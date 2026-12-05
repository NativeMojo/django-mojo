"""The counted embeddings path, the ledger's group and user, group_usage (#12678).

The test project's embeddings provider is the mock. Test-owned groups, ledger
rows and Redis keys only; nothing here patches or touches process-wide
settings. Group-scoped cap rows only: the install row belongs to
llm_group_cap.py.
"""
import datetime
import io
import json
import time
import uuid

from testit import helpers as th

PREFIX = "llmgemb_"
ADMIN = "llmgemb_admin"
PASSWORD = "Gemb##cap99"


def _admin():
    from mojo.apps.account.models import User
    user = User.objects.filter(username=ADMIN).first()
    if user is None:
        user = User.objects.create_user(
            username=ADMIN, email=f"{ADMIN}@helpers.test", password=PASSWORD)
    user.is_active = True
    user.is_superuser = True
    user.save()
    return user


def _group(label):
    from mojo.apps.account.models import Group
    return Group.objects.create(
        name=f"{PREFIX}{label}_{uuid.uuid4().hex[:8]}", kind="organization",
        is_active=True)


def _clear_group(redis, group_id):
    keys = list(redis.scan_iter(match=f"mojo:llm:group:{group_id}:*", count=1000))
    if keys:
        redis.delete(*keys)


def _counters(redis, feature, group_id):
    from mojo.apps.account.services import llm_safety
    extra, _seed = llm_safety._group_permit(redis, feature, group_id, 0, int(time.time()))
    values = [redis.get(key) for key, _amount, _cap, _ttl in extra]
    return tuple(None if value is None else int(value) for value in values)


def _estimate(texts):
    return sum(len(text) // 3 + 1 for text in texts)


@th.django_unit_setup()
def setup_group_embed(opts):
    from mojo.apps.account.models import Group, LLMRequest, User
    Group.objects.filter(name__startswith=PREFIX).delete()
    LLMRequest.objects.filter(feature__startswith="gemb").delete()
    User.objects.filter(username=ADMIN).delete()
    opts.admin = _admin()


@th.django_unit_test("embeddings without a feature behave exactly as before")
def test_embed_without_feature_is_uncounted(opts):
    from mojo.apps.account.models import LLMRequest
    from mojo.helpers import embeddings

    before = LLMRequest.objects.filter(operation="embed").count()
    texts = ["first doc", "second doc"]
    vectors = embeddings.embed_texts(texts)
    assert vectors == embeddings.MockProvider().embed(texts), \
        "an uncounted call must return the provider's own vectors"
    assert embeddings.embed_query("terms") == embeddings.MockProvider().embed(["terms"])[0], \
        "embed_query without a feature must return the provider's vector"
    assert LLMRequest.objects.filter(operation="embed").count() == before, \
        "an embeddings call with no feature must write no ledger row"
    for kwargs in ({"group_id": 5}, {"user_id": 5}):
        try:
            embeddings.embed_texts(texts, **kwargs)
            assert False, f"{kwargs} without a feature was silently left uncounted"
        except ValueError:
            pass


@th.django_unit_test("a counted embeddings call writes one ledger row and moves the counters")
def test_counted_embed_ledger_and_counters(opts):
    from mojo.apps.account.models import LLMRequest
    from mojo.apps.account.services import llm_safety
    from mojo.helpers import embeddings
    from mojo.helpers.redis import get_connection

    redis = get_connection()
    group = _group("count")
    llm_safety.set_group_caps(
        opts.admin, {"gemb_count": {"requests_month": 10, "tokens_month": 1000}},
        group_id=group.pk)
    texts = ["hello there", "general kenobi", ""]
    try:
        vectors = embeddings.embed_texts(
            texts, feature="gemb_count", group_id=group.pk, user_id=opts.admin.pk)
        assert vectors == embeddings.MockProvider().embed(texts), \
            "a counted call must return the provider's vectors unchanged"
        rows = list(LLMRequest.objects.filter(feature="gemb_count", group_id=group.pk))
        assert len(rows) == 1, f"one counted call must write one ledger row, got {len(rows)}"
        row = rows[0]
        assert (row.operation, row.provider, row.model, row.status) == \
            ("embed", "mock", "mock", "succeeded"), \
            f"the ledger row must record an embed on the mock, got {row.__dict__}"
        assert row.user_id == opts.admin.pk, "the ledger must record the user"
        assert row.reserved_tokens == _estimate(texts) and row.input_tokens == _estimate(texts), \
            f"the row must hold the reservation and the count, got {row.reserved_tokens}/" \
            f"{row.input_tokens}"
        assert row.policy_hash == "" and row.credential_fingerprint == "", \
            "an embeddings row carries no policy hash and no credential fingerprint"
        assert _counters(redis, "gemb_count", group.pk) == (1, _estimate(texts)), \
            "one counted call must count one request and its tokens"

        vector = embeddings.embed_query("terms", feature="gemb_count", group_id=group.pk)
        assert vector == embeddings.MockProvider().embed(["terms"])[0], \
            "a counted embed_query must return the provider's vector"
        assert _counters(redis, "gemb_count", group.pk)[0] == 2, \
            "embed_query with a feature must be counted"

        embeddings.embed_texts(["no group"], feature="gemb_nogroup")
        row = LLMRequest.objects.get(feature="gemb_nogroup")
        assert row.group_id is None and row.status == "succeeded", \
            "a counted call with no group must still be in the ledger, uncapped"
    finally:
        _clear_group(redis, group.pk)


@th.django_unit_test("a counted embeddings call at the group's cap is refused before the provider")
def test_counted_embed_cap_refusal(opts):
    from mojo.apps.account.models import LLMRequest
    from mojo.apps.account.services import llm_safety
    from mojo.helpers import embeddings
    from mojo.helpers.redis import get_connection

    class Counting(embeddings.MockProvider):
        calls = 0

        def embed_counted(self, texts):
            Counting.calls += 1
            return super().embed_counted(texts)

    redis = get_connection()
    group, closed = _group("cap"), _group("closed")
    llm_safety.set_group_caps(
        opts.admin, {"gemb_cap": {"requests_month": 1}}, group_id=group.pk)
    llm_safety.set_group_caps(
        opts.admin, {"gemb_cap": {"tokens_month": 0}}, group_id=closed.pk)
    try:
        llm_safety.guarded_embed(Counting(), ["one"], "gemb_cap", group.pk, redis=redis)
        for target in (group, closed):
            try:
                llm_safety.guarded_embed(Counting(), ["two"], "gemb_cap", target.pk,
                                         redis=redis)
                assert False, f"group {target.name} was admitted past its cap"
            except llm_safety.LLMSafetyError as err:
                assert err.code == "group_cap_reached", \
                    f"the cap must refuse as group_cap_reached, got {err.code}"
                assert err.retry_after and err.retry_after > 0, \
                    "a cap refusal must say when the month ends"
        assert Counting.calls == 1, \
            f"a refused call must never reach the provider, got {Counting.calls} calls"
        assert LLMRequest.objects.filter(feature="gemb_cap").count() == 1, \
            "a refused call must write no ledger row"
    finally:
        _clear_group(redis, group.pk)
        _clear_group(redis, closed.pk)


@th.django_unit_test("a failing provider keeps the whole reservation counted")
def test_counted_embed_failure_keeps_reservation(opts):
    from mojo.apps.account.models import LLMRequest
    from mojo.apps.account.services import llm_safety
    from mojo.helpers import embeddings
    from mojo.helpers.redis import get_connection

    class Failing(embeddings.MockProvider):
        def embed_counted(self, texts):
            raise RuntimeError("the third text failed")

    redis = get_connection()
    group = _group("fail")
    llm_safety.set_group_caps(
        opts.admin, {"gemb_fail": {"tokens_month": 100000}}, group_id=group.pk)
    texts = ["sent already", "sent too", "failed here"]
    try:
        try:
            llm_safety.guarded_embed(Failing(), texts, "gemb_fail", group.pk, redis=redis)
            assert False, "a failing provider must raise"
        except llm_safety.LLMSafetyError as err:
            assert err.code == "provider_failed", \
                f"a provider failure must be provider_failed, got {err.code}"
        row = LLMRequest.objects.get(feature="gemb_fail", group_id=group.pk)
        assert (row.status, row.error_code) == ("failed", "provider_failed"), \
            f"the ledger must record the failure, got {row.status}/{row.error_code}"
        assert "RuntimeError" in row.error_detail and "third" not in row.error_detail, \
            "the failure detail keeps the class name only, never the message"
        assert _counters(redis, "gemb_fail", group.pk) == (1, _estimate(texts)), \
            "the reservation must stay counted: texts before the failure were sent"
        usage = llm_safety.group_usage("gemb_fail", group.pk)
        assert usage["tokens"] == _estimate(texts), \
            f"the ledger must count the failed batch at its reservation, got {usage}"
    finally:
        _clear_group(redis, group.pk)


@th.django_unit_test("embeddings and ledger context: feature, group and user are validated")
def test_counted_embed_context_validation(opts):
    from mojo.apps.account.models import LLMRequest
    from mojo.apps.account.services import llm_safety
    from mojo.helpers import embeddings

    for feature in ("Gemb", "g" * 33, "gemb-x", 5, ""):
        try:
            llm_safety.guarded_embed(embeddings.MockProvider(), ["x"], feature)
            assert False, f"the feature {feature!r} was accepted"
        except llm_safety.LLMSafetyError as err:
            assert err.code == "context_invalid", \
                f"a bad feature must be context_invalid, got {err.code}"
    for bad in (True, "7", 0, -3, 2.0):
        for key in ("group_id", "user_id"):
            try:
                llm_safety._context_fields({key: bad})
                assert False, f"{key}={bad!r} was accepted"
            except llm_safety.LLMSafetyError as err:
                assert err.code == "context_invalid", \
                    f"{key}={bad!r} must be context_invalid, got {err.code}"
        try:
            llm_safety.guarded_embed(
                embeddings.MockProvider(), ["x"], "gemb_ctx", group_id=bad)
            assert False, f"guarded_embed accepted group_id={bad!r}"
        except llm_safety.LLMSafetyError as err:
            assert err.code == "context_invalid", \
                f"group_id={bad!r} must be context_invalid, got {err.code}"
    fields = llm_safety._context_fields({"group_id": 7, "user_id": 9, "job_id": "j"})
    assert fields == {"group_id": 7, "user_id": 9, "job_id": "j"}, \
        f"valid ids must reach the ledger fields, got {fields}"
    assert not LLMRequest.objects.filter(feature="gemb_ctx").exists(), \
        "a refused call must write no ledger row"


@th.django_unit_test("Bedrock's counted embed sums Titan's own token counts")
def test_bedrock_embed_counted_uses_titan_count(opts):
    from mojo.helpers import embeddings

    class Client:
        def __init__(self):
            self.bodies = []

        def invoke_model(self, modelId, body):
            self.bodies.append(json.loads(body))
            text = self.bodies[-1]["inputText"]
            reply = {"embedding": [float(len(text))]}
            if text != "uncounted":
                reply["inputTextTokenCount"] = len(text) + 100
            return {"body": io.BytesIO(json.dumps(reply).encode("utf-8"))}

    class Provider(embeddings.BedrockProvider):
        def __init__(self, client):
            self.model_id, self.client = "amazon.titan-embed-text-v2:0", client

        def _client(self):
            return self.client

    client = Client()
    vectors, tokens = Provider(client).embed_counted(["abc", "uncounted"])
    assert vectors == [[3.0], [9.0]], f"vectors must keep their order, got {vectors}"
    assert tokens == 103 + (len("uncounted") // 3 + 1), \
        f"tokens must be Titan's count, or the estimate where none is given, got {tokens}"
    assert Provider(Client()).embed(["abc"]) == [[3.0]], \
        "embed() must keep returning vectors only"


@th.django_unit_test("group_usage counts the month by the one rule, with or without a cap")
def test_group_usage_numbers(opts):
    from mojo.apps.account.models import LLMRequest
    from mojo.apps.account.services import llm_safety

    group, other = _group("usage"), _group("usage_other")

    def row(status="succeeded", provider="anthropic", reserved=0, tokens=0,
            error_code="", operation="call", group_id=group.pk, feature="gemb_use"):
        return LLMRequest.objects.create(
            feature=feature, operation=operation, provider=provider, model="m",
            credential_fingerprint="f", policy_hash="h", status=status,
            reserved_tokens=reserved, input_tokens=tokens, output_tokens=0,
            error_code=error_code, group_id=group_id)

    row(tokens=15, reserved=99)                                       # succeeded: 15
    row(status="failed", tokens=3, reserved=99)                       # used tokens: 3
    row(status="failed", reserved=100, error_code="provider_failed")  # refunded: 0
    row(status="failed", provider="bedrock", reserved=40)             # Bedrock: 40
    row(status="failed", reserved=30, error_code="cancelled")         # cancel: 30
    row(status="failed", provider="mock", reserved=20, operation="embed")  # embed: 20
    row(status="started", reserved=50)                                # in flight: 50
    row(status="unknown", reserved=60)                                # repaired: 60
    old = row(tokens=1000)
    now = int(time.time())
    start, end = llm_safety._month_bounds(now)
    LLMRequest.objects.filter(pk=old.pk).update(created=start - datetime.timedelta(days=1))
    row(tokens=1000, group_id=other.pk)
    row(tokens=1000, feature="gemb_elsewhere")

    usage = llm_safety.group_usage("gemb_use", group.pk, now=now)
    assert (usage["requests"], usage["tokens"]) == (8, 218), \
        f"this month's rows must count 8 requests and 218 tokens, got {usage}"
    assert (usage["requests_cap"], usage["tokens_cap"]) == (None, None), \
        f"with no cap row the caps must be None, got {usage}"
    assert usage["month"] == start.strftime("%Y-%m") and usage["resets_at"] == end, \
        f"the month and its reset must be the UTC calendar month, got {usage}"
    llm_safety.set_group_caps(
        opts.admin, {"gemb_use": {"requests_month": 9, "tokens_month": 500}},
        group_id=group.pk)
    usage = llm_safety.group_usage("gemb_use", group.pk, now=now)
    assert (usage["requests_cap"], usage["tokens_cap"]) == (9, 500), \
        f"group_usage must report the cap that decides, got {usage}"
    for feature, group_id in (("gemb_use", None), ("Bad", group.pk), ("gemb_use", True)):
        try:
            llm_safety.group_usage(feature, group_id)
            assert False, f"group_usage accepted {feature!r}/{group_id!r}"
        except llm_safety.LLMSafetyError as err:
            assert err.code == "context_invalid", \
                f"a bad feature or group must be context_invalid, got {err.code}"


@th.django_unit_test("the ledger migration is reversible")
def test_ledger_migration_reverses(opts):
    from django.core.management import call_command
    from mojo.apps.account.models import LLMRequest

    fields = {field.name for field in LLMRequest._meta.get_fields()}
    assert {"group_id", "user_id"} <= fields, "the ledger must carry group_id and user_id"
    forwards, backwards = io.StringIO(), io.StringIO()
    call_command("sqlmigrate", "account", "0060", stdout=forwards)
    call_command("sqlmigrate", "account", "0060", backwards=True, stdout=backwards)
    sql = forwards.getvalue().lower()
    assert "account_llmr_group_idx" in sql and "where" in sql, \
        f"the migration must add the partial group index: {sql}"
    undo = backwards.getvalue().lower()
    assert "drop index" in undo and "drop column" in undo, \
        f"the migration must reverse to dropping the index and columns: {undo}"
