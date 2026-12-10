"""Installation policy, permit and ledger boundary for Google media requests."""

import os
import time

from django.db import transaction
from django.utils import timezone
from django.utils.module_loading import import_string

from mojo.apps.account.services import llm_safety as safety
from mojo.helpers.llm_providers import google_media as google
from mojo.helpers.settings import settings

OPERATIONS = frozenset({"generate_image", "edit_image", "generate_video", "edit_video"})
MODEL_RATES = {google.IMAGE_MODEL: (1500, 30000), google.VIDEO_MODEL: (1500, 12000)}
MAX_TIMEOUT = 180
GOOGLE_POOL_IDENTITY = "installation-google-media"
DUPLICATE_WINDOW_SECONDS = 86400
_HEALTH_ERRORS = frozenset({
    "provider_authentication", "provider_billing_exhausted", "provider_rate_limited",
    "provider_timeout", "provider_unavailable", "provider_failed",
})


def _config(feature, operation, config, credential):
    if not isinstance(config, dict) or config.get("enabled") is not True \
            or config.get("paid_service") is not True:
        safety._deny("media_disabled")
    if type(config.get("share_text_budget", False)) is not bool:
        safety._deny("policy_invalid")
    if not isinstance(feature, str):
        safety._deny("route_missing")
    allowed = config.get("features")
    operations = allowed.get(feature) if isinstance(allowed, dict) else None
    if not isinstance(operations, (list, tuple)) or not operations \
            or any(not isinstance(item, str) or item not in OPERATIONS for item in operations) \
            or operation not in operations:
        safety._deny("media_disabled")
    if not isinstance(credential, str) or not 0 < len(credential) <= 256 \
            or not credential.isascii() or not credential.isprintable() or any(char.isspace() for char in credential):
        safety._deny("credential_missing")


def _admit(policy, feature, operation, model, context, credential, input_bytes,
           config, redis, pool_credential):
    from mojo.apps.account.models import LLMRequest

    shared, limits = policy["shared"], policy["features"][feature]
    if input_bytes > min(shared["max_input_bytes"], limits["max_input_bytes"]):
        safety._deny("input_too_large")
    # Google cannot enforce the policy's output limit per request. Assume the
    # entire documented output allowance, including thought tokens.
    # An installation may explicitly budget generated images/video separately
    # from text output. Shared rolling token permits still reserve the complete
    # provider maximum, and the per-request currency limit remains mandatory.
    max_output = config.get("max_output_tokens", min(shared["max_output_tokens"], limits["max_output_tokens"]))
    if type(max_output) is not int or max_output < 1:
        safety._deny("policy_invalid")
    if google.OUTPUT_TOKENS > max_output:
        safety._deny("output_too_large")
    input_rate, highest_output_rate = MODEL_RATES[model]
    cost = google.INPUT_TOKENS * input_rate + google.OUTPUT_TOKENS * highest_output_rate
    declared_limit = config.get("max_request_nano_usd")
    if type(declared_limit) is not int or not 0 < declared_limit or cost > declared_limit:
        safety._deny("request_exceeds_budget")

    context = context if context is not None else {}
    scalar_context = safety._context_fields(context)
    operation_id = context.get("operation_id")
    if operation_id is not None and (not isinstance(operation_id, str) or not 0 < len(operation_id) <= 128
                                     or not operation_id.isascii() or not operation_id.isprintable()
                                     or not operation_id.strip()):
        safety._deny("operation_invalid")
    if not transaction.get_autocommit(using="default"):
        # An outer rollback could erase the only receipt after Google billed.
        safety._deny("ledger_unavailable")
    fingerprint = safety.credential_fingerprint(google.PROVIDER, credential)
    if config.get("share_text_budget"):
        route = policy["routes"][feature]
        pool_provider, pool_identity = route["provider"], pool_credential(route)
    else:
        pool_provider, pool_identity = google.PROVIDER, GOOGLE_POOL_IDENTITY
    pool = safety.credential_fingerprint(pool_provider, pool_identity)
    generation, owner = safety._breaker_lease(google.PROVIDER, fingerprint, policy)
    permit = None
    try:
        reserve = google.INPUT_TOKENS + google.OUTPUT_TOKENS
        now = int(time.time())
        extra, seed = safety._group_permit(redis, feature, scalar_context.get("group_id"), reserve, now)
        permit = safety.acquire_permit(redis, pool_provider, pool, feature, shared, limits,
                                       reserve, now=now, extra=extra, seed=seed)
        if operation_id is not None:
            scope = f"{feature}:{scalar_context.get('group_id')}:{scalar_context.get('user_id')}"
            digest = safety.credential_fingerprint(scope, operation_id)
            try:
                first = redis.set(f"mojo:llm:google:media-attempt:{digest}", 1, nx=True, ex=DUPLICATE_WINDOW_SECONDS)
            except Exception:
                safety._deny("permit_unavailable")
            if not first:
                safety._deny("media_duplicate")
        safety._record_burn(google.PROVIDER, feature, reserve, shared, limits)
        try:
            ledger = LLMRequest.objects.using("default").create(
                feature=feature, operation=operation, provider=google.PROVIDER, model=model,
                credential_fingerprint=fingerprint, policy_hash=policy["hash"], reserved_tokens=reserve,
                estimate_source="model_limit", **scalar_context)
        except Exception:
            safety._deny("ledger_unavailable")
    except BaseException:
        if permit is not None:
            safety.release_permit(redis, permit)
        safety._release_probe(google.PROVIDER, fingerprint, generation, owner)
        raise

    return {
        "policy": policy, "permit": permit, "redis": redis, "ledger": ledger,
        "fingerprint": fingerprint, "generation": generation, "owner": owner,
        "started": time.monotonic(), "seconds": min(shared["timeout_seconds"], limits["timeout_seconds"], MAX_TIMEOUT),
    }


def _finish(admission, code, usage=None, *, dispatched=True):
    from mojo.apps.account.models import LLMRequest

    provider = google.PROVIDER
    ledger = admission["ledger"]
    circuit = (provider, admission["fingerprint"], admission["generation"], admission["owner"])
    fields = {
        "status": "unknown", "error_code": code or "usage_unmeasured",
        "finished_at": timezone.now(),
        "duration_ms": int((time.monotonic() - admission["started"]) * 1000),
    }
    actual = ledger.reserved_tokens
    if not dispatched:
        actual = 0
        fields.update(status="failed", input_tokens=0, output_tokens=0)
    elif usage is not None:
        inputs, outputs, thoughts = usage
        actual = inputs + outputs + thoughts
        fields.update(status="succeeded", error_code="", input_tokens=inputs, output_tokens=outputs + thoughts)

    def record():
        updated = LLMRequest.objects.using("default").filter(
            pk=ledger.pk, status__in=("started", "unknown")).update(**fields, modified=fields["finished_at"])
        if updated != 1:
            safety._deny("ledger_persistence_unknown")

    try:
        safety._settle_and_record(admission["redis"], admission["permit"], actual, record)
    except Exception:
        safety._release_probe(*circuit)
        safety._deny("ledger_persistence_unknown")
    try:
        # Finish the spend receipt even when breaker persistence is unavailable.
        # A rejection or malformed media answer does not signal service health.
        if code in _HEALTH_ERRORS:
            safety._breaker_failure(*circuit, code, admission["policy"])
        elif code is None or code == "provider_rejected":
            safety._breaker_success(*circuit)
        else:
            safety._release_probe(*circuit)
    except Exception:
        safety._deny("ledger_persistence_unknown")
    safety._record_metrics(provider, ledger.feature, fields["status"], actual)


def _prepare(operation, prompt, reference, transparent, duration, probe):
    if operation.endswith("_image"):
        if type(transparent) is not bool:
            raise google.Refused("capability_unsupported")
        background = "transparent" if transparent else None
        if reference is not None:
            mime, data = reference
            data, _ = google.raster(data, mime)
            reference = mime, data
        body = google.image_payload(prompt, reference, background)
        return body, lambda reply: google.image_result(reply, transparent)
    google._validate_prompt(prompt)
    animate = operation == "generate_video" and reference is not None
    if animate:
        if not isinstance(reference, tuple) or len(reference) != 2:
            raise google.Refused("invalid_image")
        mime, data = reference
        clean, _ = google.raster(data, mime)
        reference = mime, clean
    elif reference is not None:
        mime, data = reference
        google.validate_video(data, mime, google.MAX_VIDEO_SECONDS, probe=probe)
    body = google.video_payload(prompt, reference, duration, animate=animate)
    return body, lambda reply: google.video_result(reply, duration, probe=probe)


def _safe_code(error):
    code = {
        "invalid_image": "image_invalid", "invalid_video": "video_invalid",
        "invalid_result": "media_invalid_result", "no_image": "provider_rejected",
        "no_video": "provider_rejected",
    }.get(error.code, error.code)
    return code if code in safety.SAFE_CODES else "provider_failed"


def _execute(operation, prompt, reference, *, feature, context, transparent, duration,
             config, credential, send, probe=None, policy_raw=None, agreement=None,
             stopped=None, pool_credential=None, redis=None, installation_current=None):
    """The injected boundaries are used by fixture tests. invoke uses live controls."""
    metric_feature = ""
    try:
        if safety._in_event_loop():
            safety._deny("operation_invalid")
        _config(feature, operation, config, credential)
        policy = safety.parse_policy(policy_raw)
        if feature not in policy["routes"]:
            safety._deny("route_missing")
        metric_feature = feature
        (agreement or safety._policy_agreement)(policy)
        if (stopped or safety.emergency_stopped)():
            safety._deny("emergency_stopped")
        body, decode = _prepare(operation, prompt, reference, transparent, duration, probe)
        # The LLM input byte control applies to the text envelope, as on vision
        # routes. Binary limits are enforced before base64 encoding.
        input_bytes = len(prompt.encode("utf-8"))
        admission = _admit(
            policy, feature, operation, body["model"], context, credential, input_bytes,
            config, redis or safety.get_connection(),
            pool_credential or safety._credential)
    except google.Refused as error:
        safety._blocked(google.PROVIDER, metric_feature, _safe_code(error))
    except safety.LLMSafetyError as error:
        safety._blocked(google.PROVIDER, metric_feature, error.code, error.retry_after)
    except Exception:
        safety._blocked(google.PROVIDER, metric_feature, "safety_unavailable")

    # Permit acquisition and validating a video may take time. Fail closed if
    # operators stopped dispatch while that work was running.
    try:
        halted = (stopped or safety.emergency_stopped)()
    except Exception:
        _finish(admission, "safety_unavailable", dispatched=False)
        safety._deny("safety_unavailable")
    if halted:
        _finish(admission, "emergency_stopped", dispatched=False)
        safety._deny("emergency_stopped")
    if installation_current is not None:
        try:
            permitted = installation_current()
        except Exception:
            permitted = False
        if permitted is not True:
            _finish(admission, "media_disabled", dispatched=False)
            safety._deny("media_disabled")
    try:
        mime, media, usage = decode(send(credential, body, admission["seconds"]))
    except BaseException as error:
        if not isinstance(error, Exception):
            _finish(admission, "cancelled")
            raise
        code = _safe_code(error) if isinstance(error, google.Refused) else "provider_failed"
        _finish(admission, code)
        safety._deny(code)

    _finish(admission, None, usage)
    return {"model": body["model"], "mime_type": mime, "data": media, "usage": (
        dict(zip(("input_tokens", "output_tokens", "thought_tokens"), usage)) if usage is not None else None)}


def _installation_config(*, read_static=None, lookup=None):
    """Resolve only an installation-owned callable, never a request parameter."""
    read_static = read_static or settings.get_static
    path = read_static("LLM_GOOGLE_MEDIA_RESOLVER", None)
    if path is None:
        return read_static("LLM_GOOGLE_MEDIA", None), os.environ.get("LLM_GOOGLE_MEDIA_API_KEY", "")
    try:
        if not isinstance(path, str) or not path:
            raise ValueError()
        pair = (lookup or import_string)(path)()
        if not isinstance(pair, tuple) or len(pair) != 2 or not isinstance(pair[0], dict):
            raise ValueError()
        return pair
    except Exception:
        safety._deny("media_disabled")


def invoke(operation, prompt, reference=None, *, feature, context=None, transparent=False, duration=5):
    """Execute one guarded, paid request using the current installation settings."""
    config, credential = _installation_config()
    return _execute(
        operation, prompt, reference, feature=feature, context=context,
        transparent=transparent, duration=duration, config=config, credential=credential, send=google._post,
        installation_current=lambda: _installation_config() == (config, credential),
    )
