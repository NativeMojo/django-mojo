"""
Fleet code-deploy coordination — the state and the decisions.

The deploy state is two Redis keys, both TTL'd (maestro item #1458, D3):

- ``TARGET_KEY`` — what the fleet should converge onto: the pushed commit SHA
  and who asked for it. The request accepted last wins, on purpose: a push
  arriving mid-deploy overwrites the target and the orchestrator's chain check
  picks it up at its terminal, so the fleet converges on the newest commit
  exactly once. Postgres holds the order of acceptance (``claim_target``).
- ``STATUS_KEY`` — what is happening right now (``migrating`` | ``deploying`` |
  ``failed``), stamped with the SHA of the deploy it belongs to. Arming is a
  Lua compare-and-set that lands only when nothing is armed **or** the armed
  lease is already terminal-``failed``; ``migrating``/``deploying`` are never
  stealable, so a same-second webhook race still starts exactly one deploy.
  Terminal writes are compare-and-set on the stamped SHA (a Lua script, so a
  ghost redelivery or a slow canary from a superseded deploy is ignored
  without needing to know it is stale).

The invariant is "never a second concurrent deploy **while one is live**" —
not "never a second deploy for the whole TTL". A ``failed`` lease describes a
deploy that is over; holding the plane shut behind it for the remaining TTL
buys nothing and costs every push in that window.

The TTL is load-bearing: a canary that dies hard would otherwise leave
``migrating`` set forever and wedge every future deploy. The multi-node
orchestrator clears the status at its terminal; the TTL is the backstop for
every crash before terminal intent. It is NOT a deadline on a deploy that is
being driven: the orchestrator renews the lease (``touch_status``) while it
waits on the canary, so time the orchestrate job spent queued behind other
work never counts against the canary window. A lease that vanishes anyway is
an expiry with no successor, which the orchestrator reports as a failure with
an incident — never as a supersession (item #4857). A single-runner replacement engine
finalizes its exact UUID lease from durable evidence and atomic local proof,
then resumes one waiting target. A target whose deploy was never queued is not
left to the TTL backstop either — ``resume_stranded_target`` publishes it,
and ``recover_lost_target`` writes it again when the target itself was lost.
One that was certainly queued and never began is for a person.

Redis remains ephemeral coordination, while ``edge.PlatformDeployment`` is the
durable UUID-addressed attempt journal. A Redis flush can release coordination,
but the five-minute reconciler closes the abandoned durable attempt as unknown
instead of erasing its history.

Every ``EDGE_DEPLOY_*`` setting is read with ``settings.get_static`` — never
``settings.get``. ``settings.get`` resolves a DB-backed ``Setting`` row first,
and ``Setting`` is REST-writable, which would make the update-script argv, the
deploy branch and the PyPI URL attacker-controlled data for any holder of a
global ``manage_settings`` grant (same reasoning as ``installer.py``).
"""
import json
import re
import subprocess
import uuid
from datetime import timedelta

import redis as redis_lib
import requests
from django.db import transaction
from django.utils import timezone
from objict import objict

from mojo import errors as me
from mojo.helpers import dates
from mojo.helpers import logit
from mojo.helpers.redis import get_bounded_connection
from mojo.helpers.redis import get_client
from mojo.helpers.settings import settings

from mojo.apps.edge.services import acme_hub_deploy

logger = logit.get_logger("edge", "edge.log")


class DeploymentCoordinationError(RuntimeError):
    """A fixed, non-provider failure safe for endpoint classification."""


class NewerDeployRequest(Exception):
    """Something was requested after the caller looked up what to request."""


class FrameworkPinError(ValueError):
    """``EDGE_FRAMEWORK_VERSION`` cannot be turned into a version to install.

    Deliberately never carries the stored value: this becomes an operator-
    facing incident, and the setting is operator-written data. ``reason``
    distinguishes the two cases the incident wording separates — an unusable
    value, and ``hold`` on a fleet that has never converged.
    """

    def __init__(self, message, reason="unusable"):
        super().__init__(message)
        self.reason = reason


TARGET_KEY = "edge:deploy:target"
STATUS_KEY = "edge:deploy:status"

STATUS_MIGRATING = "migrating"
STATUS_DEPLOYING = "deploying"
STATUS_FAILED = "failed"
TERMINAL_STATES = (STATUS_DEPLOYING, STATUS_FAILED)

# Only update.sh's fixed phase labels may cross from process execution into
# Redis, incidents, or the durable deployment journal.  Exception and command
# output can echo credentials, so an arbitrary --detail is never persisted.
_FAILURE_PHASES = {
    "git fetch": "git_fetch",
    "git clean": "git_clean",
    "post_deploy (migrate)": "post_deploy_migrate",
    "sanity_check": "sanity_check",
    "deploy_status report": "deploy_status_report",
    "post_deploy": "post_deploy",
    "rollback failed": "rollback_failed",
    "rollback impossible: no previous state": "rollback_impossible",
    "identity mismatch": "identity_mismatch",
    "identity invalidation": "identity_invalidation",
    "identity publish": "identity_publish",
    "identity sha mismatch": "identity_sha_mismatch",
}

# Phases the NODE decides, not the script: deploy_node reports these when the
# update script never got far enough to report anything itself. Kept separate
# from _FAILURE_PHASES because they have no script-owned label to map from —
# deploy_node passes the classification straight through.
_NODE_FAILURE_PHASES = {
    "exec_failed", "script_timeout", "preflight_failed", "unconfigured",
}

# The orchestrator rides the `priority` channel, and every node update is
# addressed to that node's box-direct channel. Both are RESERVED channels in
# the job engine (JOBS_ENGINE_RESERVED_WORKERS): a fleet whose ordinary
# workers are all busy with renditions still has a slot to start a deploy.
# On 2026-09-18 a push sat 9 minutes behind ten file renditions per node,
# the canary never got a worker, and the lease expired mid-canary (item #4857).
DEPLOY_CHANNEL = "priority"
# Used instead when no live engine consumes `priority` — a deployment whose
# JOBS_CHANNELS omits it, or a fleet still on engines from before the reserve.
# A deploy published where nobody listens would never start, and say nothing.
DEPLOY_FALLBACK_CHANNEL = "default"
DEPLOY_ORCHESTRATE_JOB = "mojo.apps.edge.asyncjobs.deploy_orchestrate"
DEPLOY_NODE_JOB = "mojo.apps.edge.asyncjobs.deploy_node"

# The value of EDGE_FRAMEWORK_VERSION that means "stay on the framework the
# fleet last converged onto" instead of naming a version.
FRAMEWORK_HOLD = "hold"

# The row's queue notes. The first is written before every publish, naming the
# note that follows it; the second is the receiver's own.
QUEUE_PUBLISHING = "publishing"
QUEUED_BY_RECEIVER = "orchestrator_published"

# A git commit id, abbreviated or full. The zero SHA of a branch deletion is
# hex-valid, so callers must also refuse it explicitly (see is_valid_sha).
SHA_PATTERN = re.compile(r"^[0-9a-f]{7,40}$")
# PEP 440-shaped, loosely: enough to refuse shell metacharacters and whitespace
# before a version string enters a subprocess argv.
VERSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._!+-]{0,63}$")

# The two ways the sweep asks for a deploy, as the row's source.
HEAD_SOURCE = "github_reconcile"
RETRY_SOURCE = "reconcile_retry"
RECONCILE_ACTOR = "reconciler"
# How far back requests_seen looks. A server whose clock is behind still records
# attempts well inside it.
REQUESTS_SEEN_WINDOW = timedelta(days=1)
# Seconds Redis gets per try for the target write, which other requests wait for, and
# for the last check before a publish, which holds the row.
TARGET_WRITE_TIMEOUT = 2.0
# The outcome of a request that something newer overtook.
NEWER_REQUEST = "newer_request"
# How long after a failed request the next automatic one may be made, in
# minutes. The last value repeats when EDGE_DEPLOY_HEAD_RETRIES is raised.
RETRY_BACKOFF_MINUTES = (5, 10, 20, 40, 80)
# What request_deploy raises when a deploy could not be coordinated.
COORDINATION_ERRORS = (
    DeploymentCoordinationError, redis_lib.RedisError, OSError, me.ValueException)

# How long one update-script run may take before the subprocess is killed.
# pip installs and migrations are the slow parts; 15 minutes is generous.
TRANSIENT_RUNTIME_SECONDS = 1800
TRANSIENT_ROLLBACK_SECONDS = 900
# systemd owns the transaction timeout and rollback window. The parent waits
# longer than both so it never kills the systemd-run client while recovery is
# still legitimately in progress.
SCRIPT_TIMEOUT = TRANSIENT_RUNTIME_SECONDS + TRANSIENT_ROLLBACK_SECONDS + 60
ROLLBACK_GRACE_SECONDS = 60


def stderr_tail(raw, limit=10):
    """Return the bounded, per-line-redacted tail of deploy process output."""
    from mojo.apps.account.services.setup_safety import sanitize

    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", "replace")
    lines = [line for line in str(raw or "").splitlines() if line.strip()]
    return [sanitize(line, max_bytes=1024) for line in lines[-limit:]]

# Version of the small on-disk deployment identity document. This is data
# shape, not an update-script permission gate.
DEPLOY_IDENTITY_SCHEMA = 3
DEPLOY_OUTCOME_SCHEMA = 1

# Terminal status writes are compare-and-set on the stamped SHA, atomically —
# a get-then-set in Python would leave a window where a ghost writer with a
# superseded SHA lands between the read and the write.
_CAS_STATUS_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local cur = cjson.decode(raw)
if cur['sha'] ~= ARGV[1] then return 0 end
if (cur['deployment'] or '') ~= ARGV[2] then return 0 end
redis.call('SET', KEYS[1], ARGV[3], 'EX', tonumber(ARGV[4]))
return 1
"""

# Arming is the same shape: set when NOTHING is armed, or when the armed lease
# is already terminal-failed. `migrating`/`deploying` are never stealable —
# that is the "one live deploy" invariant. A lease that will not decode is
# treated as absent: garbage in the key must not be able to wedge the plane.
# The very payload being written means the client repeated a claim that landed:
# every claim carries an id of its own.
_ARM_STATUS_LUA = """
local raw = redis.call('GET', KEYS[1])
if raw and raw ~= ARGV[1] then
  local ok, cur = pcall(cjson.decode, raw)
  if ok and type(cur) == 'table' and cur['state'] ~= ARGV[3] then return 0 end
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
return 1
"""

# A deploy that is ending hands the plane to the target recorded behind it. It
# may replace its OWN lease in any state, which plain arming may not, and
# otherwise only what arming may. A live lease owned by anyone else stays,
# including one the target's own deployment already holds: whoever took that
# has published, or is about to publish, its orchestrator. A repeat of this very
# claim is answered as in plain arming.
_CLAIM_SUCCESSOR_LUA = """
local raw = redis.call('GET', KEYS[1])
if raw and raw ~= ARGV[1] then
  local ok, cur = pcall(cjson.decode, raw)
  if ok and type(cur) == 'table' and cur['state'] ~= ARGV[3]
      and (ARGV[4] == '' or cur['deployment'] ~= ARGV[4]) then return 0 end
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
return 1
"""

# The target carries the order in which its request was accepted, in microseconds.
# A write that Redis executes late must not replace the target of a later request.
# The very same write sent twice succeeds twice, whatever became of the key in
# between. A target without an order, or one that cannot be read, is replaced.
_SET_TARGET_LUA = """
local raw = redis.pcall('GET', KEYS[1])
if type(raw) == 'string' and ARGV[2] ~= '' then
  local ok, cur = pcall(cjson.decode, raw)
  local order = ok and type(cur) == 'table' and tonumber(cur['order'])
  if order and order > tonumber(ARGV[2]) then return 0 end
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[3]))
return 1
"""

# Renewing the lease is owner-gated like everything else: only the deploy the
# lease names may push its expiry out. The orchestrator calls this while it
# waits on the canary, so a lease armed at webhook time cannot expire under a
# deploy that is still being driven — the TTL then only ever fires for an
# orchestrator that stopped touching it, which is exactly the crash it backstops.
_TOUCH_STATUS_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local ok, cur = pcall(cjson.decode, raw)
if not ok or type(cur) ~= 'table' then return 0 end
if (cur['deployment'] or '') ~= ARGV[1] then return 0 end
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
return 1
"""

# The last look before a job is queued, in two calls: Redis Cluster refuses one call
# that names two keys (``_may_publish`` has the order). First, is there a target that
# this attempt may be queued for? An attempt that was queued before (ARGV[4]) needs its
# own. One that never was may find a newer attempt's: its job then hands over.
_CONFIRM_TARGET_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local ok, cur = pcall(cjson.decode, raw)
if not ok or type(cur) ~= 'table' then return 0 end
local own = cur['deployment'] == ARGV[1] and cur['sha'] == ARGV[2]
if not own and ARGV[4] == '1' then return 0 end
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
return 1
"""

# Then, is the lease still this very claim?
_CONFIRM_CLAIM_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local ok, cur = pcall(cjson.decode, raw)
if not ok or type(cur) ~= 'table' then return 0 end
if cur['deployment'] ~= ARGV[1] or cur['claim'] ~= ARGV[2] then return 0 end
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
return 1
"""

_CLEAR_STATUS_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local cur = cjson.decode(raw)
if (cur['deployment'] or '') ~= ARGV[1] then return 0 end
if ARGV[2] ~= '' and cur['claim'] ~= ARGV[2] then return 0 end
return redis.call('DEL', KEYS[1])
"""


def status_ttl():
    return int(settings.get_static("EDGE_DEPLOY_STATUS_TTL", 900))


def canary_timeout():
    return int(settings.get_static("EDGE_DEPLOY_CANARY_TIMEOUT", 600))


def head_retries():
    return int(settings.get_static("EDGE_DEPLOY_HEAD_RETRIES", 5))


def deploy_branch():
    return settings.get_static("EDGE_DEPLOY_BRANCH", "main")


def pypi_url():
    return settings.get_static(
        "EDGE_PYPI_URL", "https://pypi.org/pypi/django-mojo/json")


def framework_version_pin():
    """The operator's framework hold, normalized, read live from the database.

    NOT a ``settings.get_static`` read, and the exception to this module's
    "never ``settings.get``" rule is deliberate: the whole point of this
    setting is that an operator can freeze the fleet's framework version from
    the Admin portal without shipping a deploy. It is therefore a **protected**
    system setting, whose only writer proves an active literal superuser —
    a generic ``manage_settings`` grant cannot reach it, which is exactly the
    property the get_static rule protects for the other EDGE_DEPLOY_* keys.

    Re-normalizing what the validator already normalized is defense in depth:
    a row written before the validator existed must not become a deploy argv.
    """
    from mojo.apps.account.models import Setting
    from mojo.apps.edge import settings_validators

    # Setting.get_from_db, not system_settings.get_value: get_value re-parses
    # the stored string as JSON, so a number-shaped pin ("1.12", "2") would
    # come back as a float/int the validator refuses — every deploy refusing
    # while the portal reports the pin as saved.
    raw, found = Setting.get_from_db(settings_validators.FRAMEWORK_VERSION_KEY)
    try:
        return settings_validators.framework_pin(
            settings_validators.FRAMEWORK_VERSION_KEY, raw if found else "")
    except ValueError as err:
        raise FrameworkPinError(str(err)) from None


def deploy_script_argv():
    """The update argv, defaulting to the permanent packaged-script locator.

    Projects may still override the entire argv. Ordinary API projects keep a
    tiny stable endpoint and automatically execute the script from the
    framework version being installed; they do not vendor framework shell.
    """
    default = ["sudo", "-n", "bash", "-c",
               'exec bash "$(python3 -m mojo.deploy locate update.sh)" --parent-status "$@"',
               "django-mojo-update"]
    argv = settings.get_static("EDGE_DEPLOY_SCRIPT", default, kind="list")
    if not argv:
        return None
    return list(argv)


def local_node_type():
    """This node's static deployment lifecycle (never DB-overridable)."""
    from mojo.apps.edge.settings_validators import deploy_node_type
    return deploy_node_type(settings.get_static("EDGE_DEPLOY_NODE_TYPE", "api"))


def is_valid_sha(value):
    if not isinstance(value, str) or not SHA_PATTERN.match(value):
        return False
    # A branch-deletion push carries the all-zero SHA, which is hex-valid.
    return value.strip("0") != ""


def is_valid_version(value):
    return isinstance(value, str) and bool(VERSION_PATTERN.match(value))




def failure_phase(value):
    """Map script-owned labels to a fixed non-secret failure classification."""
    value = str(value or "")
    allowed = (set(_FAILURE_PHASES.values()) | _NODE_FAILURE_PHASES
               | {"git_reset", "update_failed"})
    if value in allowed:
        return value
    if value.startswith("git reset to "):
        return "git_reset"
    return _FAILURE_PHASES.get(value, "update_failed")


# ----------------------------------------------------------------------
# state
# ----------------------------------------------------------------------

def _loads(raw):
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def set_target(sha, actor=None, deployment_id=None, order=None, client=None):
    """Record what the fleet should be on, unless a later request already did.

    Every deploy request goes through ``claim_target``, which passes ``order``.
    Returns the recorded payload, or None when the target is a later request's.
    """
    payload = dict(
        sha=sha, actor=actor or "unknown",
        deployment=str(deployment_id) if deployment_id else "",
        at=dates.utcnow().isoformat())
    if order is not None:
        payload["order"] = order
    recorded = (client or get_client()).eval(
        _SET_TARGET_LUA, 1, TARGET_KEY, json.dumps(payload),
        "" if order is None else order, status_ttl())
    return payload if recorded else None


def claim_target(row, seen=None):
    """Make ``row`` the target unless a request was accepted after it.

    The one way a deploy request writes the target, whoever made it. The check
    and the write are one step for every other request: none can be accepted in
    between. Redis is given little time, because they all wait for it.

    Also refused when somebody has queued or ended the attempt since its queue note
    was ``seen``. By default that is none, as for the process that just made it.
    """
    from mojo.apps.edge.services import platform_deploy

    with get_bounded_connection(timeout=TARGET_WRITE_TIMEOUT) as client:
        with platform_deploy.accepting():
            if (platform_deploy.accepted_after(row)
                    or not platform_deploy.still_to_start(row.pk, seen)):
                return False
            return bool(set_target(
                row.sha, actor=row.actor, deployment_id=row.pk,
                order=platform_deploy.acceptance_order(row), client=client))


def requests_seen():
    """What has been requested so far, for ``request_deploy(unless_newer=...)``.

    Take it before looking up what to request. Raises when Redis cannot be read.
    """
    from mojo.apps.edge.models import PlatformDeployment

    target = get_client().get(TARGET_KEY) or ""
    since = timezone.now() - REQUESTS_SEEN_WINDOW
    return objict(target=target, since=since, attempts=list(
        PlatformDeployment.objects.filter(
            created__gte=since).values_list("pk", flat=True)))


def requested_since(seen, own=None):
    """Was any attempt, other than ``own``, recorded after ``seen`` was taken?

    The attempts themselves are compared, not how many there are: one that was
    taken back must not hide one that was added.
    """
    from mojo.apps.edge.models import PlatformDeployment

    return PlatformDeployment.objects.filter(created__gte=seen.since).exclude(
        pk__in=[*seen.attempts, own] if own else seen.attempts).exists()


def get_target():
    return _loads(get_client().get(TARGET_KEY))


def get_status():
    return _loads(get_client().get(STATUS_KEY))


def _claim_payload(sha, deployment_id):
    """A lease claim, as (id, payload). The id tells it from any other caller's claim
    for the same deploy, and stays the same when the Redis client repeats the command."""
    claim = uuid.uuid4().hex
    return claim, json.dumps(dict(
        state=STATUS_MIGRATING, sha=sha,
        deployment=str(deployment_id) if deployment_id else "",
        at=dates.utcnow().isoformat(), claim=claim))


def arm_status(sha, force=False, deployment_id=None):
    """Arm ``migrating`` for one deploy.

    Lands when nothing is armed, or when the armed lease is already terminal
    ``failed`` — a finished deploy is not a reason to refuse the next one, and
    refusing for the rest of the TTL is how a single failed deploy used to
    swallow every push behind it. A ``migrating`` or ``deploying`` lease is
    never stolen: of two same-second webhooks exactly one still starts a
    deploy and the other has merely recorded its target.

    ``force=True`` replaces the lease whatever it says. Nothing in the deploy
    plane uses it: an ending deploy hands over with ``claim_successor``, which
    never takes a live lease from anyone else. Returns the id of the claim that
    landed, or None.
    """
    claim, payload = _claim_payload(sha, deployment_id)
    client = get_client()
    if force:
        landed = client.set(STATUS_KEY, payload, ex=status_ttl())
    else:
        landed = client.eval(
            _ARM_STATUS_LUA, 1, STATUS_KEY, payload, status_ttl(), STATUS_FAILED)
    return claim if landed else None


def claim_successor(sha, deployment_id, ending):
    """Arm ``migrating`` for the target recorded behind the ``ending`` deploy.

    One atomic step, because a receiver or the stranded-target sweep may be
    arming the same target: exactly one of them lands, and only that one may
    publish the orchestrator. Returns the id of the claim that landed, or None.
    """
    claim, payload = _claim_payload(sha, deployment_id)
    landed = get_client().eval(
        _CLAIM_SUCCESSOR_LUA, 1, STATUS_KEY, payload, status_ttl(),
        STATUS_FAILED, str(ending) if ending else "")
    return claim if landed else None


def set_status(state, sha, detail=None, deployment_id=None):
    """Terminal status write, compare-and-set on the stamped SHA (D3).

    Returns True when applied, False when the armed status no longer belongs
    to ``sha`` (superseded deploy, ghost redelivery) or nothing is armed at
    all — the write is ignored in both cases.
    """
    if state not in TERMINAL_STATES:
        raise ValueError(f"not a terminal deploy state: {state!r}")
    deployment_id = str(deployment_id) if deployment_id else ""
    payload = json.dumps(dict(
        state=state, sha=sha, deployment=deployment_id,
        detail=failure_phase(detail) if state == STATUS_FAILED else "",
        at=dates.utcnow().isoformat()))
    result = get_client().eval(
        _CAS_STATUS_LUA, 1, STATUS_KEY, sha, deployment_id, payload, status_ttl())
    return bool(result)


def touch_status(deployment_id=None):
    """Renew the lease TTL for the deploy that owns it.

    Returns True when the lease still belongs to ``deployment_id`` and its
    expiry was pushed out by a full ``status_ttl()``; False when the lease is
    gone (expired, flushed) or names another deploy. Never creates a lease.
    The target key, when present, is extended with it — whichever deployment
    it names — and is never created either.
    """
    deployment_id = str(deployment_id) if deployment_id else ""
    client, ttl = get_client(), status_ttl()
    if not client.eval(_TOUCH_STATUS_LUA, 1, STATUS_KEY, deployment_id, ttl):
        return False
    # The target shares the lease's lifetime. A push recorded onto this deploy
    # lives only there; left alone it would expire under a long canary wait and
    # the terminal's chain check would find nothing to chain. A call of its own:
    # Redis Cluster refuses one that names both keys.
    client.expire(TARGET_KEY, ttl)
    return True


def touch_unstarted(deployment_id):
    """``touch_status`` for a job that has not begun its release yet.

    Another copy of the job may have begun or ended the release, and the keys are
    then not this one's to renew. The row stays locked until they are renewed, so
    that cannot happen in between. Returns whether the attempt is still ``requested``.
    """
    from mojo.apps.edge.services import platform_deploy

    with transaction.atomic():
        row = platform_deploy.get(deployment_id, for_update=True)
        if row is None or row.status != "requested":
            return False
        touch_status(deployment_id)
        return True


def orchestrate_channel():
    """The channel a deploy orchestration is published on, decided per publish.

    `priority` when a live engine consumes it, so the job can claim a reserved
    worker slot; otherwise `default`, as before the reserve existed. Reading
    live engines (not settings) keeps a fleet mid-rollout, and a deployment
    that never listed `priority`, deploying. A roster that cannot be read is
    treated as "nobody on priority": the old channel is the safe one.
    """
    from mojo.apps.edge.services import platform_deploy
    try:
        if platform_deploy._channel_roster(DEPLOY_CHANNEL):
            return DEPLOY_CHANNEL
    except Exception:
        pass
    return DEPLOY_FALLBACK_CHANNEL


def clear_status(deployment_id=None, claim=None):
    """Delete only the UUID-owned lease; legacy empty leases stay compatible.

    With ``claim``, only while the lease is still that very claim.
    """
    deployment_id = str(deployment_id) if deployment_id else ""
    return bool(get_client().eval(
        _CLEAR_STATUS_LUA, 1, STATUS_KEY, deployment_id, claim or ""))


# ----------------------------------------------------------------------
# decisions
# ----------------------------------------------------------------------

def alive_runner_ids(runners):
    """The runner ids worth talking to, sorted for determinism.

    ``jobs.get_runners()`` keeps reporting a dead runner for one heartbeat TTL
    (~15s) with ``alive: False`` — publishing a deploy to one guarantees a
    timed-out canary or a node incident for a box that no longer exists.
    """
    ids = set()
    for runner in runners or []:
        if runner.get("alive") and runner.get("runner_id"):
            ids.add(runner["runner_id"])
    return sorted(ids)


def pick_canary(runner_ids, me):
    """Lowest alive runner id excluding self; None for a single-runner fleet.

    Deterministic on purpose: a random canary makes a failed deploy
    irreproducible, and "the canary is always node X" is worth having while
    debugging at 3am.
    """
    for runner_id in sorted(runner_ids or []):
        if runner_id != me:
            return runner_id
    return None


def local_runner_id():
    """This box's runner id — the fallback when a job row carries none

    (``th.run_pending_jobs`` executes handlers without an engine claim, so
    ``job.runner_id`` is only stamped in production)."""
    from mojo.apps.jobs import ENGINE_CHANNEL_SUFFIX
    from mojo.apps.jobs.job_engine import host_channel
    return f"{host_channel()}{ENGINE_CHANNEL_SUFFIX}"


def resolve_framework_version():
    """The ONE django-mojo version this deploy installs, resolved once (D6).

    Not "the newest" — newest is only the DEFAULT. ``EDGE_FRAMEWORK_VERSION``
    is the operator's hold, and it decides which of three branches runs:

    - **unset** — resolve the newest published release from PyPI. The original
      behavior, and still the common case.
    - **``hold``** — the framework version of the last CONVERGED deploy, so a
      commit ships without also moving the framework.
    - **a version** — exactly that version, with no PyPI request at all, so a
      pinned fleet still deploys while PyPI is unreachable.

    Raises on any failure — C1's whole point is that a silently skipped
    upgrade is the failure mode, so a deploy that cannot resolve the version
    fails rather than letting each node resolve "latest" at its own moment.
    The corollary is what the pin adds: an operator who asked NOT to take
    latest must never be handed latest as a fallback, so an unusable hold
    raises ``FrameworkPinError`` instead of falling through to PyPI.
    """
    from mojo.apps.edge.services import platform_deploy

    pin = framework_version_pin()
    if pin == FRAMEWORK_HOLD:
        version = platform_deploy.last_converged_framework()
        if not is_valid_version(version or ""):
            raise FrameworkPinError(
                "EDGE_FRAMEWORK_VERSION is 'hold' but this fleet has no "
                "converged deployment to hold at",
                reason="hold_without_converged")
        return acme_hub_deploy.check_framework(version)
    if pin:
        # Validated on write and re-validated on read; PyPI is never asked
        # whether the version exists — pip is what discovers that, on the
        # node, with its own message.
        return acme_hub_deploy.check_framework(pin)
    response = requests.get(pypi_url(), timeout=10)
    response.raise_for_status()
    version = (response.json().get("info") or {}).get("version")
    if not is_valid_version(version or ""):
        raise ValueError(f"unusable version from PyPI: {version!r}")
    return acme_hub_deploy.check_framework(version)


def _may_publish(client, sha, deployment_id, claim, queued_before):
    """Are this starter's target and claim both still there? Gives both their full time.

    The lease comes last, and must stay last. Claim ids are never reused, so a lease
    that is still this claim now was also this claim when the target was read: both
    held at that moment, as if one call had read them. In the other order the lease
    could run out in between, unseen. A push that replaces the target after it was read
    is the same as one that arrives just after both checks: this attempt's job finds the
    newer target and hands over.

    A starter that then fails on the lease has already renewed the target, perhaps a
    newer attempt's, which can then outlive that attempt's own lease. So a target that
    is still recorded never says that its attempt may be queued again: the row's queue
    note does (``resume_stranded_target``).
    """
    ttl = status_ttl()
    return bool(
        client.eval(_CONFIRM_TARGET_LUA, 1, TARGET_KEY,
                    str(deployment_id), sha, ttl, "1" if queued_before else "")
        and client.eval(_CONFIRM_CLAIM_LUA, 1, STATUS_KEY,
                        str(deployment_id), claim, ttl))


def publish_orchestrator(sha, deployment_id, queued, claim, seen, **note):
    """Start one deploy: the only step between a won lease and its publish.

    Every starter comes through here once its atomic claim has landed: the
    receiver, the stranded-target sweep and an ending deploy's terminal. A
    claim alone does not prove the deploy is new. A starter that stalled
    before claiming can find the lease free because that deploy has already
    run and cleared it, so the row must still be ``requested``. It can also have
    been queued by somebody else, with a job that nobody has taken up. So the row's
    queue note must still be ``seen``, which the starter read before it looked at
    the lease.

    The lease and the target can also have run out or changed while the starter
    stalled. So both are checked with the row locked and before anything is written on
    it (``_may_publish``). A job queued without them could only fail, and an attempt
    with a queue note is not started again by itself. The row lock does not stop their
    time: a starter that freezes after that check for longer than ``status_ttl()`` still
    queues its job, which then ends the attempt as ``lease_expired_before_start``.

    Returns True when this call published the orchestrator. Returns False when it may
    not: the row is then as it was, and only this starter's own claim is given back.
    An attempt that was never queued is started by a later sweep. Raises
    ``DeploymentCoordinationError`` when it could not be published: the row is
    then ``failed`` and the lease is released. A publish that raised can have
    queued the job all the same. If that job has begun, this counts as published
    and the deploy keeps its lease; if it has not, it finds the row ``failed``
    and does nothing.

    ``claim`` is what the won lease was armed with. A starter that slept past its
    lease may find the same deploy running under somebody else's, and must not take
    that away.

    ``queued`` names the note written on the row after the publish. No write
    here ever moves a row back to ``requested``: a fast orchestrator may have
    moved it on already, and a running deploy set back would be refused its
    next node and then started again by the sweep.
    """
    from mojo.apps import jobs
    from mojo.apps.edge.services import platform_deploy

    try:
        with get_bounded_connection(timeout=TARGET_WRITE_TIMEOUT) as client:
            with transaction.atomic():
                fresh = (
                    platform_deploy.still_to_start(deployment_id, seen)
                    and _may_publish(client, sha, deployment_id, claim, bool(seen))
                    and platform_deploy.transition(
                        deployment_id, "requested",
                        {"queue": QUEUE_PUBLISHING, "next": queued, "claim": claim},
                        expected=["requested"], seen=seen))
    except Exception:
        # Nothing was published. With the lease free and the row untouched,
        # the sweep starts this target.
        _release_claim(deployment_id, claim)
        raise DeploymentCoordinationError(
            "deployment coordination unavailable") from None
    if not fresh:
        _release_claim(deployment_id, claim)
        return False
    # State first, publish second — a published job with no state would be a
    # deploy with no coordination. max_retries=0: a redelivered orchestrator
    # double-driving the protocol is worse than a bounded wedge (the status
    # TTL). The atomic claim is what dedupes GitHub's own webhook retries.
    try:
        jobs.publish(
            func=DEPLOY_ORCHESTRATE_JOB,
            payload=dict(sha=sha, deployment=str(deployment_id)),
            channel=orchestrate_channel(),
            max_retries=0,
            expires_in=canary_timeout())
    except Exception:
        row = platform_deploy.get(deployment_id)
        latest = platform_deploy.queue_note(row) if row else None
        if (latest and row.status == "requested"
                and latest["detail"].get("claim") != claim):
            # This publish took so long that somebody else has queued it since.
            _release_claim(deployment_id, claim)
            return False
        if not platform_deploy.transition(
                deployment_id, "failed", {"reason": "orchestrator_publish_failed"},
                expected=["requested"], seen=latest):
            logger.warning(f"deploy {sha}: started, but its publish was not confirmed")
            return True
        # Never leave a claimed lease with no orchestrator behind it, whoever
        # claimed it: a failed attempt is not started by any job.
        _release_claim(deployment_id)
        raise DeploymentCoordinationError("deployment queue unavailable") from None
    platform_deploy.transition(
        deployment_id, "requested", dict(note, queue=queued),
        expected=["requested"])
    return True


def _release_claim(deployment_id, claim=None):
    try:
        clear_status(deployment_id, claim=claim)
    except Exception:
        pass


def _receiver_published(row):
    """Did the push that created ``row`` publish its orchestrator itself?

    Its note says so. A fast orchestrator can move the row on before the note
    is written; then the row left ``requested`` straight after this receiver
    began to publish. Two moves do not prove a publish: the failed publish
    itself, and the stale sweep closing a row nobody drove.
    """
    publishing = False
    entries = [item for item in row.transitions or [] if isinstance(item, dict)]
    for index, item in enumerate(entries):
        detail = item.get("detail") or {}
        if detail.get("queue") == QUEUED_BY_RECEIVER:
            return True
        if detail.get("queue"):
            publishing = (detail["queue"] == QUEUE_PUBLISHING
                          and detail.get("next") == QUEUED_BY_RECEIVER)
        elif publishing and item.get("status") != "requested":
            return item.get("status") != "unknown" and not any(
                (later.get("detail") or {}).get("reason")
                == "orchestrator_publish_failed" for later in entries[index:])
    return False


def _withdraw(row):
    """Take back an attempt that lost to a newer request before it was a target.

    It is deleted, not closed: a row for this commit would make the branch check
    and a late webhook believe it had been requested. An attempt that shows any
    sign of having been queued or started is kept, and False is returned.
    """
    from mojo.apps.edge.services import platform_deploy

    with transaction.atomic():
        current = platform_deploy.get(row.pk, for_update=True)
        if current is not None:
            if not platform_deploy.untouched(current):
                logger.warning(f"deploy {row.sha}: kept, it has already been taken up")
                return False
            current.delete()
    logger.info(f"deploy {row.sha}: not requested, something newer was")
    raise NewerDeployRequest(row.sha)


@acme_hub_deploy.guarded
def request_deploy(sha, actor=None, source="external", created_by=None,
                   idempotency_key=None, source_delivery="", retry_of=None,
                   return_deployment=False, links=None, unless_newer=None):
    """The uniform receiver rule (D3), shared by the webhook and the manual
    endpoint: record the target unless a later request was accepted; publish an
    orchestrate job only when this call armed the status. Returns True when a
    deploy was started, False when the target was recorded onto a deploy already
    in flight, or when a later request overtook this one: its attempt then ends
    ``superseded`` with the reason ``newer_request``.

    ``unless_newer`` is for a caller that looked ``sha`` up: what ``requests_seen``
    returned before it did. If anything else was requested since, this raises
    ``NewerDeployRequest`` and leaves neither a target nor an attempt.
    """
    from mojo.apps.edge.services import platform_deploy

    row, replayed = platform_deploy.create(
        sha, actor=actor or "", source=source, created_by=created_by,
        idempotency_key=idempotency_key, source_delivery=source_delivery,
        retry_of=retry_of, links=links, unless_newer=unless_newer)
    if row.status == "failed" and row.detail.get("reason") == "roster_unavailable":
        raise DeploymentCoordinationError("edge runner roster unavailable")
    if replayed:
        started = _receiver_published(row)
        return (started, row) if return_deployment else started

    try:
        recorded = claim_target(row)
    except Exception:
        # The write can have landed all the same, and an ending deploy started it.
        if not platform_deploy.transition(
                row.pk, "failed", {"reason": "coordination_unavailable"},
                expected=["requested"], seen=None):
            logger.warning(f"deploy {sha}: somebody else has queued or started it")
            return (False, row) if return_deployment else False
        raise DeploymentCoordinationError("deploy coordination unavailable") from None
    if not recorded:
        # Something newer, unless the attempt itself has been queued meanwhile. Then
        # it is left alone: ending it would strand the lease its job is to run under.
        if unless_newer:
            _withdraw(row)
        elif platform_deploy.transition(
                row.pk, "superseded", {"reason": NEWER_REQUEST},
                expected=["requested"], seen=None):
            logger.info(f"deploy {sha}: superseded, something newer was requested")
        row.refresh_from_db()
        return (False, row) if return_deployment else False
    platform_deploy.transition(
        row.pk, "requested", {"coordination": "target_recorded"},
        # An ending deploy may have started this target already.
        expected=["requested"])
    claim = arm_status(sha, deployment_id=row.pk)
    if not claim:
        logger.info(f"deploy {sha}: recorded onto an in-flight deploy")
        return (False, row) if return_deployment else False
    if not publish_orchestrator(sha, row.pk, QUEUED_BY_RECEIVER, claim, seen=None):
        logger.info(f"deploy {sha}: not queued here, it was already or its target "
                    "or lease is gone")
        return (False, row) if return_deployment else False
    logger.info(f"deploy {sha}: started by {row.actor or 'unknown'}")
    return (True, row) if return_deployment else True


@acme_hub_deploy.guarded
def recover_lost_target():
    """Make the newest request the target again when nobody is left to start it.

    A process can die between recording a request and queueing its job. If the target
    was not written yet, or has expired with the lease since, only the row is left.
    This writes the target for that same row. ``resume_stranded_target``, or the end
    of a deploy that is running, then starts it as it starts any other target.

    Left alone:

    - a request that is not the newest, and one ``claim_target`` refuses because a
      newer one was accepted meanwhile;
    - an attempt whose job was certainly queued. It may have been taken up, so a
      person has to look (``platform_deploy.interrupted``);
    - an attempt whose own process may still be going on: its lease is held, or it is
      too recent (``platform_deploy.recovery_due``). If that process does come back,
      it finds the attempt started and starts nothing.

    This sweep can stall too. ``claim_target`` checks again, under the lock, that the
    attempt is ``requested`` with the same queue note. It is then still interrupted
    and due, because nothing else decides that.

    Returns the sha, or None when nothing was recovered.
    """
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import platform_deploy

    row = PlatformDeployment.objects.order_by("-created").first()
    if not platform_deploy.recoverable(row):
        return None
    seen = platform_deploy.queue_note(row)
    holders = [(held or {}).get("deployment") for held in (get_status(), get_target())]
    if str(row.pk) in holders:
        return None
    if not claim_target(row, seen):
        return None
    platform_deploy.transition(
        row.pk, "requested", {"coordination": "target_recovered"},
        expected=["requested"])
    logger.warning(f"deploy {row.sha}: recovered, the process that requested it is gone")
    return row.sha


@acme_hub_deploy.guarded
def resume_stranded_target():
    """Republish the orchestrate job for a target whose deploy never started.

    The wedge this heals: something armed the lease and then died before —
    or instead of — publishing an orchestrator (a queue outage, a runner that
    vanished between arm and publish). The target is recorded, the durable row still says
    ``requested``, and nothing is going to move it. Before this, the fleet sat
    on the old commit until a human pushed again.

    Every guard is a reason NOT to act, and one publish per sweep at most:

    - a live lease (``migrating``/``deploying``) means a deploy IS running;
    - the target must name a valid sha and a deployment UUID;
    - that row must exist, carry the same sha, and still be exactly
      ``requested`` — a row already at canary/fleet/terminal is not stranded;
    - its job must not have been queued for certain, and one that may have been must
      have expired (``platform_deploy.recoverable``). The target does not tell: an older
      deploy that stalled can renew it past this attempt's lease;
    - ``arm_status`` must land. That is the atomic claim: two reconcilers on
      two nodes race here and exactly one wins, which is the same rule the
      webhook receiver uses;
    - after that claim the row must still be ``requested``, with the queue note it
      had before the lease was read: this sweep may have stalled while the release
      ran, or while another one queued it (``publish_orchestrator``);
    - the claim and a target must still be there at that moment. An attempt that may
      have been queued before needs its own target.

    Returns the resumed sha, or None when nothing needed resuming.
    """
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import platform_deploy

    target = get_target() or {}
    sha = target.get("sha") or ""
    row_id = platform_deploy.deployment_id(target.get("deployment"))
    if not is_valid_sha(sha) or not row_id:
        return None
    row = platform_deploy.get(row_id)
    if (row is None or row.sha != sha
            or row.status != PlatformDeployment.STATUS_REQUESTED):
        return None
    # Before the lease: once it is free, only this tells an attempt that was queued
    # and has lost its lease since from one that nobody has queued.
    seen = platform_deploy.queue_note(row)
    if seen and not platform_deploy.recoverable(row):
        return None
    status = get_status()
    if status and status.get("state") != STATUS_FAILED:
        return None
    claim = arm_status(sha, deployment_id=row.pk)
    if not claim:
        return None
    try:
        if not publish_orchestrator(
                sha, row.pk, "orchestrator_republished", claim, seen,
                reason="stranded_target"):
            return None
    except DeploymentCoordinationError:
        return None
    logger.info(f"deploy {sha}: resumed a stranded target")
    return sha


def reconcile_branch_head():
    """Request what a lost webhook or a failed request left undeployed.

    At most one ``request_deploy`` per sweep:

    - **Retry.** The newest attempt failed before it reached an orchestrator, so
      the same commit is requested again, a bounded number of times. Needs no
      GitHub read, so it does not wait for the interval.
    - **Branch check.** When it is due, a head with no attempt at all is
      requested. Any existing attempt for it is left alone: it is running, or it
      ended in a way a person has to look at first, or it is the retry's.

    Neither replaces anything requested after the sweep began. Nothing happens
    while Redis is unreadable: a request would only fail and use up a retry.
    Returns a short outcome for the cron log.
    """
    from mojo.apps.edge.services import deploy_head

    try:
        state, seen = deploy_head.load_state(), requests_seen()
    except (redis_lib.RedisError, OSError):
        return "coordination_unavailable"
    retried = _retry_failed_request(seen)
    if retried:
        return retried
    if not deploy_head.is_due(state):
        return "not_due"

    head = deploy_head.read_branch_head(state)
    state = deploy_head.record(state, head)
    if not head.ok:
        deploy_head.save_state(state)
        return f"unreadable:{head.reason}"
    deploy_head.save_state(state)
    if deploy_head.rows_for(head.sha).exists():
        return "known"
    links = {}
    if head.reader == deploy_head.READER_GITHUB_APP:
        links["github_commit"] = (
            f"https://github.com/{deploy_head.repository()}/commit/{head.sha}")
    outcome = _reconcile_request(
        "requested", head.sha, seen, source=HEAD_SOURCE, links=links)
    if outcome == NEWER_REQUEST:
        # Perhaps a newer push, perhaps not: read again on the next sweep.
        deploy_head.save_state(dict(state, checked_at=None))
    return outcome


def _retry_failed_request(seen):
    """Retry the newest attempt if it never reached an orchestrator, or None.

    ``seen`` was taken before the newest attempt is read here, so the retry is
    made only while that attempt is still the newest.
    """
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import platform_deploy

    newest = PlatformDeployment.objects.select_related(
        "retry_of").order_by("-created").first()
    if not platform_deploy.never_started(newest):
        return None
    target = _loads(seen.target) or {}
    if (platform_deploy.failure_reason(newest) == "orchestrator_publish_failed"
            and target.get("deployment") not in (None, "", str(newest.pk))):
        # It was the target when its publish failed. Something was asked for since.
        return None
    limit, made, row = head_retries(), 0, newest
    while row is not None and row.source == RETRY_SOURCE and made < limit:
        made, row = made + 1, row.retry_of
    if made >= limit:
        return None
    wait = RETRY_BACKOFF_MINUTES[min(made, len(RETRY_BACKOFF_MINUTES) - 1)]
    if platform_deploy.database_now() < (
            newest.finished or newest.modified) + timedelta(minutes=wait):
        return None
    # One retry per failed attempt, however many sweeps hold the same row.
    return _reconcile_request(
        "retried", newest.sha, seen, source=RETRY_SOURCE, retry_of=newest,
        idempotency_key=f"retry_of:{newest.pk}")


def _reconcile_request(outcome, sha, seen, **kwargs):
    try:
        request_deploy(sha, actor=RECONCILE_ACTOR, unless_newer=seen, **kwargs)
    except NewerDeployRequest:
        return NEWER_REQUEST
    except COORDINATION_ERRORS as err:
        logger.error(
            f"deploy {sha}: the sweep could not request it (error={type(err).__name__})")
        return f"failed:{sha}"
    logger.info(f"deploy {sha}: {outcome} by the sweep")
    return f"{outcome}:{sha}"


def _run(argv, popen=None, kill_group=None, timeout=None):
    """Run one update process group and reap every child on timeout."""
    import os
    import signal

    popen = popen or subprocess.Popen
    kill_group = kill_group or os.killpg
    timeout = SCRIPT_TIMEOUT if timeout is None else timeout
    environment = os.environ.copy()
    environment["MOJO_DEPLOY_PARENT_STATUS"] = "1"
    process = popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=environment, start_new_session=True)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as err:
        kill_group(process.pid, signal.SIGTERM)
        try:
            stdout, stderr = process.communicate(timeout=ROLLBACK_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            kill_group(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate()
        raise subprocess.TimeoutExpired(
            argv, timeout, output=stdout or err.output,
            stderr=stderr or err.stderr) from None
    return subprocess.CompletedProcess(
        argv, process.returncode, stdout=stdout, stderr=stderr)
