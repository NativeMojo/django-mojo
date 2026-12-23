"""The Stripe client: what it sends, what it makes of each answer, and that the
key is in no error. No network: the stand-in answers."""
import traceback

import requests

from testit import helpers as th
from tests.test_billing._stripe_stand_in import KEY, PAGING, StandIn, StripeError, answer, new_id, page


def _world():
    """A client, the stand-in behind it, and the refunds it has made."""
    from mojo.apps.billing.services.stripe_api import StripeApi
    stripe, made = StandIn(), []

    def create(params):
        if int(params["amount"]) > 1000:
            raise StripeError(400, "Refund amount is greater than charge amount")
        made.append({"id": new_id("re"), "object": "refund", "amount": int(params["amount"]),
                     "metadata": params.get("metadata", {})})
        return made[-1]

    def read(params, ref):
        for row in made:
            if row["id"] == ref:
                return row
        raise StripeError(404, f"No such refund: '{ref}'", code="resource_missing", param="id")
    stripe.route("POST refunds", create, ("amount", "metadata[*]", "items[][price]"))
    stripe.route("GET refunds", lambda params: page(made, params), (*PAGING, "created[gte]"))
    stripe.route("GET refunds/{id}", read)
    stripe.route("DELETE refunds/{id}", lambda params, ref: {"id": ref, "object": "refund", "deleted": True})
    return StripeApi(KEY, transport=stripe), stripe, made


def _error(call, *args, **kwargs):
    from mojo.apps.billing.services.stripe_api import StripeRefused, StripeUnavailable
    try:
        call(*args, **kwargs)
    except (StripeRefused, StripeUnavailable) as err:
        return err
    raise AssertionError("the call must be refused or have no answer")


@th.django_unit_test("stripe client: nested parameters become Stripe's form fields")
def test_encoding(opts):
    from mojo.apps.billing.services.stripe_api import encode
    got = encode({
        "amount": 1250, "confirm": True, "off_session": False, "note": "Größe & <b>", "email": "", "customer": None,
        "expand": ["data.source"], "created": {"gte": 17}, "a": {"b": [{"c": 1}, {"c": 2, "d": None}]},
        "metadata": {}, "types": ("card", "bank")})
    assert got == [
        ("amount", "1250"), ("confirm", "true"), ("off_session", "false"), ("note", "Größe & <b>"), ("email", ""),
        ("expand[0]", "data.source"), ("created[gte]", "17"), ("a[b][0][c]", "1"), ("a[b][1][c]", "2"),
        ("types[0]", "card"), ("types[1]", "bank")], f"None is left out, an empty text is sent: {got}"


@th.django_unit_test("stripe client: address, key, version, time limits and where the fields go")
def test_request(opts):
    from mojo.apps.billing.services.stripe_api import StripeApi
    sent = []

    def transport(method, url, **kwargs):
        sent.append((method, url, kwargs))
        return answer(200, {"id": "x"})
    api = StripeApi(KEY, transport=transport)
    api.get("refunds", limit=3)
    api.post("refunds", amount=5)
    api.post("refunds", "key-1", amount=5)
    api.delete("refunds/re_1")
    headers = {"Authorization": f"Bearer {KEY}", "Stripe-Version": "2026-12-16.endive"}
    keyed = {**headers, "Idempotency-Key": "key-1"}
    base = "https://api.stripe.com/v1/refunds"
    expected = [
        ("GET", base, {"headers": headers, "timeout": (5, 25), "params": [("limit", "3")]}),
        ("POST", base, {"headers": headers, "timeout": (5, 25), "data": [("amount", "5")]}),
        ("POST", base, {"headers": keyed, "timeout": (5, 25), "data": [("amount", "5")]}),
        ("DELETE", f"{base}/re_1", {"headers": headers, "timeout": (5, 25)})]
    for got, want in zip(sent, expected, strict=True):
        assert got == want, f"sent {got}, expected {want}"


@th.django_unit_test("stripe client: a definite no carries what Stripe said")
def test_refused(opts):
    from mojo.apps.billing.services.stripe_api import StripeRefused
    api, stripe, made = _world()
    for status, fields in (
            (400, {"code": "parameter_missing", "param": "amount"}), (400, {}),
            (402, {"type": "card_error", "code": "card_declined", "decline_code": "lost_card",
                   "payment_intent": {"id": "pi_1"}}),
            (404, {"code": "resource_missing", "param": "id"})):
        stripe.fail(status, **fields)
        err = _error(api.post, "refunds", amount=5)
        assert isinstance(err, StripeRefused), f"{status} is a no: {err!r}"
        assert (err.status, err.code, err.param, err.message) == (
            status, fields.get("code"), fields.get("param"), "Told to fail"), f"{status}: {vars(err)}"
        for name, value in fields.items():
            assert err.error[name] == value, f"{status}: all that Stripe said is kept: {err.error}"
    assert not made, "a refused call did nothing"
    err = _error(api.get, "refunds/re_x")
    assert isinstance(err, StripeRefused) and err.status == 404, f"nothing there is a no: {err!r}"


@th.django_unit_test("stripe client: every other answer means that nobody knows")
def test_unavailable(opts):
    from mojo.apps.billing.services.stripe_api import StripeApi, StripeUnavailable
    api, stripe, made = _world()
    for status in (None, 401, 403, 409, 429, 500, 502, 503):
        stripe.fail(status)
        err = _error(api.post, "refunds", amount=5)
        assert isinstance(err, StripeUnavailable) and err.status == status, f"{status} is no answer: {err!r}"
    assert not made, "a call that fails before its work did nothing"
    stripe.fail(500, on="GET refunds")
    api.post("refunds", amount=5)
    assert _error(api.get, "refunds").status == 500 and len(made) == 1, "a failure can wait for its route"
    for status, body in (
            (200, "<html>"), (200, ""), (200, "[]"), (400, "<html>"), (404, "null"), (404, {"error": "gone"}),
            (302, {"id": "x"})):
        err = _error(StripeApi(KEY, transport=lambda *a, **kw: answer(status, body)).get, "balance")
        assert isinstance(err, StripeUnavailable) and err.status == status, f"{status} {body!r}: {err!r}"


@th.django_unit_test("stripe client: the same key gives the same answer, and other parameters are no answer")
def test_idempotency(opts):
    from mojo.apps.billing.services.stripe_api import StripeRefused, StripeUnavailable
    api, stripe, made = _world()
    first = api.post("refunds", "key-1", amount=5, metadata={"ours": "a"})
    made[0]["amount"] = 9
    again = api.post("refunds", "key-1", amount=5, metadata={"ours": "a"})
    assert again == first and len(made) == 1, f"the first answer again, and no second refund: {again}"
    err = _error(api.post, "refunds", "key-1", amount=6, metadata={"ours": "a"})
    assert isinstance(err, StripeUnavailable) and err.status == 400, \
        f"the first call with this key may have worked, so this is not a no: {err!r}"
    for _ in range(2):
        err = _error(api.post, "refunds", "key-2", amount=5000)
        assert isinstance(err, StripeRefused) and err.message.startswith("Refund amount"), f"a no is kept too: {err!r}"
    assert api.post("refunds", amount=5)["id"] != api.post("refunds", amount=5)["id"], "without a key each is new"
    stripe.answers.clear()
    assert api.post("refunds", "key-1", amount=6)["id"] != first["id"], "a day later the key is forgotten"


@th.django_unit_test("stripe client: a lost answer, then the same call again")
def test_lost_answer(opts):
    from mojo.apps.billing.services.stripe_api import StripeUnavailable
    api, stripe, made = _world()
    stripe.lose()
    err = _error(api.post, "refunds", "key-1", amount=5)
    assert isinstance(err, StripeUnavailable) and err.status is None, f"nobody knows: {err!r}"
    assert len(made) == 1, "but it was done"
    assert api.post("refunds", "key-1", amount=5)["id"] == made[0]["id"], "the same key finds it"
    assert len(made) == 1 and [call.route for call in stripe.calls] == ["POST refunds"] * 2, "two calls, one refund"


@th.django_unit_test("stripe stand-in: a parameter it does not know is refused as Stripe does")
def test_unknown_parameter(opts):
    api, stripe, made = _world()
    err = _error(api.post, "refunds", "key-1", amount=5, items=[{"price": "a", "colour": "red"}])
    assert (err.status, err.code, err.param, err.message) == (
        400, "parameter_unknown", "items[0][colour]", "Received unknown parameter: items[0][colour]"), f"{vars(err)}"
    err = _error(api.post, "refunds", amount=5, metadata_x="1", metadata="")
    assert err.message == "Received unknown parameters: metadata_x, metadata", f"each is named: {err.message}"
    assert not made, "and nothing was done"
    api.post("refunds", "key-1", amount=5, items=[{"price": "a"}], metadata={"any": "x"}, expand=["charge"])
    assert stripe.calls[-1].params == {
        "amount": "5", "items": [{"price": "a"}], "metadata": {"any": "x"}, "expand": ["charge"]}, \
        f"the key was still free, and the route sees them nested: {stripe.calls[-1].params}"


@th.django_unit_test("stripe client: every row of a list, over all its pages")
def test_pages(opts):
    api, stripe, made = _world()
    assert list(api.pages("refunds")) == [], "an empty list has no rows"
    assert stripe.calls[-1].params == {"limit": "100"}, f"the largest page: {stripe.calls[-1].params}"
    for amount in range(1, 6):
        api.post("refunds", amount=amount)
    stripe.calls.clear()
    rows = list(api.pages("refunds", limit=2, created={"gte": 17}))
    assert [row["amount"] for row in rows] == [5, 4, 3, 2, 1], f"each once, newest first: {rows}"
    base = {"limit": "2", "created": {"gte": "17"}}
    assert [call.params for call in stripe.calls] == [
        base, {**base, "starting_after": rows[1]["id"]}, {**base, "starting_after": rows[3]["id"]}], \
        f"three pages, each after the last row of the one before: {[call.params for call in stripe.calls]}"
    stripe.calls.clear()
    assert next(api.pages("refunds", limit=2))["amount"] == 5 and len(stripe.calls) == 1, \
        "a page is asked for when it is needed"
    stripe.fail(500)
    assert _error(list, api.pages("refunds")).status == 500, "a page that fails ends the list with the error"


@th.django_unit_test("stripe client: the key is in no error")
def test_key_is_never_shown(opts):
    from mojo.apps.billing.services.stripe_api import StripeApi
    _, stripe, _ = _world()
    wrong = "sk_test_wrong_7Qx9"
    status = {}

    def check(why, key, transport):
        api = StripeApi(key, transport=transport)
        err = _error(api.get, "refunds")
        shown = "".join([str(err), repr(err), repr(api), repr(vars(err)), *traceback.format_exception(err)])
        assert key.strip() not in shown and "7Qx9" not in shown, f"{why}: the error shows the key"
        assert err.__context__ is None, f"{why}: the error under it can show the key"
        status[why] = err.status

    def unsendable(method, url, headers, **kwargs):
        requests.Request(method, url, headers=headers).prepare()

    def not_latin(method, url, headers, **kwargs):
        headers["Authorization"].encode("latin-1")
    check("a wrong key", wrong, stripe)
    check("a key with a line end", f"{wrong}\n", unsendable)
    check("a shortened key", f"{wrong}…", not_latin)
    assert status == {"a wrong key": 401, "a key with a line end": None, "a shortened key": None}, \
        f"only Stripe can say that a key is wrong: {status}"
