"""
Django-MOJO Jobs System - Public API

A reliable background job system for Django with Redis fast path and Postgres truth.
"""
import json
import re
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Optional, Union

from django.utils import timezone
from django.db import DatabaseError, router, transaction

from mojo.helpers import logit
from mojo.helpers.settings import settings
from mojo.apps import metrics
from .keys import JobKeys
from .adapters import get_adapter

# Channels the framework itself publishes to. This is the JOBS_CHANNELS
# default, so an out-of-the-box deployment consumes everything the framework
# can produce. Publishing does NOT consult this list — it exists purely so a
# box that never configures JOBS_CHANNELS still runs framework jobs now that
# publish() no longer reroutes unlisted channels to "default".
#
# "certs" covers the DEFAULT of DNSMAN_CERT_SYNC_CHANNEL; override that setting
# and you must add your channel to some consumer's list AND to
# JOBS_ALLOWED_CHANNELS (publish refuses undeclared channels).
DEFAULT_CHANNELS = [
    'default',
    'priority',
    'cleanup',
    'incident_handlers',
    'renditions',
    'certs',
    'webhooks',
    'webhook_fanout',
    # "edge" carries the broadcast that makes a node converge its nginx
    # generation. A deployment that sets JOBS_ALLOWED_CHANNELS must list it
    # THERE too — this list is the CONSUME default, and enforcement reads the
    # other one.
    'edge',
    'firewall',
    # The fileman reading job (maestro #12682): its own channel so it never
    # waits behind renditions or video.
    'reading',
]

# Per-channel concurrency caps the engine applies when JOBS_CHANNEL_LIMITS is
# unset (item #7407): one rendition job at a time per engine, so a burst of
# uploads can never hold every worker. An explicit JOBS_CHANNEL_LIMITS REPLACES
# this dict (it does not merge); a channel at 0, or absent, is uncapped.
DEFAULT_CHANNEL_LIMITS = {
    'renditions': 1,
    'reading': 2,
}

# Module-level settings for readability. JOB_CHANNELS is the box's CONSUME
# list; JOBS_ALLOWED_CHANNELS is the deployment's declared user channels.
# The setting doubles as the enforcement switch: None (unset — the default)
# means MONITOR mode, where an undeclared publish still routes as named but
# files a jobs:undeclared_channel incident; any list (even []) turns
# enforcement on and publish() refuses undeclared channels. Upgrading
# deployments therefore never hit a flag day — they get incidents naming the
# channels to declare, and opt into strictness by declaring them.
JOB_CHANNELS = settings.get_static('JOBS_CHANNELS', DEFAULT_CHANNELS)
JOBS_ALLOWED_CHANNELS = settings.get_static('JOBS_ALLOWED_CHANNELS', None)

# Test capture hook (maestro item #2558). None in production — publish() pays
# one attribute read. testit's capture_publishes registers scoped captures
# through this router instead of rebinding this module's `publish` attribute:
# import-time binders (e.g. mojo.apps.jobs.rest.jobs binds `publish` at
# import) never see an attribute rebind, and two concurrent wrap-style
# captures could restore each other out of order and strand a stale wrapper.
_capture_router = None
JOBS_PAYLOAD_MAX_BYTES = settings.get_static('JOBS_PAYLOAD_MAX_BYTES', 16384)
JOBS_DEFAULT_EXPIRES_SEC = settings.get_static('JOBS_DEFAULT_EXPIRES_SEC', 900)
JOBS_DEFAULT_MAX_RETRIES = settings.get_static('JOBS_DEFAULT_MAX_RETRIES', 0)
JOBS_DEFAULT_BACKOFF_BASE = settings.get_static('JOBS_DEFAULT_BACKOFF_BASE', 2.0)
JOBS_DEFAULT_BACKOFF_MAX = settings.get_static('JOBS_DEFAULT_BACKOFF_MAX', 3600)
JOBS_STREAM_MAXLEN = settings.get_static('JOBS_STREAM_MAXLEN', 100000)
JOBS_WEBHOOK_MAX_RETRIES = settings.get_static("JOBS_WEBHOOK_MAX_RETRIES", 5, kind="int")
JOBS_RUNNER_HEARTBEAT_SEC = settings.get_static(
    'JOBS_RUNNER_HEARTBEAT_SEC', 5)

__all__ = [
    'publish',
    'publish_local',
    'publish_webhook',
    'cancel',
    'status',
    'get_sysinfo',
]

# register_sched_channel/get_sched_channels are framework plumbing — called by
# publish(), the engine's retry path, and the scheduler. Importable, but kept
# out of __all__ because app code has no reason to touch them.


# A channel name becomes a Redis key segment, a metric slug, a log line, and an
# incident title. Publishing no longer clamps unknown channels to "default", so
# this is the one place that keeps those downstream uses safe. Letters, digits,
# underscore, dot and dash only — notably NO colons (the engine recovers the
# channel by splitting the queue key on ":", job_engine.py) and no whitespace or
# control characters (they would forge log lines and skip the unconsumed-channel
# scan). 100 chars matches Job.channel's column width.
CHANNEL_NAME_RE = re.compile(r'^[A-Za-z0-9_.\-]{1,100}$')


def validate_channel_name(channel):
    """
    Raise ValueError unless `channel` is a usable channel name.

    Deliberately a CHARSET check only. Membership — may this box target the
    channel at all — is is_channel_allowed(); publish() enforces both, in
    that order.
    """
    if not channel or not isinstance(channel, str):
        raise ValueError(f"Job channel must be a non-empty string, got {channel!r}")
    if not CHANNEL_NAME_RE.match(channel):
        raise ValueError(
            f"Invalid job channel {channel!r}: use only letters, digits, '_', '.' "
            f"and '-' (max 100 chars). Channel names become Redis keys and log "
            f"fields, so ':' and whitespace are not allowed."
        )
    return channel


# Channels ending in this suffix remain unconditionally box-direct for
# compatibility: every default engine consumes a channel named
# "<hostname>-engine". Explicit runner ids need not use the suffix; enforced
# immediate publishing proves those exact targets from their live heartbeat.
ENGINE_CHANNEL_SUFFIX = '-engine'


def channels_enforced():
    """
    Whether this box refuses undeclared channels.

    Declaring JOBS_ALLOWED_CHANNELS (any list, even []) IS the opt-in: a
    deployment that has never heard of the setting keeps 906's route-as-named
    behavior and gets jobs:undeclared_channel incidents instead of failures —
    no flag day on upgrade.
    """
    return JOBS_ALLOWED_CHANNELS is not None


def is_channel_allowed(channel):
    """
    Whether `channel` is a statically declared publish target from this box.

    Declared: the framework's DEFAULT_CHANNELS, anything this box itself
    consumes (JOBS_CHANNELS), the deployment's declared user channels
    (JOBS_ALLOWED_CHANNELS — set it identically on every box), and box-direct
    channels ending in '-engine'. What happens to everything else depends on
    channels_enforced(): refused with a jobs:rejected_channel incident, or
    (monitor mode) routed anyway with a jobs:undeclared_channel incident.
    Exact live runner ids are deliberately not part of this static predicate;
    publish() may prove one only for immediate work.
    """
    return (
        channel in DEFAULT_CHANNELS
        or channel in JOB_CHANNELS
        or channel in (JOBS_ALLOWED_CHANNELS or [])
        or channel.endswith(ENGINE_CHANNEL_SUFFIX)
    )


def _read_live_runner_channel(client, channel, now=None):
    """Prove one exact direct runner channel from one Redis round trip."""
    pipe = client.pipeline(transaction=False)
    try:
        heartbeat_key = JobKeys().runner_hb(channel)
        pipe.get(heartbeat_key)
        pipe.ttl(heartbeat_key)
        result = pipe.execute()
    finally:
        pipe.reset()

    if not isinstance(result, (list, tuple)) or len(result) != 2:
        return False
    raw, ttl = result
    heartbeat_window = max(1, int(JOBS_RUNNER_HEARTBEAT_SEC)) * 3
    try:
        ttl = int(ttl)
    except (TypeError, ValueError):
        return False
    # Missing/expired (0/-2), persistent (-1), and unexpectedly extended
    # documents are not an engine heartbeat created by JobEngine.
    if ttl <= 0 or ttl > heartbeat_window:
        return False

    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode('utf-8')
        row = json.loads(raw)
    except (TypeError, ValueError, UnicodeDecodeError):
        return False
    if not isinstance(row, dict) or row.get('runner_id') != channel:
        return False
    channels = row.get('channels')
    if (not isinstance(channels, list)
            or not all(isinstance(item, str) and CHANNEL_NAME_RE.match(item)
                       for item in channels)
            or channel not in channels):
        return False

    last_heartbeat = row.get('last_heartbeat')
    if not isinstance(last_heartbeat, str):
        return False
    try:
        observed = datetime.fromisoformat(last_heartbeat)
    except ValueError:
        return False
    if timezone.is_naive(observed):
        observed = timezone.make_aware(observed)
    now = now or timezone.now()
    if timezone.is_naive(now):
        now = timezone.make_aware(now)
    age = (now - observed).total_seconds()
    return -heartbeat_window < age < heartbeat_window


def _is_live_runner_channel(channel, *, client=None, connect=None, now=None):
    """Return whether ``channel`` is one current self-advertised runner id.

    The production path owns a short-lived primary-only connection so replica
    lag cannot authorize a runner that has already disappeared. Any Redis or
    document failure is a closed authorization decision.
    """
    try:
        if client is not None:
            return _read_live_runner_channel(client, channel, now=now)
        if connect is None:
            from mojo.helpers.redis import get_bounded_connection
            connect = get_bounded_connection
        with connect(
                timeout=1.0, max_connections=1,
                read_from_replicas=False) as bounded:
            return _read_live_runner_channel(bounded, channel, now=now)
    except Exception as e:
        logit.warning(
            f"jobs: live runner channel proof failed for {channel}: {e}")
        return False


# One undeclared/rejected-channel incident per channel per window — a code bug
# retrying publish() in a loop must not flood the incident log.
REJECTED_RENOTIFY_SEC = 3600


def _undeclared_notice_key(channel, enforced):
    kind = "rejected" if enforced else "undeclared"
    return f"{JobKeys().prefix}:alerted:{kind}:{channel}"


def _report_undeclared_channel(channel, func_path, enforced):
    """File a suppressed incident for an undeclared publish target. Never
    raises — in enforced mode the caller is already about to raise the
    ValueError that matters, and in monitor mode the publish must proceed."""
    try:
        redis = get_adapter()
        notice_key = _undeclared_notice_key(channel, enforced)
        if redis.get(notice_key) is not None:
            return
        redis.set(notice_key, "1", ex=REJECTED_RENOTIFY_SEC)
    except Exception as e:
        logit.warning(f"jobs: undeclared-channel suppression check failed: {e}")
    if enforced:
        body = (
            f"jobs.publish(channel='{channel}') was refused and the job was NOT "
            f"queued: the channel is not in DEFAULT_CHANNELS, this box's "
            f"JOBS_CHANNELS, or JOBS_ALLOWED_CHANNELS; does not end in "
            f"'{ENGINE_CHANNEL_SUFFIX}'; and was not proven as an exact live "
            f"runner id for immediate work. Publisher func: {func_path}. If "
            f"the channel is real, add it to JOBS_ALLOWED_CHANNELS on every "
            f"box."
        )
        title = f"Rejected job channel: {channel}"
        category = "jobs:rejected_channel"
    else:
        body = (
            f"jobs.publish(channel='{channel}') targets an undeclared channel. "
            f"The job WAS queued (JOBS_ALLOWED_CHANNELS is not set, so "
            f"enforcement is off). Publisher func: {func_path}. Declare your "
            f"user channels in JOBS_ALLOWED_CHANNELS on every box — once set, "
            f"undeclared publishes are refused instead of reported."
        )
        title = f"Undeclared job channel: {channel}"
        category = "jobs:undeclared_channel"
    try:
        from mojo.apps import incident
        incident.report_event(
            body,
            title=title,
            category=category,
            level=3,
            channel=channel,
            func=func_path)
    except Exception as e:
        logit.error(f"jobs: failed to report undeclared channel {channel}: {e}")


# ---------------------------------------------------------------------------
# Fan-out roster (item #2729)
#
# A fan-out decides who receives fleet-wide work, so an incomplete roster is a
# silent under-delivery, not a cosmetic gap. get_runners() SCANs the shared
# keyspace and swallows every exception into [] — indistinguishable from "no
# runners", which is how a Redis blip turned a broadcast back into the unicast
# item #1771 existed to fix. get_runners_bounded() reads one dedicated
# per-channel index, primary-only, and RAISES instead of returning short.
# ---------------------------------------------------------------------------

# Deliberately generous. With a fallback in place a tight bound buys nothing —
# bounded would raise overflow, the fallback would return every runner anyway,
# and the fan-out would publish to all of them with an incident attached. This
# keeps overflow a real sanity ceiling instead of a slow path.
JOBS_BROADCAST_ROSTER_LIMIT = 512

DEGRADED_BROADCAST_CATEGORY = "jobs:degraded_broadcast"

# The exception message is the ONLY signal get_runners_bounded gives about
# which fault occurred. invalid/overflow mean Redis answered promptly, so the
# cheap reader will too and is likely to return the better roster. A timeout
# means Redis is SLOW: answering that with get_runners' unbounded scan_iter on
# the process-shared pool (60s socket timeout by default) — inside publish(),
# inside a cron minute — is strictly worse than not answering at all.
_ROSTER_FALLBACK_FAULTS = ("runner_roster_invalid", "runner_roster_overflow")


def _report_degraded_broadcast(channel, func_path, err):
    """File a suppressed incident for a roster this publish could not prove.

    fail_open=False, unlike _report_undeclared_channel above: that trigger is a
    config error, so reporting without suppression is the safe direction. This
    trigger IS a Redis fault, so failing open would remove suppression exactly
    when the flood happens — dnsman publishes one broadcast per certificate on
    a bulk renewal. Never raises: a lost diagnostic must not fail the publish.
    """
    try:
        from mojo.apps import incident
        incident.report_event_suppressed(
            f"jobs.publish(broadcast=True) on channel '{channel}' could not "
            f"prove its runner roster ({type(err).__name__}: {err}). Publisher "
            f"func: {func_path}. Fleet-wide work may have reached fewer nodes "
            f"than intended. Likely causes, in order: a node whose clock runs "
            f"more than one heartbeat window ahead, a runner that exited "
            f"without deregistering, or Redis latency.",
            key=channel,
            title=f"Degraded broadcast roster: {channel}",
            category=DEGRADED_BROADCAST_CATEGORY,
            level=3,
            window=REJECTED_RENOTIFY_SEC,
            budget=8,
            fail_open=False,
            channel=channel,
            func=func_path,
            fault=str(err)[:120])
    except Exception as e:
        logit.error(
            f"jobs: failed to report a degraded broadcast on {channel}: {e}")


def broadcast_roster(channel, func_path):
    """Live runner rows for a fan-out decision, with any failure REPORTED.

    Returns (rows, exact). `exact` is False when the roster could not be
    proven: the caller still fans out to whatever it got, but the degradation
    has been surfaced instead of swallowed. Never raises — a raising publish
    inside run_now() skips every later scheduled function that minute.
    """
    try:
        rows = get_runners_bounded(
            channel, limit=JOBS_BROADCAST_ROSTER_LIMIT)
        return (rows or []), True
    except Exception as err:
        _report_degraded_broadcast(channel, func_path, err)
        if str(err) in _ROSTER_FALLBACK_FAULTS:
            return (get_runners(channel) or []), False
        return [], False


# ---------------------------------------------------------------------------
# Keyed fan-out (maestro #7480)
#
# A keyed broadcast gives each runner its own job keyed `key:runner_id`. Both
# halves can be 64 characters, so that text could overflow the column, fail the
# insert part-way through the fan-out and leave the later runners with nothing.
# ---------------------------------------------------------------------------

# Job.idempotency_key's column width. publish() stores the caller's key itself
# (the direct path, and a broadcast with no live runner), so a longer key can
# never be stored and is refused before any write.
IDEMPOTENCY_KEY_MAX_LEN = 64

INCOMPLETE_BROADCAST_CATEGORY = "jobs:incomplete_broadcast"


def runner_idempotency_key(key, runner_id):
    """The idempotency key for one runner's job in a keyed broadcast.

    Today's exact `key:runner_id` when it fits the column, otherwise the
    SHA-256 hex digest of that same text (64 characters) — the rule #7270 uses
    for webhook fan-out. Deterministic, so re-publishing with the same key
    de-duplicates. The exact form always contains ':' and a hex digest never
    does, so the two forms cannot collide with each other. (A key published
    directly that happens to equal a derived key still wins that runner's
    slot, as it always has.)
    """
    text = f"{key}:{runner_id}"
    if len(text) <= IDEMPOTENCY_KEY_MAX_LEN:
        return text
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class BroadcastIncomplete(RuntimeError):
    """An immediate broadcast reached some live runners but not all of them.

    Raised only after every runner has been tried. `job_ids` lists the jobs
    that were published, in sorted-runner order; `failed` maps each runner id
    that got nothing to a short error. Re-publishing with the same
    idempotency_key fills the gaps without duplicating the jobs that exist.
    A RuntimeError, so handlers written for publish()'s documented
    RuntimeError still catch it.
    """

    def __init__(self, message, job_ids, failed):
        super().__init__(message)
        self.job_ids = list(job_ids)
        self.failed = dict(failed)


def _broadcast_retry_hint(keyed):
    if keyed:
        return "Re-publish with the same idempotency_key to fill the gaps."
    return ("It had no idempotency_key, so re-publishing runs the job again on "
            "every runner.")


def _report_incomplete_broadcast(channel, func_path, failed, published,
                                 keyed=False):
    """File a suppressed incident for a broadcast some runners missed.

    A separate category from jobs:degraded_broadcast: that one means the
    roster could not be proven, this one means a known runner did not get
    fleet-wide work. Never raises: a lost diagnostic must not mask the
    BroadcastIncomplete the caller is about to receive.
    """
    try:
        from mojo.apps import incident
        runners = ", ".join(sorted(failed))
        incident.report_event_suppressed(
            f"jobs.publish(broadcast=True) on channel '{channel}' published to "
            f"{published} of {published + len(failed)} live runner(s). No job "
            f"for: {runners}. Publisher func: {func_path}. "
            f"{_broadcast_retry_hint(keyed)}",
            key=channel,
            title=f"Incomplete broadcast: {channel}",
            category=INCOMPLETE_BROADCAST_CATEGORY,
            level=3,
            window=REJECTED_RENOTIFY_SEC,
            budget=8,
            fail_open=False,
            channel=channel,
            func=func_path,
            failed=runners[:200])
    except Exception as e:
        logit.error(
            f"jobs: failed to report an incomplete broadcast on {channel}: {e}")


def register_sched_channel(channel):
    """
    Record that `channel` has scheduled (delayed or retrying) work.

    The cluster runs ONE scheduler, but each box configures only the channels
    it consumes. Without this registry the lock-winning scheduler would never
    promote another box's delayed jobs. Called by every writer that puts a job
    into a sched ZSET.

    Never raises: losing a registry write degrades promotion latency, it must
    not fail the publish that triggered it.
    """
    try:
        get_adapter().get_client().sadd(JobKeys().sched_registry(), channel)
    except Exception as e:
        logit.warning(f"jobs: failed to register sched channel {channel}: {e}")


def get_sched_channels():
    """
    Channels known to have scheduled work — see register_sched_channel().

    Returns a sorted list; an empty list means the registry is genuinely empty.
    Redis errors PROPAGATE on purpose: a caller that merges this into its own
    channel list has to tell "nothing registered" apart from "could not read",
    or a transient blip would silently drop channels it was already serving.
    """
    members = get_adapter().get_client().smembers(JobKeys().sched_registry())
    return sorted(
        m.decode('utf-8') if isinstance(m, (bytes, bytearray)) else m
        for m in (members or [])
    )


# Dotted paths run when a runner daemon comes up — registered from an app's
# AppConfig.ready(), so registration happens in EVERY Django process and stays
# inert: hooks fire only from JobEngine.start(), the entry point unique to a
# real engine (never a shell, a management command, or the test runner).
ENGINE_STARTUP_HOOKS = []


def register_startup_hook(func_path):
    """
    Register a dotted function path to run when a job engine starts.

    The function is called with the JobEngine instance, on the engine's own
    worker pool: a hook that raises is logged and never stops the engine, and
    a slow one never delays job consumption. Exists so a node can reconcile
    itself because it booted, rather than depending on a broadcast it may
    have been down for (maestro #1772).
    """
    if func_path not in ENGINE_STARTUP_HOOKS:
        ENGINE_STARTUP_HOOKS.append(func_path)


def get_startup_hooks():
    """Registered startup hook paths — see register_startup_hook()."""
    return list(ENGINE_STARTUP_HOOKS)


# ---------------------------------------------------------------------------
# Commit-ordered publication (maestro item #3326)
#
# The Redis mirror is what makes a job id visible to every worker on the
# channel, so doing it inside the caller's transaction is a race the worker
# wins on a fast box: it loads the row, gets DoesNotExist, drops the queue
# entry and returns, leaving the job pending at attempt 0 forever. Only the
# mirror rides transaction.on_commit — validation, the durable Job row, the
# 'created' event and the returned id all stay synchronous.
#
# A mirror error is UNCERTAINTY, not failure: the RPUSH may well have landed
# and only the acknowledgment was lost. The row therefore stays executable and
# carries a marker, instead of the old status='failed' write that could kill
# work already sitting on the queue.
# ---------------------------------------------------------------------------

# The single fixed safe text, in Job.last_error and in JobLog.message. Fixed on
# purpose: both are REST-readable under view_jobs and a Redis exception string
# can carry the connection DSN. The exception itself goes to the log only.
UNCONFIRMED_PUBLISH_ERROR = "Redis publish not confirmed"

UNCONFIRMED_PUBLISH_CATEGORY = "jobs:unconfirmed_publish"

# Job.last_error on a job the engine's reaper closed because its in-flight lease
# ran out with no retry left. Nobody saw how that job's work ended. Edge deploys
# recognize such a job by this text.
REAPED_JOB_ERROR = "in-flight lease expired and the job is not retryable"


def _job_write_alias(job):
    """The database alias the Job row was actually written on.

    router.db_for_write, not job._state.db alone: it honors a consumer's router
    (and under a reader/writer router its pinning keeps later reads on primary).
    Never the alias of the idempotency lookup — that read routes through
    db_for_read and can land on a replica.
    """
    from .models import Job

    try:
        from django.db import router
        alias = router.db_for_write(Job, instance=job)
        if alias:
            return alias
    except Exception as e:
        logit.warning(f"jobs: write-alias lookup failed for job {job.pk}: {e}")
    return job._state.db or 'default'


def _record_uncertain_publication(job_id, channel, alias, err, deferred, operation):
    """Record that a Redis mirror write may or may not have landed.

    NEVER raises, and each write is independently guarded: on the deferred path
    this runs inside an on_commit callback, where an exception would abort every
    remaining callback in the queue.
    """
    from .models import Job, JobLog

    logit.error(
        f"jobs: Redis {operation} for job {job_id} on {channel} is unconfirmed "
        f"(deferred={bool(deferred)}): {err}")

    try:
        JobLog.objects.using(alias).create(
            job_id=job_id,
            channel=channel,
            kind='error',
            message=UNCONFIRMED_PUBLISH_ERROR,
            meta={
                'phase': 'redis_mirror',
                'delivery_state': 'unknown',
                'deferred': bool(deferred),
                'operation': operation,
            })
    except Exception as e:
        logit.error(f"jobs: failed to log the unconfirmed publish of {job_id}: {e}")

    try:
        # Conditional: a row a worker already claimed keeps its own execution
        # error. A queryset update bypasses auto_now, hence the explicit value.
        Job.objects.using(alias).filter(
            pk=job_id, status='pending', attempt=0,
        ).update(last_error=UNCONFIRMED_PUBLISH_ERROR, modified=timezone.now())
    except Exception as e:
        logit.error(f"jobs: failed to mark job {job_id} unconfirmed: {e}")

    try:
        from mojo.apps import incident
        incident.report_event_suppressed(
            f"jobs.publish could not confirm the Redis {operation} for job "
            f"{job_id} on channel '{channel}' ({type(err).__name__}). The write "
            f"may well have landed, so the row is left pending and executable "
            f"with last_error='{UNCONFIRMED_PUBLISH_ERROR}'. If the job never "
            f"runs, re-publish with the SAME idempotency_key (a keyless "
            f"re-publish is at-least-once), or have an operator run "
            f"JobManager.requeue_db_pending(channel) to re-mirror the "
            f"channel's pending rows. prune_jobs removes the row after "
            f"7 days.",
            key=channel,
            title=f"Unconfirmed job publication: {channel}",
            category=UNCONFIRMED_PUBLISH_CATEGORY,
            level=3,
            window=REJECTED_RENOTIFY_SEC,
            budget=8,
            fail_open=False,
            channel=channel,
            deferred=bool(deferred),
            operation=operation)
    except Exception as e:
        logit.error(
            f"jobs: failed to report an unconfirmed publication on {channel}: {e}")


def _clear_uncertainty_marker(job_id, alias):
    """Drop the delivery-uncertainty marker after a confirmed mirror. Never raises.

    Filtered on the marker text alone, deliberately not on status/attempt: a
    worker may claim the row between the RPUSH and this clear, and stranding a
    stale marker on a job that ran fine is worse than a no-op.
    """
    from .models import Job

    try:
        Job.objects.using(alias).filter(
            pk=job_id, last_error=UNCONFIRMED_PUBLISH_ERROR,
        ).update(last_error="", modified=timezone.now())
    except Exception as e:
        logit.warning(
            f"jobs: failed to clear the uncertainty marker on {job_id}: {e}")


def _mirror_job_to_redis(job_id, channel, run_at, broadcast, alias, deferred):
    """Make one job id visible to workers, then record what follows.

    Returns True on a confirmed mirror; on the deferred path a failure returns
    False instead of raising. run_at and expires_at are never recomputed — only
    the due-versus-scheduled decision is re-made here, so a transaction that
    outlived run_at queues immediately instead of waiting for a scheduler poll,
    and no expiry is extended.
    """
    from .models import JobEvent

    keys = JobKeys()
    now = timezone.now()
    scheduled = bool(run_at and run_at > now)
    operation = 'zadd' if scheduled else 'rpush'

    # Mirror to Redis (Plan B: List + ZSET + Scheduled ZSET)
    try:
        redis = get_adapter()

        # No per-job Redis hash (KISS): DB is source of truth

        if scheduled:
            # Add to scheduled ZSET (two-ZSET routing remains)
            score = run_at.timestamp() * 1000  # milliseconds
            target_zset = keys.sched_broadcast(channel) if broadcast else keys.sched(channel)
            redis.zadd(target_zset, {job_id: score})

            # So the cluster's single scheduler promotes this even if the box it
            # runs on does not consume `channel`.
            register_sched_channel(channel)

            logit.info(f"Scheduled job {job_id} on {channel} for {run_at} "
                       f"(zset={'sched_broadcast' if broadcast else 'sched'})")
        else:
            # Immediate execution: enqueue to List queue (Plan B)
            queue_key = keys.queue(channel)
            redis.rpush(queue_key, job_id)

            logit.info(f"Queued job {job_id} on {channel} (broadcast={broadcast}) to queue {queue_key}")

    except Exception as e:
        _record_uncertain_publication(
            job_id, channel, alias, e, deferred, operation)
        if deferred:
            return False
        # The row is NOT marked failed any more, so a blind retry can execute
        # the work twice — the message has to say so.
        raise RuntimeError(
            f"Failed to queue job {job_id}: delivery unconfirmed "
            f"({type(e).__name__}). The job row remains pending and may still "
            f"execute; retry ONLY with the same idempotency_key.")

    _clear_uncertainty_marker(job_id, alias)

    try:
        JobEvent.objects.using(alias).create(
            job_id=job_id,
            channel=channel,
            event='scheduled' if scheduled else 'queued',
            details=(
                {'run_at': run_at.isoformat()}
                if scheduled
                else {'queue': keys.queue(channel)}
            ),
        )
    except Exception as e:
        logit.warning(f"Failed to record publish event for job {job_id}: {e}")

    try:
        metrics.record(
            slug="jobs.published",
            when=now,
            count=1,
            category="jobs"
        )
        metrics.record(
            slug=f"jobs.published.{channel}",
            when=now,
            count=1,
            category="jobs"
        )
    except Exception as e:
        logit.warning(f"Failed to record publish metrics for job {job_id}: {e}")

    return True


def _publish_after_commit(job_id, channel, run_at, broadcast, alias):
    """Mirror the job now that its row is durable — the on_commit callback.

    Blanket except: Django abandons every remaining run_on_commit callback when
    one raises, so a Redis fault here must not take unrelated callbacks with it.
    """
    try:
        _mirror_job_to_redis(
            job_id, channel, run_at, broadcast, alias, deferred=True)
    except Exception as e:
        logit.error(
            f"jobs: deferred publish of job {job_id} on {channel} failed: {e}")


def publish(
    func: Union[str, Callable],
    payload: Dict[str, Any] = None,
    *,
    channel: str = "default",
    delay: Optional[int] = None,
    run_at: Optional[datetime] = None,
    broadcast: bool = False,
    max_retries: Optional[int] = None,
    backoff_base: Optional[float] = None,
    backoff_max: Optional[int] = None,
    expires_in: Optional[int] = None,
    expires_at: Optional[datetime] = None,
    max_exec_seconds: Optional[int] = None,
    idempotency_key: Optional[str] = None
) -> str:
    """
    Publish a job to be executed asynchronously.

    Args:
        func: Job function (registered name or callable with _job_name)
        payload: Data to pass to the job handler
        channel: Channel to publish to (default: "default"). Must be an
            allowed target: a framework DEFAULT_CHANNELS entry, a channel this
            box consumes (JOBS_CHANNELS), a declared user channel
            (JOBS_ALLOWED_CHANNELS), a box-direct channel ending '-engine', or
            for immediate work the exact id of a live runner advertising that
            direct channel. Routed verbatim — the job lands on this channel
            whether or not this box consumes it, which is how work is handed
            to another box. An unlisted channel raises ValueError and files a
            jobs:rejected_channel incident.
        delay: Delay in seconds from now
        run_at: Specific time to run the job (overrides delay)
        broadcast: If True, EVERY live runner consuming `channel` executes the
            job. Implemented as a fan-out at publish time: one ordinary job per
            runner, addressed to that runner's box-direct channel. The return
            value is therefore a LIST of job ids, one per runner — not a single
            id. With no live runner on the channel it degrades to one queued
            job on the shared queue and returns a plain id. A DELAYED broadcast
            (`delay`/`run_at`) is NOT fanned out and warns. Every runner is
            tried; if any get no job, BroadcastIncomplete is raised after the
            rest are served (see Raises).
        max_retries: Maximum retry attempts (default from settings or 3)
        backoff_base: Base for exponential backoff (default 2.0)
        backoff_max: Maximum backoff in seconds (default 3600)
        expires_in: Seconds until job expires (default from settings)
        expires_at: Specific expiration time (overrides expires_in)
        max_exec_seconds: Maximum execution time before hard kill
        idempotency_key: Optional key for exactly-once semantics, at most
            IDEMPOTENCY_KEY_MAX_LEN (64) characters; longer raises ValueError
            before any write. On a broadcast each runner's job is keyed by
            runner_idempotency_key(key, runner_id): `key:runner_id` when that
            fits, otherwise its SHA-256 hex digest.

    Returns:
        Job ID (UUID string without dashes) — or, for an immediate broadcast
        with at least one live runner, a list of such ids (one per runner).

        The row, its 'created' event and this id are synchronous. The Redis
        queue/scheduled entry is NOT: inside an enclosing transaction it is
        deferred to that transaction's commit, so a worker can never see the id
        before the row it needs. Rollback (outer or savepoint) publishes nothing.

    Raises:
        ValueError: If func is not registered or arguments are invalid,
            including an idempotency_key longer than 64 characters
        BroadcastIncomplete: (a RuntimeError) An immediate broadcast published
            to some live runners but not all. Raised after every runner was
            tried; `.job_ids` holds the published ids and `.failed` maps each
            missed runner id to a short error. A suppressed
            jobs:incomplete_broadcast incident is filed. Re-publish with the
            same idempotency_key to fill the gaps.
        RuntimeError: If the immediate (autocommit) mirror cannot be confirmed.
            The row stays pending and executable, marked
            last_error=UNCONFIRMED_PUBLISH_ERROR — so retry ONLY with the same
            idempotency_key. A deferred mirror records the same uncertainty and
            returns instead of raising; the caller has already been given the id.
    """
    if _capture_router is not None:
        handled, captured_result = _capture_router({
            "func": func, "payload": payload, "channel": channel,
            "delay": delay, "run_at": run_at, "broadcast": broadcast,
            "max_retries": max_retries, "backoff_base": backoff_base,
            "backoff_max": backoff_max, "expires_in": expires_in,
            "expires_at": expires_at, "max_exec_seconds": max_exec_seconds,
            "idempotency_key": idempotency_key})
        if handled:
            return captured_result

    from .models import Job, JobEvent

    # Convert callable to module path string
    if callable(func):
        func_path = f"{func.__module__}.{func.__name__}"
    else:
        func_path = func

    # Fail before any DB write. A malformed channel would otherwise reach a
    # Redis key, a metric slug, and an incident title verbatim.
    validate_channel_name(channel)

    # A key the column cannot hold would fail the insert anyway (Postgres
    # rejects it); refuse it here, before any write or fan-out (#7480).
    if idempotency_key and len(str(idempotency_key)) > IDEMPOTENCY_KEY_MAX_LEN:
        raise ValueError(
            f"idempotency_key is {len(str(idempotency_key))} characters; the "
            f"limit is {IDEMPOTENCY_KEY_MAX_LEN}")

    # Gate undeclared channels. The pre-1.2.62 reroute-to-default hid typos by
    # running the job in the wrong place; routing-as-named alone let a typo
    # strand the job on a queue nobody consumes. With JOBS_ALLOWED_CHANNELS
    # set, an undeclared channel is refused loudly at the call site; unset
    # (monitor mode) it still routes as named but files an incident naming the
    # channel and publisher, so upgrading deployments learn their channel list
    # instead of breaking.
    if not is_channel_allowed(channel):
        enforced = channels_enforced()
        # Explicit runner ids are intentionally arbitrary safe names. For an
        # immediate enforced publish, their exact live heartbeat is a bounded
        # declaration that the same runner currently consumes this channel.
        # Delayed work and ScheduledTask validation remain static: a heartbeat
        # that is live now says nothing about who will consume work later.
        live_runner = (
            enforced
            and delay is None
            and run_at is None
            and _is_live_runner_channel(channel)
        )
        if not live_runner:
            _report_undeclared_channel(channel, func_path, enforced)
            if enforced:
                raise ValueError(
                    f"Job channel {channel!r} is not a declared publish target. "
                    f"Allowed: framework DEFAULT_CHANNELS, this box's "
                    f"JOBS_CHANNELS, the deployment's JOBS_ALLOWED_CHANNELS, "
                    f"box-direct channels ending '{ENGINE_CHANNEL_SUFFIX}', "
                    f"and exact live runner ids for immediate work. Add it to "
                    f"JOBS_ALLOWED_CHANNELS to declare it."
                )

    # Validate payload
    payload = payload or {}
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a dictionary")

    # Check payload size
    payload_json = json.dumps(payload)
    max_bytes = JOBS_PAYLOAD_MAX_BYTES
    if len(payload_json.encode('utf-8')) > max_bytes:
        raise ValueError(f"Payload exceeds maximum size of {max_bytes} bytes")

    # BROADCAST FAN-OUT.
    #
    # Under Plan B every runner BRPOPs the one per-channel List, so a single
    # job_id on that List is consumed by exactly ONE runner — competing
    # consumers, the opposite of broadcast. Before this, `broadcast=True` was
    # recorded on the row and printed in the log line while delivering a
    # unicast; six broadcasts across two runners landed 3/3 instead of 6/6.
    # Fleet-wide work (edge convergence, dnsman certificate-updated) therefore
    # reached one box per publish and the rest drifted until some later sweep
    # happened to pick them.
    #
    # The mechanism to do it properly already existed and was unused: each
    # engine consumes the box-direct channel named after its runner id. So fan
    # out into one ordinary job per live runner, addressed to that runner's own
    # channel. Generated ids use ENGINE_CHANNEL_SUFFIX; explicit safe ids may
    # use any name and are proven by the same heartbeat used for this roster.
    #
    # One job ROW per runner, not one row on N queues: the row carries status,
    # runner_id, attempt and its events, and N runners writing one row would
    # race to last-writer-wins and destroy job accounting.
    #
    # Only the immediate path fans out. A DELAYED broadcast still lands in
    # sched_broadcast and is promoted to the shared queue by the scheduler,
    # which cannot be fixed here — the roster at publish time is not the roster
    # at fire time. No caller in this codebase publishes a delayed broadcast;
    # the warning below fires if one appears.
    if broadcast:
        if run_at or delay:
            logit.warning(
                f"jobs.publish: delayed broadcast on {channel!r} is NOT fanned "
                f"out — it promotes to the shared queue and one runner wins. "
                f"func={func_path}")
        else:
            rows, roster_exact = broadcast_roster(channel, func_path)
            targets = [
                r.get("runner_id") for r in rows
                if r.get("alive") and r.get("runner_id")
            ]
            if targets:
                fan = dict(
                    payload=payload, delay=None, run_at=None, broadcast=False,
                    max_retries=max_retries, backoff_base=backoff_base,
                    backoff_max=backoff_max, expires_in=expires_in,
                    expires_at=expires_at, max_exec_seconds=max_exec_seconds,
                )
                job_ids = []
                failed = {}
                first_err = None
                for runner_id in sorted(targets):
                    # idempotency_key is deliberately NOT forwarded: it is
                    # unique per row, so reusing it would collapse the fan-out
                    # back to a single job. Derive one per runner instead,
                    # sized to fit the column (#7480).
                    try:
                        job_ids.append(publish(
                            func_path, channel=runner_id,
                            idempotency_key=(
                                runner_idempotency_key(idempotency_key, runner_id)
                                if idempotency_key else None),
                            **fan))
                    except Exception as err:
                        # A raw database error inside the caller's transaction
                        # means that transaction is broken (each child insert
                        # has its own savepoint), so every later runner would
                        # fail too. Let the caller see the real error.
                        if isinstance(err, DatabaseError) and transaction.get_connection(
                                using=router.db_for_write(Job)).in_atomic_block:
                            raise
                        # One runner's failure must not cost the runners after
                        # it their job: try them all, then tell the caller.
                        failed[runner_id] = f"{type(err).__name__}: {str(err)[:200]}"
                        if first_err is None:
                            first_err = err
                if failed:
                    total = len(job_ids) + len(failed)
                    logit.error(
                        f"Broadcast {func_path} on {channel} published to "
                        f"{len(job_ids)} of {total} runner(s); failed: "
                        f"{sorted(failed)}")
                    # Filed on commit: inside a caller's transaction that rolls
                    # back on this raise, nothing was published, and an Event
                    # written now would roll back while its one-hour
                    # suppression claim in Redis stayed. In autocommit this
                    # runs at once.
                    transaction.on_commit(
                        lambda: _report_incomplete_broadcast(
                            channel, func_path, dict(failed), len(job_ids),
                            keyed=bool(idempotency_key)),
                        using=router.db_for_write(Job))
                    raise BroadcastIncomplete(
                        f"Broadcast {func_path} on {channel} published to "
                        f"{len(job_ids)} of {total} runner(s); no job for "
                        f"{', '.join(sorted(failed))}. "
                        f"{_broadcast_retry_hint(bool(idempotency_key))}",
                        job_ids, failed) from first_err
                logit.info(
                    f"Broadcast {func_path} on {channel} fanned out to "
                    f"{len(job_ids)} runner(s): {sorted(targets)}")
                return job_ids
            # Fall through to the normal enqueue so the job waits on the shared
            # queue for a runner to appear — the pre-existing behaviour, and
            # better than dropping it. The two ways of getting here are NOT the
            # same event and must not read the same in the logs.
            if roster_exact:
                logit.warning(
                    f"Broadcast {func_path} on {channel}: no live runners; queued "
                    f"on the shared channel queue for whichever runner arrives")
            else:
                logit.error(
                    f"Broadcast {func_path} on {channel}: roster UNREADABLE and no "
                    f"fallback runners; queued on the shared channel queue, so this "
                    f"fleet-wide work will reach ONE node. See the "
                    f"{DEGRADED_BROADCAST_CATEGORY} incident for the fault.")

    # From here the channel is used verbatim — never rerouted. An allowed
    # channel this box does not consume is a supported target (that is how work
    # is handed to another box); an allowed channel nobody consumes is surfaced
    # by the jobs:unconsumed_channel incident (see cronjobs), not by silently
    # running the job somewhere it does not belong.

    # Generate job ID
    job_id = uuid.uuid4().hex  # UUID without dashes

    # Calculate run_at time
    now = timezone.now()
    if run_at:
        if timezone.is_naive(run_at):
            run_at = timezone.make_aware(run_at)
    elif delay:
        run_at = now + timedelta(seconds=delay)
    else:
        run_at = None  # Immediate execution

    # Calculate expiration
    if expires_at:
        if timezone.is_naive(expires_at):
            expires_at = timezone.make_aware(expires_at)
    elif expires_in:
        expires_at = now + timedelta(seconds=expires_in)
    else:
        default_expire = JOBS_DEFAULT_EXPIRES_SEC
        expires_at = now + timedelta(seconds=default_expire)

    # Apply defaults
    if max_retries is None:
        max_retries = JOBS_DEFAULT_MAX_RETRIES
    if backoff_base is None:
        backoff_base = JOBS_DEFAULT_BACKOFF_BASE
    if backoff_max is None:
        backoff_max = JOBS_DEFAULT_BACKOFF_MAX

    # Create job in database
    mirror_existing_job = False
    try:
        with transaction.atomic():
            job = Job.objects.create(
                id=job_id,
                channel=channel,
                func=func_path,
                payload=payload,
                status='pending',
                run_at=run_at,
                expires_at=expires_at,
                max_retries=max_retries,
                backoff_base=backoff_base,
                backoff_max_sec=backoff_max,
                broadcast=broadcast,
                max_exec_seconds=max_exec_seconds,
                idempotency_key=idempotency_key
            )

            # Create initial event
            JobEvent.objects.create(
                job=job,
                channel=channel,
                event='created',
                details={'func': func_path, 'channel': channel}
            )

    except Exception as e:
        if idempotency_key and ('UNIQUE constraint' in str(e) or 'duplicate key' in str(e)):
            # Idempotent request - return existing job ID
            try:
                existing = Job.objects.get(idempotency_key=idempotency_key)
                can_resume = (
                    existing.status == 'failed'
                    and existing.attempt == 0
                    and existing.last_error.startswith('Failed to queue:')
                )
                if not can_resume and existing.status != 'pending':
                    logit.info(f"Idempotent job request, returning existing: {existing.id}")
                    return existing.id
                if can_resume and (
                    existing.func != func_path
                    or existing.payload != payload
                    or existing.channel != channel
                    or existing.broadcast != broadcast
                ):
                    raise ValueError(
                        "Idempotency key belongs to different failed job content"
                    )
                with transaction.atomic():
                    existing = Job.objects.select_for_update().get(
                        idempotency_key=idempotency_key,
                    )
                    if (
                        existing.status == 'failed'
                        and existing.attempt == 0
                        and existing.last_error.startswith('Failed to queue:')
                    ):
                        existing.status = 'pending'
                        existing.last_error = ''
                        existing.stack_trace = ''
                        existing.finished_at = None
                        existing.save(update_fields=[
                            'status', 'last_error', 'stack_trace', 'finished_at',
                            'modified',
                        ])
                    elif existing.status != 'pending':
                        return existing.id
                job = existing
                job_id = existing.id
                channel = existing.channel
                run_at = existing.run_at
                broadcast = existing.broadcast
                now = timezone.now()
                mirror_existing_job = True
                logit.info(f"Mirroring existing idempotent job: {existing.id}")
            except Job.DoesNotExist:
                pass
        if not mirror_existing_job:
            logit.error(f"Failed to create job in database: {e}")
            raise RuntimeError(f"Failed to create job: {e}")

    # The Redis mirror is the moment the id becomes claimable, so it must never
    # precede the commit of the transaction that wrote the row. publish()'s own
    # atomic() block has already exited above, so in_atomic_block here means a
    # CALLER transaction encloses us. Branching explicitly rather than leaning on
    # on_commit's autocommit passthrough keeps the immediate path's RuntimeError
    # unambiguous and survives a manual set_autocommit(False).
    write_alias = _job_write_alias(job)
    if transaction.get_connection(using=write_alias).in_atomic_block:
        # Written inside the caller's transaction and cleared on a confirmed
        # mirror: a row that commits but never gets mirrored — process death, or
        # an earlier non-robust on_commit callback aborting the queue — is then
        # detectable from the row alone, with no schema change.
        Job.objects.using(write_alias).filter(pk=job_id).update(
            last_error=UNCONFIRMED_PUBLISH_ERROR, modified=timezone.now())
        transaction.on_commit(
            lambda: _publish_after_commit(
                job_id, channel, run_at, broadcast, write_alias),
            using=write_alias)
        logit.info(f"Deferred publish of job {job_id} on {channel} until commit")
    else:
        _mirror_job_to_redis(job_id, channel, run_at, broadcast, write_alias,
                             deferred=False)

    return job_id


def publish_local(func: Union[str, Callable], *args,
                 run_at: Optional[datetime] = None,
                 delay: Optional[int] = None,
                 **kwargs) -> str:
    """
    Publish a job to the local in-process queue.

    Simple approach: spawns a thread that sleeps if delay is specified,
    then executes the function.

    Args:
        func: Job function (module path or callable)
        *args: Positional arguments for the job
        run_at: When to execute the job (None for immediate)
        delay: Delay in seconds before execution (ignored if run_at is provided)
        **kwargs: Keyword arguments for the job

    Returns:
        Job ID (for compatibility, though local jobs aren't persistent)

    Raises:
        ImportError: If function cannot be loaded
    """
    from .local_queue import get_local_queue
    import importlib

    # Resolve function
    if callable(func):
        func_path = f"{func.__module__}.{func.__name__}"
        func_obj = func
    else:
        # Dynamic import
        func_path = func
        try:
            module_path, func_name = func_path.rsplit('.', 1)
            module = importlib.import_module(module_path)
            func_obj = getattr(module, func_name)
        except (ImportError, AttributeError, ValueError) as e:
            raise ImportError(f"Cannot load local job function '{func_path}': {e}")

    # Generate a pseudo job ID
    job_id = f"local-{uuid.uuid4().hex[:8]}"

    # Calculate run_at time
    if run_at is None and delay is not None:
        from django.utils import timezone
        from datetime import timedelta
        run_at = timezone.now() + timedelta(seconds=delay)

    # Queue the job (always succeeds with new simple approach)
    queue = get_local_queue()
    queue.put(func_obj, args, kwargs, job_id, run_at=run_at)

    if run_at:
        logit.info(f"Scheduled local job {job_id} ({func_path}) for {run_at}")
    else:
        logit.info(f"Queued local job {job_id} ({func_path})")
    return job_id


def publish_webhook(
    url: str,
    data: Dict[str, Any],
    *,
    group=None,
    headers: Optional[Dict[str, str]] = None,
    channel: str = "webhooks",
    delay: Optional[int] = None,
    run_at: Optional[datetime] = None,
    timeout: Optional[int] = 30,
    max_retries: Optional[int] = None,
    backoff_base: Optional[float] = None,
    backoff_max: Optional[int] = None,
    expires_in: Optional[int] = None,
    expires_at: Optional[datetime] = None,
    idempotency_key: Optional[str] = None,
    webhook_id: Optional[str] = None
) -> str:
    """
    Publish a webhook job to POST data to an external URL.

    Args:
        url: Target webhook URL
        data: Data to POST (will be JSON encoded)
        group: Optional account.Group (or int id). When provided, the job
               handler signs the outbound body with the Group's webhook secret
               and adds a signature header at delivery time — `X-Mojo-Signature`
               by default, or the WEBHOOK_SIGNATURE_HEADER setting if configured.
               The secret is never stored in the queue — only the group id.
        headers: Optional HTTP headers (default includes Content-Type: application/json)
        channel: Channel to publish to (default: "webhooks")
        delay: Delay in seconds from now
        run_at: Specific time to run the webhook (overrides delay)
        timeout: Request timeout in seconds (default: 30)
        max_retries: Maximum retry attempts (default from settings or 5 for webhooks)
        backoff_base: Base for exponential backoff (default 2.0)
        backoff_max: Maximum backoff in seconds (default 3600)
        expires_in: Seconds until webhook expires (default from settings)
        expires_at: Specific expiration time (overrides expires_in)
        idempotency_key: Optional key for exactly-once semantics
        webhook_id: Optional webhook identifier for tracking

    Returns:
        Job ID (UUID string without dashes)

    Raises:
        ValueError: If URL is invalid or data cannot be serialized
        RuntimeError: If publishing fails

    Example:
        job_id = publish_webhook(
            url="https://api.example.com/webhooks/user-signup",
            data={"user_id": 123, "email": "user@example.com", "event": "signup"},
            headers={"Authorization": "Bearer secret"},
            max_retries=3
        )

        # Signed webhook — handler injects the signature header
        # (X-Mojo-Signature by default) at delivery
        job_id = publish_webhook(
            url=receiver_url,
            data={"event": "verification_complete", "customer_id": 42},
            group=customer.group,
        )
    """
    # Validate URL
    if not url or not isinstance(url, str):
        raise ValueError("URL must be a non-empty string")

    if not url.startswith(('http://', 'https://')):
        raise ValueError("URL must start with http:// or https://")

    # Validate data can be JSON serialized
    import json
    try:
        json.dumps(data)
    except (TypeError, ValueError) as e:
        raise ValueError(f"Data must be JSON serializable: {e}")

    # Build headers with defaults. The User-Agent default is overridable via the
    # JOBS_WEBHOOK_USER_AGENT setting so operators need not advertise the
    # framework; a caller-supplied User-Agent in `headers` still wins (merge below).
    webhook_headers = {
        'Content-Type': 'application/json',
        'User-Agent': settings.get_static('JOBS_WEBHOOK_USER_AGENT', 'Django-MOJO-Webhook/1.0')
    }
    if headers:
        webhook_headers.update(headers)

    # Resolve sign_group_id without storing the secret in the queue payload
    sign_group_id = None
    if group is not None:
        sign_group_id = group.id if hasattr(group, "id") else int(group)

    # Build payload for webhook handler
    payload = {
        'url': url,
        'data': data,
        'headers': webhook_headers,
        'timeout': timeout or 30,
        'webhook_id': webhook_id,
        'sign_group_id': sign_group_id,
    }

    # Set webhook-specific defaults
    if max_retries is None:
        max_retries = JOBS_WEBHOOK_MAX_RETRIES

    # Validate timeout limits
    max_allowed_timeout = int(settings.get('JOBS_WEBHOOK_MAX_TIMEOUT', 300))
    if timeout > max_allowed_timeout:
        raise ValueError(f"Timeout cannot exceed {max_allowed_timeout} seconds")

    # Use the main publish function with webhook handler
    return publish(
        func='mojo.apps.jobs.handlers.webhook.post_webhook',
        payload=payload,
        channel=channel,
        delay=delay,
        run_at=run_at,
        max_retries=max_retries,
        backoff_base=backoff_base,
        backoff_max=backoff_max,
        expires_in=expires_in,
        expires_at=expires_at,
        idempotency_key=idempotency_key
    )


def cancel(job_id: str) -> bool:
    """
    Request cancellation of a job.

    Sets a cooperative cancel flag that the job handler should check.
    The job will only stop if it checks the flag via context.should_cancel().

    Args:
        job_id: Job ID to cancel

    Returns:
        True if cancel was requested, False if job not found or already terminal

    Note:
        This is a cooperative cancel. Jobs must check should_cancel() to stop.
        For hard termination, use max_exec_seconds when publishing the job.
    """
    from .models import Job, JobEvent

    try:
        # Update database
        job = Job.objects.get(id=job_id)

        if job.is_terminal:
            logit.info(f"Job {job_id} already in terminal state: {job.status}")
            return False

        job.cancel_requested = True
        job.save(update_fields=['cancel_requested', 'modified'])

        # DB-only cancellation (KISS): handlers check DB flag

        # Record event
        JobEvent.objects.create(
            job=job,
            channel=job.channel,
            event='canceled',
            details={'requested_at': timezone.now().isoformat()}
        )

        logit.info(f"Requested cancellation of job {job_id}")
        return True

    except Job.DoesNotExist:
        logit.warn(f"Cannot cancel non-existent job: {job_id}")
        return False
    except Exception as e:
        logit.error(f"Failed to cancel job {job_id}: {e}")
        return False


def status(job_id: str) -> Optional[Dict[str, Any]]:
    """
    Get the current status of a job from the database (source of truth).

    Args:
        job_id: Job ID to check

    Returns:
        Status dict with keys: id, status, channel, func, created, started_at,
        finished_at, attempt, last_error, metadata; or None if not found.
    """
    try:
        from .models import Job
        job = Job.objects.get(id=job_id)

        return {
            'id': job.id,
            'status': job.status,
            'channel': job.channel,
            'func': job.func,
            'created': job.created.isoformat() if job.created else '',
            'started_at': job.started_at.isoformat() if job.started_at else '',
            'finished_at': job.finished_at.isoformat() if job.finished_at else '',
            'attempt': job.attempt,
            'last_error': job.last_error,
            'metadata': job.metadata
        }
    except Job.DoesNotExist:
        return None
    except Exception as e:
        logit.error(f"Failed to get status from DB for {job_id}: {e}")
        return None


def broadcast_command(command, data=None, timeout=2.0):
    from .manager import get_manager
    manager = get_manager()
    return manager.broadcast_command(command, data, timeout)

def broadcast_execute(func_path, data=None, timeout=2.0, collect_replies=False):
    from .manager import get_manager
    manager = get_manager()
    return manager.broadcast_execute(func_path, data, timeout, collect_replies)


def broadcast_execute_checked(func_path, data=None, timeout=5.0, channel=None,
                              correlation_id=None):
    """Capability-negotiated, exact-host companion to broadcast_execute()."""
    from .manager import get_manager
    return get_manager().broadcast_execute_checked(
        func_path, data=data, timeout=timeout, channel=channel,
        correlation_id=correlation_id)

def ping(runnder_id, timeout=2.0):
    from .manager import get_manager
    manager = get_manager()
    return manager.ping(runnder_id, timeout)

def get_runners(channel=None):
    from .manager import get_manager
    manager = get_manager()
    return manager.get_runners(channel)


def get_runners_bounded(channel, limit=128, max_scan_pages=16, timeout=1.0):
    from .manager import get_manager
    return get_manager().get_runners_bounded(
        channel, limit=limit, max_scan_pages=max_scan_pages, timeout=timeout)


def get_sysinfo(runner_id=None, timeout=5.0, diagnostic=False, roster=None,
                channel=None, deadline=None, revision=None, *, manager=None,
                connect=None):
    """
    Collect host system info from one or all active runners.

    Sends a broadcast-execute (or targeted execute) to runners, each of which
    calls sysinfo.get_host_info() in-process and replies with the result.

    Args:
        runner_id: Target a specific runner by ID. If None, collects from all
                   active runners via broadcast.
        timeout:   Seconds to wait for replies (default 5.0).

    Returns:
        List of reply dicts, one per responding runner. Each dict contains:
            - runner_id   (str)
            - func        (str)
            - status      ("success" | "error")
            - timestamp   (ISO string)
            - result      (dict from sysinfo.get_host_info(), on success)
            - error       (str, on failure)

    Example:
        from mojo.apps import jobs

        # All runners
        info = jobs.get_sysinfo()

        # Single runner
        info = jobs.get_sysinfo(runner_id='runner-host1-abc123')
    """
    from .manager import get_manager
    manager = manager or get_manager()
    if diagnostic:
        import time
        from mojo.helpers.redis import get_bounded_connection
        from mojo.helpers.settings import settings
        connect = connect or get_bounded_connection
        deadline = min(deadline if deadline is not None else time.monotonic() + 5,
                       time.monotonic() + min(5, max(0, float(timeout))))
        channel = channel or settings.get_static("ADMIN_FLEET_CONFIG_CHANNEL", "edge")
        if roster is None:
            raise ValueError("diagnostic_roster_required")
        if runner_id is not None:
            raise ValueError("diagnostic_uses_bound_roster")
        with connect(timeout=max(0.001, deadline - time.monotonic()),
                     max_connections=2, read_from_replicas=False,
                     deadline=deadline) as client:
            return manager.broadcast_execute_checked(
                "mojo.apps.jobs.services.sysinfo_task.collect_diagnostics",
                {"revision": revision} if revision else {},
                timeout=min(5, float(timeout)), channel=channel, roster=roster,
                client=client, deadline=deadline)
    func_path = "mojo.apps.jobs.services.sysinfo_task.collect_sysinfo"
    if runner_id:
        result = manager.execute_on_runner(runner_id, func_path, timeout=timeout)
        return [result] if result else []
    return manager.broadcast_execute(func_path, collect_replies=True, timeout=timeout)
