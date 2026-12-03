import hashlib
import math
import secrets
import time
from functools import wraps
from mojo import errors as merrors
from mojo.helpers.redis import get_connection
from mojo.helpers.response import JsonResponse
from mojo.helpers.settings import settings
from mojo.helpers import logit
from mojo.helpers.request import is_signed_in_user
from mojo.apps import metrics

logger = logit.get_logger("error", "error.log")

__all__ = ["rate_limit", "strict_rate_limit", "endpoint_metrics", "clear_rate_limits",
           "check_account_attempt", "read_account_attempt", "check_api_throttle",
           "check_code_attempt", "clear_code_attempts", "unknown_account_id",
           "clear_account_limits", "account_bucket_numbers",
           "allow_code_send", "clear_code_sends"]


def _hash_key(value):
    """Hash an arbitrary string to a fixed 16-char hex identifier for use in Redis keys."""
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _retry_after_fixed(window_start, window):
    return max(1, window_start + window - int(time.time()))


def _retry_after_sliding(window):
    return max(1, window)


def _note_block(key, request, min_granularity, include_request_in_incident=True):
    # Metric + incident event are gated to fire once per key+IP per minute
    # (SET NX). A retry storm that keeps hitting a limit must not turn every
    # rejected request into a synchronous Event INSERT + rule evaluation —
    # that makes a failed request cost MORE than a served one, the classic
    # self-amplifying failure loop. The 429 itself is always returned.
    #
    # include_request_in_incident=False drops the request-derived metadata the
    # reporter stamps on every request-backed Event (http_path,
    # http_query_string, http_user_agent, ...) and hands it only the source IP
    # it already resolved. Endpoints whose URL carries a single-use credential
    # — the token confirmation landings — opt out so a throttled diagnostic
    # cannot persist the token it was throttling.
    ip = None
    try:
        r = get_connection()
        ip = getattr(request, "ip", None) or request.META.get("REMOTE_ADDR", "unknown")
        api_key = getattr(request, "api_key", None)
        engage_identity = f"apikey:{api_key.pk}" if api_key is not None else f"ip:{ip}"
        first_engage = r.set(f"rlb:{key}:{engage_identity}", 1, nx=True, ex=60)
    except Exception:
        first_engage = False
    if first_engage:
        from mojo.apps import incident
        try:
            metrics.record(f"rate_limit:{key}", category="rate_limits", min_granularity=min_granularity)
            event_kwargs = {}
            if api_key is not None:
                event_kwargs.update({
                    "model_name": "traffic:apikey",
                    "model_id": api_key.pk,
                    "identity": f"apikey:{api_key.pk}",
                })
            if include_request_in_incident:
                event_kwargs["request"] = request
            else:
                event_kwargs["request"] = None
                event_kwargs["source_ip"] = ip
            incident.report_event(
                f"Rate limit exceeded: {key}",
                category=f"rate_limit:{key}",
                scope="api",
                level=5,
                **event_kwargs,
            )
        except Exception:
            pass


def _block(key, request, retry_after, min_granularity, include_request_in_incident=True):
    _note_block(key, request, min_granularity, include_request_in_incident)
    resp = JsonResponse({"error": "Rate limit exceeded", "code": 429, "status": False}, status=429)
    resp["Retry-After"] = str(retry_after)
    return resp


def _incr_fixed(r, redis_key, window):
    """
    Fixed-window counter. Increments and returns the count.
    Sets TTL on first write only (window * 2 as safety margin).
    """
    count = r.incr(redis_key)
    if count == 1:
        r.expire(redis_key, window * 2)
    return count


def _attempt_member(now):
    # The timestamp alone is not unique: two tries in the same instant would
    # be one set member and count once.
    return f"{now}:{secrets.token_hex(4)}"


def _check_sliding(r, redis_key, window, limit, now=None):
    """
    Sliding-window counter using a Redis sorted set.
    Adds current timestamp, removes entries outside the window, returns current count.
    Returns (count, allowed).

    `now` is a test seam.
    """
    if now is None:
        now = time.time()
    cutoff = now - window
    p = r.pipeline(transaction=False)
    p.zremrangebyscore(redis_key, 0, cutoff)
    p.zadd(redis_key, {_attempt_member(now): now})
    p.zcard(redis_key)
    p.expire(redis_key, window * 2)
    results = p.execute()
    count = results[2]
    return count, count <= limit


def _log_invalid_apikey_limit(api_key, key, reason):
    """Log malformed per-key configuration at most once per key per hour."""
    try:
        r = get_connection()
        marker = f"rl:invalid:apikey:{api_key.pk}:{_hash_key(str(key))}"
        if r.set(marker, 1, nx=True, ex=3600):
            logger.error(
                f"invalid ApiKey limit for api_key={api_key.pk} key={key!r}: {reason}"
            )
    except Exception:
        pass


def _positive_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _get_apikey_limits(request, key, default_limit=None, default_window=60):
    """
    Resolve the effective limit and window for an api_key check.

    Looks up request.api_key.limits[key] for a per-key hard limit. Falls back
    to a positive developer/deployment default when no entry is present.

    Returns (api_key_pk, limit_or_none, window_or_none, explicit) or None when
    the request is not ApiKey-authenticated. Per-key windows are minutes and
    are converted to seconds. Malformed/non-positive explicit entries fail
    open rather than becoming an accidental denial-of-service control.
    """
    api_key = getattr(request, "api_key", None)
    if api_key is None:
        return None

    try:
        all_limits = getattr(api_key, "limits", None) or {}
        if not isinstance(all_limits, dict):
            _log_invalid_apikey_limit(api_key, key, "limits must be an object")
            return api_key.pk, None, None, True
        if key in all_limits:
            override = all_limits.get(key)
            if not isinstance(override, dict):
                _log_invalid_apikey_limit(api_key, key, "entry must be an object")
                return api_key.pk, None, None, True
            limit = _positive_int(override.get("limit"))
            if limit is None:
                _log_invalid_apikey_limit(api_key, key, "limit must be a positive integer")
                return api_key.pk, None, None, True
            if "window" in override:
                window_minutes = _positive_int(override.get("window"))
                if window_minutes is None:
                    _log_invalid_apikey_limit(api_key, key, "window must be positive minutes")
                    return api_key.pk, None, None, True
                window = window_minutes * 60
            else:
                window = _positive_int(default_window) or 60
            return api_key.pk, limit, window, True
    except Exception as err:
        _log_invalid_apikey_limit(api_key, key, str(err))
        return api_key.pk, None, None, True

    limit = _positive_int(default_limit)
    window = _positive_int(default_window)
    if limit is None or window is None:
        return api_key.pk, None, None, False
    return api_key.pk, limit, window, False


def _resolve_apikey_observation(ip_limit, ip_window, duid_limit, duid_window,
                                muid_limit, muid_window, apikey_observe_limit,
                                apikey_window):
    """Return the ApiKey shadow threshold/window for an ordinary endpoint."""
    explicit = _positive_int(apikey_observe_limit)
    if explicit is not None:
        return explicit, (_positive_int(apikey_window) or 60)
    candidates = []
    for limit, window in (
        (ip_limit, ip_window),
        (duid_limit, duid_window),
        (muid_limit, muid_window),
    ):
        parsed_limit = _positive_int(limit)
        parsed_window = _positive_int(window)
        if parsed_limit is not None and parsed_window is not None:
            candidates.append((parsed_limit, parsed_window))
    return min(candidates, key=lambda item: item[0]) if candidates else (None, None)


def _report_apikey_threshold(request, redis, api_key_pk, source, count, threshold,
                             window, event_window=None, event_budget=None,
                             report=None):
    """Best-effort, bounded evidence for an allowed ApiKey threshold crossing."""
    category = "traffic:apikey_threshold"
    identity = f"apikey:{api_key_pk}"
    try:
        api_key = getattr(request, "api_key", None)
        group = getattr(api_key, "group", None)
        account = f"group-{group.pk}" if group is not None else "global"
        metrics.record(
            f"apikey_threshold:{source}:apikey:{api_key_pk}",
            category="traffic_apikey_threshold",
            account=account,
            min_granularity="hours",
        )
    except Exception:
        pass

    try:
        if event_window is None:
            event_window = settings.get(
                "API_THROTTLE_APIKEY_EVENT_WINDOW", 3600, kind="int")
        if event_budget is None:
            event_budget = settings.get(
                "API_THROTTLE_APIKEY_EVENT_BUDGET", 100, kind="int")
        event_window = _positive_int(event_window) or 3600
        event_budget = _positive_int(event_budget) or 100
        if report is None:
            from mojo.apps import incident
            report = incident.report_event_suppressed
        report(
            (
                f"ApiKey observation threshold crossed: {identity} made "
                f"{count} requests against {source} (threshold {threshold}/{window}s); "
                "traffic was allowed"
            ),
            key=f"{api_key_pk}:{source}",
            title=f"ApiKey traffic threshold: {source}",
            category=category,
            scope="api",
            level=5,
            request=request,
            window=event_window,
            budget=event_budget,
            fail_open=False,
            connection=redis,
            model_name="traffic:apikey",
            model_id=api_key_pk,
            identity=identity,
            source=source,
            count=count,
            threshold=threshold,
            threshold_window=window,
        )
    except Exception:
        pass


def _get_dimension(request, dimension):
    """Resolve the tracking value for a given dimension from the request."""
    if dimension == "ip":
        return getattr(request, "ip", None) or request.META.get("REMOTE_ADDR")
    if dimension == "duid":
        return request.DATA.get("duid")
    if dimension == "muid":
        return getattr(request, "muid", None) or None
    if dimension == "api_key":
        api_key = getattr(request, "api_key", None)
        if api_key:
            return str(api_key.pk)
    if dimension == "user":
        # A key-backed session buckets on the KEY, not on the member it acts
        # as (ApiKey.override_user) — otherwise several keys linked to the same
        # member would share one budget, and a key's traffic would eat the
        # human's. The "api_key" dimension above is per-key by pk; this keeps
        # the "user" dimension consistent with it rather than merging the two.
        api_key = getattr(request, "api_key", None)
        if api_key is not None:
            return f"apikey-{api_key.pk}"
        user = getattr(request, "user", None)
        if user and getattr(user, "is_authenticated", False):
            return str(user.id)
    if dimension == "group":
        group = request.group
        if group is None:
            # Same reasoning: fall back to the key's OWN group before the
            # acting member's default org, which may be a different tenant.
            api_key = getattr(request, "api_key", None)
            if api_key is not None:
                group = getattr(api_key, "group", None)
            elif request.user:
                group = request.user.org
        return str(group.id) if group else None
    return None


def rate_limit(key, ip_limit, duid_limit=None, muid_limit=None, apikey_limit=None,
               ip_window=60, duid_window=60, muid_window=60, apikey_window=60,
               min_granularity="hours", apikey_observe_limit=None,
               include_request_in_incident=True):
    """
    Fixed-window rate limiting decorator.

    Suitable for general API throughput limits where a small burst across a
    window boundary is acceptable. For security-sensitive endpoints (login,
    password reset, MFA) use strict_rate_limit instead.

    Ordinary ApiKey traffic skips the consumer IP/duid/muid gates. Positive
    per-key limits and apikey_limit remain hard; otherwise the consumer
    threshold is shadow-counted per ApiKey and crossing it records bounded
    evidence without blocking. Use strict_rate_limit for security boundaries.

    Usage:
        @md.POST("feed")
        @md.rate_limit("feed", ip_limit=60)

        @md.POST("assess")
        @md.rate_limit("assess", ip_limit=20, apikey_limit=100, apikey_window=3600)

    Args:
        key:             Rate limit bucket name (e.g. "assess", "feed")
        ip_limit:        Max requests per ip_window seconds per IP
        duid_limit:      Max requests per duid_window seconds per device UUID (optional)
        apikey_limit:    Hard max requests per apikey_window per ApiKey (optional)
        apikey_observe_limit: Non-blocking ApiKey threshold; defaults to the
                          lowest positive consumer limit (optional)
        ip_window:       Window in seconds for IP counter (default 60)
        duid_window:     Window in seconds for duid counter (default 60)
        apikey_window:   Default window in seconds for API key counter (default 60)
        min_granularity: Granularity passed to metrics.record() (default "hours")
        include_request_in_incident: Whether the throttle Event carries the
                          request-derived metadata (path, query string, user
                          agent). False keeps only fixed text, the category and
                          the source IP — for endpoints whose URL carries a
                          single-use credential (default True)
    """
    def decorator(func):
        @wraps(func)
        def wrapper(request, *args, **kwargs):
            try:
                r = get_connection()
                now = int(time.time())

                api_key = getattr(request, "api_key", None)
                if api_key is not None:
                    resolved = _get_apikey_limits(
                        request, key, apikey_limit, apikey_window)
                    api_key_pk, ak_limit, ak_window, _ = resolved
                    if ak_limit is not None:
                        ak_window_start = now // ak_window * ak_window
                        ak_key = f"rl:{key}:apikey:{api_key_pk}:{ak_window_start}"
                        if _incr_fixed(r, ak_key, ak_window) > ak_limit:
                            return _block(key, request, _retry_after_fixed(ak_window_start, ak_window), min_granularity, include_request_in_incident)
                    else:
                        observe_limit, observe_window = _resolve_apikey_observation(
                            ip_limit, ip_window, duid_limit, duid_window,
                            muid_limit, muid_window, apikey_observe_limit,
                            apikey_window,
                        )
                        if observe_limit is not None:
                            observe_start = now // observe_window * observe_window
                            observe_key = (
                                f"rl:{key}:observe:apikey:{api_key_pk}:{observe_start}")
                            count = _incr_fixed(r, observe_key, observe_window)
                            if count == observe_limit + 1:
                                _report_apikey_threshold(
                                    request, r, api_key_pk, f"endpoint:{key}",
                                    count, observe_limit, observe_window)
                else:
                    # --- IP check ---
                    ip = getattr(request, "ip", None) or request.META.get("REMOTE_ADDR", "unknown")
                    ip_window_start = now // ip_window * ip_window
                    ip_key = f"rl:{key}:ip:{ip}:{ip_window_start}"
                    if _incr_fixed(r, ip_key, ip_window) > ip_limit:
                        return _block(key, request, _retry_after_fixed(ip_window_start, ip_window), min_granularity, include_request_in_incident)

                    # --- duid check (optional) ---
                    if duid_limit is not None:
                        duid = request.DATA.get("duid")
                        if duid:
                            duid_window_start = now // duid_window * duid_window
                            duid_key = f"rl:{key}:duid:{duid}:{duid_window_start}"
                            if _incr_fixed(r, duid_key, duid_window) > duid_limit:
                                return _block(key, request, _retry_after_fixed(duid_window_start, duid_window), min_granularity, include_request_in_incident)

                    # --- muid check (optional) — server-set cookie, bypass-resistant ---
                    if muid_limit is not None:
                        muid = getattr(request, "muid", None)
                        if muid:
                            muid_window_start = now // muid_window * muid_window
                            muid_key = f"rl:{key}:muid:{muid}:{muid_window_start}"
                            if _incr_fixed(r, muid_key, muid_window) > muid_limit:
                                return _block(key, request, _retry_after_fixed(muid_window_start, muid_window), min_granularity, include_request_in_incident)

            except Exception as err:
                logger.error(f"rate_limit: Redis error for key '{key}': {err}")

            return func(request, *args, **kwargs)
        return wrapper
    return decorator


def strict_rate_limit(key, ip_limit, duid_limit=None, muid_limit=None, apikey_limit=None,
                      ip_window=60, duid_window=60, muid_window=60, apikey_window=60,
                      min_granularity="hours", include_request_in_incident=True):
    """
    Sliding-window rate limiting decorator.

    Counts hits within a true rolling window so bursts straddling window
    boundaries are correctly caught. Use this for security-sensitive endpoints:
    login, password reset, MFA, registration.

    ApiKey callers do not bypass this decorator's IP/duid/muid gates. Positive
    hard limits resolve from request.api_key.limits[key] when present, falling
    back to apikey_limit / apikey_window, and are keyed by the ApiKey pk.
    Per-key window overrides are in minutes.

    Uses a Redis sorted set per key (slightly more memory than fixed-window
    but the only correct approach for tight limits).

    Usage:
        @md.POST("login")
        @md.strict_rate_limit("login", ip_limit=10, duid_limit=5, duid_window=300)

        @md.POST("password/reset")
        @md.strict_rate_limit("password_reset", ip_limit=5, ip_window=300)

    Args:
        key:             Rate limit bucket name (e.g. "login", "password_reset")
        ip_limit:        Max requests per ip_window seconds per IP
        duid_limit:      Max requests per duid_window seconds per device UUID (optional)
        apikey_limit:    Hard max requests per apikey_window per ApiKey (optional)
        ip_window:       Window in seconds for IP sliding window (default 60)
        duid_window:     Window in seconds for duid sliding window (default 60)
        apikey_window:   Default window in seconds for API key sliding window (default 60)
        min_granularity: Granularity passed to metrics.record() (default "hours")
        include_request_in_incident: Whether the throttle Event carries the
                          request-derived metadata (path, query string, user
                          agent). False keeps only fixed text, the category and
                          the source IP — for endpoints whose URL carries a
                          single-use credential (default True)
    """
    def decorator(func):
        @wraps(func)
        def wrapper(request, *args, **kwargs):
            try:
                r = get_connection()

                # --- IP check ---
                ip = getattr(request, "ip", None) or request.META.get("REMOTE_ADDR", "unknown")
                ip_key = f"srl:{key}:ip:{ip}"
                _, allowed = _check_sliding(r, ip_key, ip_window, ip_limit)
                if not allowed:
                    return _block(key, request, _retry_after_sliding(ip_window), min_granularity, include_request_in_incident)

                # --- duid check (optional) ---
                if duid_limit is not None:
                    duid = request.DATA.get("duid")
                    if duid:
                        duid_key = f"srl:{key}:duid:{duid}"
                        _, allowed = _check_sliding(r, duid_key, duid_window, duid_limit)
                        if not allowed:
                            return _block(key, request, _retry_after_sliding(duid_window), min_granularity, include_request_in_incident)

                # --- muid check (optional) — server-set cookie, bypass-resistant ---
                if muid_limit is not None:
                    muid = getattr(request, "muid", None)
                    if muid:
                        muid_key = f"srl:{key}:muid:{muid}"
                        _, allowed = _check_sliding(r, muid_key, muid_window, muid_limit)
                        if not allowed:
                            return _block(key, request, _retry_after_sliding(muid_window), min_granularity, include_request_in_incident)

                # --- api_key check (optional developer or explicit per-key hard limit) ---
                resolved = _get_apikey_limits(request, key, apikey_limit, apikey_window)
                if resolved:
                    api_key_pk, ak_limit, ak_window, _ = resolved
                    if ak_limit is not None:
                        ak_key = f"srl:{key}:apikey:{api_key_pk}"
                        _, allowed = _check_sliding(r, ak_key, ak_window, ak_limit)
                        if not allowed:
                            return _block(key, request, _retry_after_sliding(ak_window), min_granularity, include_request_in_incident)

            except Exception as err:
                logger.error(f"strict_rate_limit: Redis error for key '{key}': {err}")

            return func(request, *args, **kwargs)
        return wrapper
    return decorator


def check_account_attempt(key, account_id, limit, window, request=None,
                          min_granularity="hours"):
    """
    Per-account sliding-window check for failed-attempt counters.

    Used by views that have already resolved a user (or other account-scoped
    identity) and want to throttle attempts against that specific account
    independent of IP/duid/muid. Mirrors the response shape of
    strict_rate_limit so 429s look identical to the decorator's.

    Fail-open on Redis errors — same contract as strict_rate_limit. A Redis
    outage must never lock everyone out of authentication.

    Args:
        key:         Rate limit bucket name (e.g. "login")
        account_id:  Resolved user/account identifier (e.g. user.pk)
        limit:       Max attempts per window
        window:      Sliding window in seconds
        request:     Request object — used for the 429 response and incident
                     reporting. Optional; if None, the helper still tracks
                     the count but cannot produce a block response.
        min_granularity: Granularity passed to metrics on block.

    Returns:
        (count, response) — count is current attempts in window;
        response is a 429 JsonResponse if blocked, else None.
    """
    try:
        r = get_connection()
        redis_key = f"srl:{key}:account:{account_id}"
        count, allowed = _check_sliding(r, redis_key, window, limit)
        if not allowed and request is not None:
            return count, _block(key, request, _retry_after_sliding(window), min_granularity)
        return count, None
    except Exception as err:
        logger.error(f"check_account_attempt: Redis error for key '{key}' account '{account_id}': {err}")
        return 0, None


def read_account_attempt(key, account_id, limit=None, window=None):
    """Read the current per-account sliding-window attempt count from Redis.

    Pure read — does not increment, does not clean up old entries. Used by
    support tooling that wants to know whether a user is currently throttled
    without affecting their counter.

    Args:
        key:        Rate limit bucket name (e.g. "login")
        account_id: Resolved user/account identifier
        limit:      Caller-known limit (used to compute retry_after when over)
        window:     Caller-known window in seconds (required for any meaningful read)

    Returns:
        dict with keys: count, limit, window, retry_after_seconds.
        retry_after_seconds is 0 when the caller is under the limit or when
        window is None. Fail-open on Redis errors — returns count=0.
    """
    result = {
        "count": 0,
        "limit": limit,
        "window": window,
        "retry_after_seconds": 0,
    }
    if window is None:
        return result
    try:
        r = get_connection()
        if not r:
            return result
        redis_key = f"srl:{key}:account:{account_id}"
        now = time.time()
        cutoff = now - window
        count = r.zcount(redis_key, cutoff, "+inf")
        result["count"] = count
        if limit is not None and count >= limit:
            oldest = r.zrangebyscore(redis_key, cutoff, "+inf", start=0, num=1, withscores=True)
            if oldest:
                _, oldest_score = oldest[0]
                retry_after = int(oldest_score + window - now) + 1
                result["retry_after_seconds"] = max(1, retry_after)
            else:
                result["retry_after_seconds"] = max(1, int(window))
    except Exception as err:
        logger.error(f"read_account_attempt: Redis error for key '{key}' account '{account_id}': {err}")
    return result


# ---------------------------------------------------------------------------
# Per-account limit on one-time code checks (maestro #6226)
#
# A six-digit code is one in a million per guess, and the per-IP limits on the
# verify endpoints do nothing against a guesser who rotates addresses. Every
# code check therefore counts tries against the ACCOUNT the code belongs to.
#
# Unlike the password counter above, a refused try is not counted: retrying
# while locked must not extend the wait, and the wait reported is the real
# one. The refuse-or-count step is one Lua script so that two tries arriving
# together are both counted before either compare — no sixth compare happens
# in a window. One key per script call keeps it valid on a Redis cluster.
# ---------------------------------------------------------------------------

# Kinds of code, each its own bucket `code:<kind>`. `totp_manage` (the
# signed-in set-up checks) is separate from the two sign-in checks so set-up
# typos can't lock sign-in, and `totp_login` is separate from the password
# `login` bucket so wrong authenticator codes can't lock password sign-in.
CODE_KINDS = ("sms", "reset", "phone_verify", "email_verify", "email_change",
              "phone_register", "oauth_email", "totp", "totp_login", "totp_manage")

# Three authenticator codes are valid at any moment and the secret never
# expires, so the two authenticator sign-in checks also share a daily cap.
TOTP_DAILY_KINDS = ("totp", "totp_login")
TOTP_DAILY_BUCKET = "code:totp_daily"
TOTP_DAILY_WINDOW = 86400

# Kinds of code a caller who is not signed in can ask to be sent. Each has a
# send counter `code_send:<kind>` beside its try counter.
CODE_SEND_KINDS = ("sms", "reset", "phone_register", "oauth_email")

# A signed-in caller asked for the account's current password (the password
# change, the email-change and phone-change requests). Its own bucket, so
# these tries can't lock password sign-in, with the sign-in numbers.
PASSWORD_CHECK_BUCKET = "password_check"

# Kinds of code sent before any account exists, keyed on what the code was
# sent to: the phone sign-up code (a phone number) and the held OAuth sign-up
# code (an email address, #12255).
PRE_ACCOUNT_KINDS = ("phone_register", "oauth_email")

# Every counter keyed on a user account: what an admin release clears and the
# throttle read reports. The pre-account counters are not here — they are keyed
# on a phone number or an email, no account exists yet, and they end on their own.
ACCOUNT_BUCKETS = (("login", PASSWORD_CHECK_BUCKET)
                   + tuple(f"code:{kind}" for kind in CODE_KINDS if kind not in PRE_ACCOUNT_KINDS)
                   + (TOTP_DAILY_BUCKET,)
                   + tuple(f"code_send:{kind}" for kind in CODE_SEND_KINDS
                           if kind not in PRE_ACCOUNT_KINDS))

# The setting holding each code's lifetime, for reporting a counter's window.
# The check itself is handed the lifetime by its caller.
_CODE_TTL_SETTINGS = {
    "sms": "SMS_OTP_TTL",
    "reset": "PASSWORD_RESET_CODE_TTL",
    "phone_verify": "PHONE_VERIFY_CODE_TTL",
    "email_verify": "EMAIL_VERIFY_CODE_TTL",
    "email_change": "EMAIL_CHANGE_CODE_TTL",
}

# KEYS[1] the sorted set. ARGV: now, member, limit, window, count ("1"/"0").
# Returns {admitted, wait}. admitted is 1 when the bucket has room (and, when
# count is "1", the try has been added), 0 when it is full. The verdict is its
# own value and never inferred from the wait: a wait that rounds to zero is
# still a refusal. wait is the seconds until the try that has to age out does,
# as a string (a Lua number would be truncated to an integer on the way out).
_TAKE_ATTEMPT_LUA = """
local now = tonumber(ARGV[1])
local limit = tonumber(ARGV[3])
local window = tonumber(ARGV[4])
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, now - window)
if redis.call('ZCARD', KEYS[1]) >= limit then
    local ages_out = redis.call('ZRANGE', KEYS[1], -limit, -limit, 'WITHSCORES')
    return {0, tostring(tonumber(ages_out[2]) + window - now)}
end
if ARGV[5] == "1" then
    redis.call('ZADD', KEYS[1], now, ARGV[2])
    redis.call('EXPIRE', KEYS[1], window * 2)
end
return {1, "0"}
"""


def _account_key(key, account_id):
    return f"srl:{key}:account:{account_id}"


def _take_attempt(r, key, account_id, limit, window, now, member, count=True):
    """Refuse or admit one try against one bucket.

    Returns (admitted, wait). admitted is True when the bucket has room; the
    try is then counted unless count is False (a look without counting).
    When the bucket is full, wait is the whole seconds until it has room
    again, never less than one.
    """
    admitted, wait = r.eval(_TAKE_ATTEMPT_LUA, 1, _account_key(key, account_id),
                            repr(float(now)), member, int(limit), int(window),
                            "1" if count else "0")
    if int(admitted) == 1:
        return True, 0
    if isinstance(wait, bytes):
        wait = wait.decode()
    # Rounded before the ceiling only so float noise can't turn 600.0000001
    # into 601. The verdict above does not depend on it.
    return False, max(1, math.ceil(round(float(wait), 3)))


def check_code_attempt(kind, account_id, request=None, ttl=None, *, limit=None,
                       window=None, daily_limit=None, now=None, also=()):
    """
    Count one try at a one-time code against the account it belongs to.

    Call it BEFORE the compare. When the account already has its tries in the
    window the try is refused, not counted, and RateLimitException is raised;
    the REST dispatcher answers the standard 429 with `Retry-After` and a
    `retry_after` field. Otherwise the try is counted and the call returns.
    Call clear_code_attempts() as soon as a code matches.

    Fail-open on Redis errors, like check_account_attempt: a Redis outage must
    never lock everyone out, and the codes still expire.

    Args:
        kind:        One of CODE_KINDS.
        account_id:  The account the code belongs to (user.pk), or for a code
                     with no account yet, what it was sent to.
        request:     Request, for the once-a-minute metric and incident on a
                     refusal. Optional.
        ttl:         That code's lifetime in seconds. The window is never
                     shorter, or a long-lived code would get more than `limit`
                     guesses.
        also:        More ids the same try is counted against, with the same
                     limit and window. The try is refused if any of them is
                     full, and is then counted against none.
        limit, window, daily_limit, now: test seams. The limit and window come
                     from CODE_ATTEMPT_LIMIT (5) and CODE_ATTEMPT_WINDOW
                     (900 s), the daily cap from TOTP_ATTEMPT_DAILY_LIMIT (20).
    """
    if limit is None:
        limit = settings.get("CODE_ATTEMPT_LIMIT", 5, kind="int")
    if window is None:
        window = settings.get("CODE_ATTEMPT_WINDOW", 900, kind="int")
    key = f"code:{kind}"
    code_limit = max(1, int(limit))
    code_window = max(1, int(window), int(ttl or 0))
    buckets = [(key, account_id, code_limit, code_window)]
    for other in also:
        if other != account_id:
            buckets.append((key, other, code_limit, code_window))
    if kind in TOTP_DAILY_KINDS:
        if daily_limit is None:
            daily_limit = settings.get("TOTP_ATTEMPT_DAILY_LIMIT", 20, kind="int")
        buckets.append((TOTP_DAILY_BUCKET, account_id, max(1, int(daily_limit)), TOTP_DAILY_WINDOW))
    if now is None:
        now = time.time()
    member = _attempt_member(now)
    wait = 0
    try:
        r = get_connection()
        counted = []
        for bucket, bucket_id, bucket_limit, bucket_window in buckets:
            # Once one bucket has refused, the rest are only looked at: the
            # wait reported must be the longest any full bucket needs, or the
            # caller is told to come back while still locked out.
            admitted, bucket_wait = _take_attempt(
                r, bucket, bucket_id, bucket_limit, bucket_window, now, member,
                count=(wait == 0))
            if not admitted:
                wait = max(wait, bucket_wait)
            elif wait == 0:
                counted.append((bucket, bucket_id))
        if wait:
            # Refused: the try must not stay counted in a bucket that took it
            # before the refusal.
            for earlier, earlier_id in counted:
                r.zrem(_account_key(earlier, earlier_id), member)
    except Exception as err:
        logger.error(f"check_code_attempt: Redis error for key '{key}' account '{account_id}': {err}")
        return
    if wait:
        if request is not None:
            _note_block(key, request, "hours")
        raise merrors.RateLimitException(wait)


def allow_code_send(kind, account_id, request=None, ttl=None, *, limit=None,
                    window=None, now=None):
    """
    Decide whether a one-time code may be sent now, and count the send.

    False means send nothing and answer exactly as if it had been sent — the
    endpoints that call this answer the same for every caller. It is False:
      - while the account's code entry is locked: a code sent then could
        expire before the lock ends;
      - when the account (or, for sign-up, the phone number or email) has
        already been sent CODE_SEND_LIMIT (5) codes in CODE_SEND_WINDOW (900 s).
    A refused send is not counted.

    Fail-open on Redis errors, like the try counter.

    Args:
        kind:        One of CODE_SEND_KINDS.
        account_id:  The account, or for sign-up the phone number (or, for a
                     held OAuth sign-up, the email).
        request:     Request, for the once-a-minute metric and incident when
                     the cap refuses a send. Optional.
        ttl:         The code's lifetime, as handed to check_code_attempt, so
                     the lock is judged over the same window.
        limit, window, now: test seams.
    """
    if limit is None:
        limit = settings.get("CODE_SEND_LIMIT", 5, kind="int")
    if window is None:
        window = settings.get("CODE_SEND_WINDOW", 900, kind="int")
    if now is None:
        now = time.time()
    key = f"code_send:{kind}"
    try:
        r = get_connection()
        try_limit = max(1, settings.get("CODE_ATTEMPT_LIMIT", 5, kind="int"))
        try_window = max(1, settings.get("CODE_ATTEMPT_WINDOW", 900, kind="int"), int(ttl or 0))
        tries = r.zcount(_account_key(f"code:{kind}", account_id), now - try_window, "+inf")
        if tries >= try_limit:
            return False
        admitted, _ = _take_attempt(r, key, account_id, max(1, int(limit)), max(1, int(window)),
                                    now, _attempt_member(now))
    except Exception as err:
        logger.error(f"allow_code_send: Redis error for key '{key}' account '{account_id}': {err}")
        return True
    if not admitted:
        if request is not None:
            _note_block(key, request, "hours")
        return False
    return True


def check_password_attempt(account_id, request=None, *, limit=None, window=None, now=None):
    """
    Count one try at an account's current password by a signed-in caller.

    Call it BEFORE the compare, keyed on the account whose password is being
    checked. It behaves like check_code_attempt: at the limit the try is
    refused, not counted, and RateLimitException is raised with the real wait;
    otherwise the try is counted and the call returns. Call
    clear_password_attempts() as soon as the password matches.

    The numbers are those of password sign-in, LOGIN_USERNAME_LIMIT (10) per
    LOGIN_USERNAME_WINDOW (900 s), in a bucket of its own.

    Fail-open on Redis errors, like every other limit here.

    Args:
        account_id:  The account whose password is checked (user.pk).
        request:     Request, for the once-a-minute metric and incident on a
                     refusal. Optional: the model setter may have none.
        limit, window, now: test seams.
    """
    if limit is None:
        limit = settings.get("LOGIN_USERNAME_LIMIT", 10, kind="int")
    if window is None:
        window = settings.get("LOGIN_USERNAME_WINDOW", 900, kind="int")
    if now is None:
        now = time.time()
    try:
        admitted, wait = _take_attempt(
            get_connection(), PASSWORD_CHECK_BUCKET, account_id,
            max(1, int(limit)), max(1, int(window)), now, _attempt_member(now))
    except Exception as err:
        logger.error(f"check_password_attempt: Redis error for account '{account_id}': {err}")
        return
    if not admitted:
        if request is not None:
            _note_block(PASSWORD_CHECK_BUCKET, request, "hours")
        raise merrors.RateLimitException(wait)


def clear_password_attempts(account_id):
    """Clear an account's current-password counter. Call it as soon as the
    password matches, before anything else can fail."""
    try:
        get_connection().delete(_account_key(PASSWORD_CHECK_BUCKET, account_id))
    except Exception as err:
        logger.error(f"clear_password_attempts: Redis error for account '{account_id}': {err}")


def clear_code_sends(kind, account_id):
    """Clear an account's (or phone number's) send counter for one kind of code."""
    try:
        get_connection().delete(_account_key(f"code_send:{kind}", account_id))
    except Exception as err:
        logger.error(f"clear_code_sends: Redis error for kind '{kind}' account '{account_id}': {err}")


def account_bucket_numbers(key):
    """(limit, window) for one of ACCOUNT_BUCKETS, or None for any other key."""
    if key not in ACCOUNT_BUCKETS:
        return None
    if key == "login":
        return (settings.get("LOGIN_USERNAME_LIMIT", 10, kind="int"),
                settings.get("LOGIN_USERNAME_WINDOW", 900, kind="int"))
    if key == PASSWORD_CHECK_BUCKET:
        return (max(1, settings.get("LOGIN_USERNAME_LIMIT", 10, kind="int")),
                max(1, settings.get("LOGIN_USERNAME_WINDOW", 900, kind="int")))
    if key == TOTP_DAILY_BUCKET:
        return (max(1, settings.get("TOTP_ATTEMPT_DAILY_LIMIT", 20, kind="int")),
                TOTP_DAILY_WINDOW)
    if key.startswith("code_send:"):
        return (max(1, settings.get("CODE_SEND_LIMIT", 5, kind="int")),
                max(1, settings.get("CODE_SEND_WINDOW", 900, kind="int")))
    limit = max(1, settings.get("CODE_ATTEMPT_LIMIT", 5, kind="int"))
    window = max(1, settings.get("CODE_ATTEMPT_WINDOW", 900, kind="int"))
    ttl_setting = _CODE_TTL_SETTINGS.get(key.split(":", 1)[1])
    if ttl_setting:
        window = max(window, settings.get(ttl_setting, 600, kind="int"))
    return limit, window


def clear_account_limits(account_id):
    """Clear every per-account counter for one user: the password counter, each
    code counter and the daily authenticator cap. Returns how many were set.

    This is the admin release. It takes no bucket name on purpose: support
    tooling sends the one it knows ("login"), and a user locked out of code
    entry must be released by the same button."""
    r = get_connection()
    if not r:
        return 0
    deleted = 0
    for key in ACCOUNT_BUCKETS:
        deleted += int(r.delete(_account_key(key, account_id)))
    return deleted


def unknown_account_id(identifier):
    """Counter id for an identifier as typed, whether or not it names an account.

    On an endpoint that answers the same for an unknown account and a wrong
    code, every try is counted against what was typed — for a real account
    too, beside its own counter. The 429 at the limit, and the counters a try
    leaves behind, then can't be used to tell which identifiers exist. The
    identifier is hashed: it is whatever the caller typed.
    """
    return f"unknown:{_hash_key(str(identifier).lower().strip())}"


def clear_code_attempts(kind, account_id):
    """Clear an account's counter for one kind of code. Call it as soon as a
    code matches, before anything else can fail: a right code followed by, say,
    a weak new password is not a guess."""
    try:
        r = get_connection()
        keys = [_account_key(f"code:{kind}", account_id)]
        if kind in TOTP_DAILY_KINDS:
            keys.append(_account_key(TOTP_DAILY_BUCKET, account_id))
        for key in keys:
            r.delete(key)
    except Exception as err:
        logger.error(f"clear_code_attempts: Redis error for kind '{kind}' account '{account_id}': {err}")


# ---------------------------------------------------------------------------
# Global per-identity API throttle (DM-042)
#
# Called by the URL dispatcher for EVERY @md.URL route, before group
# resolution and the view. Keyed by authenticated identity only (user pk or
# api key pk) — never by IP: anonymous traffic is covered by the per-endpoint
# decorators above, and IP-keyed global limits punish CGNAT bystanders.
#
# Hot-path cost: one pipelined Redis round-trip. Every request increments the
# traffic-accounting buckets so a burst that stops before the next identity
# window is still visible to the concentration detector. Every request except
# one on an API_THROTTLE_EXEMPT_PREFIXES path also increments the identity's
# enforcement counter (#6601): an exempt request is neither refused nor
# counted against the identity, so the application must bound it some other
# way. Fail-open on any Redis error.
# ---------------------------------------------------------------------------

TRAFFIC_BUCKET_SECONDS = 300   # accounting bucket the concentration detector reads
TRAFFIC_KEY_TTL = 3600         # keep accounting keys around long enough to inspect
TRAFFIC_IP_MEMBER_LIMIT = 1000  # informational attribution must have bounded cardinality

_throttle_config_cache = None
_throttle_config_ts = 0.0


def _build_throttle_config(get_setting):
    """Build config through an injectable setting reader for isolated tests."""
    return {
        "enabled": get_setting("API_THROTTLE_ENABLED", True, kind="bool"),
        "user_limit": get_setting("API_THROTTLE_USER", 240, kind="int"),
        # ApiKeys are unlimited by default. A positive deployment value keeps
        # the legacy global hard ceiling; positive per-key `limits["api"]`
        # values remain hard regardless of this default.
        "apikey_limit": get_setting("API_THROTTLE_APIKEY", 0, kind="int"),
        "apikey_observe_limit": get_setting(
            "API_THROTTLE_APIKEY_OBSERVE", 600, kind="int"),
        "window": get_setting("API_THROTTLE_WINDOW", 60, kind="int"),
        "exempt_prefixes": get_setting(
            "API_THROTTLE_EXEMPT_PREFIXES", [], kind="list") or [],
        "report_floor": get_setting(
            "API_THROTTLE_REPORT_FLOOR", 60, kind="int"),
        "config_ttl": get_setting(
            "API_THROTTLE_CONFIG_TTL", 30, kind="int"),
    }


def _get_throttle_config():
    """Resolve throttle config, cached in-process for API_THROTTLE_CONFIG_TTL
    seconds. settings.get consults the DB Setting plane (Redis-backed) — fine
    once per TTL, never per request."""
    global _throttle_config_cache, _throttle_config_ts
    now = time.monotonic()
    cached = _throttle_config_cache
    if cached is not None and (now - _throttle_config_ts) < cached["config_ttl"]:
        return cached
    cfg = _build_throttle_config(settings.get)
    _throttle_config_cache = cfg
    _throttle_config_ts = now
    return cfg


def _matches_prefix_rule(request, prefix):
    """Same "METHOD:/path" | "/path" rule shape as the LOGIT_*_PREFIX settings."""
    method = None
    path_prefix = prefix
    if ":" in prefix:
        parts = prefix.split(":", 1)
        if len(parts) == 2 and parts[0].upper() in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"):
            method, path_prefix = parts[0].upper(), parts[1]
    if not request.path.startswith(path_prefix):
        return False
    if method and request.method != method:
        return False
    return True


def _resolve_throttle_identity(request):
    """Return ("apikey"|"user", pk) for an authenticated identity, else (None, None).

    is_signed_in_user is the framework's canonical "real request User" test;
    ANONYMOUS_USER and bare ApiKey identities fail it.
    """
    api_key = getattr(request, "api_key", None)
    if api_key is not None:
        return "apikey", api_key.pk
    user = getattr(request, "user", None)
    if is_signed_in_user(user):
        return "user", user.pk
    return None, None


def _test_mode_throttle_config(request, cfg):
    """Per-request override via X-Mojo-Test-Api-Throttle (JSON dict), gated by
    the standard test-mode gate. Lets throttle tests run in parallel without
    server reloads or poisoning global config."""
    header = request.headers.get("X-Mojo-Test-Api-Throttle")
    if not header:
        return cfg
    from mojo.helpers import test_mode
    if not test_mode.is_test_request(request):
        return cfg
    import json as _json
    try:
        overrides = _json.loads(header)
    except Exception:
        return cfg
    if not isinstance(overrides, dict):
        return cfg
    merged = dict(cfg)
    for name in (
        "enabled", "user_limit", "apikey_limit", "apikey_observe_limit",
        "window", "report_floor", "exempt_prefixes",
    ):
        if name in overrides:
            merged[name] = overrides[name]
    return merged


def _throttle_block(request, kind, pk, limit, window_start, window):
    """Cheap static 429. Metric + incident event fire only when the block
    FIRST engages for this identity+window (SET NX) — never per rejected
    request, so a machine-rate client can't turn its own rejections into
    load."""
    retry_after = _retry_after_fixed(window_start, window)
    try:
        r = get_connection()
        if r.set(f"rl:api:blocked:{kind}:{pk}:{window_start}", 1, nx=True, ex=window * 2):
            from mojo.apps import incident
            metrics.record("rate_limit:api", category="rate_limits", min_granularity="hours")
            event_kwargs = {}
            if kind == "apikey":
                event_kwargs.update({
                    "model_name": "traffic:apikey",
                    "model_id": pk,
                    "identity": f"apikey:{pk}",
                })
            incident.report_event(
                f"API throttle engaged: {kind}:{pk} exceeded {limit}/{window}s",
                category="rate_limit:api",
                scope="api",
                level=5,
                request=request,
                **event_kwargs,
            )
    except Exception:
        pass
    resp = JsonResponse({"error": "Rate limit exceeded", "code": 429, "status": False}, status=429)
    resp["Retry-After"] = str(retry_after)
    return resp


def check_api_throttle(request, now=None, config=None, connection=None):
    """Global per-identity throttle + traffic accounting for every dispatched
    REST request. Returns a 429 HttpResponse when the identity is over budget
    and enforcement is enabled, else None.

    - Anonymous requests: immediate None, zero Redis cost.
    - Traffic accounting (bucket total + top talkers) always runs for
      authenticated identities, even when enforcement is disabled or the
      path is exempt — the concentration detector must see traffic
      regardless of 429 posture.
    - The identity counter — what enforcement and the ApiKey observation
      threshold read — counts every request except one on an exempt prefix,
      with enforcement on or off. An exempt request is never refused, never
      counted against the identity, and never triggers an ApiKey observation
      Event (#6601).
    - Per-key hard override: request.api_key.limits["api"] = {"limit": N,
      "window": minutes} (same convention as the rate_limit decorators).
    - ApiKeys have no built-in hard ceiling; their default 600/window
      threshold records bounded review evidence while allowing traffic.
    - Fail-open: any Redis/config error logs and allows the request.
    """
    try:
        kind, pk = _resolve_throttle_identity(request)
        if kind is None:
            return None
        cfg = _get_throttle_config() if config is None else dict(config)
        cfg = _test_mode_throttle_config(request, cfg)
        window = _positive_int(cfg["window"]) or 60
        explicit = False
        if kind == "apikey":
            limit = _positive_int(cfg["apikey_limit"])
            resolved = _get_apikey_limits(request, "api", limit, window)
            if resolved:
                _, limit, resolved_window, explicit = resolved
                if resolved_window is not None:
                    window = resolved_window
        else:
            limit = _positive_int(cfg["user_limit"])

        exempt = any(
            _matches_prefix_rule(request, prefix)
            for prefix in cfg["exempt_prefixes"]
        )
        enforcement_active = bool(cfg["enabled"]) and not exempt and limit is not None

        now = int(time.time()) if now is None else int(now)
        window_start = now // window * window
        bucket = now // TRAFFIC_BUCKET_SECONDS * TRAFFIC_BUCKET_SECONDS
        ident_key = f"rl:api:{kind}:{pk}:{window_start}"
        top_key = f"traffic:top:{bucket}"
        top_ip_key = f"traffic:top_ip:{bucket}"

        r = get_connection() if connection is None else connection
        p = r.pipeline(transaction=False)
        if not exempt:
            # Exempt requests never spend the identity's budget: counted, a
            # burst of them would 429 the identity's next ordinary request.
            p.incr(ident_key)
            p.expire(ident_key, window * 2)
        p.incr(f"traffic:total:{bucket}")
        p.expire(f"traffic:total:{bucket}", TRAFFIC_KEY_TTL)
        p.zincrby(top_key, 1, f"{kind}:{pk}")
        p.expire(top_key, TRAFFIC_KEY_TTL)
        ip = getattr(request, "ip", None)
        if ip:
            p.zincrby(top_ip_key, 1, f"ip:{ip}")
            # Keep only the highest-scoring source IPs. IP attribution is
            # informational; it must never let rotating sources grow Redis
            # without bound or crowd authenticated identities out of top-K.
            p.zremrangebyrank(top_ip_key, 0, -(TRAFFIC_IP_MEMBER_LIMIT + 1))
            p.expire(top_ip_key, TRAFFIC_KEY_TTL)
        results = p.execute()
        if exempt:
            # Never refused and never an ApiKey observation trigger: the
            # counter either would be judged by did not move.
            return None
        count = results[0]

        if kind == "apikey" and not enforcement_active:
            observe_limit = _positive_int(cfg["apikey_observe_limit"])
            if observe_limit is not None and count == observe_limit + 1:
                source = "global:explicit-bypass" if explicit else "global"
                _report_apikey_threshold(
                    request, r, pk, source, count, observe_limit, window)

        if enforcement_active and count > limit:
            return _throttle_block(request, kind, pk, limit, window_start, window)
    except Exception as err:
        logger.error(f"check_api_throttle: fail-open: {err}")
    return None


# Redis SCAN pays one network round trip per COUNT keys, and redis-py's
# ``scan_iter`` defaults to COUNT 10 — so a pattern sweep over a 75k-key
# database costs ~7,500 round trips (~0.9s measured) even when it matches a
# single key. Every sweep below is bounded work on the server and dominated
# by that chatter, so ask for a real batch. Measured on a 74,734-key db:
# 4 sweeps took 0.885s at COUNT 10 and 0.023s at COUNT 1000 (38x).
_SCAN_COUNT = 1000

# One DEL per matched key is the same round-trip tax again; Redis takes a
# variadic DEL, so delete in batches.
_DELETE_BATCH = 500

_GLOB_CHARS = ("*", "?", "[")


def _delete_matching(r, pattern):
    """Delete every key matching ``pattern`` and return how many were removed.

    A pattern with no glob metacharacter is a literal key name — SCAN would
    walk the whole keyspace to rediscover what the caller already told us, so
    DEL it directly. ``srl:<key>:ip:<ip>`` is exactly that shape and is the
    single most common call here.
    """
    if not any(ch in pattern for ch in _GLOB_CHARS):
        return int(r.delete(pattern))
    deleted = 0
    batch = []
    for k in r.scan_iter(match=pattern, count=_SCAN_COUNT):
        batch.append(k)
        if len(batch) >= _DELETE_BATCH:
            deleted += int(r.delete(*batch))
            batch = []
    if batch:
        deleted += int(r.delete(*batch))
    return deleted


def clear_rate_limits(ip=None, key=None, duid=None, muid=None, account_id=None,
                      user_id=None, apikey_id=None):
    """
    Clear rate limit counters from Redis.

    Args:
        ip:         Clear all srl keys for this IP (optionally scoped to key)
        key:        Limit bucket name (e.g. "login") — required when clearing by duid/muid/account_id
        duid:       Clear the duid counter for this device UUID (requires key)
        muid:       Clear the muid counter for this client cookie (requires key)
        account_id: Clear the per-account counter for this resolved user (requires key)
        user_id:    Clear the global API throttle counters (rl:api:user:*) for this user
        apikey_id:  Clear the global API throttle counters (rl:api:apikey:*) for this api key

    Examples:
        clear_rate_limits(ip="1.2.3.4")                       # clear all limits for an IP
        clear_rate_limits(ip="1.2.3.4", key="login")          # clear login limit for an IP
        clear_rate_limits(key="login", duid="abc123")         # clear login limit for a device
        clear_rate_limits(key="login", account_id=42)         # clear per-account login counter
        clear_rate_limits(user_id=42)                         # clear API throttle for a user
    """
    r = get_connection()
    if not r:
        return 0
    deleted = 0
    for kind, ident in (("user", user_id), ("apikey", apikey_id)):
        if ident is not None:
            for pattern in (f"rl:api:{kind}:{ident}:*", f"rl:api:blocked:{kind}:{ident}:*"):
                deleted += _delete_matching(r, pattern)
    if apikey_id is not None:
        endpoint_patterns = (
            f"rl:*:apikey:{apikey_id}:*",
            f"rl:*:observe:apikey:{apikey_id}:*",
            f"srl:*:apikey:{apikey_id}",
            f"rl:invalid:apikey:{apikey_id}:*",
        )
        for pattern in endpoint_patterns:
            deleted += _delete_matching(r, pattern)
    if ip:
        # Clear both strict (srl:) and fixed-window (rl:) rate limit keys
        srl_pattern = f"srl:{key}:ip:{ip}" if key else f"srl:*:ip:{ip}"
        rl_pattern = f"rl:{key}:ip:{ip}:*" if key else f"rl:*:ip:{ip}:*"
        for pattern in (srl_pattern, rl_pattern):
            deleted += _delete_matching(r, pattern)
    if duid and key:
        r.delete(f"srl:{key}:duid:{duid}")
        r.delete(f"rl:{key}:duid:{duid}")
        deleted += 1
    if muid and key:
        r.delete(f"srl:{key}:muid:{muid}")
        deleted += 1
        # rl: muid keys are window-suffixed; pattern-scan to clear them all
        deleted += _delete_matching(r, f"rl:{key}:muid:{muid}:*")
    if account_id is not None and key:
        r.delete(f"srl:{key}:account:{account_id}")
        r.delete(f"rl:{key}:account:{account_id}")
        deleted += 1
    return deleted


def endpoint_metrics(slug, by=None, min_granularity="hours", category="endpoint_metrics"):
    """
    Decorator to record per-endpoint usage metrics.

    Disabled entirely (zero overhead) when API_METRICS setting is falsy.
    Records on every hit before the view runs.
    Always records a global count for slug, plus one record per resolved dimension.

    Usage:
        @md.endpoint_metrics("login_attempts", by=["ip", "duid"])
        @md.endpoint_metrics("assess_calls", by="api_key", min_granularity="days")
        @md.endpoint_metrics("report_views", by=["user", "group"])
        @md.endpoint_metrics("signup_total")  # global count only

    Args:
        slug:            Metric name (e.g. "login_attempts", "assess_calls")
        by:              String or list of dimensions: "ip", "duid", "api_key", "user", "group"
        min_granularity: Granularity passed to metrics.record() (default "hours")
        category:        Category passed to metrics.record() (default "endpoint_metrics")
    """
    def decorator(func):
        if not settings.get("API_METRICS", False):
            return func  # no-op passthrough — no wrapper overhead

        by_list = [by] if isinstance(by, str) else (list(by) if by else [])

        @wraps(func)
        def wrapper(request, *args, **kwargs):
            try:
                logit.info(f"Recording metric {slug}  {category}", by_list)
                metrics.record(slug, category=category, min_granularity=min_granularity)
                group = request.group
                if not group:
                    # Prefer the key's own group over the acting member's org
                    # (ApiKey.override_user) so metrics land in the tenant the
                    # key belongs to, not the member's default one.
                    api_key = getattr(request, "api_key", None)
                    if api_key is not None:
                        group = getattr(api_key, "group", None)
                    elif request.user and request.user.org:
                        group = request.user.org
                account = f"group-{group.pk}" if group else "global"
                for dimension in by_list:
                    value = _get_dimension(request, dimension)
                    if value:
                        if dimension == "group":
                            dslug = slug
                        else:
                            dslug = f"{slug}:{dimension}:{value}"
                        metrics.record(
                            dslug,
                            category=f"{category}_{dimension}",
                            min_granularity=min_granularity,
                            account=account
                        )
            except Exception:
                logit.exception(f"Failed to record metric {slug}")
            return func(request, *args, **kwargs)
        return wrapper
    return decorator
