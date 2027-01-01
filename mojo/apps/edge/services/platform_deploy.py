"""Durable truth and bounded evidence for platform deployment attempts."""

import contextlib
import hashlib
import json
import os
import re
import stat
import uuid
from datetime import datetime, timedelta, timezone as datetime_timezone

from django.db import IntegrityError, connection, transaction
from django.db.models import Max
from django.utils import timezone

from mojo.apps.edge.models import PlatformDeployment
from mojo.helpers import advisory_locks


EPOCH = datetime(1970, 1, 1, tzinfo=datetime_timezone.utc)
MAX_ROSTER = 128
SPECIALIZED_DEPLOY_CHANNEL = "platform-deploy"
MAX_TRANSITIONS = 64
MAX_EVIDENCE = 128
# Per KIND ("failure" and "outcome" budget separately), and the FIRST entries
# are the story — a flood of late reports can never evict them.
MAX_DIAGNOSIS = 16
MAX_TEXT = 320
EVIDENCE_TTL = 600
FLEET_PROOF_GRACE = 120
# How long a request may take to record its target before the sweep does it.
RECOVERY_GRACE = timedelta(seconds=60)
# "Whatever its queue note says", for ``transition``. None means "no note at all".
ANY_NOTE = object()
# Evidence states that end an attempt on a node. These are copied into the
# immutable diagnosis journal, because node_evidence keeps only the LATEST
# observation per runner and a later probe (verify's `unavailable`) replaces
# them (item 2225).
TERMINAL_EVIDENCE_STATES = {"failed", "identity_mismatch"}
# States that mean the node's update script finished: for an API node, that it
# is serving again. "proven" is the later identity check on top of it.
UPDATED_EVIDENCE_STATES = {"deploying", "identity_pending", "proven"}
# Failures of the request itself: the deploy never reached an orchestrator, so no
# node was told and no migration ran.
COORDINATION_FAILURES = frozenset({
    "coordination_unavailable", "orchestrator_publish_failed", "roster_unavailable"})
# Bounds for the lease-independent rollback-outcome sweep: only recently
# failed attempts are worth asking the node about, and only a handful.
ROLLBACK_OUTCOME_WINDOW = 48 * 3600
ROLLBACK_OUTCOME_SCAN = 5
# One node deploy job per runner, and the roster is capped. The bound exists so
# a malformed payload can never turn a callback into an unbounded scan.
MAX_HANDOFF_JOBS = 8
# Phase timings: a deploy pass emits about fourteen and a rollback pass adds
# ten more, so the cap is a bound on hostile input, not a working limit.
MAX_PHASES = 32
PHASE_NAME_PATTERN = re.compile(r"^[a-z_]{1,32}$")

# Which recovery control each attempt state earns. Until now this lived only in
# the browser (admin_portal/assets/features/webapps/api.js) and the endpoints
# enforced no status at all, so a caller that was not the Admin page could ask
# for a control the Admin would never have offered. Hoisted here so a
# non-browser caller — the Assistant's cloud tools — can refuse exactly what
# the Admin never offers, from the same table the page renders from.
ACTIONS_BY_STATUS = {
    PlatformDeployment.STATUS_FAILED: ("retry", "verify"),
    PlatformDeployment.STATUS_VERIFIED: ("verify", "converge"),
    PlatformDeployment.STATUS_PARTIAL: ("verify", "converge"),
    PlatformDeployment.STATUS_UNKNOWN: ("verify", "converge"),
    PlatformDeployment.STATUS_CONVERGED: ("verify",),
}

# An attempt the orchestrator is still driving earns NO control: poking it
# mid-flight only confuses the evidence. Derived from the model rather than
# retyped, so the two can never disagree.
from mojo.apps.edge.services import acme_hub_deploy

ACTIVE_STATUSES = frozenset(PlatformDeployment.ACTIVE_STATUSES)


def actions_for_status(status):
    """The recovery controls the Admin offers for one attempt status."""
    if status in ACTIVE_STATUSES:
        return ()
    return ACTIONS_BY_STATUS.get(status, ())


def _text(value, limit=MAX_TEXT):
    value = str(value or "").replace("\r", " ").replace("\n", " ")
    return value[:limit]


def _safe(value, depth=0):
    if depth > 4:
        return "[truncated]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (str, bytes, bytearray)):
        # Redact credential-shaped content independent of the surrounding key.
        # Runner/provider values are evidence, not trusted display strings.
        # bytes route through the SAME path rather than falling through to
        # _text's str() — subprocess failures carry bytes even under text=True
        # (POSIX TimeoutExpired), and b"password=..." stringified is a
        # credential that never met the redactor.
        from mojo.apps.account.services.setup_safety import sanitize
        if isinstance(value, (bytes, bytearray)):
            value = bytes(value).decode("utf-8", "replace")
        return _text(sanitize(value, max_bytes=1024))
    if isinstance(value, (list, tuple)):
        return [_safe(item, depth + 1) for item in value[:32]]
    if isinstance(value, dict):
        result = {}
        for key, item in list(value.items())[:32]:
            name = _text(key, 64)
            lowered = name.lower()
            if any(token in lowered for token in (
                    "secret", "token", "password", "credential", "private_key")):
                result[name] = "[redacted]"
            else:
                result[name] = _safe(item, depth + 1)
        return result
    return _text(value)


def _at():
    return timezone.now().isoformat()


def deployment_id(value):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def _channel_roster(channel):
    from mojo.apps import jobs
    rows = jobs.get_runners_bounded(
        channel=channel, limit=MAX_ROSTER,
        max_scan_pages=16, timeout=1.0) or []
    return sorted({
        _text(row.get("runner_id"), 64) for row in rows
        if row.get("alive") and row.get("runner_id")
    })


def edge_roster(with_api=False):
    """Freeze the API edge cohort plus specialized deployment consumers.

    The edge channel remains the API boundary. ``platform-deploy`` adds only
    workers/content nodes; direct box channels still carry the actual job.
    Duplicate consumers are classified as API.
    """
    api = _channel_roster("edge")
    specialized = _channel_roster(SPECIALIZED_DEPLOY_CHANNEL)
    roster = sorted(set(api) | set(specialized))
    if not roster:
        raise RuntimeError("runner_roster_empty")
    if len(roster) > MAX_ROSTER:
        raise RuntimeError("runner_roster_overflow")
    if not api:
        raise RuntimeError("runner_roster_no_api")
    return (roster, api) if with_api else roster


def request_key(source, sha, supplied=None):
    if source in ("github", "github_reconcile"):
        # A commit is the logical GitHub deployment. Separate webhook
        # deliveries for that unchanged commit must not recycle the fleet
        # twice; an intentional same-SHA retry uses the admin_retry source.
        # The branch check shares the key: whichever of it and the webhook
        # comes second replays the first one's row.
        raw = f"github:{sha}"
        return hashlib.sha256(raw.encode()).hexdigest()
    if supplied:
        supplied = _text(supplied, 128)
        if supplied:
            # Idempotency keys are opaque caller credentials in some clients;
            # equality is enough, so never persist or expose the raw value.
            raw = f"{source}:{supplied}"
            return hashlib.sha256(raw.encode()).hexdigest()
    raw = f"{source}:{sha}:{uuid.uuid4()}"
    return hashlib.sha256(raw.encode()).hexdigest()


@contextlib.contextmanager
def accepting():
    """One transaction that no other deploy request can be recorded during.

    Every new attempt is inserted, and every request's target written, under this
    lock. Holding it, a caller can look for a newer request and act on the answer
    before one can appear.
    """
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(%s, %s)",
                    [advisory_locks.DEPLOY_REQUEST, 1])
        yield


def database_now():
    """The current time on the one clock that all servers share.

    Not the time the transaction began, which is what the database's ``now()`` says.
    """
    if connection.vendor != "postgresql":
        return timezone.now()
    with connection.cursor() as cursor:
        cursor.execute("SELECT clock_timestamp()")
        return cursor.fetchone()[0]


def _acceptance_time():
    """The ``created`` of an attempt accepted now. Call it while ``accepting``.

    Later than every other attempt's, whatever the clocks say: one database clock
    for all servers, and never at or before the newest attempt. It is read now, not
    when the transaction began, because that was before the wait for the lock.
    """
    now = database_now()
    newest = PlatformDeployment.objects.aggregate(newest=Max("created"))["newest"]
    if newest is not None and now <= newest:
        return newest + timedelta(microseconds=1)
    return now


def acceptance_order(row):
    """When ``row`` was accepted, as whole microseconds."""
    return (row.created - EPOCH) // timedelta(microseconds=1)


def accepted_after(row):
    """Was any request accepted after ``row``?"""
    return PlatformDeployment.objects.filter(created__gt=row.created).exists()


def create(sha, actor="", source="external", created_by=None,
           idempotency_key=None, source_delivery="", retry_of=None, links=None,
           unless_newer=None):
    """Record one attempt. Returns (row, replayed).

    With ``unless_newer`` (see ``deploy.requests_seen``) nothing is recorded once
    something newer was: ``deploy.NewerDeployRequest`` is raised instead.
    """
    from mojo.apps.edge.services import deploy

    key = request_key(source, sha, idempotency_key)
    try:
        roster_result = edge_roster(with_api=True)
        # Test and third-party compatibility for a patched legacy roster
        # provider that returns only the list: every such runner was API.
        if (isinstance(roster_result, tuple) and len(roster_result) == 2):
            roster, api_roster = roster_result
        else:
            roster = list(roster_result)
            api_roster = list(roster)
        roster_available = True
    except Exception:
        # Persist the attempt before failing closed. Provider exception text is
        # deliberately discarded; a missing roster must never silently become
        # a single-runner deployment.
        roster = []
        api_roster = []
        roster_available = False
    initial_status = (PlatformDeployment.STATUS_REQUESTED if roster_available
                      else PlatformDeployment.STATUS_FAILED)
    initial_detail = ({"api_roster": list(api_roster)} if roster_available
                      else {"reason": "roster_unavailable"})
    try:
        with accepting():
            if unless_newer:
                existing = PlatformDeployment.objects.filter(request_key=key).first()
                if existing:
                    return existing, True
                if deploy.requested_since(unless_newer):
                    raise deploy.NewerDeployRequest(sha)
            accepted = _acceptance_time()
            row = PlatformDeployment.objects.create(
                sha=sha, actor=_safe(actor), source=_text(source, 32),
                created_by=created_by, request_key=key,
                source_delivery=_text(source_delivery, 128), retry_of=retry_of,
                links=_safe(links or {}),
                frozen_roster=roster, started=accepted,
                finished=None if roster_available else accepted,
                status=initial_status, detail=initial_detail,
                transitions=[{"status": initial_status,
                              "at": accepted.isoformat(), "detail": initial_detail}])
            # Not the server's clock, which auto_now_add reads.
            row.created = accepted
            PlatformDeployment.objects.filter(pk=row.pk).update(created=accepted)
            return row, False
    except IntegrityError:
        existing = PlatformDeployment.objects.filter(request_key=key).first()
        if existing is None and source == "github" and source_delivery:
            existing = PlatformDeployment.objects.filter(
                source="github", source_delivery=source_delivery)
            existing = existing.first()
        if existing is None:
            raise
        return existing, True


def get(value, for_update=False):
    value = deployment_id(value)
    if not value:
        return None
    qs = PlatformDeployment.objects
    if for_update:
        qs = qs.select_for_update()
    return qs.filter(pk=value).first()


def transition(value, status, detail=None, expected=None, finished=None,
               seen=ANY_NOTE, framework=None):
    """Move one attempt and record it. Returns whether that happened.

    Refused when the attempt has ended, when its status is not in ``expected``, or
    when its queue note is no longer ``seen`` (see ``queue_note``). ``framework`` is
    written in the same step, so only the caller that made the move writes it.
    """
    allowed = {
        PlatformDeployment.STATUS_REQUESTED,
        PlatformDeployment.STATUS_CANARY,
        PlatformDeployment.STATUS_FLEET,
        *PlatformDeployment.TERMINAL_STATUSES,
    }
    if status not in allowed:
        raise ValueError(f"invalid platform deployment status: {status}")
    with transaction.atomic():
        row = get(value, for_update=True)
        if row is None:
            return False
        if expected is not None and row.status not in set(expected):
            return False
        if seen is not ANY_NOTE and queue_note(row) != seen:
            return False
        immutable = {
            PlatformDeployment.STATUS_FAILED,
            PlatformDeployment.STATUS_SUPERSEDED,
            PlatformDeployment.STATUS_CONVERGED,
        }
        if row.status in immutable and row.status != status:
            return False
        # Another server may measure a wait from this.
        now = database_now()
        entries = list(row.transitions or [])[-(MAX_TRANSITIONS - 1):]
        entries.append({
            "status": status, "at": now.isoformat(), "detail": _safe(detail or {})})
        row.status = status
        row.transitions = entries
        if status in PlatformDeployment.TERMINAL_STATUSES or finished:
            row.finished = now
        if framework is not None:
            row.framework_version = _text(framework, 64)
        row.save(update_fields=[
            "status", "transitions", "finished", "framework_version", "modified"])
        return True


def failure_reason(row):
    """Why this attempt is ``failed``, or None when it is not.

    Read from the transition that failed it: ``detail`` only carries the reason
    of an attempt that was already failed when it was recorded.
    """
    if row is None or row.status != PlatformDeployment.STATUS_FAILED:
        return None
    for item in row.transitions or []:
        if isinstance(item, dict) and item.get("status") == PlatformDeployment.STATUS_FAILED:
            detail = item.get("detail") or {}
            return detail.get("reason") or detail.get("phase") or None
    return None


def never_started(row):
    """Did this request fail before any orchestrator took it?

    The reason alone does not say so: an attempt that had already begun could once
    be marked with one of these when the reply to its publish was lost.
    """
    return failure_reason(row) in COORDINATION_FAILURES and not any(
        item.get("status") not in (
            PlatformDeployment.STATUS_REQUESTED, PlatformDeployment.STATUS_FAILED)
        for item in row.transitions or [] if isinstance(item, dict))


def overtaken(row):
    """Did a later request take this one's place before it was ever a target?"""
    return (row is not None and row.status == PlatformDeployment.STATUS_SUPERSEDED
            and any((item.get("detail") or {}).get("reason") == "newer_request"
                    for item in row.transitions or [] if isinstance(item, dict)))


def queue_note(row):
    """The last transition that says something about this attempt's job, or None.

    Whoever wants to start an attempt reads this before looking at the lease. If it
    is different later, somebody else has queued the attempt since (``still_to_start``).
    """
    notes = [item for item in row.transitions or [] if isinstance(item, dict)
             and (item.get("detail") or {}).get("queue")]
    return notes[-1] if notes else None


def untouched(row):
    """Is there no sign that anything queued or started this attempt?"""
    return row.status == PlatformDeployment.STATUS_REQUESTED and queue_note(row) is None


def still_to_start(value, seen):
    """Lock an attempt: has nobody begun, ended or queued it since ``seen`` was read?

    ``seen`` is its ``queue_note`` at that time. A lease or a target that is free
    does not say so: the job may have been queued and both have expired since.
    """
    row = get(value, for_update=True)
    return (row is not None and row.status == PlatformDeployment.STATUS_REQUESTED
            and queue_note(row) == seen)


def interrupted(row):
    """Is there no proof that this attempt's job was queued?

    Then the process that requested it is still at work, or it died. Its last note
    can be the one written just before the publish, so a job may exist all the same.
    """
    from mojo.apps.edge.services import deploy

    if row is None or row.status != PlatformDeployment.STATUS_REQUESTED:
        return False
    note = queue_note(row)
    return note is None or note["detail"]["queue"] == deploy.QUEUE_PUBLISHING


def recovery_due(row):
    """When an ``interrupted`` attempt may be started by somebody else.

    Without a queue note, once its own process has had time to go on. With one, once
    the job that it may have queued has expired.
    """
    from mojo.apps.edge.services import deploy

    note = queue_note(row)
    if note is None:
        return row.created + RECOVERY_GRACE
    return datetime.fromisoformat(note["at"]) + timedelta(seconds=deploy.canary_timeout())


def recoverable(row):
    """May somebody other than its own process start this attempt now?"""
    return interrupted(row) and database_now() >= recovery_due(row)


def describe(row):
    """One attempt in the few facts an operator needs, or None. No node detail."""
    if row is None:
        return None
    last = row.transitions[-1] if row.transitions else {}
    return {
        "deployment": str(row.pk), "sha": row.sha, "status": row.status,
        "source": row.source, "actor": row.actor,
        "created": row.created.isoformat(), "changed": last.get("at"),
        "finished": row.finished.isoformat() if row.finished else None,
        "reason": failure_reason(row) or ("newer_request" if overtaken(row) else None),
    }


def add_link(value, kind, target):
    with transaction.atomic():
        row = get(value, for_update=True)
        if row is None:
            return False
        links = dict(row.links or {})
        kind = _text(kind, 48)
        if kind == "incident_events":
            values = list(links.get(kind) or [])
            cleaned = _text(target, 160)
            if cleaned not in values:
                values.append(cleaned)
            links[kind] = values[-16:]
        else:
            links[kind] = _text(target, 320)
        row.links = links
        row.save(update_fields=["links", "modified"])
        return True


def _diagnosis_key(detail):
    detail = detail if isinstance(detail, dict) else {}
    # identity_mismatch details carry `reason`, not `phase`.
    return detail.get("phase") or detail.get("reason")


def _append_diagnosis(row, runner, detail=None, proof=None, kind="failure"):
    """Append one entry to an already-locked row's diagnosis, or refuse.

    Returns the rebuilt list, or None when the entry is refused: the runner is
    not in the frozen roster, this kind's budget is already spent (the first
    entries ARE the story and are never evicted), or an entry with the same
    (kind, runner, phase-or-reason) already exists — idempotence against
    repeated callbacks and repeated sweeps. The append rules live here once;
    `record_diagnosis` and `evidence` both route through it.
    """
    runner = _text(runner, 64)
    if runner not in set(row.frozen_roster or []):
        return None
    kind = _text(kind, 16)
    detail = _safe(detail or {})
    entries = [item for item in list(row.diagnosis or []) if isinstance(item, dict)]
    if len([item for item in entries if item.get("kind") == kind]) >= MAX_DIAGNOSIS:
        return None
    key = _diagnosis_key(detail)
    for item in entries:
        if (item.get("kind") == kind and item.get("runner") == runner
                and _diagnosis_key(item.get("detail")) == key):
            return None
    entries.append({
        "runner": runner, "at": _at(), "kind": kind,
        "detail": detail, "proof": _safe(proof or {}),
    })
    return entries


def record_diagnosis(value, runner, detail=None, proof=None, kind="failure"):
    """Append one immutable diagnosis entry under the same row-lock pattern
    as `evidence()`. Returns whether the entry landed."""
    with transaction.atomic():
        row = get(value, for_update=True)
        if row is None:
            return False
        entries = _append_diagnosis(
            row, runner, detail=detail, proof=proof, kind=kind)
        if entries is None:
            return False
        # Assign the rebuilt list rather than mutating the fetched one, the
        # same way evidence() assigns row.node_evidence.
        row.diagnosis = entries
        row.save(update_fields=["diagnosis", "modified"])
        return True


def evidence(value, runner, state, proof=None, detail=None):
    """Append one sanitized, bounded node observation under a row lock."""
    with transaction.atomic():
        row = get(value, for_update=True)
        if row is None or _text(runner, 64) not in set(row.frozen_roster or []):
            return False
        observed = timezone.now()
        entry = {
            "runner": _text(runner, 64), "state": _text(state, 32),
            "observed_at": observed.isoformat(),
            "stale_after": (observed + timedelta(seconds=EVIDENCE_TTL)).isoformat(),
            "proof": _safe(proof or {}), "detail": _safe(detail or {}),
        }
        # Latest-per-runner truth: repeated callbacks replace their runner's
        # observation and cannot evict proof for another frozen-roster member.
        by_runner = {
            item.get("runner"): item for item in list(row.node_evidence or [])
            if isinstance(item, dict) and item.get("runner")
        }
        by_runner[entry["runner"]] = entry
        row.node_evidence = [
            by_runner[name] for name in sorted(by_runner)
            if name in set(row.frozen_roster or [])
        ][:MAX_EVIDENCE]
        update_fields = ["node_evidence", "modified"]
        if entry["state"] in TERMINAL_EVIDENCE_STATES:
            # A terminal observation is the attempt's failure story; copy it
            # into the append-only journal before a later probe replaces this
            # runner's node_evidence entry.
            entries = _append_diagnosis(
                row, runner, detail=detail, proof=proof, kind="failure")
            if entries is not None:
                row.diagnosis = entries
                update_fields.append("diagnosis")
        row.save(update_fields=update_fields)
        return True


def parse_phases(text):
    """Phase timings as the node scripts append them, as bounded entries.

        <pass> <name> <value> <unit>        deploy post_deploy 41230 ms

    This is data written by a shell script on a box, read by the platform, so
    it is parsed as hostile input: fixed shape, a name charset, digits only,
    a known unit, and a hard entry cap. Anything that does not fit is dropped
    silently — a malformed line is a missing timing, never an error and never
    a reason to fail a deploy callback.

    Seconds normalise to milliseconds and are marked `approx`: `date +%s%3N`
    is a GNU extension, and a node whose date does not support it still has
    something worth reporting.
    """
    entries = []
    for line in (text or "").splitlines():
        if len(entries) >= MAX_PHASES:
            break
        parts = line.split()
        if len(parts) != 4:
            continue
        pass_name, name, value, unit = parts
        if pass_name not in ("deploy", "rollback"):
            continue
        if not PHASE_NAME_PATTERN.match(name):
            continue
        if not value.isdigit() or len(value) > 12:
            continue
        if unit not in ("ms", "s"):
            continue
        entry = {"phase": name, "pass": pass_name,
                 "ms": int(value) * (1000 if unit == "s" else 1)}
        if unit == "s":
            entry["approx"] = True
        entries.append(entry)
    return entries


def record_engine_restart(value):
    """Close the phase table with the one gap the node cannot time itself.

    update.sh's last act is to stop the engine that is running the deploy job,
    so nothing on the node is alive to time what happens next: the engine
    coming back on the new code and proving the release. That interval is
    measured HERE instead — from the `verified` transition the dying node
    wrote to the moment its replacement converges the row — and appended as a
    normal phase entry, so the table reads end to end.

    Idempotent, and silent about every failure: a missing timing is a missing
    timing.
    """
    from django.utils.dateparse import parse_datetime
    from mojo.helpers import logit

    try:
        with transaction.atomic():
            row = get(value, for_update=True)
            if row is None:
                return False
            at = None
            for entry in reversed(list(row.transitions or [])):
                if (isinstance(entry, dict)
                        and entry.get("status") == PlatformDeployment.STATUS_VERIFIED):
                    at = entry.get("at")
                    break
            started = parse_datetime(at) if at else None
            if started is None:
                return False
            elapsed = (database_now() - started).total_seconds()
            if elapsed < 0:
                return False
            detail = dict(row.detail or {})
            phases = [item for item in (detail.get("phases") or [])
                      if isinstance(item, dict)]
            if any(item.get("phase") == "engine_restart" for item in phases):
                return False
            phases.append({"phase": "engine_restart", "pass": "deploy",
                           "ms": int(elapsed * 1000)})
            detail["phases"] = phases[:MAX_PHASES]
            row.detail = detail
            row.save(update_fields=["detail", "modified"])
            return True
    except Exception:
        logit.exception(
            f"edge deploy {value}: failed to record the engine restart phase")
        return False


def record_phases(value, entries):
    """Store a node's phase timings on the durable row's `detail`."""
    from mojo.helpers import logit

    try:
        if not entries:
            return False
        with transaction.atomic():
            row = get(value, for_update=True)
            if row is None:
                return False
            detail = dict(row.detail or {})
            detail["phases"] = _safe(list(entries)[:MAX_PHASES])
            row.detail = detail
            row.save(update_fields=["detail", "modified"])
            return True
    except Exception:
        logit.exception(f"edge deploy {value}: failed to record phase timings")
        return False


def close_handoff_job(value, state="completed"):
    """Close this deployment's node job before its engine is killed.

    update.sh stops the engine that is running `deploy_node` for this exact
    deployment, so that job never ends on its own: the row stays `running`
    with a live in-flight lease, and the story of the deploy is told by a
    later reaper timing the lease out. The node knows the real outcome at
    callback time — it is the thing reporting it — so it writes the terminal
    status here, and drops the in-flight entry the dying engine will not.

    EVERY MATCH IS SCOPED TO THIS NODE. There is no unscoped path, and none
    may be added. A fleet deploy publishes ONE deployment UUID to EVERY node
    (`asyncjobs._publish_deploy_node`), and every node reaches this call, so
    the deployment alone identifies up to a whole fleet of sibling rows.
    Closing those records peers `completed` before they have finished and
    deletes the in-flight leases whose expiry is the only thing that ever
    detects an abandoned node deploy — and on the failure path it rewrites
    healthy peers to `failed`. Two matches run, in order:

    1. `payload["runner"]` — the node the row was PUBLISHED for. Published
       intent, which nothing rewrites, unlike `runner_id` (stamped by
       whichever engine claimed the row).
    2. `runner_id` or `channel` equal to `deploy.local_runner_id()` — for rows
       published BEFORE the payload carried `runner`, which is the deploy that
       ships this code and no later one.

    No match closes NOTHING. It is not a signal that this node's row is
    somewhere else; it is the ordinary state after this node has ALREADY
    closed its own row, because `close_handoff_job` runs twice per node per
    deploy — once from `deploy_status set` and once from the `handoff` verb in
    update.sh's restart tail, which cannot know the first ran. A fallback that
    widens on "no rows" therefore fires on the second call, when the only
    remaining `running` rows on that deployment are the PEERS. That is how
    this bug shipped twice.

    A node started with an explicit `--runner-id` (mojo.apps.jobs.cli daemon
    mode; `jobman start` passes none) has a runner id `local_runner_id()`
    cannot predict, and closes nothing here. That is deliberate and is the
    cheaper of the two errors: one job row left for the reaper to time out,
    against destroying the only detector of a hung peer.

    Every failure is logged and swallowed. This runs on the deploy callback
    and on the rollback report; neither may be blocked by a jobs-plane
    problem, the same rule `_report_failure_incident` follows.

    Returns the number of rows closed.
    """
    from django.db.models import Q
    from mojo.helpers import logit

    try:
        if state not in ("completed", "failed"):
            raise ValueError(f"invalid handoff job state: {state}")
        owner = deployment_id(value)
        if not owner:
            return 0
        from mojo.apps.jobs.manager import get_manager
        from mojo.apps.jobs.models import Job, JobEvent
        from mojo.apps.edge.services import deploy

        local = deploy.local_runner_id()
        if not local:
            logit.warn(
                f"edge deploy {value}: no local runner id — closing no node "
                "job rather than guessing which of the fleet's is ours")
            return 0
        candidates = Job.objects.filter(
            func=deploy.DEPLOY_NODE_JOB, status="running",
            payload__deployment=owner)
        # The slice is a hostile-input guard only. A node USUALLY owns one
        # running deploy_node row per deployment, but not always: a capacity
        # converge retry after proof_timeout republishes under a previous
        # deployment's uuid (aws/services/capacity.py), so two can be live at
        # once. Both are still THIS node's, and both should close — the bound
        # caps a hostile row count, it does not paper over an anomaly. What
        # makes it safe is that each match below is scoped to this node, so
        # the slice can never span peers. Ordered so the bound is
        # deterministic rather than whatever the planner returned.
        rows = list(candidates.filter(
            payload__runner=local).order_by("created")[:MAX_HANDOFF_JOBS])
        if not rows:
            rows = list(candidates.filter(
                Q(runner_id=local) | Q(channel=local)
            ).order_by("created")[:MAX_HANDOFF_JOBS])
        if not rows:
            logit.info(
                f"edge deploy {value}: no running node job for {local} — "
                "already closed, or this engine was named with --runner-id")
            return 0
        closed = 0
        for job in rows:
            metadata = dict(job.metadata or {})
            metadata["handoff"] = True
            # Compare-and-set on `running`: a job the engine somehow DID
            # finish keeps the outcome it reported for itself.
            if not Job.objects.filter(pk=job.pk, status="running").update(
                    status=state, finished_at=timezone.now(),
                    metadata=metadata, modified=timezone.now()):
                continue
            JobEvent.objects.create(
                job=job, channel=job.channel, event=state,
                runner_id=job.runner_id, attempt=job.attempt,
                details={"reason": "deploy_engine_handoff"})
            get_manager().release_inflight(job.channel, job.pk)
            closed += 1
        return closed
    except Exception:
        logit.exception(
            f"edge deploy {value}: failed to close the handoff job")
        return 0


_DESIRED_UNSET = object()


def strip_stderr_tail(entries):
    """Copy evidence-shaped entries with any `detail.stderr_tail` removed.

    The tail is the last lines of update-script stderr. It is redacted per
    line, but the redactor has gaps a credential can survive, so only
    view_platform_security / manage_platform / admin may read it.

    Copies rather than pops in place: `serialize` is called on rows other code
    paths go on to save, and mutating `row.node_evidence` here would persist
    the stripped copy and destroy the durable evidence.
    """
    result = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            result.append(entry)
            continue
        detail = entry.get("detail")
        if isinstance(detail, dict) and "stderr_tail" in detail:
            entry = dict(entry)
            detail = dict(detail)
            detail.pop("stderr_tail", None)
            entry["detail"] = detail
        result.append(entry)
    return result


def _node_summary(row):
    """Bucket counts a UI can render without re-deriving evidence semantics.

    The buckets partition the OBSERVED entries — they always sum to
    len(node_evidence) — while `expected` is the frozen roster size.
    """
    summary = {"expected": len(row.frozen_roster or []), "proven": 0,
               "reported": 0, "failed": 0, "dispatched": 0, "other": 0}
    for item in row.node_evidence or []:
        state = item.get("state") if isinstance(item, dict) else None
        if state == "proven":
            summary["proven"] += 1
        elif state in ("deploying", "identity_pending"):
            summary["reported"] += 1
        elif state in ("failed", "identity_mismatch", "publish_failed"):
            summary["failed"] += 1
        elif state == "dispatched":
            summary["dispatched"] += 1
        else:
            # unavailable, rolled_back, and anything unrecognized.
            summary["other"] += 1
    return summary


def serialize(row, desired_commit=_DESIRED_UNSET, include_stderr=False):
    duration = None
    if row.started:
        duration = ((row.finished or database_now()) - row.started).total_seconds()
    desired = desired_commit
    if desired_commit is _DESIRED_UNSET:
        desired = None
        try:
            from mojo.apps.edge.services import deploy
            target = deploy.get_target()
            desired = (target or {}).get("sha")
        except Exception:
            pass
    current = sorted({
        str((item.get("proof") or {}).get("platform_sha"))
        for item in (row.node_evidence or []) if isinstance(item, dict)
        and (item.get("proof") or {}).get("platform_sha")
    })
    return {
        "id": str(row.pk), "created": row.created.isoformat(), "sha": row.sha,
        "framework_version": row.framework_version, "status": row.status,
        "source": row.source, "actor": row.actor,
        "retry_of": str(row.retry_of_id) if row.retry_of_id else None,
        "frozen_roster": list(row.frozen_roster or []),
        "transitions": (list(row.transitions or []) if include_stderr
                        else strip_stderr_tail(row.transitions)),
        "node_evidence": (list(row.node_evidence or []) if include_stderr
                          else strip_stderr_tail(row.node_evidence)),
        "diagnosis": (list(row.diagnosis or []) if include_stderr
                      else strip_stderr_tail(row.diagnosis)),
        "node_summary": _node_summary(row),
        "links": dict(row.links or {}), "detail": dict(row.detail or {}),
        "started": row.started.isoformat() if row.started else None,
        "finished": row.finished.isoformat() if row.finished else None,
        "duration_seconds": round(duration, 3) if duration is not None else None,
        "current_commits": current, "desired_commit": desired,
    }


def last_converged_framework():
    """The framework version of the newest CONVERGED deploy, or None.

    Converged and not merely released: that status is the reconciler's proof
    that every frozen runner answered with this deployment's UUID and SHA,
    which is the only evidence the version actually RUNS on this fleet. A
    `fleet` row is a dispatch, not a proof, and holding at one would freeze the
    fleet onto a version that may never have booted.
    """
    return PlatformDeployment.objects.filter(
        status=PlatformDeployment.STATUS_CONVERGED).exclude(
            framework_version="").order_by("-created").values_list(
                "framework_version", flat=True).first() or None


def last_converged_deployment():
    """The newest CONVERGED deploy ROW, or None. See last_converged_framework."""
    return PlatformDeployment.objects.filter(
        status=PlatformDeployment.STATUS_CONVERGED).order_by("-created").first()


def same_sha_retry(row, actor, created_by=None, idempotency_key=None):
    """Retry one proven SHA through the same coordination path as a deploy.

    Creating the durable row alone leaves it in ``requested`` forever: no
    target lease is armed and no orchestrator job is published.  Re-enter the
    uniform receiver so an active deploy chains the target and an idle fleet
    starts the retry immediately.
    """
    from mojo.apps.edge.services import deploy

    _started, deployment = deploy.request_deploy(
        row.sha, actor=actor, source="admin_retry", created_by=created_by,
        idempotency_key=idempotency_key, retry_of=row,
        return_deployment=True)
    return deployment


def proof_matches(row, proof):
    """True only for this attempt's exact UUID and a full live commit SHA."""
    if not isinstance(proof, dict):
        return False
    from mojo.apps.edge.services import deploy
    sha = proof.get("platform_sha")
    return bool(
        proof.get("platform_deployment") == str(row.pk)
        and isinstance(sha, str) and len(sha) == 40
        and deploy.is_valid_sha(sha) and sha.startswith(row.sha))


def collect_proofs(roster, data=None, timeout=2.0):
    """What each runner says it is running: ``{runner: proof or None}``.

    Bounded, and read-only. A runner that does not answer in time is None or
    absent.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError
    from mojo.apps.jobs.manager import get_manager

    manager = get_manager()

    def collect(runner):
        response = manager.execute_on_runner(
            runner, "mojo.apps.edge.services.readiness.local_node_proof",
            data or {}, timeout=timeout)
        return response.get("result") if (
            isinstance(response, dict) and response.get("status") == "success") else None

    results = {}
    pool = ThreadPoolExecutor(max_workers=min(8, max(1, len(roster))))
    futures = {pool.submit(collect, runner): runner for runner in roster}
    try:
        for future in as_completed(futures, timeout=max(timeout + 1.0, 2.0)):
            runner = futures[future]
            try:
                results[runner] = future.result()
            except Exception:
                results[runner] = None
    except TimeoutError:
        pass
    finally:
        for future in futures:
            future.cancel()
        pool.shutdown(wait=False, cancel_futures=True)
    return results


def verify(value, timeout=2.0):
    """Collect bounded UUID/SHA proof from the frozen edge-channel roster."""
    row = get(value)
    if row is None:
        return None
    roster = list(row.frozen_roster or [])[:MAX_ROSTER]
    results = collect_proofs(
        roster, {"deployment": str(row.pk), "sha": row.sha}, timeout=timeout)

    proven = 0
    for runner in roster:
        proof = results.get(runner)
        good = proof_matches(row, proof)
        if good:
            proven += 1
        evidence(
            row.pk, runner, "proven" if good else "unavailable",
            proof=proof or {}, detail={} if good else {"reason": "proof_unavailable"})
    if roster and proven == len(roster):
        status = PlatformDeployment.STATUS_CONVERGED
    elif proven:
        status = PlatformDeployment.STATUS_PARTIAL
    else:
        status = PlatformDeployment.STATUS_UNKNOWN
    transition(row.pk, status, {"proven": proven, "expected": len(roster)})
    return get(row.pk)


def converge(value):
    """Publish existing desired hosting state, then return current UUID proof."""
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import convergence

    row = get(value)
    if row is None:
        return None
    receipts = []
    for pool in cronjobs.converge_pools()[:32]:
        result = convergence.publish_pool(pool)
        receipts.append({
            "pool": pool, "status": _text(getattr(result, "status", "unknown"), 32),
        })
    transition(row.pk, row.status, {"convergence": receipts})
    return verify(row.pk)


def _local_evidence(row, runner_id):
    for entry in reversed(list(row.node_evidence or [])):
        if isinstance(entry, dict) and entry.get("runner") == runner_id:
            return entry
    return None


def latest_evidence(value, runner_id):
    """One runner's newest observation on a deployment row, or None."""
    row = get(value)
    return _local_evidence(row, runner_id) if row is not None else None


@contextlib.contextmanager
def _handoff_lock(parent=None):
    """Try the node's lock. Yield (our descriptor or None, last parent UUID).

    The UUID scopes the stale sweep and distinguishes a dead guarded parent
    from an older parent that never took this lock. Only flock proves liveness.
    """
    import fcntl
    import time
    from django.conf import settings
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    root = getattr(settings, "VAR_ROOT", None) or os.path.join(settings.PROJECT_ROOT, "var")
    fd = os.open(os.path.join(root, "deploy_handoff.lock"),
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError("unsafe deployment handoff lock")
        # A successor may own the lease before its predecessor finishes a
        # long script. Keep only the successor's own claim alive while it
        # waits. A duplicate or a finalizer must never wait for this lock.
        deadline = time.monotonic() + deploy.SCRIPT_TIMEOUT + asyncjobs.RESTART_MARGIN
        renew_at = 0
        acquired = None
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = fd
                break
            except BlockingIOError:
                if not parent or os.pread(fd, 36, 0) == parent.encode("ascii"):
                    break
                now = time.monotonic()
                if now >= deadline:
                    raise TimeoutError("deployment handoff timed out") from None
                if now >= renew_at:
                    if not deploy.touch_status(parent):
                        raise TimeoutError("deployment handoff lease lost") from None
                    renew_at = now + max(1, deploy.status_ttl() // 3)
                time.sleep(0.25)
        if renew_at and not deploy.touch_status(parent):
            raise TimeoutError("deployment handoff lease lost")
        yield acquired, os.pread(fd, 36, 0).decode("ascii", "replace")
    finally:
        # Never unlock explicitly or unlink. The detached stop can still
        # hold a duplicate of this open file description after we return.
        os.close(fd)


@contextlib.contextmanager
def local_handoff(value):
    """Exclude local finalizers until the API parent and its delayed stop exit."""
    owner = deployment_id(value)
    if not owner:
        raise ValueError("invalid deployment handoff UUID")
    with _handoff_lock(parent=owner) as (fd, _):
        if fd is None:
            raise BlockingIOError("deployment handoff busy")
        if os.pwrite(fd, owner.encode("ascii"), 0) != len(owner):
            raise OSError("incomplete deployment handoff UUID")
        yield fd


def sole_api_runner(row, runner):
    """Was this runner the deployment's only API server?"""
    roster = row.frozen_roster or []
    api = (row.detail or {}).get("api_roster")
    return runner in roster and (api if isinstance(api, list) else roster) == [runner]


def _legacy_handoff(row, runner, guarded_owner, engine_started_at=None):
    """Bound the first upgrade's wait for a parent without a descriptor."""
    if str(row.pk) == guarded_owner or not sole_api_runner(row, runner):
        return False
    from django.db.models import Q
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    now = timezone.now()
    started = now - timedelta(seconds=deploy.SCRIPT_TIMEOUT + asyncjobs.RESTART_MARGIN)
    finished = now - timedelta(seconds=asyncjobs.ENGINE_RECYCLE_WINDOW)
    if engine_started_at is not None:
        # A replacement engine can finish its predecessor's handoff now.
        # The scheduler has no such start identity.
        started = max(started, engine_started_at)
        finished = max(finished, engine_started_at)
    return Job.objects.filter(
        Q(status="running", started_at__gte=started)
        | Q(status="running", started_at__isnull=True, created__gte=started)
        | Q(finished_at__gte=finished),
        func=deploy.DEPLOY_NODE_JOB, payload__deployment=str(row.pk),
        payload__runner=runner).exists()


@acme_hub_deploy.guarded
def _finalize_local_outcome(guarded_owner, engine_started_at):
    """Consume the transient unit's result after a profile restarts its engine."""
    from mojo.apps.edge.services import deploy, readiness

    outcome = readiness._read_deploy_outcome()
    owner = deployment_id(outcome.get("deployment"))
    if not owner:
        return None
    row = get(owner)
    runner = deploy.local_runner_id()
    outcome_sha = outcome.get("sha") or ""
    if (row is None or runner not in set(row.frozen_roster or [])
            or not outcome_sha.startswith(row.sha)
            or _legacy_handoff(row, runner, guarded_owner, engine_started_at)):
        return None
    observed = _local_evidence(row, runner)
    if (outcome.get("status") == "failed"
            and observed and observed.get("state") == "failed"):
        return None

    if outcome.get("status") == "failed":
        evidence(
            row.pk, runner, "failed",
            detail={"phase": "update_script",
                    "node_type": outcome.get("node_type")})
        close_handoff_job(row.pk, state="failed")
        current = deploy.get_status() or {}
        if current.get("deployment") == str(row.pk):
            transition(row.pk, PlatformDeployment.STATUS_FAILED,
                       {"reason": "post_restart_failed"})
            if deploy.clear_status(row.pk):
                deploy.resume_stranded_target()
        return str(row.pk)

    roster = list(row.frozen_roster or [])
    local_canary = (row.status == PlatformDeployment.STATUS_CANARY
                    and sole_api_runner(row, runner))
    if (observed and observed.get("state") == "proven"
            and not (len(roster) == 1
                     and row.status != PlatformDeployment.STATUS_CONVERGED)
            and not local_canary):
        return None

    try:
        proof = readiness.local_node_proof()
    except Exception:
        return None
    if not proof_matches(row, proof):
        return None
    if proof.get("node_type") != outcome.get("node_type"):
        return None
    # Without its target or lease a mixed canary cannot release peers.
    # Repeating the identical proof must not renew its age every sweep.
    if not (observed and observed.get("state") == "proven"
            and proof_matches(row, observed.get("proof"))):
        evidence(row.pk, runner, "proven", proof=proof,
                 detail={"node_type": outcome.get("node_type")})
    close_handoff_job(row.pk, state="completed")

    if len(roster) == 1:
        transition(
            row.pk, PlatformDeployment.STATUS_CONVERGED,
            {"source": "post_restart", "proven": 1, "expected": 1})
        record_engine_restart(row.pk)
        if deploy.clear_status(row.pk):
            deploy.resume_stranded_target()
    elif local_canary:
        # Sole API node in a mixed fleet: its orchestrator returned before
        # queueing a job to itself. The replacement engine now has exact proof
        # and can release the non-API cohort without inventing a role RPC.
        _release_local_peers(row, runner)
    return str(row.pk)


def _release_local_peers(row, runner):
    """Only the canary -> fleet winner may tell the specialized nodes."""
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    owner = str(row.pk)

    def still_ours(stage):
        lease, current = asyncjobs._check_lease(
            owner, row.sha, f"mid_{stage}", expected=[stage])
        if lease == asyncjobs.LEASE_MOVED:
            deploy.resume_stranded_target()
        if (lease != asyncjobs.LEASE_HELD or current.get("sha") != row.sha
                or current.get("state") not in (deploy.STATUS_MIGRATING, deploy.STATUS_DEPLOYING)):
            return False
        target = deploy.get_target() or {}
        if target and target.get("deployment") != owner:
            if transition(row.pk, "superseded", {
                    "reason": f"target_moved_mid_{stage}",
                    "next_deployment": target.get("deployment")}, expected=[stage]):
                if deploy.clear_status(row.pk):
                    deploy.resume_stranded_target()
            return False
        return target.get("deployment") == owner and target.get("sha") == row.sha

    if not still_ours("canary") or not transition(
            row.pk, "fleet", {"canary": runner, "proven": True,
                              "verification": "pending"}, expected=["canary"]):
        return
    peers = [peer for peer in row.frozen_roster if peer != runner]
    for index, peer in enumerate(peers):
        if not still_ours("fleet"):
            return
        outcome, why = asyncjobs._dispatch_node(
            peer, row.sha, row.framework_version, False, owner, False, "mid_fleet")
        if outcome != asyncjobs.DISPATCHED:
            asyncjobs._stop_rollout(
                row.sha, runner, row.framework_version, owner, outcome, why,
                stage="mid_fleet", runner=peer, updated=[runner],
                updating=peers[:index], not_told=peers[index + 1:])
            return
    if deploy.clear_status(row.pk):
        deploy.resume_stranded_target()


def finalize_post_restart(engine_started_at=None):
    """Finalize local proof only after the parent releases the handoff.

    Both the startup hook and the periodic sweep call this. The callback
    reports intent. Only a matching terminal owner can release its lease.
    """
    with _handoff_lock() as (fd, guarded_owner):
        if fd is None:
            return None
        return (_finalize_local_outcome(guarded_owner, engine_started_at)
                or _finalize_terminal_lease(guarded_owner, engine_started_at))


def _finalize_terminal_lease(guarded_owner, engine_started_at):
    """Bridge a callback-only script with no matching outcome file."""
    from mojo.apps.edge.services import deploy, readiness

    current = deploy.get_status() or {}
    if current.get("state") not in deploy.TERMINAL_STATES:
        return None
    owner = deployment_id(current.get("deployment"))
    if not owner:
        # Empty-UUID v1 leases have no safe durable owner and remain TTL-bound.
        return None
    row = get(owner)
    if row is None:
        if deploy.clear_status(owner):
            deploy.resume_stranded_target()
            return owner
        return None

    runner_id = deploy.local_runner_id()
    roster = list(row.frozen_roster or [])
    mixed = (len(roster) > 1 and row.status == PlatformDeployment.STATUS_CANARY
             and sole_api_runner(row, runner_id))
    if ((not mixed and roster != [runner_id])
            or _legacy_handoff(row, runner_id, guarded_owner, engine_started_at)):
        return None
    observed = _local_evidence(row, runner_id)
    if not observed:
        return None

    if current.get("state") == deploy.STATUS_FAILED:
        if observed.get("state") not in {"failed", "identity_mismatch"}:
            return None
        if row.status != PlatformDeployment.STATUS_FAILED:
            if not transition(
                    row.pk, PlatformDeployment.STATUS_FAILED,
                    {"reason": "post_restart_failed"}):
                return None
    else:
        if observed.get("state") not in {
                deploy.STATUS_DEPLOYING, "identity_pending", "proven"}:
            return None
        try:
            proof = readiness.local_node_proof()
        except Exception:
            return None
        if not proof_matches(row, proof) or (mixed and proof.get("node_type") != "api"):
            return None
        if not evidence(row.pk, runner_id, "proven", proof=proof, detail={}):
            return None
        if mixed:
            # Custom API updaters may publish identity and terminal intent
            # without the packaged outcome. Apply the same peer release gate.
            close_handoff_job(row.pk, state="completed")
            _release_local_peers(row, runner_id)
            return str(row.pk)
        if row.status != PlatformDeployment.STATUS_CONVERGED:
            if not transition(
                    row.pk, PlatformDeployment.STATUS_CONVERGED,
                    {"source": "post_restart", "proven": 1, "expected": 1}):
                return None
        # The node timed everything up to its own death; this is the rest.
        record_engine_restart(row.pk)

    if not deploy.clear_status(row.pk):
        return None
    deploy.resume_stranded_target()
    return str(row.pk)


def record_rollback_outcomes():
    """Close the loop on a failed single-runner deploy: what runs there NOW?

    Lease-independent and idempotent, unlike `finalize_post_restart` — a
    failed lease may be long cleared (or expired) by the time this node's
    replacement engine runs, yet the durable row still says only "failed",
    never whether the rollback took. The node's own identity answers that: a
    valid FOREIGN identity (another attempt's UUID with a full live SHA)
    proves the node serves something other than the failed attempt, so a
    `rolled_back` observation plus an outcome-kind diagnosis entry is
    recorded. The node's OWN identity, an empty one, or an invalidated one
    proves nothing and records nothing. Single-runner rosters only — on a
    multi-node fleet this node's identity says nothing about the canary that
    failed. Returns the number of attempts recorded.
    """
    from mojo.apps.edge.services import deploy, readiness

    runner = deploy.local_runner_id()
    cutoff = timezone.now() - timedelta(seconds=ROLLBACK_OUTCOME_WINDOW)
    rows = PlatformDeployment.objects.filter(
        status=PlatformDeployment.STATUS_FAILED,
        modified__gte=cutoff).order_by("-modified")[:ROLLBACK_OUTCOME_SCAN]
    candidates = []
    for row in rows:
        if list(row.frozen_roster or []) != [runner]:
            continue
        kinds = {item.get("kind") for item in (row.diagnosis or [])
                 if isinstance(item, dict)}
        if "failure" in kinds and "outcome" not in kinds:
            candidates.append(row)
    if not candidates:
        return 0
    try:
        proof = readiness.local_node_proof()
    except Exception:
        return 0
    proof = proof if isinstance(proof, dict) else {}
    sha = proof.get("platform_sha")
    owner = proof.get("platform_deployment")
    if not (isinstance(sha, str) and len(sha) == 40 and deploy.is_valid_sha(sha)):
        return 0
    if not owner:
        return 0
    recorded = 0
    for row in candidates:
        if str(owner) == str(row.pk):
            # The node still proves THIS attempt; its own identity is not
            # evidence of a rollback (the SAME_RELEASE failure case).
            continue
        evidence(row.pk, runner, "rolled_back", proof=proof,
                 detail={"reason": "post_restart_observation"})
        if record_diagnosis(row.pk, runner, detail={"phase": "rolled_back"},
                            proof=proof, kind="outcome"):
            recorded += 1
    return recorded


def _end_stale(row, status, reason):
    """An expired or failed lease can still belong to a live local parent."""
    from mojo.apps.edge.services import deploy

    def close():
        return transition(row.pk, status, {"reason": reason}, expected=[row.status])

    if row.status != PlatformDeployment.STATUS_CANARY:
        return close()
    with _handoff_lock() as (fd, guarded_owner):
        if fd is None and guarded_owner == str(row.pk):
            return False
        runner = deploy.local_runner_id()
        # A specialized peer can win the shared cron. Its local lock says
        # nothing about the API engine, so consult that runner's exact job.
        api = (row.detail or {}).get("api_roster")
        if isinstance(api, list) and len(api) == 1 and api[0] != runner:
            runner, guarded_owner = api[0], None
        if _legacy_handoff(row, runner, guarded_owner):
            return False
        return close()


def reconcile_stale(verify_fleet=None):
    """Verify released fleets, then close abandoned coordination attempts.

    ``verify_fleet`` is an injection seam for tests (None means the module's
    own ``verify``).
    """
    from datetime import timedelta
    from mojo.apps.edge.services import deploy

    if verify_fleet is None:
        verify_fleet = verify

    finalize_post_restart()
    record_rollback_outcomes()
    now = timezone.now()
    cutoff = now - timedelta(seconds=max(60, deploy.status_ttl()))
    proof_cutoff = now - timedelta(seconds=FLEET_PROOF_GRACE)
    active = list(PlatformDeployment.objects.filter(
        status__in=PlatformDeployment.ACTIVE_STATUSES).order_by("modified")[:100])
    changed = 0
    current = deploy.get_status()
    target = deploy.get_target() or {}
    for row in active:
        if current and current.get("deployment") == str(row.pk):
            if current.get("state") != deploy.STATUS_FAILED:
                # A live lease means the deploy is still running: hands off.
                continue
            # A terminal-failed lease is the node's own report that this
            # attempt is over. Nothing else closes it — the orchestrator that
            # would have is exactly the thing that died — so the row sat
            # `canary` forever and the lease held the plane shut for its TTL.
            if _end_stale(row, PlatformDeployment.STATUS_FAILED, "node_reported_failed"):
                changed += 1
                deploy.clear_status(row.pk)
            continue
        if (row.status == PlatformDeployment.STATUS_FLEET
                and row.modified < proof_cutoff):
            try:
                result = verify_fleet(row.pk)
            except Exception:
                # A transient jobs/Redis failure leaves the row active for the
                # next bounded sweep; it must not become a false terminal.
                continue
            changed += int(result is not None and result.status in {
                PlatformDeployment.STATUS_CONVERGED,
                PlatformDeployment.STATUS_PARTIAL,
                PlatformDeployment.STATUS_UNKNOWN,
            })
        elif row.modified < cutoff:
            if interrupted(row) and target.get("deployment") == str(row.pk):
                # The live target names this row: it is the fleet's desired
                # state, not an abandoned attempt. resume_stranded_target owns
                # it — closing it `unknown` here would erase the only record
                # of what the fleet is supposed to converge onto. One that was
                # certainly queued is resumed by nobody, so it is closed below.
                continue
            if interrupted(row) and not accepted_after(row):
                # The process that requested it died, and the target is lost too.
                # recover_lost_target owns it, whatever kept that from acting yet.
                continue
            never_orchestrated = row.status == PlatformDeployment.STATUS_REQUESTED
            # expected: only the caller that moves the row out of the status
            # it saw may report. Two sweeps can hold the same snapshot (the
            # cron claim fails open), and the second must find it changed.
            aged_out = _end_stale(
                row, PlatformDeployment.STATUS_UNKNOWN, "coordination_lease_expired")
            changed += int(aged_out)
            if aged_out and never_orchestrated:
                _report_never_orchestrated(row)
    return changed


def _report_never_orchestrated(row):
    """One incident for a deployment that aged out without ever being driven.

    Its orchestrate job never ran: it expired in the queue behind other work,
    or was never published. The orchestrator's own lease-expiry reports cannot
    cover this, because that code never executed. Called only on the row's
    transition to ``unknown``, so a later sweep cannot file it twice. Never
    raises: the sweep closes other rows after this one.
    """
    from mojo.helpers import logit
    try:
        from mojo.apps.incident import reporter
        event = reporter.report_event(
            f"deploy {row.sha}: the deployment was requested but never "
            f"orchestrated — its coordination lease expired with no "
            f"orchestrator running, so no node was told to update; check that "
            f"the job engines have a free worker, then retry the deployment",
            title="Edge deploy was never orchestrated",
            category="edge_deploy", level=7)
        add_link(row.pk, "incident_events", event.pk)
    except Exception as exc:
        logit.error(f"edge deploy {row.sha}: failed to report never-orchestrated: {exc}")
