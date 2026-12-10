"""Google media orchestration with fake vendor responses and real permit/ledger."""
import base64
import io
import uuid

from testit import helpers as th

TESTIT_TIER = "framework"
FEATURE = "scheduled_task"
OPERATIONS = ("generate_image", "edit_image", "generate_video", "edit_video")
VIDEO = b"\x00\x00\x00\x14ftypisom" + b"\x00" * 8


def _png(alpha=True):
    from PIL import Image

    rgba = Image.new("RGBA", (2, 1), (80, 120, 160, 255))
    if alpha:
        rgba.putpixel((0, 0), (80, 120, 160, 0))
    data = io.BytesIO()
    rgba.save(data, "PNG")
    return data.getvalue()


def _policy():
    limits = {
        "requests_minute": 100, "requests_hour": 100, "requests_day": 100,
        "tokens_minute": 400000, "tokens_hour": 500000, "tokens_day": 1000000,
        "concurrency": 1, "max_input_bytes": 200, "max_output_tokens": 65536,
        "timeout_seconds": 30, "max_loop_calls": 1,
    }
    return {"version": 1, "routes": {FEATURE: {"provider": "anthropic", "model": "fake",
                                             "credential": "admin", "capabilities": ["text"]}},
            "shared": dict(limits), "features": {FEATURE: dict(limits)},
            "breaker": {"auth_failures": 1, "rate_failures": 2, "server_failures": 2, "open_seconds": 30}}


def _config():
    return {"enabled": True, "paid_service": True, "share_text_budget": True,
            "features": {FEATURE: list(OPERATIONS)}, "max_request_nano_usd": 2_162_688_000}


def _reference(operation):
    if operation == "edit_image":
        return "image/png", _png()
    if operation == "edit_video":
        return "video/mp4", VIDEO
    return None


def _probe(source):
    assert source.read_bytes() == VIDEO, "The probe must receive only the inline reference or returned bytes"
    return {"format": {"duration": "5.0"}, "streams": [{"codec_type": "video", "width": 640, "height": 360,
                                                       "nb_read_packets": "120"}]}


def _reply(kind, data, **usage_overrides):
    usage = {"total_input_tokens": 30, "total_output_tokens": 40,
             "total_thought_tokens": 5, "total_tokens": 75}
    usage.update(usage_overrides)
    mime = {"image": "image/png", "video": "video/mp4"}[kind]
    return {"status": "completed", "usage": usage, "steps": [
        {"type": "thought", "content": [{"type": "thought", "text": "ignored vendor private text"}]},
        {"type": "model_output", "content": [{"type": kind, "mime_type": mime,
                                             "data": base64.b64encode(data).decode("ascii")}]},
    ]}


def _invoke(operation, marker, send, **overrides):
    from mojo.apps.account.services import llm_google_media

    options = dict(feature=FEATURE, context={"job_id": marker}, transparent=False, duration=5,
                   config=_config(), credential=marker, send=send, probe=_probe, policy_raw=_policy(),
                   agreement=lambda policy: None, stopped=lambda: False,
                   pool_credential=lambda route: marker)
    options.update(overrides)
    reference = options.pop("reference", _reference(operation))
    return llm_google_media._execute(operation, "A synthetic blue square", reference, **options)


def _no_send(*args):
    raise AssertionError("Provider transport must stay cold for every denied operation")


@th.django_unit_test("All four media operations commit a started receipt before one vendor call and settle reported usage")
def test_four_operations(opts):
    from mojo.apps.account.models import LLMRequest
    from mojo.helpers.llm_providers import google_media as google

    for operation in OPERATIONS:
        marker = uuid.uuid4().hex
        kind = operation.split("_")[1]
        expected_model = google.IMAGE_MODEL if kind == "image" else google.VIDEO_MODEL
        media = _png() if kind == "image" else VIDEO
        exchanges = []

        def send(key, body, seconds):
            ledger = LLMRequest.objects.get(job_id=marker)
            assert ledger.status == "started", "Spend must have a committed started receipt before dispatch"
            assert ledger.reserved_tokens == 196608, "Reserve the full documented input and output bounds"
            assert key == marker and seconds == 30, "Dispatch must use the installation credential and bounded deadline"
            assert body["model"] == expected_model and body["store"] is False, "Both models must run statelessly"
            assert all(option not in body for option in ("tools", "previous_interaction_id")), \
                "Model requests must use only the explicitly submitted prompt and reference"
            content = body["input"][0]["content"] if operation == "edit_video" else body["input"]
            expected_count = 2 if operation.startswith("edit_") else 1
            assert len(content) == expected_count, "Only edits may include one inline source"
            if kind == "video":
                assert body["response_format"] == {"type": "video", "delivery": "inline",
                                                    "resolution": "360p", "duration": "5s"}, \
                    "Omni's duration is a suffixed string and output must stay inline and bounded"
                assert body["background"] is False and body["stream"] is False, "Video must be a unary request"
            exchanges.append(body)
            return _reply(kind, media)

        result = _invoke(operation, marker, send, transparent=(kind == "image"))
        assert len(exchanges) == 1, f"{operation} must dispatch exactly once"
        assert result["model"] == expected_model and result["mime_type"] == {
            "image": "image/png", "video": "video/mp4"}[kind], "The caller must receive verified MIME and model"
        if kind == "image":
            from PIL import Image
            with Image.open(io.BytesIO(result["data"])) as image:
                assert image.getchannel("A").getextrema() == (0, 255), "Transparent output must retain real alpha"
        else:
            assert result["data"] == VIDEO, "Returned MP4 bytes must be intact"
        assert result["usage"] == {"input_tokens": 30, "output_tokens": 40, "thought_tokens": 5}, \
            "Consumer must receive metered usage with reasoning visible separately"
        ledger = LLMRequest.objects.get(job_id=marker)
        assert (ledger.status, ledger.input_tokens, ledger.output_tokens) == ("succeeded", 30, 45), \
            "Token reconciliation must include thinking in the persisted output total"
        assert (ledger.provider, ledger.operation, ledger.error_detail, ledger.provider_request_id) == (
            "google", operation, "", ""), "Receipt may record attribution, never raw response or secret"


@th.django_unit_test("Configuration, policy, spend, atomicity and media bounds deny before vendor dispatch")
def test_denials_stay_cold(opts):
    from django.db import transaction
    from mojo.apps.account.models import LLMRequest
    from mojo.apps.account.services import llm_safety as safety
    from mojo.helpers import llm_media

    marker = uuid.uuid4().hex
    tiny = _policy()
    tiny["shared"]["tokens_minute"] = 10
    cases = [
        ({"config": {}}, "media_disabled"),
        ({"config": dict(_config(), paid_service=False)}, "media_disabled"),
        ({"config": dict(_config(), features={FEATURE: ["edit_image"]})}, "media_disabled"),
        ({"credential": "bad\nkey"}, "credential_missing"),
        ({"agreement": safety._policy_agreement, "policy_raw": _policy()}, "policy_mixed"),
        ({"stopped": lambda: True}, "emergency_stopped"),
        ({"policy_raw": tiny}, "request_exceeds_budget"),
        ({"config": dict(_config(), max_request_nano_usd=1)}, "request_exceeds_budget"),
        ({"duration": True}, "capability_unsupported"),
    ]
    for options, code in cases:
        try:
            _invoke("generate_video", marker, _no_send, **options)
        except llm_media.MediaExecutionError as error:
            assert error.code == code, f"Expected {code}, received {error.code}"
        else:
            assert False, f"The guard allowed {code} through"
    try:
        with transaction.atomic():
            _invoke("generate_image", marker, _no_send)
    except llm_media.MediaExecutionError as error:
        assert error.code == "ledger_unavailable", "A rolled-back outer transaction could erase the spend receipt"
    else:
        assert False, "Provider was available inside a caller transaction"
    assert not LLMRequest.objects.filter(job_id=marker).exists(), "Denied calls must leave no paid attempt"


@th.django_unit_test("Ambiguous provider responses stay charged conservatively across group reconstruction")
def test_unknown_spend_and_error_redaction(opts):
    from mojo.apps.account.models import Group, LLMRequest
    from mojo.apps.account.services import llm_safety as safety
    from mojo.helpers.llm_providers import google_media as google

    marker = uuid.uuid4().hex
    group = Group.objects.create(name=f"Google media fixture {marker}")
    attempts = []
    context = {"job_id": marker, "group_id": group.pk}
    try:
        def unknown(key, body, seconds):
            attempts.append("unknown")
            return _reply("image", _png(), total_tokens=0)

        output = _invoke("generate_image", marker, unknown, context=context)
        assert output["usage"] is None, "Invalid provider usage must never lower actual charged tokens"

        def timeout(key, body, seconds):
            attempts.append("timeout")
            raise google.Refused("provider_timeout")

        try:
            _invoke("generate_image", marker, timeout, context=context)
        except safety.LLMSafetyError as error:
            assert error.code == "provider_timeout", "Provider timeout must have a safe stable code"
        else:
            assert False, "A timed out attempt delivered a result"
        assert attempts == ["unknown", "timeout"], "An unknown or timed-out attempt must not retry automatically"
        ledger = list(LLMRequest.objects.filter(job_id=marker).order_by("id"))
        assert [(row.status, row.error_code, row.error_detail) for row in ledger] == [
            ("unknown", "usage_unmeasured", ""), ("unknown", "provider_timeout", "")], \
            "Keep unsuccessful spend evidence without provider error text"
        assert safety.group_usage(FEATURE, group.pk)["tokens"] == 393216, \
            "When monthly usage is rebuilt, both unknown attempts must keep their full reservations"
        try:
            _invoke("generate_image", marker, _no_send, context=context)
        except safety.LLMSafetyError as error:
            assert error.code == "budget_exhausted", "Unknown charges must fill the Redis token window"
        else:
            assert False, "A third full reserve fit into an exhausted time window"
    finally:
        group.delete()


@th.django_unit_test("Validate delivered type, cardinality, real transparency and probed video duration")
def test_invalid_media_never_escapes(opts):
    from mojo.helpers.llm_providers import google_media as google

    extra = _reply("image", _png())
    extra["steps"][-1]["content"] *= 2
    uri = _reply("video", VIDEO)
    uri["steps"][-1]["content"][0]["uri"] = "https://invalid.example/file"
    opaque = _reply("image", _png(alpha=False))
    cases = [
        (lambda: google.image_result(extra), "no_image"),
        (lambda: google.image_result(opaque, require_alpha=True), "invalid_result"),
        (lambda: google.video_result(uri, 5, probe=_probe), "invalid_result"),
        (lambda: google.video_result(_reply("video", VIDEO), 8, probe=_probe), "invalid_result"),
        (lambda: google.validate_video(VIDEO, "image/png", 15, probe=_probe), "invalid_video"),
        (lambda: google.validate_video(b"arbitrary clip bytes", "video/mp4", 15, probe=_probe), "invalid_video"),
    ]
    for attempt, code in cases:
        try:
            attempt()
        except google.Refused as error:
            assert error.code == code, f"Invalid media should be rejected with {code}"
        else:
            assert False, f"Malformed media bypassed {code}"


@th.django_unit_test("Google transport fixes its endpoint and rejects redirects, compression and oversized wire data")
def test_transport_privacy(opts):
    import asyncio
    import json

    from mojo.helpers.llm_providers import google_media as google

    class Response:
        def __init__(self, *, status=200, headers=None, chunks=()):
            self.status = status
            self.headers = headers or {}
            self.content_length = self.headers.get("Content-Length")
            self.chunks = chunks
            self.content = self

        async def iter_chunked(self, chunk_size):
            for data in self.chunks:
                yield data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

    body = google.image_payload("A red box")
    calls = []

    def send(response):
        class Session:
            def __init__(self, *, timeout, auto_decompress, trust_env):
                assert timeout.total == 9 and timeout.connect == 5, "Connection and full-exchange deadlines must be bounded"
                assert auto_decompress is False and trust_env is False, "Disable decompression and inherited proxies"

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            def post(self, endpoint, *, ssl, allow_redirects, headers, json):
                calls.append(endpoint)
                assert endpoint == google.ENDPOINT and "?" not in endpoint, "The key belongs in a header on Google's fixed endpoint"
                assert ssl.verify_mode and not allow_redirects, "TLS validation and no redirects are required for credential privacy"
                assert headers == {"x-goog-api-key": "fixture-google-key", "Api-Revision": google.REVISION,
                                   "Accept-Encoding": "identity"}, "Use the pinned image revision and request uncompressed JSON"
                assert json == body, "The transport must send only the stateless media request"
                return response

        return asyncio.run(google._post_async("fixture-google-key", body, 9, session_factory=Session))

    payload = {"status": "completed"}
    assert send(Response(chunks=[json.dumps(payload).encode()])) == payload, "Return parsed fixed-endpoint JSON"
    cases = [
        (Response(status=307, headers={"Location": "https://invalid.example/"}), "provider_failed"),
        (Response(status=401, chunks=[b"fixture-provider-private-body"]), "provider_authentication"),
        (Response(headers={"Content-Encoding": "gzip"}), "invalid_result"),
        (Response(headers={"Content-Length": google.WIRE_LIMIT + 1}), "invalid_result"),
        (Response(chunks=[b"x" * 65536] * (google.WIRE_LIMIT // 65536 + 1)), "invalid_result"),
    ]
    for response, expected in cases:
        try:
            send(response)
        except google.Refused as error:
            assert error.code == expected, f"Wire response should be reduced to the safe code {expected}"
        else:
            assert False, f"Wire response bypassed {expected}"
    opaque = google.image_payload("A new white background", background="opaque")
    assert opaque["response_format"]["background"] == "opaque", "Existing image chat may request an opaque background"
    assert len(calls) == len(cases) + 1, "Every wire attempt makes exactly one POST without redirects or retries"


@th.django_unit_test("Animate one normalized still and suppress duplicate dispatch for a stable operation")
def test_animate_image_once(opts):
    from mojo.apps.account.models import LLMRequest
    from mojo.helpers import llm_media
    from mojo.helpers.llm_providers import google_media as google

    marker = uuid.uuid4().hex
    attempts = []
    reference = ("image/png", _png() + b"private trailer content")
    context = {"operation_id": marker, "job_id": marker, "user_id": 42, "group_id": 11}

    def send(key, body, seconds):
        attempts.append(body)
        return _reply("video", VIDEO)

    options = {"reference": reference, "context": context}
    result = _invoke("generate_video", marker, send, **options)
    assert result["mime_type"] == "video/mp4" and result["data"] == VIDEO, "Animation must yield a validated video"
    body = attempts[0]
    assert body["generation_config"] == {"video_config": {"task": "image_to_video"}}, \
        "An explicit animation uses the documented Google task"
    source = body["input"][0]
    assert source["mime_type"] == "image/png" and source["type"] == "image", "The still must be an inline image source"
    clean, _alpha = google.raster(reference[1], reference[0])
    assert base64.b64decode(source["data"]) == clean, "Strip original image metadata and trailer before submitting"
    try:
        _invoke("generate_video", marker, send, **options)
    except llm_media.MediaExecutionError as error:
        assert error.code == "media_duplicate", "A replay must be refused with a stable duplicate code"
    else:
        assert False, "The same operation ID bought a video twice"
    assert len(attempts) == 1, "A replay cannot reach the Google exchange"
    assert LLMRequest.objects.filter(job_id=marker, user_id=42, group_id=11).count() == 1, \
        "Only the one dispatched attempt is recorded"
    try:
        _invoke("generate_video", marker, _no_send, reference={"url": "https://invalid.example/source.png"})
    except llm_media.MediaExecutionError as error:
        assert error.code == "image_invalid", "Animation must reject URL sources before vendor dispatch"
    else:
        assert False, "A remote reference bypassed the byte-only contract"


@th.django_unit_test("A media-only host shares its Google budget across credential rotation without a text key")
def test_media_only_budget(opts):
    from mojo.helpers import llm_media

    marker = uuid.uuid4().hex
    policy = _policy()
    policy["shared"]["tokens_minute"] = 196608
    options = {"config": dict(_config(), share_text_budget=False), "policy_raw": policy,
               "pool_credential": _no_send}
    result = _invoke("generate_image", marker, lambda *unused: _reply("image", _png(), total_tokens=0), **options)
    assert result["usage"] is None, "An unmeasured media-only call should retain its full reservation"
    try:
        _invoke("generate_image", uuid.uuid4().hex, _no_send, **options)
    except llm_media.MediaExecutionError as error:
        assert error.code == "budget_exhausted", "Google credential rotation must not refresh the shared spend window"
    else:
        assert False, "A second credential reset the installation's exhausted Google budget"


@th.django_unit_test("A stop between admission and dispatch releases the full paid reservation")
def test_stop_after_admission(opts):
    from mojo.apps.account.models import LLMRequest
    from mojo.apps.account.services import llm_safety as safety

    marker = uuid.uuid4().hex
    switches = iter((False, True))
    try:
        _invoke("generate_image", marker, _no_send, stopped=lambda: next(switches))
    except safety.LLMSafetyError as error:
        assert error.code == "emergency_stopped", "The second stop check must prevent all dispatch"
    else:
        raise AssertionError("The stop arrived before dispatch but the request succeeded")
    receipt = LLMRequest.objects.get(job_id=marker)
    assert (receipt.status, receipt.input_tokens, receipt.output_tokens) == ("failed", 0, 0), (
        "The persisted receipt must settle and reconstruct a zero-token charge")

@th.django_unit_test("Media-specific output budget keeps shared limits and rechecks the installed secret before dispatch")
def test_installation_rotation_and_media_ceiling(opts):
    from unittest.mock import patch
    from mojo.apps.account.models import LLMRequest
    from mojo.apps.account.services import llm_google_media as service
    from mojo.apps.account.services import llm_safety as safety

    marker = uuid.uuid4().hex
    policy = _policy()
    policy["shared"]["max_output_tokens"] = 2048
    policy["features"][FEATURE]["max_output_tokens"] = 1024
    for cfg, check, expected in [
        (_config(), lambda: True, "output_too_large"),
        (dict(_config(), max_output_tokens=True), lambda: True, "policy_invalid"),
        (dict(_config(), max_output_tokens=65536), lambda: False, "media_disabled"),
    ]:
        try:
            _invoke("generate_image", marker, _no_send, policy_raw=policy, config=cfg, installation_current=check)
        except safety.LLMSafetyError as error:
            assert error.code == expected, f"Expected {expected} before dispatch, got {error.code}"
        else:
            raise AssertionError("Invalid or rotated installation must not dispatch a paid request")
    receipt = LLMRequest.objects.get(job_id=marker)
    assert (receipt.status, receipt.error_code, receipt.output_tokens) == ("failed", "media_disabled", 0), (
        "A switch or credential change after admission must settle the request with zero tokens")
    with patch.object(service.settings, "get_static", return_value="trusted.host.resolver"), \
         patch.object(service, "import_string", return_value=lambda: (_config(), "fixture")):
        assert service._installation_config() == (_config(), "fixture"), "Only trusted server configuration provides the installation pair"
    with patch.object(service.settings, "get_static", return_value="broken.path"), \
         patch.object(service, "import_string", side_effect=RuntimeError("sensitive fixture")):
        try:
            service._installation_config()
        except safety.LLMSafetyError as error:
            assert error.code == "media_disabled", "A broken resolver must fail closed without leaking details"
        else:
            raise AssertionError("A broken resolver must never fall back to an ambient credential")
