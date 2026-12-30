"""The deploy branch's head, read without GitHub's webhook.

The webhook is the fast path. When it never reaches Django there is no
deployment row, and nothing else knows the fleet is behind. This module asks
GitHub for the branch head on an interval, so ``deploy.reconcile_branch_head``
can request the commit.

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

import requests
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from objict import objict

from mojo.apps.edge import validators
from mojo.apps.edge.models import PlatformDeployment
from mojo.apps.edge.services import deploy
from mojo.helpers import logit
from mojo.helpers.redis import get_client
from mojo.helpers.settings import settings

logger = logit.get_logger("edge", "edge.log")

STATE_KEY = "edge:deploy:head"

CHECK_OFF = "off"
CHECK_INTERVALS = {"hourly": timedelta(hours=1), "daily": timedelta(days=1)}
DEFAULT_CHECK = "hourly"

READER_GITHUB_APP = "github_app"
READER_GIT = "git"
READERS = (READER_GITHUB_APP, READER_GIT)

NOT_CONFIGURED = "not_configured"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
GITHUB_TIMEOUT = (5, 10)
GIT_TIMEOUT = 20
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
    return _choice(
        "EDGE_DEPLOY_HEAD_CHECK", (*CHECK_INTERVALS, CHECK_OFF), DEFAULT_CHECK)


def reader_setting():
    return _choice("EDGE_DEPLOY_HEAD_SOURCE", READERS, READER_GITHUB_APP)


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
    state.update(sha=head.sha, etag=head.etag, read_at=now, error_since=None)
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
