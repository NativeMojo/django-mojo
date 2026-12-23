"""A provider's keys: who sets them, which are refused, and that they never come back."""
from testit import helpers as th
from tests.test_billing import _helpers as bt


def _new(w, issuer=None, **values):
    return {"issuer": (issuer or w.issuer).slug, "kind": "fake", "mode": "test", **values}


@th.django_unit_test("provider over REST: who may create one, and what is refused")
def test_create(opts):
    from mojo.apps.billing.models import BillingEvent, BillingProvider
    w = bt.World(opts, "key-new")
    boss = w.staff("configure_billing")
    group = w.group()
    for who, caller, code in (
            ("office staff", w.staff(), 403), ("an old login", w.staff("configure_billing", age=1000), 440),
            ("a member", w.signed_in(w.member(group, "configure_billing")), 403),
            ("a group's key", w.key(group, "configure_billing"), 403)):
        assert caller.post("provider", _new(w)).status_code == code, f"{who} must get {code}"
    for why, body, expected in (
            ("an unknown provider", _new(w, kind="nobody"), (400, "invalid_field")),
            ("no provider", _new(w, kind=None), (400, "invalid_field")),
            ("a list", _new(w, kind=["fake"]), (400, "invalid_field")),
            ("an unknown mode", _new(w, mode="play"), (400, "invalid_field")),
            ("an unknown issuer", {**_new(w), "issuer": "nobody"}, (400, "invalid_field")),
            ("a key", _new(w, api_key="x"), (400, "invalid_field")),
            ("its own secrets", _new(w, secrets={"api_key": "x"}), (400, "invalid_field"))):
        got = boss.post("provider", body)
        assert bt.answer(got) == expected, f"{why}: {got.status_code} {got.json}"
    assert not BillingProvider.objects.filter(issuer=w.issuer).exists(), "a refused one is not stored"
    made = boss.post("provider", _new(w)).json["data"]
    assert (made["kind"], made["mode"], made["is_active"], made["has_keys"]) == ("fake", "test", True, False), f"{made}"
    assert made["webhook_path"] == f"/api/billing/webhook/{made['uuid']}", f"where to send webhooks: {made}"
    assert "hosted_payment" in made["capabilities"], f"and what it can do: {made}"
    assert bt.answer(boss.post("provider", _new(w))) == (409, "already_exists"), "one active for each issuer and mode"
    assert boss.post("provider", _new(w, mode="live")).status_code == 200, "live money has its own"
    assert BillingEvent.objects.filter(issuer=w.issuer, kind="provider.created").count() == 2, "each is in the history"
    path = f"provider/{made['id']}"
    for name, value in (("account_ref", "x"), ("mode", "live"), ("kind", "x"), ("mojo_secrets", "x"),
                        ("secret", ["api_key", "x"]), ("secrets", {"api_key": "x"}), ("keys", {"api_key": "x"})):
        boss.post(path, {name: value, "expected_revision": made["revision"]})
        row = BillingProvider.objects.get(pk=made["id"])
        assert (row.account_ref, row.mode, row.kind, row.keys_are_set()) == ("", "test", "fake", False), \
            f"a posted {name} changed the record"
    off = boss.post(path, {"is_active": False, "expected_revision": bt.fresh(row).revision})
    assert off.json["data"]["is_active"] is False, f"switched off: {off.json}"
    assert boss.post("provider", _new(w)).status_code == 200, "then another can take its place"
    back = boss.post(path, {"is_active": True, "expected_revision": bt.fresh(row).revision})
    assert bt.answer(back) == (409, "already_exists"), "but not both"


@th.django_unit_test("provider over REST: one that is used for tax only is switched off for payments")
def test_create_for_tax(opts):
    from mojo.apps.billing.services import tax
    w = bt.World(opts, "key-tax")
    boss = w.staff("configure_billing")
    assert boss.post("provider", _new(w)).status_code == 200, "another one takes the payments"
    made = boss.post("provider", _new(w, kind="stripe", is_active=False))
    assert made.status_code == 200, f"beside it: {made.status_code} {made.json}"
    made = made.json["data"]
    assert (made["kind"], made["is_active"]) == ("stripe", False), f"{made}"
    assert "bank_transfer" in made["capabilities"], f"it could take payments too: {made}"
    got = boss.post(f"issuer/{w.issuer.pk}", {"tax_provider": "stripe", "expected_revision": bt.fresh(w.issuer).revision})
    assert got.status_code == 200 and got.json["data"]["tax_provider"] == "stripe", f"{got.status_code} {got.json}"
    row = tax.BillingProvider.objects.get(pk=made["id"])
    row.set_secret("api_key", "made up")
    row.save()
    assert tax.connect(bt.fresh(w.issuer), "test").row == row, "and once it has a key, the tax is asked there"


@th.django_unit_test("provider keys: tried first, and only for the same money and account")
def test_set_keys(opts):
    from mojo.apps.billing.models import BillingProvider
    from mojo.apps.billing.services.providers import fake
    w = bt.World(opts, "key-set")
    boss = w.staff("configure_billing")
    row = BillingProvider.objects.create(issuer=w.issuer, kind="fake", mode="test")
    path = f"provider/{row.pk}"
    mine, theirs, live = fake.new_account(), fake.new_account(), fake.new_account(mode="live")

    def send(caller=boss, **values):
        return caller.post(path, {"set_keys": bt.action(row, **values)})
    for why, values, expected in (
            ("nothing", {}, (400, "invalid_field")), ("a blank", {"api_key": " "}, (400, "invalid_field")),
            ("an empty key", {"api_key": ""}, (400, "invalid_field")),
            ("a number", {"api_key": 5}, (400, "invalid_field")),
            ("only the webhook secret", {"webhook_secret": "x"}, (400, "invalid_field")),
            ("a key the provider does not know", {"api_key": "nonsense"}, (400, "invalid_field")),
            ("a live key", {"api_key": live.api_key}, (400, "invalid_field")),
            ("only the public key", {"public_key": mine.public_key}, (400, "invalid_field")),
            ("a live public key", {"api_key": mine.api_key, "public_key": live.public_key}, (400, "invalid_field")),
            ("a secret as the public key", {"api_key": mine.api_key, "public_key": mine.api_key}, (400, "invalid_field")),
            ("a field nobody knows", {"api_key": mine.api_key, "x": 1}, (400, "invalid_field"))):
        got = send(**values)
        assert bt.answer(got) == expected, f"{why}: {got.status_code} {got.json}"
        assert not bt.fresh(row).keys_are_set() and not bt.fresh(row).public_key, f"{why} must not be stored"
    fake.Sandbox(mine.account_ref).fail_next("check_connection", "timeout_before")
    assert bt.answer(send(api_key=mine.api_key)) == (503, "provider_unavailable"), "not tried, so not stored"
    assert send(w.staff("configure_billing", age=1000), api_key=mine.api_key).status_code == 440, "a recent login"
    assert send(w.staff(), api_key=mine.api_key).status_code == 403, "not office staff"
    good = send(api_key=mine.api_key, webhook_secret=mine.webhook_secret)
    assert good.json["data"]["has_keys"] is True and good.json["data"]["account_ref"] == mine.account_ref, f"{good.json}"
    assert bt.answer(send(api_key=theirs.api_key)) == (400, "invalid_field"), \
        "another account: open payments could not be read any more"
    newer = fake.new_account(account_ref=mine.account_ref)
    assert send(api_key=newer.api_key).status_code == 200, "a new key for the same account"
    stored = bt.fresh(row)
    assert (stored.get_secret("api_key"), stored.get_secret("webhook_secret")) == (
        newer.api_key, mine.webhook_secret), "one can change without the other"
    shown = send(public_key=mine.public_key).json["data"]
    assert shown["public_key"] == mine.public_key, f"staff see the public one: {shown}"
    boss.post(path, {"public_key": newer.public_key, "expected_revision": bt.fresh(row).revision})
    assert bt.fresh(row).public_key == mine.public_key, "and it is set in this one way"
    stored = bt.fresh(row)
    assert (stored.get_secret("api_key"), stored.get_secret("public_key")) == (newer.api_key, None), "the others stay"
    assert send(public_key="").json["data"]["public_key"] == "", "empty takes the public one away"
    assert bt.fresh(row).get_secret("api_key") == newer.api_key, "and nothing else"
    old = bt.action(row, api_key=mine.api_key)
    send(webhook_secret="next")
    assert bt.answer(boss.post(path, {"set_keys": old})) == (409, "record_changed"), "an old copy"


@th.django_unit_test("provider keys: in no answer, log line, event or incident")
def test_never_shown(opts):
    from django.db.models import Q
    from mojo.apps.incident.models import Event
    from mojo.apps.logit.models import Log
    from mojo.apps.billing.models import BillingEvent
    w = bt.World(opts, "key-hide")
    sandbox = w.provider()
    boss, row = w.staff("configure_billing", *bt.STAFF), sandbox.row
    from mojo.apps.billing.services.providers import fake
    made = fake.new_account(account_ref=sandbox.account_ref)
    words = [made.api_key, made.webhook_secret, "WRONG-KEY-9f3a", sandbox.secret, "BODY-77c1"]
    path = f"provider/{row.pk}"
    texts = [str(boss.post(path, {"set_keys": bt.action(
        row, api_key=made.api_key, webhook_secret=made.webhook_secret)}).response)]
    texts.append(str(boss.post(path, {"set_keys": bt.action(row, api_key="WRONG-KEY-9f3a")}).response))
    body, headers = sandbox.webhook(made.webhook_secret, "payment", "x", note="BODY-77c1")
    for sent in (headers, {}):
        texts.append(str(opts.client.post(f"/api/billing/webhook/{row.uuid}", data=body, headers={
            **sent, "Content-Type": "application/json"}).response))
    for graph in ("basic", "list", "default"):
        texts += [str(boss.get(path, graph=graph).response), str(boss.get("provider", graph=graph).response)]
    texts.append(str(boss.get("event", kind="provider.keys_set").response))
    texts += [str(list(rows.values())) for rows in (
        BillingEvent.objects.filter(issuer=w.issuer), Event.objects.filter(metadata__provider=row.pk))]
    for text in texts:
        assert not [word for word in words if word in text], f"a secret is in: {text[:300]}"
    for word in words:
        found = Log.objects.filter(Q(log__contains=word) | Q(payload__contains=word))
        assert not found.exists(), f"a secret is in the log: {list(found.values_list('path', 'kind'))[:3]}"
    assert Log.objects.filter(path__contains=path).exists(), "the calls themselves are in the log, or this proves nothing"
