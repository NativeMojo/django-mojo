"""The deploy branch's head, read without GitHub's webhook.

The webhook is the fast path. When it never reaches Django there is no
deployment row, and nothing else knows the fleet is behind. This module asks
GitHub for the branch head on an interval, so ``deploy.reconcile_branch_head``
can request the commit. It also reports how far the fleet is behind, and files one
incident when that lasts too long.

What the last reads found lives in one Redis key, ``STATE_KEY``. It has no expiry
and is safe to lose: the next sweep reads the branch once, early.

Every setting is read with ``settings.get_static``, for the reason given in
``deploy.py``: a REST-writable ``Setting`` row must not choose what is deployed.
Nothing GitHub or git says is logged or stored, only a fixed reason.
"""
import json
import os
import re
import subprocess
from datetime import timedelta
from urllib.parse import quote

import redis as redis_lib
import requests
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from objict import objict

from mojo.apps.edge import validators
from mojo.apps.edge.models import PlatformDeployment
from mojo.apps.edge.services import deploy
from mojo.apps.edge.services import platform_deploy
from mojo.helpers import logit
from mojo.helpers.redis import get_client
from mojo.helpers.settings import settings

logger = logit.get_logger("edge", "edge.log")

STATE_KEY = "edge:deploy:head"

CHECK_OFF = "off"
CHECK_INTERVALS = {"hourly": timedelta(hours=1), "daily": timedelta(days=1)}
DEFAULT_CHECK = "hourly"
WEBHOOK_SECRET = "GITHUB_WEBHOOK_SECRET"

READER_GITHUB_APP = "github_app"
READER_GIT = "git"
READERS = (READER_GITHUB_APP, READER_GIT)

NOT_CONFIGURED = "not_configured"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
GITHUB_TIMEOUT = (5, 10)
GIT_TIMEOUT = 20
NODE_TIMEOUT = 1.0
# Time for one rollout on top of the interval: how long a push may take to be live.
ROLLOUT_ALLOWANCE = timedelta(hours=1)
LAG_CATEGORY = "edge_deploy_lag"
# The row link that says its commit's lag was reported.
LAG_LINK = "lag_incident"
# GitHub names its own wait. One longer than this is not believed.
MAX_PAUSE = timedelta(days=1)

_warned = set()


# ----------------------------------------------------------------------
# settings
# ----------------------------------------------------------------------

def _choice(name, allowed, default):
    value = str(settings.get_static(name, default)).strip().lower()
    if value in allowed:
        return value
    if (name, value) not in _warned:
        _warned.add((name, value))
        logger.warning(
            f"{name} must be one of {', '.join(allowed)}; using {default}")
    return default


def check_setting():
    """How often the branch is read. Unset, that follows the webhook: hourly where
    its secret is configured, off where pushes were never meant to deploy."""
    if settings.get_static("EDGE_DEPLOY_HEAD_CHECK", None) is None:
        # Read the way the receiver reads it, so a secret kept in the database
        # counts. It decides whether to look, never what is deployed.
        return DEFAULT_CHECK if settings.get(WEBHOOK_SECRET, None) else CHECK_OFF
    return _choice(
        "EDGE_DEPLOY_HEAD_CHECK", (*CHECK_INTERVALS, CHECK_OFF), DEFAULT_CHECK)


def reader_setting():
    return _choice("EDGE_DEPLOY_HEAD_SOURCE", READERS, READER_GITHUB_APP)


def lag_sla():
    """How long the fleet may be behind before an incident says so.

    The check interval plus an hour, or two hours when the check is off.
    """
    default = CHECK_INTERVALS.get(check_setting(), timedelta(hours=1)) + ROLLOUT_ALLOWANCE
    value = settings.get_static("EDGE_DEPLOY_LAG_SLA", None)
    if value is None:
        return default
    return timedelta(seconds=int(value))


def repository():
    """The configured ``owner/name``, or None when it is missing or unusable."""
    value = (settings.get_static("EDGE_DEPLOY_REPOSITORY", None)
             or settings.get_static("GITHUB_REPO", None))
    try:
        validators.validate_github_repository(value)
    except validators.me.ValueException:
        return None
    return value


# ----------------------------------------------------------------------
# what the last reads found
# ----------------------------------------------------------------------

def _source():
    """What a stored head was read from. Another source makes it meaningless."""
    return f"{reader_setting()}:{repository() or ''}:{deploy.deploy_branch()}"


def load_state():
    """The stored state, empty when it was read from another source.

    Raises when Redis cannot be read.
    """
    state = deploy._loads(get_client().get(STATE_KEY)) or {}
    return state if state.get("source") == _source() else {"source": _source()}


def save_state(state):
    get_client().set(STATE_KEY, json.dumps(state))


def stamp(state, name):
    value = state.get(name)
    return parse_datetime(value) if isinstance(value, str) else None


def next_check(state):
    """When the branch is read next. None when never, or when it is due now."""
    interval = CHECK_INTERVALS.get(check_setting())
    checked = stamp(state, "checked_at")
    if interval is None or checked is None:
        return None
    return max(filter(None, (checked + interval, stamp(state, "paused_until"))))


def is_due(state):
    if check_setting() == CHECK_OFF:
        return False
    at = next_check(state)
    return at is None or timezone.now() >= at


def record(state, head):
    """The state after one read. The caller saves it."""
    now = timezone.now().isoformat()
    state = dict(state, checked_at=now, reader=head.reader, error=head.reason,
                 paused_until=head.paused_until)
    if not head.ok:
        state["error_since"] = state.get("error_since") or now
        return state
    if state.get("sha") != head.sha:
        state["first_seen"] = now
    state.update(sha=head.sha, etag=head.etag, read_at=now, error_since=None,
                 unreadable_reported=False)
    return state


# ----------------------------------------------------------------------
# commits
# ----------------------------------------------------------------------

def same_commit(one, other):
    """A row keeps the commit id it was given, which may be abbreviated."""
    return bool(one and other) and (one.startswith(other) or other.startswith(one))


def rows_for(sha):
    """Every attempt for one commit, however its id was written."""
    shorter = [sha[:length] for length in range(7, len(sha) + 1)]
    return PlatformDeployment.objects.filter(
        Q(sha__in=shorter) | Q(sha__startswith=sha))


# ----------------------------------------------------------------------
# readers
# ----------------------------------------------------------------------

def _head(reader, sha=None, reason=None, etag=None, paused_until=None):
    return objict(
        ok=sha is not None, sha=sha, reader=reader, reason=reason, etag=etag,
        paused_until=paused_until)


def read_branch_head(state=None):
    """Read the deploy branch's head now. Never raises.

    Returns ``ok``, ``sha``, ``reader``, ``reason``, ``etag`` and
    ``paused_until``. ``reason`` says why a read is not ``ok``.
    """
    reader = reader_setting()
    try:
        if reader == READER_GIT:
            return _read_git()
        return _read_github_app(state or {})
    except Exception as err:
        logger.error(f"deploy branch head: {reader} failed (error={type(err).__name__})")
        return _head(reader, reason="reader_failed")


def _read_github_app(state):
    from django.apps import apps

    def failed(reason, **kwargs):
        return _head(READER_GITHUB_APP, reason=reason, **kwargs)

    repo = repository()
    if not repo or not apps.is_installed("mojo.apps.github"):
        return failed(NOT_CONFIGURED)
    from mojo.apps.github.models import GitHubInstall
    from mojo.apps.github.services import github_app

    installs = GitHubInstall.objects.filter(group__isnull=True).order_by("id")
    install = (installs.filter(account_name__iexact=repo.split("/")[0]).first()
               or installs.first())
    if install is None:
        return failed(NOT_CONFIGURED)
    try:
        token = github_app.get_install_token(install)
    except Exception:
        return failed("token_unavailable")

    ref = f"heads/{deploy.deploy_branch()}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    known, etag = state.get("sha"), state.get("etag")
    if known and etag:
        headers["If-None-Match"] = etag
    try:
        # No redirects: a repository that moved is not the configured one.
        response = requests.get(
            f"{github_app.GITHUB_API_BASE}/repos/{repo}/git/ref/{quote(ref)}",
            headers=headers, timeout=GITHUB_TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        return failed("unreachable")
    if response.status_code == 304 and "If-None-Match" in headers:
        return _head(READER_GITHUB_APP, sha=known, etag=etag)
    if response.status_code in (403, 429):
        paused = _pause(response.headers)
        if paused or response.status_code == 429:
            return failed("rate_limited", paused_until=paused)
    if response.status_code != 200:
        return failed(f"http_{response.status_code}")
    try:
        body = response.json()
        target = body["object"]
        sha = target["sha"]
        usable = (body["ref"] == f"refs/{ref}" and target["type"] == "commit"
                  and FULL_SHA.fullmatch(sha) and deploy.is_valid_sha(sha))
    except (ValueError, KeyError, TypeError):
        usable = False
    if not usable:
        return failed("invalid_response")
    return _head(READER_GITHUB_APP, sha=sha, etag=response.headers.get("ETag"))


def _pause(headers):
    """When GitHub says to ask again, as an ISO time, or None."""
    now = timezone.now()
    try:
        if headers.get("retry-after"):
            wait = float(headers["retry-after"])
        elif headers.get("x-ratelimit-remaining") == "0":
            wait = float(headers["x-ratelimit-reset"]) - now.timestamp()
        else:
            return None
        wait = min(max(wait, 0), MAX_PAUSE.total_seconds())
        return (now + timedelta(seconds=wait)).isoformat()
    except (KeyError, TypeError, ValueError):
        return None


def _read_git():
    """``git ls-remote`` against the checkout's own origin, with its own key."""
    from django.conf import settings as django_settings

    ref = f"refs/heads/{deploy.deploy_branch()}"
    environment = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    environment.setdefault("GIT_SSH_COMMAND", "ssh -oBatchMode=yes")
    try:
        done = subprocess.run(
            ["git", "ls-remote", "--exit-code", "origin", ref],
            cwd=django_settings.PROJECT_ROOT, env=environment,
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return _head(READER_GIT, reason="git_failed")
    if done.returncode != 0:
        return _head(READER_GIT, reason="git_failed")
    for line in done.stdout.splitlines():
        sha, _tab, name = line.partition("\t")
        if name == ref and FULL_SHA.fullmatch(sha) and deploy.is_valid_sha(sha):
            return _head(READER_GIT, sha=sha)
    return _head(READER_GIT, reason="invalid_response")


# ----------------------------------------------------------------------
# lag
# ----------------------------------------------------------------------

def _lag(state):
    """What the fleet should run, what it runs, and since when they differ.

    The branch head is what it should run, unless a newer attempt was recorded
    after the head was read: that attempt is then the newer fact. With the check
    off only recorded attempts are known.
    """
    newest = PlatformDeployment.objects.order_by("-created").first()
    serving = platform_deploy.last_converged_deployment()
    sha, origin = None, None
    read_at = stamp(state, "read_at")
    if check_setting() != CHECK_OFF and state.get("sha") and read_at and (
            newest is None or newest.created <= read_at
            or same_commit(newest.sha, state["sha"])):
        sha, origin = state["sha"], "branch"
    elif newest is not None:
        sha, origin = newest.sha, "recorded"
    since = None
    if sha and not same_commit(sha, serving.sha if serving else None):
        since = _behind_since(
            sha, serving, stamp(state, "first_seen") if origin == "branch" else None)
    behind = timezone.now() - since if since else timedelta(0)
    return objict(
        sha=sha, origin=origin, serving=serving, since=since, behind=behind,
        overdue=behind > lag_sla(),
        attempt=rows_for(sha).order_by("-created").first() if sha else None)


def _behind_since(sha, serving, first_seen):
    """When the fleet fell behind ``sha``.

    Its first attempt after the one that is serving, else when the head was first
    seen. After a rollback the older commit is serving: count from the rollback.
    """
    rows = rows_for(sha)
    if serving is not None:
        rows = rows.filter(created__gt=serving.created)
    first = rows.order_by("created").first()
    if first is not None:
        return first.created
    return max(filter(None, (first_seen, serving.created if serving else None)),
               default=None)


def lag_status():
    """How far the fleet is behind, for a person to read. Changes nothing."""
    state, unreadable = {}, None
    try:
        state = load_state()
    except (redis_lib.RedisError, OSError):
        unreadable = "coordination_unavailable"
    lag = _lag(state)
    check = check_setting()
    upcoming = next_check(state)
    head = None
    if check != CHECK_OFF:
        head = {
            "sha": state.get("sha"), "read_at": state.get("read_at"),
            "checked_at": state.get("checked_at"),
            "error": unreadable or state.get("error"),
            "error_since": state.get("error_since"),
        }
    return {
        "check": check, "reader": reader_setting(), "repository": repository(),
        "branch": deploy.deploy_branch(),
        "next_check": upcoming.isoformat() if upcoming else None,
        "sla_seconds": int(lag_sla().total_seconds()),
        "head": head,
        "desired": {"sha": lag.sha, "from": lag.origin} if lag.sha else None,
        "attempt": platform_deploy.describe(lag.attempt),
        "serving": platform_deploy.describe(lag.serving),
        "lag_seconds": int(lag.behind.total_seconds()),
        "overdue": lag.overdue,
        "nodes": _live_nodes(),
    }


def _live_nodes():
    """The commit each live server says it runs. ``sha`` is None when it is silent."""
    try:
        roster = platform_deploy.edge_roster()
        proofs = platform_deploy.collect_proofs(roster, timeout=NODE_TIMEOUT)
    except Exception:
        # No live runner, or the roster cannot be read.
        return []
    nodes = []
    for runner in roster:
        proof = proofs.get(runner) or {}
        nodes.append({
            "runner": runner, "sha": proof.get("platform_sha") or None,
            "deployment": proof.get("platform_deployment") or None,
        })
    return nodes


def report_lag():
    """File one incident per commit the fleet is late for, and one per outage of
    the branch check. Returns how many this call filed."""
    state = load_state()
    return int(_report_behind(state)) + int(_report_unreadable(state))


def _report_behind(state):
    lag = _lag(state)
    if not lag.overdue or same_commit(state.get("reported_sha"), lag.sha):
        return False
    if rows_for(lag.sha).filter(links__has_key=LAG_LINK).exists():
        return False
    latest = "none"
    if lag.attempt is not None:
        reason = platform_deploy.failure_reason(lag.attempt)
        latest = f"{lag.attempt.status}{f' ({reason})' if reason else ''}"
    serving = lag.serving.sha if lag.serving else "no converged deployment"
    event = _report(
        f"deploy {lag.sha}: not live {_minutes(lag.behind)} minutes after it was first "
        f"seen; serving: {serving}; latest attempt: {latest}. Check the servers with "
        f"`manage.py deploy_request --status`; if no deploy is running, retry it",
        title="Edge deploy is not advancing")
    if lag.attempt is None:
        save_state(dict(state, reported_sha=lag.sha))
        return True
    platform_deploy.add_link(lag.attempt.pk, "incident_events", event.pk)
    platform_deploy.add_link(lag.attempt.pk, LAG_LINK, event.pk)
    return True


def _report_unreadable(state):
    since = stamp(state, "error_since")
    if (check_setting() == CHECK_OFF or since is None
            or state.get("unreadable_reported")
            or timezone.now() - since <= lag_sla()):
        return False
    if not PlatformDeployment.objects.exists():
        # This project has never deployed through here: nothing can be lost.
        return False
    _report(
        f"the deploy branch {deploy.deploy_branch()} has not been readable for "
        f"{_minutes(timezone.now() - since)} minutes (reader={state.get('reader')} "
        f"reason={state.get('error')}). A push whose webhook is lost is not recovered "
        f"until it is; deploy it with `manage.py deploy_request --sha` or "
        f"POST /api/edge/deploy. Set EDGE_DEPLOY_HEAD_CHECK to 'off' if this project "
        f"does not need the check",
        title="Edge deploy branch cannot be read")
    save_state(dict(load_state(), unreadable_reported=True))
    return True


def _report(details, title):
    from mojo.apps.incident import reporter

    return reporter.report_event(details, title=title, category=LAG_CATEGORY, level=7)


def _minutes(delta):
    return int(delta.total_seconds() // 60)
