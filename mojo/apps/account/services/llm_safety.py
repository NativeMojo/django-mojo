"""Fail-closed provider policy, permit, ledger, and circuit boundary."""

import datetime
import hashlib
import json
import re
import secrets
import threading
import time

from django.db import models, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from mojo.helpers import logit
from mojo.helpers.llm_providers.bedrock import (
    BEDROCK_MODELS, image_reserved_tokens, model_family)
from mojo.helpers.redis import get_connection
from mojo.helpers.settings import settings

logger = logit.get_logger("mojo.helpers.llm", "llm.log")

POLICY_KEYS = frozenset({"version", "routes", "shared", "features", "breaker"})
ROUTE_KEYS = frozenset({"provider", "model", "credential", "capabilities"})
BEDROCK_ROUTE_KEYS = ROUTE_KEYS | {"region", "reasoning_efforts"}
AWS_REGION_PATTERN = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-[1-9][0-9]*$")
REASONING_EFFORTS = frozenset({"off", "low", "medium"})
BEDROCK_CREDENTIAL_IDENTITY = "installation-aws-chain"
BEDROCK_CAPABILITIES = ({"text"}, {"text", "tools"}, {"text", "images"},
                        {"text", "tools", "images"})
# A Claude route may add "prompt_cache" to any of those; Nova may not.
BEDROCK_CACHE_CAPABILITY = "prompt_cache"
# A Bedrock tool loop may answer this many tool rounds unless the caller
# passes its own max_tool_rounds (1-32).
BEDROCK_MAX_TOOL_ROUNDS = 8
MAX_TOOL_ROUNDS = 32
BEDROCK_HEALTH_FAILURES = frozenset({
    "provider_authentication", "provider_rate_limited", "provider_timeout",
    "provider_unavailable",
})
LIMIT_KEYS = frozenset({
    "requests_minute", "requests_hour", "requests_day", "tokens_minute",
    "tokens_hour", "tokens_day", "concurrency", "max_input_bytes",
    "max_output_tokens", "timeout_seconds", "max_loop_calls",
})
BREAKER_KEYS = frozenset({
    "auth_failures", "rate_failures", "server_failures", "open_seconds",
})
WINDOWS = (("minute", 60), ("hour", 3600), ("day", 86400))
COUNT_TIMEOUT_SECONDS = 3
ESTIMATE_MARGIN_PERCENT = 10  # integer math: a float 1.10 rounds 50 x 1.10 up to 56
ESTIMATE_PAD_TOKENS = 64
EXPECTED_POLICY_HASH_KEY = "LLM_SAFETY_POLICY_EXPECTED_HASH"
# The policy that hash was taken from, saved beside it by activate_policy so
# the next activation can say what it changes (llm_policy_change).
ACTIVATED_POLICY_KEY = "LLM_SAFETY_POLICY_ACTIVATED"
AUTONOMOUS_TRIAGE_KEY = "LLM_AUTONOMOUS_INCIDENT_TRIAGE_ENABLED"
AUTONOMOUS_TRIAGE_WATERMARK_KEY = "LLM_AUTONOMOUS_INCIDENT_TRIAGE_ACTIVATED_AT"
SAFE_CODES = frozenset({
    "breaker_half_open", "breaker_open", "budget_exhausted",
    "capability_unsupported", "concurrency_exhausted", "context_invalid",
    "control_state_unknown", "credential_missing", "emergency_stopped",
    "image_invalid", "input_too_large", "ledger_persistence_unknown", "ledger_unavailable",
    "loop_limit", "model_mismatch", "operation_invalid", "output_too_large",
    "permit_unavailable", "policy_invalid", "policy_mixed",
    "provider_authentication", "provider_billing_exhausted", "provider_failed",
    "provider_rate_limited", "provider_rejected", "provider_timeout",
    "provider_unavailable", "provider_unsupported", "route_missing",
    "safety_unavailable", "triage_incomplete", "credential_mismatch",
    "catalogue_unavailable", "catalogue_incomplete", "no_compatible_model",
    "refresh_in_progress", "refresh_throttled", "request_exceeds_budget",
    "cancelled", "group_cap_reached", "media_disabled", "media_duplicate", "media_invalid_result", "video_invalid",
})
# Per-group monthly caps. One protected setting holds them: a row for the
# whole install and, optionally, a row for one group (validate_group_caps,
# _group_caps). Only set_group_caps writes it.
GROUP_CAPS_KEY = "LLM_GROUP_CAPS"
GROUP_CAP_LIMITS = frozenset({"requests_month", "tokens_month"})
# A group counter lives to its month's end plus this margin, so a call
# admitted just before midnight UTC still settles into the month it was
# admitted in.
GROUP_KEY_MARGIN_SECONDS = 2 * 86400
# Sent for a limit a cap leaves out, and for the embeddings path's lease
# counts: never reached, and exact in a Lua number.
UNLIMITED = 2 ** 53 - 1
# A missing group counter is rebuilt from the ledger and the permit retried
# at most this many times.
GROUP_SEED_RETRIES = 2
# A model-call permit's keys: two leases, then two scopes x two kinds x three
# windows. Anything after them is a group counter.
WINDOW_KEY_COUNT = 2 + 2 * 2 * len(WINDOWS)
EMBED_OPERATION = "embed"
EMBED_LEASE_SECONDS = 600
_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)


class LLMSafetyError(Exception):
    def __init__(self, code, retry_after=None):
        self.code = code if code in SAFE_CODES else "provider_failed"
        self.retry_after = retry_after
        super().__init__(self.code)


def _deny(code, retry_after=None):
    raise LLMSafetyError(code, retry_after=retry_after)


def _record_metrics(provider, feature, status, tokens=0):
    """Use bounded dimensions only: no fingerprint, model, id, or raw error."""
    try:
        from mojo.apps import metrics
        metrics.record(
            "llm:requests", account=provider or "unknown",
            category=f"{feature or 'unknown'}:{status}", min_granularity="minutes")
        if tokens:
            metrics.record(
                "llm:tokens", count=max(0, int(tokens)),
                account=provider or "unknown", category=feature or "unknown",
                min_granularity="minutes")
    except Exception:
        pass


def _record_burn(provider, feature, reserved_tokens, shared, limits):
    """Bounded reservation burn-rate signals for shared and feature envelopes."""
    try:
        from mojo.apps import metrics
        for scope, source in (("shared", shared), ("feature", limits)):
            percent = min(100, int(
                max(0, reserved_tokens) * 100 / source["tokens_minute"]))
            metrics.record(
                "llm:burn_rate", count=percent, account=provider,
                category=f"{feature}:{scope}", min_granularity="minutes")
    except Exception:
        pass


def _signal(provider, feature, code):
    if code not in {
            "breaker_open", "breaker_half_open", "budget_exhausted",
            "concurrency_exhausted", "policy_mixed", "permit_unavailable",
            "request_exceeds_budget"}:
        return
    try:
        from mojo.apps.incident import report_event_suppressed
        report_event_suppressed(
            f"LLM guard blocked provider={provider or 'unknown'} "
            f"feature={feature or 'unknown'} code={code}",
            title="LLM safety guard blocked a request", category="llm:safety",
            level=7, key=f"llm-safety:{provider or 'unknown'}:"
                         f"{feature or 'unknown'}:{code}", window=300, budget=50)
    except Exception:
        pass


def _blocked(provider, feature, code, retry_after=None):
    _record_metrics(provider, feature, "blocked")
    _signal(provider, feature, code)
    _deny(code, retry_after=retry_after)


def _canonical_hash(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def credential_fingerprint(provider, credential):
    return hashlib.sha256(f"{provider}\0{credential}".encode("utf-8")).hexdigest()


def _validate_limits(value, label):
    if not isinstance(value, dict) or set(value) != LIMIT_KEYS:
        _deny("policy_invalid")
    for key in LIMIT_KEYS:
        item = value[key]
        if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
            _deny("policy_invalid")
    if not (value["requests_minute"] <= value["requests_hour"] <=
            value["requests_day"]):
        _deny("policy_invalid")
    if not (value["tokens_minute"] <= value["tokens_hour"] <=
            value["tokens_day"]):
        _deny("policy_invalid")
    return value


def parse_policy(raw=None):
    if raw is None:
        raw = settings.get_static("LLM_SAFETY_POLICY", None)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            _deny("policy_invalid")
    if not isinstance(raw, dict) or set(raw) != POLICY_KEYS or raw.get("version") != 1:
        _deny("policy_invalid")
    routes = raw.get("routes")
    features = raw.get("features")
    breaker = raw.get("breaker")
    if not isinstance(routes, dict) or not isinstance(features, dict):
        _deny("policy_invalid")
    if not isinstance(breaker, dict) or set(breaker) != BREAKER_KEYS:
        _deny("policy_invalid")
    if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0
           for value in breaker.values()):
        _deny("policy_invalid")
    _validate_limits(raw["shared"], "shared")
    from mojo.helpers.llm import feature_names
    names = feature_names()
    for feature, route in routes.items():
        if feature not in names or not isinstance(route, dict):
            _deny("policy_invalid")
        provider = route.get("provider")
        route_keys = BEDROCK_ROUTE_KEYS if provider == "bedrock" else ROUTE_KEYS
        if set(route) != route_keys:
            _deny("policy_invalid")
        if provider not in ("anthropic", "bedrock"):
            _deny("provider_unsupported")
        if not isinstance(route["model"], str) or not route["model"].strip():
            _deny("policy_invalid")
        if route["model"].startswith("auto:") and not (
                route["model"] == "auto:sonnet" and feature == "assistant"
                and provider == "anthropic"):
            _deny("policy_invalid")
        capabilities = route["capabilities"]
        if not isinstance(capabilities, list) or not capabilities \
                or any(not isinstance(item, str) for item in capabilities) \
                or len(capabilities) != len(set(capabilities)) \
                or any(item not in {"text", "tools", "images", "prompt_cache", "models"}
                       for item in capabilities):
            _deny("policy_invalid")
        if provider == "bedrock":
            efforts = route["reasoning_efforts"]
            cached = BEDROCK_CACHE_CAPABILITY in capabilities
            if route["credential"] != "aws" \
                    or set(capabilities) - {BEDROCK_CACHE_CAPABILITY} \
                    not in BEDROCK_CAPABILITIES \
                    or route["model"] not in BEDROCK_MODELS \
                    or (cached and model_family(route["model"]) != "claude") \
                    or not isinstance(route["region"], str) \
                    or not AWS_REGION_PATTERN.fullmatch(route["region"]) \
                    or not isinstance(efforts, list) or not efforts \
                    or any(not isinstance(item, str) or item not in REASONING_EFFORTS
                           for item in efforts) \
                    or len(efforts) != len(set(efforts)):
                _deny("policy_invalid")
        elif route["credential"] not in ("admin", "handler"):
            _deny("policy_invalid")
    for feature, limits in features.items():
        if feature not in names:
            _deny("policy_invalid")
        _validate_limits(limits, feature)
    if set(routes) != set(features):
        _deny("policy_invalid")
    policy = dict(raw)
    policy["hash"] = _canonical_hash(raw)
    return policy


def _single_primary_value(key):
    from mojo.apps.account.models import Setting
    rows = list(Setting.objects.using("default").filter(
        key=key, group=None).order_by("pk")[:2])
    if len(rows) != 1:
        _deny("control_state_unknown")
    return rows[0].get_value()


def _policy_agreement(policy):
    try:
        expected = str(_single_primary_value(EXPECTED_POLICY_HASH_KEY) or "").strip()
    except Exception:
        _deny("policy_mixed")
    if not expected or not secrets.compare_digest(expected, policy["hash"]):
        _deny("policy_mixed")


def _as_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    _deny("control_state_unknown")


def emergency_stopped():
    return emergency_stop_static() or emergency_stop_database()


def emergency_stop_static():
    return _as_bool(settings.get_static("LLM_EMERGENCY_STOP", False))


def emergency_stop_database():
    """Return only the authoritative database stop half, failing closed."""
    try:
        from mojo.apps.account.models import Setting
        rows = list(Setting.objects.using("default").filter(
            key="LLM_EMERGENCY_STOP", group=None).order_by("pk")[:2])
        if len(rows) > 1:
            _deny("control_state_unknown")
        database_stop = bool(rows and _as_bool(rows[0].get_value()))
    except LLMSafetyError:
        raise
    except Exception:
        _deny("control_state_unknown")
    return database_stop


def autonomous_triage_state():
    """Return authoritative primary-DB activation state, failing closed."""
    try:
        from mojo.apps.account.models import Setting
        rows = list(Setting.objects.using("default").filter(
            key__in=(AUTONOMOUS_TRIAGE_KEY, AUTONOMOUS_TRIAGE_WATERMARK_KEY),
            group=None).order_by("key", "pk"))
        grouped = {}
        for row in rows:
            grouped.setdefault(row.key, []).append(row)
        enabled_rows = grouped.get(AUTONOMOUS_TRIAGE_KEY, [])
        if len(enabled_rows) != 1 or not _as_bool(enabled_rows[0].get_value()):
            return False, None
        watermark_rows = grouped.get(AUTONOMOUS_TRIAGE_WATERMARK_KEY, [])
        if len(watermark_rows) != 1:
            return False, None
        watermark = parse_datetime(str(watermark_rows[0].get_value() or ""))
        if watermark is None:
            return False, None
        return True, watermark
    except Exception:
        return False, None


def delegates_model(route):
    return route.get("provider") == "anthropic" and route.get("model") == "auto:sonnet"


def assistant_pin():
    """Authoritative primary pin read; malformed/duplicate active controls deny."""
    from mojo.apps.account.models import Setting
    rows = list(Setting.objects.using("default").filter(
        key="LLM_ADMIN_MODEL", group=None).order_by("pk")[:2])
    if len(rows) > 1:
        _deny("control_state_unknown")
    stored = rows[0].get_value() if rows else None
    deployed = settings.get_static("LLM_ADMIN_MODEL", None)
    for value, source in ((stored, "admin"), (deployed, "deployment")):
        if value in (None, ""):
            continue
        from mojo.helpers.llm_catalogue import model_id
        if not model_id(value) or value.startswith("auto:"):
            _deny("control_state_unknown")
        return value, source
    return "", "automatic"


def model_selection_state(policy=None, *, refresh=False, credential=None, redis=None,
                          loader=None):
    """Passive by default. This is the same selector the invocation snapshots."""
    from mojo.helpers import llm
    from mojo.helpers.llm_catalogue import select_sonnet
    result = {
        "selected": "", "effective": "", "source": "policy", "choices": [],
        "mode": "fixed", "editable": False, "policy_model": "",
        "restriction": "policy_unavailable",
        "discovery": {"status": "not_applicable", "fetched_at": None,
                      "attempted_at": None, "expires_at": None,
                      "max_stale_at": None, "error_code": ""},
        "refresh": {"attempted": False, "ok": None, "code": ""},
    }
    # Preserve the legacy echo even when policy is temporarily unavailable.
    # This value has no runtime authority on any nondelegating route.
    try:
        from mojo.apps.account.services.assistant_setup import _stored_value
        legacy = _stored_value("LLM_ADMIN_MODEL")
        if not isinstance(legacy, str) or not legacy.strip():
            legacy = settings.get_static("LLM_ADMIN_MODEL", None)
        result["selected"] = legacy.strip() if isinstance(legacy, str) else ""
    except Exception:
        pass
    try:
        policy = policy or parse_policy()
        route = policy["routes"].get("assistant")
        if route is None:
            _deny("route_missing")
        result.update(policy_model=route["model"], effective=route["model"],
                      restriction="fixed_policy" if route["provider"] == "anthropic"
                      else "provider_unsupported")
        if delegates_model(route):
            result.update(selected="", effective="", editable=True, mode="auto",
                          source="automatic", restriction="")
            pin, source = assistant_pin()
            if pin:
                result.update(selected=pin, effective=pin, mode="pinned", source=source,
                              restriction="deployment_pin"
                              if settings.get_static("LLM_ADMIN_MODEL", None) else "")
            else:
                catalogue = llm.catalogue_state(
                    policy=policy, credential=credential or _credential(route),
                    redis=redis, refresh=refresh, force=False, loader=loader)
                result.update(discovery=catalogue["discovery"], refresh=catalogue["refresh"])
                result["effective"] = select_sonnet(
                    catalogue["models"], min(policy["shared"]["max_output_tokens"],
                        policy["features"]["assistant"]["max_output_tokens"]),
                    images="images" in route["capabilities"])
                if not result["effective"] and not result["discovery"]["error_code"]:
                    result["discovery"]["error_code"] = (
                        "no_compatible_model" if result["discovery"]["status"] in {"fresh", "stale"}
                        else "catalogue_unavailable")
                result["choices"] = [{"id": row["id"],
                                      "label": row["display_name"] or row["id"]}
                                     for row in catalogue["models"][:40]]
        return result
    except LLMSafetyError as error:
        result["discovery"]["error_code"] = error.code
        if result["editable"]:
            result["discovery"]["status"] = "unavailable"
        return result
    except Exception:
        result["effective"] = "" if result["editable"] else result["effective"]
        result["discovery"]["error_code"] = "control_state_unknown"
        if result["editable"]:
            result["discovery"]["status"] = "unavailable"
        return result


def route_state(feature, selection=None):
    """Passive resolved readiness and admission to the guarded invocation path.

    An automatic route can admit a turn while its catalogue is cold/expired.
    Only the invocation guard may refresh and prove a usable runtime model.
    """
    result = {"feature": feature, "provider": "", "model": "", "credential": "",
              "credential_configured": False, "ready": False, "can_invoke": False,
              "error": ""}
    try:
        policy = parse_policy()
        route = policy["routes"].get(feature)
        if route is None:
            _deny("route_missing")
        effective = route["model"]
        if feature == "assistant":
            selection = selection or model_selection_state(policy)
            effective = selection["effective"]
        result.update(provider=route["provider"], model=effective,
                      credential=route["credential"])
        _policy_agreement(policy)
        result["credential_configured"] = bool(_credential(route))
        if emergency_stopped():
            _deny("emergency_stopped")
        # Invocation admission deliberately precedes resolved-model readiness:
        # a cold automatic route must reach _execute to populate its catalogue.
        # No discovery, permit or provider request happens on this passive read.
        result["can_invoke"] = result["credential_configured"]
        if not effective:
            code = (selection or {}).get("discovery", {}).get("error_code")
            _deny(code or "catalogue_unavailable")
        result["ready"] = result["credential_configured"]
    except LLMSafetyError as err:
        result["error"] = err.code
    except Exception:
        result["error"] = "safety_unavailable"
    return result


def _credential(route):
    if route.get("provider") == "bedrock":
        # Declarative installation identity, not an SDK credential lookup.
        # Role refresh must not reset the installation's budgets or circuit.
        return BEDROCK_CREDENTIAL_IDENTITY
    key = "LLM_ADMIN_API_KEY" if route["credential"] == "admin" \
        else "LLM_HANDLER_API_KEY"
    credential = settings.get(key, None)
    if not credential:
        _deny("credential_missing")
    return credential


# ARGV: owner, now, lease expiry, the two concurrency limits, then per counted
# key (KEYS[3..]) its amount, cap and TTL, then the lease TTL and, last, the
# index of the first counted key that must already exist (0 for none).
ACQUIRE_LUA = r"""
local now = tonumber(ARGV[2])
local lease_ttl = tonumber(ARGV[#ARGV - 1])
local required = tonumber(ARGV[#ARGV])
-- A required counter that is missing is refused before anything is written:
-- the caller rebuilds it from the ledger and retries, so it never starts
-- from zero.
if required > 0 then
  for i=required,#KEYS do
    if redis.call('EXISTS', KEYS[i]) == 0 then return {0, 'missing', i} end
  end
end
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, now)
redis.call('ZREMRANGEBYSCORE', KEYS[2], 0, now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[4]) then return {0, 'concurrency'} end
if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[5]) then return {0, 'concurrency'} end
for i=3,#KEYS do
  local current = tonumber(redis.call('GET', KEYS[i]) or '0')
  local offset = 6 + ((i - 3) * 3)
  if current + tonumber(ARGV[offset]) > tonumber(ARGV[offset + 1]) then
    return {0, 'budget', i}
  end
end
redis.call('ZADD', KEYS[1], tonumber(ARGV[3]), ARGV[1])
redis.call('ZADD', KEYS[2], tonumber(ARGV[3]), ARGV[1])
redis.call('EXPIRE', KEYS[1], lease_ttl)
redis.call('EXPIRE', KEYS[2], lease_ttl)
for i=3,#KEYS do
  local offset = 6 + ((i - 3) * 3)
  redis.call('INCRBY', KEYS[i], tonumber(ARGV[offset]))
  redis.call('EXPIRE', KEYS[i], tonumber(ARGV[offset + 2]))
end
return {1, 'ok'}
"""

RELEASE_LUA = r"""
if not redis.call('ZSCORE', KEYS[1], ARGV[1]) or
   not redis.call('ZSCORE', KEYS[2], ARGV[1]) then return 0 end
redis.call('ZREM', KEYS[1], ARGV[1]); redis.call('ZREM', KEYS[2], ARGV[1])
local excess = tonumber(ARGV[2]) - tonumber(ARGV[3])
-- Releasing never creates a key: an expired window would come back with no
-- TTL, and a missing group counter must be rebuilt from the ledger.
if excess > 0 then
  for i=3,#KEYS do
    if string.find(KEYS[i], ':tokens:') and redis.call('EXISTS', KEYS[i]) == 1 then
      local current = tonumber(redis.call('GET', KEYS[i]) or '0')
      redis.call('SET', KEYS[i], math.max(0, current - excess), 'KEEPTTL')
    end
  end
elseif excess < 0 then
  -- Usage above the reservation is charged to the counters still live.
  for i=3,#KEYS do
    if string.find(KEYS[i], ':tokens:') and redis.call('EXISTS', KEYS[i]) == 1 then
      redis.call('INCRBY', KEYS[i], -excess)
    end
  end
end
return 1
"""

LOOP_LUA = r"""
local value = redis.call('INCR', KEYS[1])
if value == 1 then redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2])) end
if value > tonumber(ARGV[1]) then return 0 end
return value
"""


def _permit_keys(provider, fingerprint, feature, now):
    root = f"mojo:llm:{provider}:{fingerprint}"
    keys = [f"{root}:shared:leases", f"{root}:{feature}:leases"]
    for scope in ("shared", feature):
        for kind in ("requests", "tokens"):
            for window, ttl in WINDOWS:
                epoch = int(now) // ttl
                keys.append(f"{root}:{scope}:{kind}:{window}:{epoch}")
    return keys


def _run_acquire(redis, keys, args, seed=None):
    """Run ACQUIRE_LUA; rebuild a missing group counter and retry.

    Returns ``(result, code)``. A missing counter is seeded from the ledger
    and the acquire retried at most GROUP_SEED_RETRIES times; a further miss,
    a miss with nothing to seed it, or any Redis or ledger error while seeding
    is ``permit_unavailable``.
    """
    for attempt in range(GROUP_SEED_RETRIES + 1):
        try:
            result = redis.eval(ACQUIRE_LUA, len(keys), *(keys + args))
        except Exception:
            _deny("permit_unavailable")
        code = result[1].decode("utf-8") if isinstance(result[1], bytes) else result[1]
        if code != "missing":
            return result, code
        if seed is None or attempt == GROUP_SEED_RETRIES:
            break
        try:
            seed()
        except Exception:
            _deny("permit_unavailable")
    _deny("permit_unavailable")


def _counted_args(counters):
    """ACQUIRE_LUA's amount, cap and TTL for each ``(key, amount, cap, ttl)``."""
    args = []
    for _key, amount, cap, ttl in counters:
        args.extend((str(int(amount)), str(UNLIMITED if cap is None else int(cap)),
                     str(int(ttl))))
    return args


def acquire_permit(redis, provider, fingerprint, feature, shared, limits,
                   reserved_tokens, owner=None, now=None, extra=None, seed=None):
    """One atomic permit over the window counters and any group counters.

    ``extra`` is a list of ``(key, amount, cap, ttl)`` counted after the
    twelve window keys; each must already exist (``seed`` rebuilds a missing
    one). Without ``extra`` the script runs exactly as before.
    """
    now = int(now or time.time())
    if reserved_tokens > min(shared["tokens_minute"], limits["tokens_minute"]):
        # It can never fit, whatever the windows hold: refuse permanently,
        # before any lease or budget key is written.
        _deny("request_exceeds_budget")
    owner = owner or secrets.token_hex(16)
    timeout = min(shared["timeout_seconds"], limits["timeout_seconds"])
    keys = _permit_keys(provider, fingerprint, feature, now)
    args = [owner, str(now), str(now + timeout + 30),
            str(shared["concurrency"]), str(limits["concurrency"])]
    for source in (shared, limits):
        for kind, amount in (("requests", 1), ("tokens", reserved_tokens)):
            for window, ttl in WINDOWS:
                remaining = ttl - (now % ttl) + 30
                args.extend((str(amount), str(source[f"{kind}_{window}"]), str(remaining)))
    required = 0
    if extra:
        required = len(keys) + 1
        keys.extend(key for key, _amount, _cap, _ttl in extra)
        args.extend(_counted_args(extra))
    args.append(str(timeout + 60))
    args.append(str(required))
    result, code = _run_acquire(redis, keys, args, seed)
    if int(result[0]) != 1:
        if code != "budget":
            _deny("concurrency_exhausted")
        if _refused_index(result) > WINDOW_KEY_COUNT:
            _deny("group_cap_reached", retry_after=_seconds_to_month_end(now))
        _deny("budget_exhausted", retry_after=_retry_after(result, now))
    return {"keys": keys, "owner": owner, "reserved_tokens": reserved_tokens}


def _refused_index(result):
    try:
        return int(result[2])
    except (IndexError, TypeError, ValueError):
        return 0


def _retry_after(result, now):
    """Seconds until the first refusing window rolls over, or None."""
    try:
        index = int(result[2])
    except (IndexError, TypeError, ValueError):
        return None
    if index < 3:
        return None
    # Key order is _permit_keys': two leases, then per scope and kind the
    # minute, hour and day windows.
    ttl = WINDOWS[(index - 3) % len(WINDOWS)][1]
    return ttl - (now % ttl)


def release_permit(redis, permit, actual_tokens=0):
    try:
        return bool(redis.eval(
            RELEASE_LUA, len(permit["keys"]),
            *(permit["keys"] + [permit["owner"], str(permit["reserved_tokens"]),
                                str(max(0, int(actual_tokens or 0)))])))
    except Exception:
        return False


def _settle_and_record(redis, permit, actual_tokens, record):
    """Release a dispatched call's permit and write its final ledger row, in
    the order that can only count high. Every ending of a call uses it.

    A release that lowers the counters (usage under the reservation) runs
    before the ledger write: a group counter rebuilt in between reads the row
    as started, at its whole reservation, and one rebuilt after the row is
    final is never refunded a second time. A release that raises them (usage
    over the reservation) runs after it: a counter rebuilt in between already
    reads the billed usage, and the release then adds the overrun on top. A
    release at exactly the reservation moves no counter and keeps the old
    order, after the row. The permit is released even when ``record`` raises;
    what ``record`` returns or raises is the caller's.
    """
    if permit is not None and int(actual_tokens or 0) >= permit["reserved_tokens"]:
        try:
            return record()
        finally:
            release_permit(redis, permit, actual_tokens=actual_tokens)
    if permit is not None:
        release_permit(redis, permit, actual_tokens=actual_tokens)
    return record()


# ---------------------------------------------------------------------------
# Per-group monthly caps
# ---------------------------------------------------------------------------

def validate_group_caps(value):
    """Return the clean LLM_GROUP_CAPS value, or raise ValueError.

    ``{"<feature>": {"requests_month": int, "tokens_month": int}}``: the
    feature is a lowercase slug as a host feature is, each limit is a whole
    number from 0 up (a bool is not one), at least one limit and no other key.
    ``0`` allows nothing; ``{}`` names no feature.
    """
    from mojo.helpers.llm import HOST_FEATURE_PATTERN
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            raise ValueError(f"{GROUP_CAPS_KEY} must be a JSON object")
    if not isinstance(value, dict):
        raise ValueError(f"{GROUP_CAPS_KEY} must be a JSON object")
    clean = {}
    for feature, limits in value.items():
        if not isinstance(feature, str) or not HOST_FEATURE_PATTERN.fullmatch(feature):
            raise ValueError(
                f"{GROUP_CAPS_KEY}: {feature!r} is not a feature name (a lowercase "
                "slug of at most 32 characters)")
        if not isinstance(limits, dict) or not limits or set(limits) - GROUP_CAP_LIMITS:
            raise ValueError(
                f"{GROUP_CAPS_KEY}: {feature} needs requests_month, tokens_month "
                "or both, and nothing else")
        for name, limit in limits.items():
            if isinstance(limit, bool) or not isinstance(limit, int) \
                    or not 0 <= limit <= UNLIMITED:
                raise ValueError(
                    f"{GROUP_CAPS_KEY}: {feature}.{name} must be a whole number from 0")
        clean[feature] = {name: limits[name] for name in sorted(limits)}
    return clean


def _month_bounds(now=None):
    """``(start, end)`` of the UTC calendar month holding ``now``.

    ``now`` is epoch seconds or an aware datetime; None is the current time.
    """
    if now is None:
        now = time.time()
    if isinstance(now, datetime.datetime):
        moment = now.astimezone(datetime.timezone.utc)
    else:
        moment = datetime.datetime.fromtimestamp(int(now), tz=datetime.timezone.utc)
    start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + datetime.timedelta(days=32)).replace(day=1)
    return start, end


def _seconds_to_month_end(now):
    return int(_month_bounds(now)[1].timestamp()) - int(now)


def _cap_revision(row):
    """The cap row's pk and its modified time in microseconds.

    Part of every counter key, so an edited, removed or restored cap starts
    from a counter rebuilt from the ledger, never one that stopped counting.
    """
    modified = row.modified
    if modified.tzinfo is None:
        modified = modified.replace(tzinfo=datetime.timezone.utc)
    return f"{row.pk}.{(modified - _EPOCH) // datetime.timedelta(microseconds=1)}"


def _caps_from_rows(rows, feature, group_id):
    """The cap that decides ``feature`` for ``group_id``, from its cap rows.

    The group's own row decides when its value names the feature, else the
    install row, else there is no cap (None). Parent groups are never read.
    A second row in a scope, a row outside the two scopes, or a value that
    does not validate is ``control_state_unknown``: never "no cap".

    The revision covers both rows whichever decides, so clearing a group's
    own row never hands the feature back to the install row's old counter.
    """
    scopes = {group_id: [], None: []}
    for row in rows:
        if row.group_id not in scopes:
            _deny("control_state_unknown")
        scopes[row.group_id].append(row)
    if any(len(found) > 1 for found in scopes.values()):
        _deny("control_state_unknown")
    decided = []
    for scope in (group_id, None):
        for row in scopes[scope]:
            try:
                caps = validate_group_caps(row.get_value())
            except Exception:
                _deny("control_state_unknown")
            decided.append((row, caps))
    rev = "-".join(_cap_revision(scopes[scope][0]) if scopes[scope] else "n"
                   for scope in (group_id, None))
    for _row, caps in decided:
        limits = caps.get(feature)
        if limits is not None:
            return {"rev": rev,
                    "requests": limits.get("requests_month"),
                    "tokens": limits.get("tokens_month")}
    return None


def _group_caps(feature, group_id):
    """``None`` or ``{"rev", "requests", "tokens"}`` (an absent limit is None).

    One primary read of the group's row and the install row; not
    settings.get, which swallows a read error and falls back to a default.
    """
    from mojo.apps.account.models import Setting
    try:
        # One row per scope is the most a sound install holds; a third row
        # can only mean a duplicate, which _caps_from_rows refuses.
        rows = list(Setting.objects.using("default").filter(
            models.Q(group__isnull=True) | models.Q(group_id=group_id),
            key=GROUP_CAPS_KEY).order_by("pk")[:3])
    except Exception:
        _deny("control_state_unknown")
    return _caps_from_rows(rows, feature, group_id)


def _group_keys(group_id, feature, rev, month):
    """The requests and tokens counters of one group's cap on one feature.

    The feature is last, so no feature name can put ``:tokens:`` into a
    requests key (RELEASE_LUA settles every key that holds it).
    """
    start, _end = _month_bounds(month)
    stamp = start.strftime("%Y%m")
    base = f"mojo:llm:group:{group_id}"
    return (f"{base}:requests:month:{stamp}:{rev}:{feature}",
            f"{base}:tokens:month:{stamp}:{rev}:{feature}")


def _group_month_charge(feature, group_id, month):
    """``(requests, tokens)`` the ledger holds for a group's feature in a month.

    The one rule for what a ledger row counts, used by the counter rebuild
    and by group_usage. Every row is one request. Tokens per row:

    - succeeded: the four token columns;
    - failed with any token column above zero: the four token columns;
    - failed with zero columns, a model call (not an embeddings call) on a
      provider other than Bedrock, not cancelled: 0 (its tokens were refunded);
    - anything else (started, unknown, a Bedrock failure, a cancel, an
      embeddings failure): the reservation, because spend is unknown.
    """
    from django.db.models import BigIntegerField, Case, Count, F, Q, Sum, Value, When
    from mojo.apps.account.models import LLMRequest
    start, end = _month_bounds(month)
    columns = ("input_tokens", "output_tokens", "cache_read_input_tokens",
               "cache_creation_input_tokens")
    used = F(columns[0]) + F(columns[1]) + F(columns[2]) + F(columns[3])
    any_used = Q(**{f"{columns[0]}__gt": 0})
    for column in columns[1:]:
        any_used |= Q(**{f"{column}__gt": 0})
    refunded = (Q(status="failed") & ~Q(provider="bedrock")
                & ~Q(error_code="cancelled") & ~Q(operation=EMBED_OPERATION))
    charge = Case(
        When(status="succeeded", then=used),
        When(Q(status="failed") & any_used, then=used),
        When(refunded, then=Value(0)),
        default=F("reserved_tokens"),
        output_field=BigIntegerField())
    totals = LLMRequest.objects.using("default").filter(
        group_id=group_id, feature=feature, created__gte=start, created__lt=end,
    ).aggregate(requests=Count("id"), tokens=Sum(charge))
    return int(totals["requests"] or 0), int(totals["tokens"] or 0)


def _seed_group_month(redis, feature, group_id, month, requests_key, tokens_key, ttl):
    """Rebuild missing group counters from the ledger, each with its own NX.

    NX leaves a counter another worker rebuilt, or one still counting, alone.
    """
    requests, tokens = _group_month_charge(feature, group_id, month)
    redis.set(requests_key, requests, nx=True, ex=ttl)
    redis.set(tokens_key, tokens, nx=True, ex=ttl)


def _group_counters(redis, feature, group_id, caps, reserved_tokens, now):
    """``(extra, seed)``: one group's two counters for this call, and their rebuild."""
    start, end = _month_bounds(now)
    requests_key, tokens_key = _group_keys(group_id, feature, caps["rev"], start)
    ttl = int(end.timestamp()) - int(now) + GROUP_KEY_MARGIN_SECONDS
    extra = [(requests_key, 1, caps["requests"], ttl),
             (tokens_key, reserved_tokens, caps["tokens"], ttl)]

    def seed():
        _seed_group_month(redis, feature, group_id, start, requests_key, tokens_key, ttl)
    return extra, seed


def _group_permit(redis, feature, group_id, reserved_tokens, now):
    """``(extra, seed)`` for acquire_permit, or ``(None, None)``.

    No group, or no cap for this feature: the permit is built exactly as it
    was before group caps existed.
    """
    if group_id is None:
        return None, None
    caps = _group_caps(feature, group_id)
    if caps is None:
        return None, None
    return _group_counters(redis, feature, group_id, caps, reserved_tokens, now)


def group_usage(feature, group_id, now=None):
    """A group's use of one feature this UTC month, and its cap.

    Returns ``{"feature", "group_id", "month", "requests", "tokens",
    "requests_cap", "tokens_cap", "resets_at"}``; a cap is None when none is
    set. The numbers come from the ledger by the same rule the counter is
    rebuilt with, so this works with no cap and without Redis. A cap that
    cannot be read raises ``control_state_unknown``.
    """
    from mojo.helpers.llm import HOST_FEATURE_PATTERN
    if not isinstance(feature, str) or not HOST_FEATURE_PATTERN.fullmatch(feature) \
            or group_id is None:
        _deny("context_invalid")
    _context_fields({"group_id": group_id})
    start, end = _month_bounds(now)
    requests, tokens = _group_month_charge(feature, group_id, start)
    caps = _group_caps(feature, group_id) or {}
    return {
        "feature": feature, "group_id": group_id, "month": start.strftime("%Y-%m"),
        "requests": requests, "tokens": tokens,
        "requests_cap": caps.get("requests"), "tokens_cap": caps.get("tokens"),
        "resets_at": end,
    }


def set_group_caps(actor, caps, group_id=None):
    """Write the install's caps (``group_id=None``) or one group's caps.

    Only a live system administrator may; every generic Setting writer refuses
    the key in every scope. Clearing a group's own caps writes ``{}`` (the
    install row then decides); no row is ever deleted. Returns the clean value.
    """
    from mojo import errors as merrors
    from mojo.apps.account.models import Group, Setting
    from mojo.apps.account.services import system_settings
    actor = system_settings.require_system_admin(actor)
    try:
        clean = validate_group_caps(caps)
    except ValueError as exc:
        raise merrors.ValueException(str(exc))
    group = None
    if group_id is not None:
        if isinstance(group_id, bool) or not isinstance(group_id, int) or group_id <= 0:
            raise merrors.ValueException("group_id must be a group's id")
        group = Group.objects.filter(pk=group_id).first()
        if group is None:
            raise merrors.ValueException("group_id must be a group's id")
    with transaction.atomic():
        _save_protected(Setting, GROUP_CAPS_KEY, json.dumps(clean, sort_keys=True),
                        group=group)
    try:
        actor.log(f"LLM group caps set scope={'group:' + str(group_id) if group else 'install'} "
                  f"features={','.join(sorted(clean)) or 'none'}"[:1000], "llm:group_caps")
    except Exception:
        pass
    return clean


def _count_operation(redis, provider, fingerprint, feature, operation_id,
                     shared, limits):
    if not isinstance(operation_id, str) or not operation_id \
            or len(operation_id) > 128:
        _deny("operation_invalid")
    digest = hashlib.sha256(operation_id.encode("utf-8")).hexdigest()
    key = f"mojo:llm:{provider}:{fingerprint}:{feature}:operation:{digest}"
    maximum = min(shared["max_loop_calls"], limits["max_loop_calls"])
    ttl = min(shared["timeout_seconds"], limits["timeout_seconds"]) * maximum + 60
    try:
        allowed = redis.eval(LOOP_LUA, 1, key, str(maximum), str(ttl))
    except Exception:
        _deny("permit_unavailable")
    if int(allowed) == 0:
        _deny("loop_limit")


def _breaker_lease(provider, fingerprint, policy):
    from mojo.apps.account.models import LLMCircuitBreaker
    now = timezone.now()
    owner = secrets.token_hex(16)
    with transaction.atomic():
        row, _ = LLMCircuitBreaker.objects.select_for_update().get_or_create(
            provider=provider, credential_fingerprint=fingerprint)
        if row.state == "open" and row.opened_until and row.opened_until > now:
            _deny("breaker_open")
        if row.state == "open":
            row.state = "half_open"
            row.half_open_owner = owner
            row.half_open_expires_at = now + timezone.timedelta(
                seconds=policy["breaker"]["open_seconds"])
            row.save(update_fields=[
                "state", "half_open_owner", "half_open_expires_at", "modified"])
        elif row.state == "half_open":
            if row.half_open_expires_at and row.half_open_expires_at > now:
                _deny("breaker_half_open")
            row.half_open_owner = owner
            row.half_open_expires_at = now + timezone.timedelta(
                seconds=policy["breaker"]["open_seconds"])
            row.save(update_fields=["half_open_owner", "half_open_expires_at", "modified"])
        else:
            owner = ""
        return row.generation, owner


def _breaker_success(provider, fingerprint, generation, owner):
    from mojo.apps.account.models import LLMCircuitBreaker
    query = LLMCircuitBreaker.objects.filter(
        provider=provider, credential_fingerprint=fingerprint, generation=generation)
    if owner:
        query = query.filter(state="half_open", half_open_owner=owner)
    query.update(
        state="closed", failure_count=0, error_code="", opened_until=None,
        half_open_owner="", half_open_expires_at=None)


def _breaker_release(provider, fingerprint, generation, owner):
    """Give back an unused half-open probe so the next call may probe at once."""
    from mojo.apps.account.models import LLMCircuitBreaker
    LLMCircuitBreaker.objects.filter(
        provider=provider, credential_fingerprint=fingerprint, generation=generation,
        state="half_open", half_open_owner=owner).update(
            state="open", opened_until=timezone.now(), half_open_owner="",
            half_open_expires_at=None)


def _release_probe(provider, fingerprint, generation, owner):
    # The caller's own denial code wins over any failure here.
    if not owner:
        return
    try:
        _breaker_release(provider, fingerprint, generation, owner)
    except Exception:
        pass


def _breaker_failure(provider, fingerprint, generation, owner, code, policy):
    from mojo.apps.account.models import LLMCircuitBreaker
    with transaction.atomic():
        row = LLMCircuitBreaker.objects.select_for_update().filter(
            provider=provider, credential_fingerprint=fingerprint,
            generation=generation).first()
        if row is None or (owner and row.half_open_owner != owner):
            return
        row.failure_count += 1
        immediate = code == "provider_billing_exhausted"
        threshold = policy["breaker"]["server_failures"]
        if code == "provider_authentication":
            threshold = policy["breaker"]["auth_failures"]
        elif code == "provider_rate_limited":
            threshold = policy["breaker"]["rate_failures"]
        if immediate or row.failure_count >= threshold or owner:
            row.state = "open"
            row.generation += 1
            row.opened_until = timezone.now() + timezone.timedelta(
                seconds=policy["breaker"]["open_seconds"])
            row.half_open_owner = ""
            row.half_open_expires_at = None
        row.error_code = code
        row.save()
    if row.state == "open":
        _record_metrics(provider, "breaker", "open")
        _signal(provider, "breaker", "breaker_open")


def _context_fields(context):
    allowed = {"job_id", "incident_id", "conversation_id", "file_id", "operation_id",
               "group_id", "user_id"}
    if not isinstance(context, dict) or set(context) - allowed:
        _deny("context_invalid")
    result = {}
    for key in allowed - {"operation_id"}:
        value = context.get(key)
        if value is None:
            continue
        if key in ("group_id", "user_id"):
            # A group's cap is keyed on this id: a bool or a string is refused
            # rather than coerced.
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                _deny("context_invalid")
        elif not isinstance(value, (str, int)):
            _deny("context_invalid")
        result[key] = value
    return result


def _contains_image(value):
    if isinstance(value, dict):
        if value.get("type") == "image":
            return True
        if value.get("type") == "tool_use":
            # A model's tool arguments are JSON data, never content.
            return False
        return any(_contains_image(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_image(item) for item in value)
    return False


def _input_estimate(adapter, provider_name, messages, system, tools,
                    resolved_model, serialized):
    """Return (reserved_input, estimated_input, source) for one call.

    Anthropic text and tool calls reserve the provider's own count plus a
    margin, never more than the byte length. Everything else, and any count
    that fails, reserves the byte length exactly as before.
    """
    fallback = (len(serialized), 0, "bytes")
    if provider_name != "anthropic" or _contains_image(messages):
        return fallback
    try:
        count = adapter.count_input_tokens(
            messages, resolved_model, system=system, tools=tools,
            timeout=COUNT_TIMEOUT_SECONDS)
    except Exception:
        return fallback
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        return fallback
    margin = -(-count * (100 + ESTIMATE_MARGIN_PERCENT) // 100) + ESTIMATE_PAD_TOKENS
    return min(len(serialized), margin), count, "count"


def _tool_blocks(message):
    """The tool_use/tool_result block types one message carries."""
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return set()
    return {block.get("type") for block in content if isinstance(block, dict)
            and block.get("type") in ("tool_use", "tool_result")}


def _tool_rounds(messages):
    """Answered tool rounds since the newest question.

    A user message without a tool_result is a question and restarts the count,
    so steps from earlier, finished answers don't use up the limit (#15864).
    A note marked ``omitted`` stands for a tool_result and counts as one.
    A loop that adds questions itself is still bound by max_loop_calls.
    """
    rounds = 0
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        answered = "tool_result" in _tool_blocks(message) or any(
            isinstance(block, dict) and block.get("omitted") == "tool_result"
            for block in (content if isinstance(content, list) else []))
        rounds = rounds + 1 if answered else 0
    return rounds


def _tool_round_limit(provider_name, max_tool_rounds):
    """Bedrock always has a limit; Anthropic only when the caller sets one."""
    if max_tool_rounds is None:
        return BEDROCK_MAX_TOOL_ROUNDS if provider_name == "bedrock" else None
    if isinstance(max_tool_rounds, bool) or not isinstance(max_tool_rounds, int) \
            or not 1 <= max_tool_rounds <= MAX_TOOL_ROUNDS:
        _deny("loop_limit")
    return max_tool_rounds


def _required_capabilities(messages, tools, cache_enabled):
    required = {"text"}
    if tools:
        required.add("tools")
    if _contains_image(messages):
        required.add("images")
    if cache_enabled:
        required.add("prompt_cache")
    return required


def _candidate_envelopes(policy):
    """Return hard single-flight envelopes independent of policy concurrency."""
    shared = dict(policy["shared"])
    limits = dict(policy["features"]["configuration"])
    shared["concurrency"] = 1
    limits["concurrency"] = 1
    return shared, limits


def _admit(messages, system, tools, model, max_tokens, feature, operation,
           context, reasoning_effort="off", provider_factory=None, redis=None,
           policy_raw=None, stream=False, max_tool_rounds=None):
    """Every pre-dispatch guard, the permit and the started ledger, in order.

    Returns the admission a dispatch settles. Nothing here touches an SDK
    client or the network beyond Anthropic's free input count.
    """
    from mojo.apps.account.models import LLMRequest
    from mojo.helpers.llm_providers import get_provider
    from mojo.helpers.llm_providers.base import ProviderError

    policy = parse_policy(policy_raw)
    route = policy["routes"].get(feature)
    limits = policy["features"].get(feature)
    if route is None or limits is None:
        _blocked("", feature, "route_missing")
    provider_name = route["provider"]
    circuit, generation, breaker_owner = None, None, ""
    try:
        _policy_agreement(policy)
        if emergency_stopped():
            _deny("emergency_stopped")
        if not delegates_model(route) and model is not None and model != route["model"]:
            _deny("model_mismatch")
        if not isinstance(reasoning_effort, str) \
                or reasoning_effort not in REASONING_EFFORTS \
                or (provider_name == "anthropic" and reasoning_effort != "off") \
                or (provider_name == "bedrock" and
                    reasoning_effort not in route["reasoning_efforts"]):
            _deny("capability_unsupported")
        context = context or {}
        scalar_context = _context_fields(context)
        image_count = 0
        sized_messages = messages
        if _contains_image(messages) or _contains_image(system) \
                or _contains_image(tools):
            if "images" not in route["capabilities"]:
                _deny("capability_unsupported")
            from mojo.helpers.llm_images import ImageInputError, collect_images
            try:
                image_count, sized_messages = collect_images(
                    messages, system=system, tools=tools)
            except ImageInputError as err:
                _deny(err.code)
        # Image data is bounded by llm_images constants; the operator's byte
        # cap and the token reservation size the request with it blanked.
        serialized = json.dumps(
            {"messages": sized_messages, "system": system, "tools": tools},
            separators=(",", ":"), default=str).encode("utf-8")
        max_input = min(policy["shared"]["max_input_bytes"], limits["max_input_bytes"])
        if len(serialized) > max_input:
            _deny("input_too_large")
        output_cap = min(policy["shared"]["max_output_tokens"],
                         limits["max_output_tokens"])
        if provider_name == "bedrock":
            output_cap = min(output_cap, 65000)
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) \
                or max_tokens <= 0 or max_tokens > output_cap:
            _deny("output_too_large")
        credential = _credential(route)
        if not credential:
            _deny("credential_missing")
        fingerprint = credential_fingerprint(provider_name, credential)
        # Claude routes get their own circuit row; permits, budgets and the
        # ledger stay on the shared installation fingerprint.
        circuit = fingerprint
        if provider_name == "bedrock" and model_family(route["model"]) == "claude":
            circuit = credential_fingerprint(
                "bedrock", BEDROCK_CREDENTIAL_IDENTITY + ":claude")
        factory = provider_factory or get_provider
        if provider_name == "bedrock":
            adapter = factory(provider_name, region=route["region"])
        else:
            adapter = factory(provider_name, api_key=credential)
        if adapter is None:
            _deny("provider_unsupported")
        if provider_name == "bedrock":
            # Bedrock caches only on a route that declares prompt_cache, and
            # only where the caller marks it; the Anthropic setting below
            # does not reach Bedrock.
            cache_enabled = BEDROCK_CACHE_CAPABILITY in route["capabilities"]
        else:
            cache_enabled = bool(settings.get(
                "LLM_ADMIN_PROMPT_CACHE_ENABLED", True, kind="bool"))
        required = _required_capabilities(messages, tools, cache_enabled)
        if not required.issubset(set(route["capabilities"])) \
                or any(not adapter.supports(item) for item in required):
            _deny("capability_unsupported")
        if stream and not adapter.supports("stream"):
            _deny("capability_unsupported")
        # Converse refuses tool turns without a tool configuration; refuse
        # them here, before any reservation, instead of after dispatch.
        if provider_name == "bedrock" and not tools and isinstance(messages, list) \
                and any(_tool_blocks(message) for message in messages):
            _deny("capability_unsupported")
        round_limit = _tool_round_limit(provider_name, max_tool_rounds)
        if round_limit is not None and _tool_rounds(messages) > round_limit:
            _deny("loop_limit")
        # A transcript can be trimmed; the operation counter cannot. A Bedrock
        # tool loop must share one operation id so max_loop_calls binds it.
        if provider_name == "bedrock" and tools and not context.get("operation_id"):
            _deny("operation_invalid")
        # Refuse a malformed request before it reserves anything or touches
        # the circuit; only the Bedrock adapter offers this check.
        check_request = getattr(adapter, "check_request", None)
        if provider_name == "bedrock" and check_request is not None:
            try:
                check_request(
                    messages=messages, model=route["model"], max_tokens=max_tokens,
                    system=system, tools=tools, reasoning_effort=reasoning_effort,
                    timeout=min(policy["shared"]["timeout_seconds"],
                                limits["timeout_seconds"]),
                    cache_enabled=cache_enabled)
            except ProviderError as err:
                # No ledger row exists yet; the log keeps which check refused.
                if err.detail:
                    logger.warning(
                        f"LLM request refused before dispatch {provider_name} "
                        f"{feature}: {err.detail}")
                _deny("provider_rejected")
        redis = redis or get_connection()
        resolved_model = route["model"]
        if delegates_model(route):
            selection = model_selection_state(
                policy, refresh=True, credential=credential, redis=redis,
                loader=lambda: discover_models(
                    expected_policy_hash=policy["hash"],
                    expected_fingerprint=fingerprint,
                    provider_factory=factory, redis=redis, policy_raw=policy_raw))
            resolved_model = selection["effective"]
            if not resolved_model:
                _deny(selection["discovery"]["error_code"] or "catalogue_unavailable")
            # Discovery may span several requests; prove current controls again
            # before the actual inference permit and durable message ledger.
            _policy_agreement(policy)
            if emergency_stopped():
                _deny("emergency_stopped")
            if _credential(route) != credential:
                _deny("credential_mismatch")
        if model is not None and model != resolved_model:
            _deny("model_mismatch")
        operation_id = context.get("operation_id") or secrets.token_hex(16)
        _count_operation(
            redis, provider_name, fingerprint, feature, operation_id,
            policy["shared"], limits)
        generation, breaker_owner = _breaker_lease(
            provider_name, circuit, policy)
        reserved_input, estimated_input, estimate_source = _input_estimate(
            adapter, provider_name, messages, system, tools, resolved_model,
            serialized)
        reserved_tokens = reserved_input + max_tokens
        if image_count and provider_name == "bedrock":
            reserved_tokens += image_count * image_reserved_tokens(route["model"])
        elif image_count:
            from mojo.helpers.llm_images import IMAGE_RESERVED_TOKENS
            reserved_tokens += image_count * IMAGE_RESERVED_TOKENS
        # A group with a cap on this feature adds its two monthly counters to
        # the same atomic permit; no group, or no cap, changes nothing.
        now = int(time.time())
        extra, seed = _group_permit(
            redis, feature, scalar_context.get("group_id"), reserved_tokens, now)
        permit = acquire_permit(
            redis, provider_name, fingerprint, feature, policy["shared"],
            limits, reserved_tokens, now=now, extra=extra, seed=seed)
        _record_burn(
            provider_name, feature, reserved_tokens, policy["shared"], limits)
    except LLMSafetyError as err:
        _release_probe(provider_name, circuit, generation, breaker_owner)
        _blocked(provider_name, feature, err.code, retry_after=err.retry_after)

    started = time.monotonic()
    try:
        ledger = LLMRequest.objects.create(
            feature=feature, operation=str(operation)[:64], provider=provider_name,
            model=resolved_model, credential_fingerprint=fingerprint,
            policy_hash=policy["hash"], reserved_tokens=reserved_tokens,
            estimated_input_tokens=estimated_input, estimate_source=estimate_source,
            **scalar_context)
    except Exception:
        release_permit(redis, permit)
        _release_probe(provider_name, circuit, generation, breaker_owner)
        _blocked(provider_name, feature, "ledger_unavailable")
    call_kwargs = dict(
        messages=messages, system=system, tools=tools, model=resolved_model,
        max_tokens=max_tokens, cache_enabled=cache_enabled,
        timeout=min(policy["shared"]["timeout_seconds"], limits["timeout_seconds"]))
    if provider_name == "bedrock":
        call_kwargs["reasoning_effort"] = reasoning_effort
    return {
        "policy": policy, "feature": feature, "provider": provider_name,
        "fingerprint": fingerprint, "circuit": circuit, "adapter": adapter,
        "redis": redis,
        "resolved_model": resolved_model, "generation": generation,
        "breaker_owner": breaker_owner, "reserved_tokens": reserved_tokens,
        "permit": permit, "ledger": ledger, "started": started,
        "call_kwargs": call_kwargs,
    }


def _elapsed_ms(admission):
    return int((time.monotonic() - admission["started"]) * 1000)


def _unexpected_detail(err):
    """An unclassified failure's class name only: never its message."""
    return f"unexpected {type(err).__name__}"[:512]


def _log_rejection(ledger_id, provider, code, request_id, detail):
    """One warning carrying the provider's own reason; nothing without one."""
    if detail:
        logger.warning(
            f"LLM request {ledger_id} {provider} {code} {request_id}: {detail}")


def _bedrock_failed(admission, code, request_id="", usage=None, retry_after=None,
                    breaker="health", detail=""):
    """Settle a dispatched Bedrock failure, then raise its safe code.

    Validated usage reconciles the reservation; unknown spend keeps all of it.
    Only provider health failures count toward the circuit. ``breaker`` is
    "success" or "skip" when the failure says nothing about AWS's health.
    """
    from mojo.apps.account.models import LLMRequest
    from mojo.helpers.llm_providers.base import validated_usage

    provider_name = admission["provider"]
    if not isinstance(code, str) or code not in SAFE_CODES \
            or not code.startswith("provider_"):
        code = "provider_failed"
    failed_usage = validated_usage(usage)
    actual_tokens = sum(failed_usage.values()) if failed_usage is not None \
        else admission["reserved_tokens"]
    detail = detail if isinstance(detail, str) else ""
    fields = dict(
        status="failed", error_code=code,
        provider_request_id=str(request_id or "")[:128], error_detail=detail[:512],
        duration_ms=_elapsed_ms(admission), finished_at=timezone.now())
    if failed_usage is not None:
        fields.update(failed_usage)

    def record():
        if breaker == "health" and code in BEDROCK_HEALTH_FAILURES:
            _breaker_failure(
                provider_name, admission["circuit"], admission["generation"],
                admission["breaker_owner"], code, admission["policy"])
        elif breaker != "skip":
            _breaker_success(provider_name, admission["circuit"],
                             admission["generation"], admission["breaker_owner"])
        LLMRequest.objects.filter(pk=admission["ledger"].pk).update(**fields)
    try:
        _settle_and_record(admission["redis"], admission["permit"], actual_tokens, record)
    except Exception:
        _deny("provider_failed")
    _log_rejection(admission["ledger"].pk, provider_name, code, request_id,
                   fields["error_detail"])
    _record_metrics(provider_name, admission["feature"], "failed",
                    sum(failed_usage.values()) if failed_usage is not None else 0)
    _deny(code, retry_after=retry_after)


def _bedrock_unexpected(admission, detail=""):
    """An unclassified post-dispatch failure: unknown spend, not a health signal."""
    from mojo.apps.account.models import LLMRequest

    detail = detail[:512] if isinstance(detail, str) else ""

    def record():
        LLMRequest.objects.filter(pk=admission["ledger"].pk).update(
            status="failed", error_code="provider_failed", error_detail=detail,
            finished_at=timezone.now())
        _breaker_success(admission["provider"], admission["circuit"],
                         admission["generation"], admission["breaker_owner"])
    try:
        _settle_and_record(admission["redis"], admission["permit"],
                           admission["reserved_tokens"], record)
    except Exception:
        _deny("provider_failed")
    _log_rejection(admission["ledger"].pk, admission["provider"], "provider_failed",
                   "", detail)
    _record_metrics(admission["provider"], admission["feature"], "failed")
    _deny("provider_failed")


def _bedrock_cancelled(admission, usage=None, request_id="", healthy=False):
    """The caller stopped a dispatched stream. Never raises.

    Only a stream that already delivered provider events releases the
    circuit as healthy; a cancel cannot hide a provider that accepts and then
    hangs. Spend seen in the final metadata reconciles; otherwise the
    reservation stays.
    """
    from mojo.apps.account.models import LLMRequest
    from mojo.helpers.llm_providers.base import validated_usage

    seen = validated_usage(usage)
    actual_tokens = sum(seen.values()) if seen is not None else admission["reserved_tokens"]
    fields = dict(
        status="failed", error_code="cancelled",
        provider_request_id=str(request_id or "")[:128],
        duration_ms=_elapsed_ms(admission), finished_at=timezone.now())
    if seen is not None:
        fields.update(seen)

    def record():
        if healthy:
            _breaker_success(admission["provider"], admission["circuit"],
                             admission["generation"], admission["breaker_owner"])
        # A stream slower than repair_started's cutoff may already read
        # "unknown"; what it reported before the cancel is the truth.
        LLMRequest.objects.filter(
            pk=admission["ledger"].pk, status__in=("started", "unknown")).update(**fields)
    try:
        _settle_and_record(admission["redis"], admission["permit"], actual_tokens, record)
    except Exception:
        pass
    _record_metrics(admission["provider"], admission["feature"], "cancelled",
                    sum(seen.values()) if seen is not None else 0)


def _settle_success(admission, response):
    """Reconcile actual usage, close the circuit lease, finish the ledger."""
    from mojo.apps.account.models import LLMRequest

    provider_name = admission["provider"]
    usage = response.get("usage") or {}
    actual_tokens = sum(max(0, int(usage.get(key, 0) or 0)) for key in (
        "input_tokens", "output_tokens", "cache_read_input_tokens",
        "cache_creation_input_tokens"))

    def record():
        try:
            _breaker_success(provider_name, admission["circuit"],
                             admission["generation"], admission["breaker_owner"])
        except Exception:
            if provider_name == "bedrock":
                _deny("provider_failed")
            raise
        try:
            # A call slower than repair_started's cutoff may already read
            # "unknown"; finishing it is the truth, and the ledger keeps what
            # the provider billed rather than the reservation.
            return LLMRequest.objects.filter(
                    pk=admission["ledger"].pk, status__in=("started", "unknown")).update(
                status="succeeded", error_code="", finished_at=timezone.now(),
                duration_ms=_elapsed_ms(admission),
                provider_request_id=str(response.get("id") or "")[:128],
                input_tokens=max(0, int(usage.get("input_tokens", 0) or 0)),
                output_tokens=max(0, int(usage.get("output_tokens", 0) or 0)),
                cache_read_input_tokens=max(
                    0, int(usage.get("cache_read_input_tokens", 0) or 0)),
                cache_creation_input_tokens=max(
                    0, int(usage.get("cache_creation_input_tokens", 0) or 0)))
        except Exception:
            if provider_name == "bedrock":
                _deny("provider_failed")
            raise
    updated = _settle_and_record(
        admission["redis"], admission["permit"], actual_tokens, record)
    if updated != 1:
        _blocked(provider_name, admission["feature"],
                 "provider_failed" if provider_name == "bedrock"
                 else "ledger_persistence_unknown")
    _record_metrics(provider_name, admission["feature"], "succeeded", actual_tokens)
    response["model"] = admission["resolved_model"]
    return response


def _execute(messages, system, tools, model, max_tokens, feature, operation,
             context, reasoning_effort="off", provider_factory=None, redis=None,
             policy_raw=None, max_tool_rounds=None):
    from mojo.apps.account.models import LLMRequest
    from mojo.helpers.llm_providers.base import ProviderError, validated_usage

    admission = _admit(
        messages, system, tools, model, max_tokens, feature, operation, context,
        reasoning_effort=reasoning_effort, provider_factory=provider_factory,
        redis=redis, policy_raw=policy_raw, max_tool_rounds=max_tool_rounds)
    provider_name = admission["provider"]
    try:
        response = admission["adapter"].call(**admission["call_kwargs"])
        if provider_name == "bedrock" and (
                not isinstance(response, dict) or
                validated_usage(response.get("usage")) is None):
            raise ProviderError("provider_rejected",
                                detail="the answer carries no valid usage")
    except ProviderError as err:
        if provider_name == "bedrock":
            _bedrock_failed(admission, err.code, err.request_id,
                            getattr(err, "usage", None),
                            getattr(err, "retry_after", None),
                            detail=getattr(err, "detail", ""))
        detail = getattr(err, "detail", "")

        def record():
            _breaker_failure(
                provider_name, admission["circuit"], admission["generation"],
                admission["breaker_owner"], err.code, admission["policy"])
            LLMRequest.objects.filter(pk=admission["ledger"].pk).update(
                status="failed", error_code=err.code,
                provider_request_id=err.request_id[:128], error_detail=detail,
                duration_ms=_elapsed_ms(admission), finished_at=timezone.now())
        _settle_and_record(admission["redis"], admission["permit"], 0, record)
        _log_rejection(admission["ledger"].pk, provider_name, err.code,
                       err.request_id, detail)
        _record_metrics(provider_name, feature, "failed")
        _deny(err.code, retry_after=getattr(err, "retry_after", None))
    except Exception as err:
        detail = _unexpected_detail(err)
        if provider_name == "bedrock":
            _bedrock_unexpected(admission, detail)
        _settle_and_record(
            admission["redis"], admission["permit"], 0,
            lambda: LLMRequest.objects.filter(pk=admission["ledger"].pk).update(
                status="failed", error_code="provider_failed", error_detail=detail,
                finished_at=timezone.now()))
        _log_rejection(admission["ledger"].pk, provider_name, "provider_failed", "",
                       detail)
        _breaker_failure(
            provider_name, admission["circuit"], admission["generation"],
            admission["breaker_owner"], "provider_failed", admission["policy"])
        _record_metrics(provider_name, feature, "failed")
        _deny("provider_failed")
    return _settle_success(admission, response)


def _in_event_loop():
    import asyncio
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class GuardedStream:
    """A dispatched provider stream that settles its admission exactly once.

    Settlement happens on the final event (actual usage), on a provider
    failure, or on cancel. The reading thread does the settling. close()
    from another thread only flags the cancel and interrupts the blocked
    read, so it never waits on the socket and never touches the database;
    close() with no read in progress settles the cancel itself.
    """

    def __init__(self, admission, provider_stream):
        self._admission = admission
        self._stream = provider_stream
        self._lock = threading.Lock()
        self._settled = False
        self._cancelled = False
        self._reading = False
        self.response = None

    def __iter__(self):
        return self

    def _claim(self):
        with self._lock:
            if self._settled:
                return False
            self._settled = True
            return True

    def _settle_cancel(self):
        if not self._claim():
            return
        try:
            self._stream.close()
        except Exception:
            pass
        _bedrock_cancelled(self._admission, getattr(self._stream, "usage", None),
                           getattr(self._stream, "request_id", ""),
                           healthy=bool(getattr(self._stream, "events_seen", 0)))

    def __next__(self):
        from mojo.helpers.llm_providers.base import ProviderError, validated_usage

        with self._lock:
            if self._settled:
                raise StopIteration
            self._reading = not self._cancelled
        if self._cancelled:
            self._settle_cancel()
            raise StopIteration
        error = None
        try:
            event = next(self._stream)
        except Exception as err:
            event, error = None, err
        with self._lock:
            self._reading = False
        if self._cancelled:
            self._settle_cancel()
            raise StopIteration
        if error is None and (not isinstance(event, dict) or event.get("type") != "final"):
            return event
        if not self._claim():
            raise StopIteration
        request_id = getattr(self._stream, "request_id", "")
        if isinstance(error, StopIteration):
            # A provider stream ends only through its final event.
            _bedrock_failed(self._admission, "provider_rejected", request_id,
                            getattr(self._stream, "usage", None),
                            detail="the stream ended without a final answer")
        if isinstance(error, ProviderError):
            breaker = "health"
            if getattr(error, "caller_stalled", False):
                # The deadline passed while the caller held the stream, not
                # while AWS was answering a read.
                breaker = "success" if getattr(self._stream, "events_seen", 0) else "skip"
            _bedrock_failed(self._admission, error.code, error.request_id or request_id,
                            getattr(error, "usage", None),
                            getattr(error, "retry_after", None), breaker=breaker,
                            detail=getattr(error, "detail", ""))
        if error is not None:
            try:
                self._stream.close()
            except Exception:
                pass
            _bedrock_unexpected(self._admission, _unexpected_detail(error))
        response = event.get("response")
        if not isinstance(response, dict) or \
                validated_usage(response.get("usage")) is None:
            _bedrock_failed(self._admission, "provider_rejected", request_id,
                            detail="the final answer carries no valid usage")
        self.response = _settle_success(self._admission, response)
        return {"type": "final", "response": self.response}

    def close(self):
        """Cancel. Idempotent and never raises.

        With a read in progress on another thread, or when called from an
        event loop, this only interrupts the read and the iterating thread
        settles on its next step. Otherwise it settles here (it writes the
        ledger, so that path is synchronous code).
        """
        with self._lock:
            if self._settled or self._cancelled:
                return
            self._cancelled = True
            reading = self._reading
        if reading or _in_event_loop():
            interrupt = getattr(self._stream, "interrupt", None)
            if interrupt is not None:
                try:
                    interrupt()
                except Exception:
                    pass
            return
        try:
            self._settle_cancel()
        except Exception:
            pass


def _execute_stream(messages, system, tools, model, max_tokens, feature, operation,
                    context, reasoning_effort="off", provider_factory=None, redis=None,
                    policy_raw=None, max_tool_rounds=None):
    """Admit, then dispatch; a refusal or pre-stream failure raises here."""
    from mojo.helpers.llm_providers.base import ProviderError

    admission = _admit(
        messages, system, tools, model, max_tokens, feature, operation, context,
        reasoning_effort=reasoning_effort, provider_factory=provider_factory,
        redis=redis, policy_raw=policy_raw, stream=True,
        max_tool_rounds=max_tool_rounds)
    try:
        provider_stream = admission["adapter"].stream(**admission["call_kwargs"])
    except ProviderError as err:
        _bedrock_failed(admission, err.code, err.request_id,
                        getattr(err, "usage", None), getattr(err, "retry_after", None),
                        detail=getattr(err, "detail", ""))
    except Exception as err:
        _bedrock_unexpected(admission, _unexpected_detail(err))
    return GuardedStream(admission, provider_stream)


def invoke(messages, system=None, tools=None, model=None, max_tokens=4096, *,
           feature, operation, context=None, reasoning_effort="off",
           max_tool_rounds=None):
    """The only production message execution entry point."""
    return _execute(
        messages, system, tools, model, max_tokens, feature, operation, context,
        reasoning_effort=reasoning_effort, max_tool_rounds=max_tool_rounds)


def invoke_stream(messages, system=None, tools=None, model=None, max_tokens=4096, *,
                  feature, operation, context=None, reasoning_effort="off",
                  max_tool_rounds=None):
    """The only production streamed execution entry point."""
    return _execute_stream(
        messages, system, tools, model, max_tokens, feature, operation, context,
        reasoning_effort=reasoning_effort, max_tool_rounds=max_tool_rounds)


def execute_guarded_for_test(messages, *, feature, operation="test", context=None,
                             system=None, tools=None, model=None, max_tokens=4,
                             reasoning_effort="off", max_tool_rounds=None,
                             provider_factory, redis, policy_raw):
    """Explicit test-only injection; every production guard still executes."""
    return _execute(
        messages, system, tools, model, max_tokens, feature, operation, context,
        reasoning_effort=reasoning_effort, provider_factory=provider_factory,
        redis=redis, policy_raw=policy_raw, max_tool_rounds=max_tool_rounds)


def stream_guarded_for_test(messages, *, feature, operation="test", context=None,
                            system=None, tools=None, model=None, max_tokens=4,
                            reasoning_effort="off", max_tool_rounds=None,
                            provider_factory, redis, policy_raw):
    """Streamed twin of execute_guarded_for_test; every guard still executes."""
    return _execute_stream(
        messages, system, tools, model, max_tokens, feature, operation, context,
        reasoning_effort=reasoning_effort, provider_factory=provider_factory,
        redis=redis, policy_raw=policy_raw, max_tool_rounds=max_tool_rounds)


def _acquire_embed_permit(redis, feature, group_id, caps, reserved_tokens, now=None):
    """One permit through ACQUIRE_LUA for a counted embeddings call.

    The group's two lease keys (concurrency not limited) and its two monthly
    counters are the only keys: no provider window applies to embeddings.
    """
    now = int(now or time.time())
    extra, seed = _group_counters(redis, feature, group_id, caps, reserved_tokens, now)
    base = f"mojo:llm:group:{group_id}"
    keys = [f"{base}:leases", f"{base}:leases:{feature}"]
    owner = secrets.token_hex(16)
    args = [owner, str(now), str(now + EMBED_LEASE_SECONDS), str(UNLIMITED),
            str(UNLIMITED)]
    required = len(keys) + 1
    keys.extend(key for key, _amount, _cap, _ttl in extra)
    args.extend(_counted_args(extra))
    args.append(str(EMBED_LEASE_SECONDS + 60))
    args.append(str(required))
    result, code = _run_acquire(redis, keys, args, seed)
    if int(result[0]) != 1:
        if code != "budget":
            _deny("concurrency_exhausted")
        _deny("group_cap_reached", retry_after=_seconds_to_month_end(now))
    return {"keys": keys, "owner": owner, "reserved_tokens": reserved_tokens}


def guarded_embed(provider, texts, feature, group_id=None, user_id=None, *,
                  redis=None, now=None):
    """The counted embeddings call: the stop, a group's cap, the ledger, the call.

    ``provider`` is an embeddings provider with ``embed_counted(texts)``. One
    call is one request whatever the number of texts; it reserves
    ``len(text) // 3 + 1`` tokens per text and settles at the provider's own
    count. A failure keeps the whole reservation counted, because the texts
    before the failing one were already sent. Refusals raise LLMSafetyError.
    """
    from mojo.apps.account.models import LLMRequest
    from mojo.helpers.llm import HOST_FEATURE_PATTERN

    provider_name = str(getattr(provider, "name", "") or "unknown")[:32]
    model = str(getattr(provider, "model_id", "") or "")[:128]
    texts = list(texts)
    permit = None
    try:
        if not isinstance(feature, str) or not HOST_FEATURE_PATTERN.fullmatch(feature):
            _deny("context_invalid")
        scalar_context = _context_fields(
            {key: value for key, value in (("group_id", group_id), ("user_id", user_id))
             if value is not None})
        if not texts:
            return []
        if emergency_stopped():
            _deny("emergency_stopped")
        reserved_tokens = sum(len(text) // 3 + 1 for text in texts)
        group = scalar_context.get("group_id")
        caps = _group_caps(feature, group) if group is not None else None
        if caps is not None:
            redis = redis or get_connection()
            permit = _acquire_embed_permit(
                redis, feature, group, caps, reserved_tokens, now)
    except LLMSafetyError as err:
        _blocked(provider_name, feature, err.code, retry_after=err.retry_after)

    started = time.monotonic()
    try:
        ledger = LLMRequest.objects.create(
            feature=feature, operation=EMBED_OPERATION, provider=provider_name,
            model=model, credential_fingerprint="", policy_hash="",
            reserved_tokens=reserved_tokens, **scalar_context)
    except Exception:
        if permit is not None:
            release_permit(redis, permit)
        _blocked(provider_name, feature, "ledger_unavailable")
    try:
        vectors, tokens = provider.embed_counted(texts)
    except Exception as err:
        detail = _unexpected_detail(err)
        try:
            _settle_and_record(
                redis, permit, reserved_tokens,
                lambda: LLMRequest.objects.filter(pk=ledger.pk).update(
                    status="failed", error_code="provider_failed", error_detail=detail,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    finished_at=timezone.now()))
        except Exception:
            pass
        _record_metrics(provider_name, feature, "failed")
        _deny("provider_failed")
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
        # A count the provider did not give: the spend is unknown.
        tokens = reserved_tokens
    try:
        # A batch slower than repair_started's cutoff may already read
        # "unknown"; finishing it is the truth.
        updated = _settle_and_record(
            redis, permit, tokens,
            lambda: LLMRequest.objects.filter(
                pk=ledger.pk, status__in=("started", "unknown")).update(
                    status="succeeded", error_code="", input_tokens=tokens,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    finished_at=timezone.now()))
    except Exception:
        updated = 0
    if updated != 1:
        _blocked(provider_name, feature, "ledger_persistence_unknown")
    _record_metrics(provider_name, feature, "succeeded", tokens)
    return vectors


def _fixed_configuration_probe_core(actor, credential, identity, operation):
    """Run the module-owned text-only four-token configuration probe.

    This is deliberately not parameterized with messages, tools, system,
    model, capabilities, or output size. The sole stopped-state exception is
    selected by the private candidate wrapper below.
    """
    from mojo.apps.account.models import LLMRequest
    from mojo.helpers.llm_providers import get_provider
    from mojo.helpers.llm_providers.base import ProviderError

    recovery_probe = identity == "candidate-installation"
    if recovery_probe:
        # Authority is proved before policy, Redis, ledger, or provider work.
        # Thus even a malformed installation cannot expose the stopped-state
        # exception to an unauthorised caller.
        from mojo.apps.account.services import system_settings
        system_settings.require_system_admin(actor)
    policy = parse_policy()
    feature = "configuration"
    route = policy["routes"].get(feature)
    limits = policy["features"].get(feature)
    provider = route["provider"] if route else ""
    try:
        if route is None or limits is None:
            _deny("route_missing")
        if provider != "anthropic":
            _deny("provider_unsupported")
        _policy_agreement(policy)
        if not recovery_probe and emergency_stopped():
            _deny("emergency_stopped")
        if not isinstance(credential, str) or not credential.strip():
            _deny("credential_missing")
        fingerprint = credential_fingerprint(provider, credential)
        adapter = get_provider(provider, api_key=credential)
        if adapter is None or "text" not in route["capabilities"] \
                or not adapter.supports("text"):
            _deny("capability_unsupported")
        redis = get_connection()
        shared = dict(policy["shared"])
        feature_limits = dict(limits)
        if recovery_probe:
            # Candidate recovery is a single installation-wide lane even
            # when the configured shared/feature concurrency is larger.
            shared, feature_limits = _candidate_envelopes(policy)
        operation_id = secrets.token_hex(16)
        _count_operation(redis, provider, identity, feature, operation_id,
                         shared, feature_limits)
        generation, breaker_owner = _breaker_lease(provider, fingerprint, policy)
        prompt = [{"role": "user", "content": "Reply OK"}]
        serialized = json.dumps(
            {"messages": prompt, "system": None, "tools": None},
            separators=(",", ":")).encode("utf-8")
        if len(serialized) > min(shared["max_input_bytes"],
                                 feature_limits["max_input_bytes"]):
            _deny("input_too_large")
        if 4 > min(shared["max_output_tokens"],
                   feature_limits["max_output_tokens"]):
            _deny("output_too_large")
        reserved_tokens = len(serialized) + 4
        permit = acquire_permit(
            redis, provider, identity, feature, shared, feature_limits,
            reserved_tokens)
    except LLMSafetyError as err:
        _blocked(provider, feature, err.code, retry_after=err.retry_after)

    try:
        ledger = LLMRequest.objects.create(
            feature=feature, operation=operation, provider=provider,
            model=route["model"], credential_fingerprint=fingerprint,
            policy_hash=policy["hash"], reserved_tokens=reserved_tokens)
    except Exception:
        release_permit(redis, permit)
        _blocked(provider, feature, "ledger_unavailable")
    started = time.monotonic()
    try:
        response = adapter.call(
            messages=prompt, system=None, tools=None, model=route["model"],
            max_tokens=4, cache_enabled=False,
            timeout=min(shared["timeout_seconds"],
                        feature_limits["timeout_seconds"]))
    except ProviderError as err:
        _breaker_failure(
            provider, fingerprint, generation, breaker_owner, err.code, policy)
        LLMRequest.objects.filter(pk=ledger.pk).update(
            status="failed", error_code=err.code,
            provider_request_id=err.request_id[:128],
            error_detail=getattr(err, "detail", ""), finished_at=timezone.now())
        _log_rejection(ledger.pk, provider, err.code, err.request_id,
                       getattr(err, "detail", ""))
        release_permit(redis, permit)
        _deny(err.code, retry_after=getattr(err, "retry_after", None))
    except Exception as err:
        _breaker_failure(
            provider, fingerprint, generation, breaker_owner,
            "provider_failed", policy)
        LLMRequest.objects.filter(pk=ledger.pk).update(
            status="failed", error_code="provider_failed",
            error_detail=_unexpected_detail(err), finished_at=timezone.now())
        release_permit(redis, permit)
        _deny("provider_failed")
    usage = response.get("usage") or {}
    actual_tokens = sum(max(0, int(usage.get(key, 0) or 0)) for key in (
        "input_tokens", "output_tokens", "cache_read_input_tokens",
        "cache_creation_input_tokens"))
    release_permit(redis, permit, actual_tokens=actual_tokens)
    _breaker_success(provider, fingerprint, generation, breaker_owner)
    updated = LLMRequest.objects.filter(pk=ledger.pk, status="started").update(
        status="succeeded", finished_at=timezone.now(),
        duration_ms=int((time.monotonic() - started) * 1000),
        input_tokens=max(0, int(usage.get("input_tokens", 0) or 0)),
        output_tokens=max(0, int(usage.get("output_tokens", 0) or 0)))
    if updated != 1:
        _blocked(provider, feature, "ledger_persistence_unknown")
    return True


def _fixed_configuration_probe(actor, credential, identity, operation):
    """Fixed probe; candidate recovery re-proves actor authority in the core."""
    return _fixed_configuration_probe_core(actor, credential, identity, operation)


def _candidate_audit_requested(actor):
    """Durably record authority before the stopped-state exception can spend."""
    try:
        row = actor.log(
            "LLM candidate recovery probe outcome=requested",
            "llm:candidate_probe")
    except Exception:
        _deny("safety_unavailable")
    if row is None or not getattr(row, "pk", None):
        _deny("safety_unavailable")
    return row


def _candidate_audit_outcome(row, outcome):
    """Finish the one actor-linked audit row with a bounded safe outcome."""
    outcome = "accepted" if outcome == "accepted" else "rejected"
    try:
        updated = type(row).objects.filter(pk=row.pk).update(
            log=f"LLM candidate recovery probe outcome={outcome}")
    except Exception:
        _deny("safety_unavailable")
    if updated != 1:
        _deny("safety_unavailable")


def verify_candidate(actor, candidate):
    """Owner-authorized fixed recovery probe; the only stopped exception."""
    from mojo.apps.account.services import system_settings
    system_settings.require_system_admin(actor)
    if not isinstance(candidate, str) or not candidate.strip() \
            or candidate != candidate.strip() or len(candidate) > 4096 \
            or any(char.isspace() for char in candidate):
        _deny("credential_missing")
    audit = _candidate_audit_requested(actor)
    try:
        result = _fixed_configuration_probe(
            actor, candidate, "candidate-installation", "candidate_key_probe")
    except Exception:
        _candidate_audit_outcome(audit, "rejected")
        raise
    _candidate_audit_outcome(audit, "accepted")
    return result


def verify_stored_key(target="admin"):
    """Verify exactly one stored target, never falling back or bypassing stop."""
    if target not in {"admin", "handler"}:
        _deny("operation_invalid")
    key = "LLM_ADMIN_API_KEY" if target == "admin" else "LLM_HANDLER_API_KEY"
    credential = settings.get(key, None)
    if not credential:
        _deny("credential_missing")
    fingerprint = credential_fingerprint("anthropic", credential)
    return _fixed_configuration_probe(
        None, credential, fingerprint, f"stored_{target}_key_probe")


def _discover_models_page(*, after_id, operation_id, deadline,
                          expected_policy_hash=None, expected_fingerprint=None,
                          provider_factory=None, redis=None, policy_raw=None):
    """Each page independently proves policy, stop, credential, budget and ledger."""
    from mojo.apps.account.models import LLMRequest
    from mojo.helpers.llm_providers import get_provider
    from mojo.helpers.llm_providers.base import ProviderError

    policy = parse_policy(policy_raw)
    feature = "model_discovery"
    route = policy["routes"].get(feature)
    limits = policy["features"].get(feature)
    provider = route["provider"] if route else ""
    try:
        if route is None or limits is None:
            _deny("route_missing")
        if provider != "anthropic":
            _deny("provider_unsupported")
        if expected_policy_hash is not None and policy["hash"] != expected_policy_hash:
            _deny("policy_mixed")
        _policy_agreement(policy)
        if emergency_stopped():
            _deny("emergency_stopped")
        credential = _credential(route)
        fingerprint = credential_fingerprint(provider, credential)
        if expected_fingerprint is not None and fingerprint != expected_fingerprint:
            _deny("credential_mismatch")
        adapter = (provider_factory or get_provider)(provider, api_key=credential)
        if adapter is None or "models" not in route["capabilities"] \
                or not adapter.supports("models"):
            _deny("capability_unsupported")
        redis = redis or get_connection()
        _count_operation(
            redis, provider, fingerprint, feature, operation_id,
            policy["shared"], limits)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _deny("provider_timeout")
        generation, owner = _breaker_lease(provider, fingerprint, policy)
        permit = acquire_permit(
            redis, provider, fingerprint, feature, policy["shared"], limits, 1)
        _record_burn(provider, feature, 1, policy["shared"], limits)
    except LLMSafetyError as err:
        _blocked(provider, feature, err.code, retry_after=err.retry_after)
    try:
        ledger = LLMRequest.objects.create(
            feature=feature, operation="model_discovery", provider=provider,
            model=route["model"], credential_fingerprint=fingerprint,
            policy_hash=policy["hash"], reserved_tokens=1, job_id=operation_id)
    except Exception:
        release_permit(redis, permit)
        _blocked(provider, feature, "ledger_unavailable")
    started = time.monotonic()
    try:
        models = adapter.list_models_page(after_id=after_id, timeout=min(
            deadline - time.monotonic(), policy["shared"]["timeout_seconds"],
            limits["timeout_seconds"]))
    except ProviderError as err:
        _breaker_failure(provider, fingerprint, generation, owner, err.code, policy)
        LLMRequest.objects.filter(pk=ledger.pk).update(
            status="failed", error_code=err.code,
            error_detail=getattr(err, "detail", ""), finished_at=timezone.now())
        _log_rejection(ledger.pk, provider, err.code, err.request_id,
                       getattr(err, "detail", ""))
        release_permit(redis, permit)
        _deny(err.code, retry_after=getattr(err, "retry_after", None))
    except Exception as err:
        _breaker_failure(
            provider, fingerprint, generation, owner, "provider_failed", policy)
        LLMRequest.objects.filter(pk=ledger.pk).update(
            status="failed", error_code="provider_failed",
            error_detail=_unexpected_detail(err), finished_at=timezone.now())
        release_permit(redis, permit)
        _deny("provider_failed")
    release_permit(redis, permit)
    _breaker_success(provider, fingerprint, generation, owner)
    updated = LLMRequest.objects.filter(pk=ledger.pk, status="started").update(
        status="succeeded", finished_at=timezone.now(),
        duration_ms=int((time.monotonic() - started) * 1000))
    if updated != 1:
        _deny("ledger_persistence_unknown")
    _record_metrics(provider, feature, "succeeded")
    return models


def discover_models(*, expected_policy_hash=None, expected_fingerprint=None,
                    provider_factory=None, redis=None, policy_raw=None):
    """Complete catalogue, at most five separately guarded pages in 20 seconds."""
    policy = parse_policy(policy_raw)
    limits = policy["features"].get("model_discovery")
    route = policy["routes"].get("model_discovery")
    if limits is None or route is None:
        _deny("route_missing")
    if route["provider"] != "anthropic":
        _deny("provider_unsupported")
    if expected_fingerprint is None:
        expected_fingerprint = credential_fingerprint("anthropic", _credential(route))
    deadline = time.monotonic() + min(
        20, policy["shared"]["timeout_seconds"], limits["timeout_seconds"])
    operation_id = secrets.token_hex(16)
    rows, seen, after_id = [], set(), None
    from mojo.helpers.llm_catalogue import model_id
    for page_number in range(5):
        page = _discover_models_page(
            after_id=after_id, operation_id=operation_id, deadline=deadline,
            expected_policy_hash=expected_policy_hash or policy["hash"],
            expected_fingerprint=expected_fingerprint, provider_factory=provider_factory,
            redis=redis, policy_raw=policy_raw)
        if time.monotonic() > deadline:
            _deny("provider_timeout")
        if not isinstance(page, dict) or not isinstance(page.get("data"), list) \
                or len(page["data"]) > 100 or type(page.get("has_more")) is not bool:
            _deny("catalogue_incomplete")
        rows.extend(page["data"])
        if not page["has_more"]:
            return rows
        cursor = page.get("last_id")
        if not page["data"] or not model_id(cursor) or cursor in seen:
            _deny("catalogue_incomplete")
        seen.add(cursor)
        after_id = cursor
    _deny("catalogue_incomplete")


def repair_started(max_age_seconds=300, limit=100):
    from mojo.apps.account.models import LLMRequest
    cutoff = timezone.now() - timezone.timedelta(seconds=max_age_seconds)
    ids = list(LLMRequest.objects.filter(
        status="started", created__lt=cutoff).order_by("created").values_list(
            "pk", flat=True)[:max(1, min(int(limit), 500))])
    if not ids:
        return 0
    return LLMRequest.objects.filter(pk__in=ids, status="started").update(
        status="unknown", error_code="persistence_unknown", finished_at=timezone.now())


def repair_started_job(job):
    repaired = repair_started()
    job.add_log(f"Marked {repaired} uncertain LLM request(s) for inspection")


def aggregate_state(hours=24):
    from django.db.models import Count, Sum
    from mojo.apps.account.models import LLMCircuitBreaker, LLMRequest
    bounded_hours = min(max(int(hours), 1), 168)
    cutoff = timezone.now() - timezone.timedelta(hours=bounded_hours)
    requests = list(LLMRequest.objects.filter(created__gte=cutoff).values(
        "provider", "feature", "status").annotate(
            requests=Count("id"), input_tokens=Sum("input_tokens"),
            output_tokens=Sum("output_tokens")).order_by(
                "provider", "feature", "status")[:200])
    breakers = list(LLMCircuitBreaker.objects.values(
        "provider", "state", "error_code").annotate(count=Count("id")).order_by(
            "provider", "state", "error_code")[:100])
    return {"hours": bounded_hours, "requests": requests, "breakers": breakers}


class PolicyChangedError(Exception):
    """The deployed policy is not the one the caller summarized."""


def _activated_policy(rows):
    """The recorded activated policy from its rows, or None when absent/unusable."""
    if len(rows) != 1:
        return None
    value = rows[0].get_value()
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None
    return value if isinstance(value, dict) else None


def _raw_policy(policy):
    return {key: value for key, value in policy.items() if key != "hash"}


def _same(a, b):
    """Constant-time equality that never raises: bytes, so any text compares."""
    return secrets.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


def _activation_state(hash_rows, record_rows, policy):
    """``(active, previous, mismatch)`` from the two protected rows.

    ``previous`` is the recorded policy only when its own hash equals the
    activated hash: a record left behind by an older release (which wrote the
    hash alone) or a repaired hash row is not a baseline, and ``mismatch`` says
    so.
    """
    expected = [str(row.get_value() or "").strip() for row in hash_rows]
    expected = expected[0] if len(expected) == 1 else ""
    active = bool(expected) and _same(expected, policy["hash"])
    recorded = _activated_policy(record_rows)
    previous = None
    if recorded is not None and expected and \
            _same(_canonical_hash(recorded), expected):
        previous = recorded
    return active, previous, recorded is not None and previous is None


def _summary(raw, active, previous, mismatch, done=False):
    """The TL;DR. ``done`` words it as an activation that just happened."""
    from mojo.apps.account.services import llm_policy_change
    if active and previous is not None:
        tldr = ("The deployed policy was already active; nothing changed." if done
                else "The deployed policy is already active; nothing changes.")
        return {"tldr": tldr, "changes": [], "first": False, "record_needed": False}
    if active:
        tldr = ("The deployed policy was already active; nothing changed. What it "
                "holds is now recorded, so the next change can be compared." if done
                else "The deployed policy is already active, but what it holds is "
                "not recorded yet. Activating it once changes nothing and lets the "
                "next change be compared.")
        return {"tldr": tldr, "changes": [], "first": True, "record_needed": not done}
    summary = llm_policy_change.describe(raw, previous)
    if mismatch:
        summary["tldr"] = summary["tldr"].replace(
            "No earlier policy was recorded to compare with.",
            "The saved record of the last activation did not match it, so this "
            "cannot be compared.")
    summary["record_needed"] = False
    return summary


def policy_change(actor):
    """Read-only: is the deployed policy active, and what would activating it change.

    Returns ``{"active", "hash", "tldr", "changes", "first", "record_needed"}``.
    ``record_needed`` means the policy is active but its contents were never
    recorded (an activation made by an older release): activate once to record
    it. Raises ``policy_invalid`` when the deployed policy does not parse,
    exactly as a guarded call would.
    """
    from mojo.apps.account.models import Setting
    from mojo.apps.account.services import system_settings
    system_settings.require_system_admin(actor)
    policy = parse_policy()
    # One query, so an activation committing in between cannot pair an old
    # hash with a new record.
    rows = list(Setting.objects.using("default").filter(
        group=None, key__in=(EXPECTED_POLICY_HASH_KEY, ACTIVATED_POLICY_KEY)
    ).order_by("pk"))
    active, previous, mismatch = _activation_state(
        [row for row in rows if row.key == EXPECTED_POLICY_HASH_KEY][:2],
        [row for row in rows if row.key == ACTIVATED_POLICY_KEY][:2], policy)
    return {"active": active, "hash": policy["hash"],
            **_summary(_raw_policy(policy), active, previous, mismatch)}


def _save_protected(Setting, key, value, group=None):
    rows = list(Setting.objects.select_for_update().filter(
        key=key, group=group).order_by("pk")[:2])
    row = rows[0] if rows else Setting(key=key, group=group, is_secret=False)
    row.is_secret = False
    row.set_value(value)
    row.save(_protected_writer=key, _skip_cache=True)
    if len(rows) > 1:
        Setting.objects.filter(key=key, group=group).exclude(pk=row.pk).delete()
    # robust: the rows are committed; a Redis failure must not report the
    # activation as failed, nor stop the other row's push.
    transaction.on_commit(row.push_to_cache, robust=True)


def activate_with_summary(actor, expected_hash=None, via="admin"):
    """Activate the deployed policy and say what that changed.

    Returns ``{"activated", "already_active", "hash", "tldr", "changes",
    "first"}``. The summary compares the deployed policy with the one recorded
    at the previous activation (``ACTIVATED_POLICY_KEY``), trusted only when
    its hash is the activated one; both rows are rewritten in one transaction,
    so an already-active activation records the contents and changes nothing
    else. With ``expected_hash`` the activation refuses (``PolicyChangedError``)
    unless that is the deployed hash, so a summary read on one node or before
    a deploy cannot approve a different policy.
    """
    from mojo.apps.account.models import Setting
    from mojo.apps.account.services import system_settings
    actor = system_settings.require_system_admin(actor)
    policy = parse_policy()
    if expected_hash is not None and not _same(str(expected_hash).strip(), policy["hash"]):
        raise PolicyChangedError(policy["hash"])
    raw = _raw_policy(policy)
    with transaction.atomic():
        lock = Setting.objects.select_for_update().filter(group=None).order_by("pk")
        record_rows = list(lock.filter(key=ACTIVATED_POLICY_KEY)[:2])
        hash_rows = list(lock.filter(key=EXPECTED_POLICY_HASH_KEY)[:2])
        already, previous, mismatch = _activation_state(hash_rows, record_rows, policy)
        summary = _summary(raw, already, previous, mismatch, done=True)
        summary.pop("record_needed", None)
        _save_protected(Setting, EXPECTED_POLICY_HASH_KEY, policy["hash"])
        _save_protected(Setting, ACTIVATED_POLICY_KEY, json.dumps(raw, sort_keys=True))
    try:
        actor.log(f"LLM safety policy {policy['hash'][:12]} activated via {via}: "
                  f"{summary['tldr']}"[:1000], "llm:policy_activated")
    except Exception:
        pass
    return {"activated": True, "already_active": already, "hash": policy["hash"],
            **summary}


def activate_policy(actor):
    """Owner acknowledgment for a deployed policy hash (see activate_with_summary)."""
    activate_with_summary(actor)
    return True


def reset_breakers(actor, provider=None):
    from mojo.apps.account.models import LLMCircuitBreaker
    from mojo.apps.account.services import system_settings
    system_settings.require_system_admin(actor)
    rows = LLMCircuitBreaker.objects.all()
    if provider is not None:
        if provider not in {"anthropic", "bedrock", "google"}:
            raise ValueError("Unsupported provider")
        rows = rows.filter(provider=provider)
    count = rows.update(
        state="closed", failure_count=0, error_code="", opened_until=None,
        half_open_owner="", half_open_expires_at=None,
        generation=models.F("generation") + 1)
    try:
        actor.log(
            f"LLM circuit reset provider={provider or 'all'} count={count}",
            "llm:circuit_reset")
    except Exception:
        pass
    return count
