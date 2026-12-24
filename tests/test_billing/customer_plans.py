"""What a customer sees and does with subscriptions and autopay, over REST."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt

SEE, PAY, CHANGE = "view_account_billing", "pay_account_billing", "change_account_plan"


def _world(opts, name, **issuer):
    w = bt.World(opts, name, **{"auto_issue_days": 0, "terms_days": 5000, "customer_can_cancel": True, **issuer})
    return w, w.provider()


def _body(**values):
    return {"idempotency_key": bt.new_key(), **values}


def _bills(account):
    from mojo.apps.billing.models import Invoice
    return list(Invoice.objects.filter(account=account).order_by("pk"))


def _due(invoice, due_on):
    type(invoice).objects.filter(pk=invoice.pk).update(due_on=due_on)


def _held(w, account):
    """The account's autopay waits for approval of this one."""
    w.subscribe(account, w.plan(), "2037-02-01", quantity=100)
    w.run(account, "2037-02-01")
    bill = _bills(account)[-1]
    assert bill.is_held(), f"over the limit: {bill.autopay_state!r}"
    return bill


@th.django_unit_test("customer plans: who sees them, who pays, and who ends them")
def test_who(opts):
    w, _ = _world(opts, "plans-who")
    top = w.group()
    group = w.group(top)
    person = w.user()
    account, personal = w.account(group), w.account(user=person)
    everything = {"see", "pay", "change"}
    callers = {
        "a member who may only look": (w.signed_in(w.member(group, SEE)), {"see"}, set()),
        "a member who may only pay": (w.signed_in(w.member(group, PAY)), {"pay"}, set()),
        "a member who may only change": (w.signed_in(w.member(group, CHANGE)), {"change"}, set()),
        "a group's key": (w.key(group, SEE, PAY, CHANGE), everything, set()),
        "a key that may only pay": (w.key(group, PAY), {"pay"}, set()),
        "a person with their own account": (w.signed_in(person), set(), everything),
        "a member with staff permissions only": (w.signed_in(w.member(group, *bt.STAFF)), set(), set()),
        "a parent's member": (w.signed_in(w.member(top, SEE, PAY, CHANGE)), set(), set()),
        "a parent's key": (w.key(top, SEE, PAY, CHANGE), set(), set()),
        "another group's member": (w.signed_in(w.member(w.group(), SEE, PAY, CHANGE)), set(), set()),
        "global staff": (w.staff(), set(), set())}
    rows = {payer.pk: (w.issued(payer), w.subscribe(payer, w.plan())) for payer in (account, personal)}
    for who, (caller, on_group, on_person) in callers.items():
        for payer, may in ((account, on_group), (personal, on_person)):
            bill, plan = rows[payer.pk]
            for right, method, path, values in (
                    ("see", "get", "my/overview", {"account": payer.uuid}),
                    ("see", "get", "my/subscriptions", {"account": payer.uuid}),
                    ("see", "get", "my/autopay", {"account": payer.uuid}),
                    ("pay", "post", "my/autopay", {"account": payer.uuid, "enabled": False}),
                    ("pay", "post", f"my/approve_charge/{bill.uuid}", {}),
                    ("pay", "post", f"my/use_credit/{bill.uuid}", {}),
                    ("change", "post", f"my/cancel/{plan.uuid}", {})):
                got = caller.get(path, **values) if method == "get" else caller.post(path, _body(**values))
                assert (bt.answer(got) != (404, "not_found")) == (right in may) and got.status_code < 500, \
                    f"{who}: {method} {path} of the {'group' if payer is account else 'person'}: {got.status_code} {got.json}"
        listed = {row["uuid"] for row in caller.get("my/subscriptions").json["data"]}
        assert listed == {rows[payer.pk][1].uuid for payer, may in ((account, on_group), (personal, on_person))
                          if "see" in may}, f"{who} must list their own only: {listed}"
    caller = callers["a group's key"][0]
    bill, plan = rows[account.pk]
    for bad in ("0" * 32, "nope", str(plan.pk), bill.uuid):
        assert bt.answer(caller.post(f"my/cancel/{bad}", _body())) == (404, "not_found"), f"cancel {bad}"
        for path in ("my/overview", "my/subscriptions", "my/autopay"):
            assert bt.answer(caller.get(path, account=bad)) == (404, "not_found"), f"{path} of {bad}"
    nobody = bt.Caller(opts.client, "nope")
    for path in ("my/overview", "my/subscriptions", "my/autopay"):
        assert nobody.get(path, account=account.uuid).status_code in (401, 403), f"{path}: signed in only"


@th.django_unit_test("customer plans: the buttons of an account, and what each subscription shows")
def test_shapes(opts):
    from mojo.apps.billing.models import IssuerProfile
    w, _ = _world(opts, "plans-shape")
    group, person = w.group(), w.user()
    account = w.account(group)
    w.account(user=person)
    looks, pays, ends = (w.signed_in(w.member(group, SEE, *more)) for more in ((), (PAY,), (CHANGE,)))

    def rights(caller):
        return [(row["group"], row["can"]) for row in caller.get("my/accounts").json["data"]]
    for caller, may in ((looks, {"pay": False, "cancel": False, "change": False}),
                        (pays, {"pay": True, "cancel": False, "change": False}),
                        (ends, {"pay": False, "cancel": True, "change": False})):
        assert rights(caller) == [(group.pk, may)], f"expected {may}: {rights(caller)}"
    assert rights(w.signed_in(person)) == [(None, {"pay": True, "cancel": True, "change": False})], \
        "their own account, without a group"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(customer_can_cancel=False, customer_can_change=True)
    assert rights(ends) == [(group.pk, {"pay": False, "cancel": False, "change": True})], "only what the issuer allows"

    row = w.subscribe(account, w.plan(name="Kiosk"), quantity=2, reference="K-9", detail={"site": "PRIVATE"})
    signup = w.subscribe(account, w.plan(), pay_first=True)
    listed = looks.get("my/subscriptions", account=account.uuid).json
    assert (listed["count"], [found["uuid"] for found in listed["data"]]) == (2, [signup.uuid, row.uuid]), "newest first"
    first, second = listed["data"]
    assert set(second) == {
        "uuid", "revision", "plan", "quantity", "unit_amount", "currency", "status", "reference", "starts_on",
        "period_start", "period_end", "bills_on", "ends_on", "pay_invoice", "changes"}, f"no more than this: {sorted(second)}"
    assert (second["plan"], second["quantity"], second["unit_amount"], second["status"], second["pay_invoice"]) == \
        ({"slug": row.plan.slug, "name": "Kiosk", "description": "", "interval": "month"}, 2, 9900, "active", None), \
        f"{second}"
    assert (first["status"], first["pay_invoice"]) == ("pending", _bills(account)[0].uuid), "what a sign-up must pay"
    assert "PRIVATE" not in str(listed), "never the project's own details"
    assert looks.get("my/subscriptions", size=1, start=1).json["data"][0]["uuid"] == row.uuid, "in pages"


@th.django_unit_test("customer plans: ending one needs the switch, a recent login and the usual checks")
def test_cancel(opts):
    from mojo.apps.billing.models import BillingEvent, IssuerProfile
    w, _ = _world(opts, "plans-end", customer_can_cancel=False)
    group = w.group()
    account, person = w.account(group), w.member(group, SEE, CHANGE)
    caller = w.signed_in(person)
    row = w.subscribe(account, w.plan())
    w.run(account, row.starts_on.isoformat())
    row = bt.fresh(row)
    path = f"my/cancel/{row.uuid}"
    assert bt.answer(caller.post(path, _body())) == (400, "not_supported"), "the issuer does not allow it"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(customer_can_cancel=True)
    assert w.signed_in(person, age=1000).post(path, _body()).status_code == 440, "a recent login"
    for why, body, expected in (
            ("no request ID", {}, (400, "idempotency_key_required")),
            ("a day of their own", _body(ends_on="2020-01-01"), (400, "invalid_field")),
            ("an old copy", _body(expected_revision=row.revision - 1), (409, "record_changed"))):
        got = bt.answer(caller.post(path, body))
        assert got == expected, f"{why}: expected {expected}, got {got}"
    assert bt.fresh(row).ends_on is None, "a refusal changes nothing"
    body = _body(reason="Too many machines", expected_revision=row.revision)
    done = caller.post(path, body)
    assert done.status_code == 200 and (done.json["data"]["ends_on"], done.json["data"]["bills_on"]) == \
        (row.period_end.isoformat(), None), f"it ends with the paid period: {done.json}"
    assert set(done.json["data"]) == set(caller.get("my/subscriptions").json["data"][0]), "as in the list"
    assert caller.post(path, body).json["data"] == done.json["data"], "a retry gets the same answer"
    event = BillingEvent.objects.get(account=account, kind="subscription.end_set")
    assert (event.user_id, event.reason) == (person.pk, "Too many machines"), "one event, with who and why"

    signup = w.subscribe(account, w.plan(), pay_first=True)
    assert caller.post(f"my/cancel/{signup.uuid}", _body()).json["data"]["status"] == "ended", "an unpaid sign-up ends now"
    assert _bills(account)[-1].state == "void", "with its invoice"


@th.django_unit_test("customer autopay: read the words, agree, and say no")
def test_autopay(opts):
    from mojo.apps.billing.models import AutopayConsent, BillingEvent
    from mojo.apps.billing.services import autopay
    w, sandbox = _world(opts, "plans-auto", legal_name="Laundry Works LLC")
    group = w.group()
    account, person = w.account(group, mode="test"), w.member(group, SEE, PAY)
    caller, old = w.signed_in(person), w.signed_in(person, age=1000)

    def read():
        return caller.get("my/autopay", account=account.uuid).json["data"]
    words, version = autopay.text(account)
    assert read() == {"enabled": False, "max_amount": None, "starts_on": None, "method": None,
                      "text": words, "version": version}, f"off, with the words to agree to: {read()}"

    def post(who=caller, **values):
        return who.post("my/autopay", _body(account=account.uuid, **values))
    assert bt.answer(post(enabled=True, version=version)) == (409, "wrong_state"), "nothing to charge yet"
    w.save_method(sandbox, account)
    for why, got, expected in (
            ("no request ID", caller.post("my/autopay", {"account": account.uuid, "enabled": True}),
             (400, "idempotency_key_required")),
            ("neither on nor off", post(version=version), (400, "invalid_field")),
            ("text for on", post(enabled="yes", version=version), (400, "invalid_field")),
            ("no version", post(enabled=True), (409, "record_changed")),
            ("a day of their own", post(enabled=True, version=version, starts_on="2020-01-01"), (400, "invalid_field"))):
        assert bt.answer(got) == expected, f"{why}: expected {expected}, got {bt.answer(got)}"
    assert post(old, enabled=True, version=version).status_code == 440, "agreeing needs a recent login"
    assert not AutopayConsent.objects.filter(account=account).exists(), "a refusal leaves nothing"
    done = post(enabled=True, version=version, max_amount=20000)
    today = account.issuer.local_day().isoformat()
    assert done.status_code == 200 and done.json["data"] == read(), f"the answer is what is read next: {done.json}"
    methods = caller.get("my/methods", account=account.uuid).json["data"]
    assert (read()["enabled"], read()["max_amount"], read()["starts_on"], read()["method"]) == \
        (True, 20000, today, methods[0]), f"on, with the card as in the list of methods: {read()}"
    consent = autopay.find(account)
    assert (consent.user_id, bool(consent.ip), consent.text) == (person.pk, True, words), "who, from where, and to what"
    shown = w.staff().get(f"account/{account.pk}").json["data"]
    assert shown["autopay"] == {"max_amount": 20000, "starts_on": today}, f"staff see that it is on: {shown['autopay']}"
    off = post(old, enabled=False)
    assert off.status_code == 200 and off.json["data"]["enabled"] is False, "a no needs no login"
    assert post(old, enabled=False).status_code == 200, "and can be said twice"
    assert w.staff().get(f"account/{account.pk}").json["data"]["autopay"] is None, "staff see that too"

    for whose in ({"user": person, "override_user": True}, {"user": person}, {}):
        key = w.key(group, PAY, **whose)
        assert post(key, enabled=True, version=version).json["data"]["enabled"] is True, f"a key may agree: {whose}"
        event = BillingEvent.objects.filter(account=account, kind="autopay.turned_on").latest("pk")
        assert autopay.find(account).user_id is None and event.actor.get("api_key_id"), \
            f"then no person did, also not the one it is linked to, and the event names the key: {whose} {event.actor}"
    post(enabled=True, version=version, max_amount=100)
    bill = _held(w, account)
    done = key.post(f"my/approve_charge/{bill.uuid}", _body())
    event = BillingEvent.objects.get(account=account, kind="autopay.approved")
    assert done.status_code == 200 and event.user_id is None and event.actor.get("api_key_id"), "and approve a charge"


@th.django_unit_test("customer plans: which invoices are open, wait, or will be charged, and when")
def test_invoices(opts):
    from django.db import connection
    from django.test import Client
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.billing.services import attempts, autopay, methods
    w, sandbox = _world(opts, "plans-bills")
    group = w.group()
    account = w.account(group, mode="test")
    caller, looks = w.signed_in(w.member(group, SEE, PAY)), w.signed_in(w.member(group, SEE))
    card = w.save_method(sandbox, account)
    w.agree(account)
    hand, paid = w.issued(account), w.issued(account)
    w.pay(account, 100, paid)
    w.subscribe(account, w.plan(), "2037-02-10")
    w.run(account, "2037-02-10")
    bill = _bills(account)[-1]
    _due(bill, "2037-03-01")

    def shown(invoice=bill):
        rows = {row["uuid"]: row for row in looks.get("my/invoices", size=100).json["data"]}
        full = looks.get(f"my/invoice/{invoice.uuid}").json["data"]
        row = rows[invoice.uuid]
        assert (full["needs_approval"], full["charge_on"]) == (row["needs_approval"], row["charge_on"]), \
            f"the list and the invoice agree: {row} {full}"
        assert full["account"] == account.uuid, "the invoice says whose it is"
        return row["needs_approval"], row["charge_on"]
    opened = [row["uuid"] for row in looks.get("my/invoices", open=1).json["data"]]
    assert opened == [bill.uuid, hand.uuid], "only what is owed"
    assert looks.get("my/invoices").json["count"] == 3, "without it, all of them"
    assert (shown(), shown(hand), shown(paid)) == ((False, "2037-03-01"), (False, None), (False, None)), \
        "the subscription's is charged on its due date"
    sandbox.fail_next("charge_saved_method", "declined")
    w.run(account, "2037-03-01")
    assert shown() == (False, "2037-03-04"), "after a failure, the day of the next try"
    page = w.start(bill)
    assert shown() == (False, None), "nothing while the customer is paying"
    attempts.close_open(page)
    methods.remove(card)
    assert shown() == (False, None), "nothing without a method"
    w.save_method(sandbox, account)
    assert shown() == (False, "2037-03-04"), "and again with one"
    autopay.turn_off(account)
    assert shown() == (False, None), "nothing after a no"

    w.agree(account, max_amount=9900)
    waits = _held(w, account)
    assert shown(waits) == (True, None), "too large, it waits"
    path = f"my/approve_charge/{waits.uuid}"
    assert bt.answer(looks.post(path, _body())) == (404, "not_found"), "for who may pay"
    assert bt.answer(caller.post(path, _body(expected_revision=0))) == (409, "record_changed"), "an old copy"
    done = caller.post(path, _body(expected_revision=waits.revision)).json["data"]
    assert done == caller.get(f"my/invoice/{waits.uuid}").json["data"], "the answer is the invoice"
    assert shown(waits) == (False, bt.fresh(waits).due_on.isoformat()), "approved, it is charged"
    _due(waits, w.issuer.local_day() - datetime.timedelta(days=3))
    assert shown(waits) == (False, w.issuer.local_day().isoformat()), "approved late, it is charged today"
    assert bt.answer(caller.post(path, _body())) == (409, "wrong_state"), "once"

    w.pay(account, 500)
    body = _body(amount=200)
    done = caller.post(f"my/use_credit/{waits.uuid}", body)
    assert done.json["data"]["paid_amount"] == 200 and bt.fresh(account).credit_amount == 300, f"a part: {done.json}"
    assert caller.post(f"my/use_credit/{waits.uuid}", body).json["data"]["paid_amount"] == 200, "once"
    assert caller.post(f"my/use_credit/{waits.uuid}", _body()).json["data"]["paid_amount"] == 500, "or all of it"
    assert bt.answer(caller.post(f"my/use_credit/{waits.uuid}", _body(amount=1))) == (422, "over_limit"), "no more"
    bt.assert_books(account)

    w.agree(account)
    w.run(account, "2037-12-10")
    client = Client(HTTP_AUTHORIZATION=looks.headers["Authorization"])

    def count(size):
        url = f"/api/billing/my/invoices?open=1&size={size}"
        client.get(url)             # the first request also fills caches
        connection.queries_log.clear()   # a full log (9000 queries) captures nothing
        with CaptureQueriesContext(connection) as queries:
            rows = client.get(url).json()["data"]
        assert len(rows) == size and all(row["charge_on"] for row in rows), f"{len(rows)} rows, all charged"
        return len(queries)
    assert count(1) == count(20), "20 invoices take as many queries as one"


@th.django_unit_test("customer overview: what is owed, what is late, and what comes next")
def test_overview(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import attempts, invoices, pending
    w, sandbox = _world(opts, "plans-sum")
    group = w.group()
    account, other = w.account(group, mode="test"), w.account(mode="test")
    caller = w.signed_in(w.member(group, SEE))

    def read():
        return caller.get("my/overview", account=account.uuid).json["data"]
    assert read() == {"currency": "USD", "balance_amount": 0, "overdue_amount": 0, "credit_amount": 0,
                      "next_invoice": None}, f"nothing yet: {read()}"
    late, _, forgiven = w.issued(account, 300), w.issued(account, 50), w.issued(account, 7)
    _due(late, "2026-01-01")
    w.pay(account, 100, late)
    w.draft(account, 9)
    w.issued(other, 4000)
    invoices.write_off(forgiven, "x")
    w.pay(account, 25)
    today = account.issuer.local_day()
    row = w.subscribe(account, w.plan(), (today + datetime.timedelta(days=5)).isoformat(), quantity=2, today=today)
    pending.add_pending(account, "Repair", 200, reason="x")
    assert read() == {
        "currency": "USD", "balance_amount": 250, "overdue_amount": 200, "credit_amount": 25,
        "next_invoice": {"date": row.bills_on.isoformat(), "estimated_amount": 20000, "plus_tax": False}}, f"{read()}"
    debit = w.start(late)
    sandbox.complete(debit.provider_ref, "submitted")
    attempts.sync(debit)
    assert (read()["balance_amount"], read()["overdue_amount"]) == (250, 0), "what is on its way is not late"
    assert Invoice.objects.filter(account=account, state="draft").count() == 1, "reading makes no invoice"


@th.django_unit_test("customer plans: many subscriptions are a row for each plan and price, and can be found")
def test_groups(opts):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.billing.services import plan_changes, subscriptions
    w = bt.World(opts, "plan-rows")
    group, other = w.group(), w.group()
    account, theirs = w.account(group), w.account(other)
    today = w.issuer.local_day().isoformat()
    pro, basic = w.plan(1200, name="Pro"), w.plan(600, name="Basic")
    rows = [w.subscribe(account, pro, today, reference=f"Harbor {number}", detail={"serial_number": f"A-{number}"})
            for number in range(5)]
    rows += [w.subscribe(account, basic, today, quantity=3, reference="Zoo"),
             w.subscribe(account, pro, today, custom_unit_amount=1000, reference="Agreed")]
    gone = w.subscribe(account, basic, today, reference="Gone")
    w.subscribe(theirs, pro, today, reference="Harbor other")
    w.run(account, today)
    type(gone).objects.filter(pk=gone.pk).update(state="ended")
    plan_changes.start(account, [{"subscription": row.pk, "plan": basic.slug} for row in rows[:2]], when="next_period",
                       key=bt.new_key())
    plan_changes.start(account, [{"subscription": rows[2].pk, "ends": True}], key=bt.new_key())
    caller, staff = w.signed_in(w.member(group, SEE)), w.staff("view_billing")
    expected = [
        {"plan": {"slug": plan.slug, "name": plan.name}, "interval": "month", "unit_amount": price, "currency": "USD",
         "count": count, "quantity": quantity, "amount": price * quantity, "ending": ending, "changing": changing}
        for plan, price, count, quantity, ending, changing in (
            (basic, 600, 1, 3, 0, 0), (pro, 1200, 5, 5, 1, 2), (pro, 1000, 1, 1, 0, 0))]
    got = caller.get("my/subscription_groups", account=account.uuid)
    assert got.json["data"] == expected, f"{got.json}"
    assert staff.get("subscription_groups", account=account.pk).json["data"] == expected, "the same for staff"
    assert w.signed_in(w.member(group, "view_billing")).get(
        "subscription_groups", account=account.pk).status_code == 200, "and for staff of the group"
    assert bt.answer(caller.get("my/subscription_groups", account=theirs.uuid)) == (404, "not_found"), "not of others"
    for who, one in (("a customer", caller), ("staff of another", w.signed_in(w.member(other, "view_billing")))):
        got = one.get("subscription_groups", account=account.pk)
        assert got.status_code == 403, f"{who}: {got.status_code}"
    with CaptureQueriesContext(connection) as queries:
        subscriptions.groups(bt.fresh(account))
    assert len(queries) < 8, f"not one query for each: {len(queries)}"

    def found(**values):
        got = caller.get("my/subscriptions", account=account.uuid, **values).json
        assert got["count"] == len(got["data"]), f"{values}: {got}"
        return {row if isinstance(row, str) else row["reference"] for row in got["data"]}
    assert found(search="harbor") == {f"Harbor {number}" for number in range(5)}, "by its name"
    assert found(search="a-3") == {"Harbor 3"} and found(search="basic") == {"Zoo", "Gone"}, "its facts, or its plan"
    assert found(search="serial number a-3") == {"Harbor 3"}, "a fact in the words that the bill's list has"
    assert found(plan=basic.slug, open=1) == {"Zoo"}, "without what ended"
    assert found(plan=pro.slug, search="harbor", ids_only=1) == {str(row.uuid) for row in rows[:5]}, "all to choose"
    got = caller.get("my/subscriptions", search="harbor", ids_only=1).json
    assert got["count"] == 5, f"never those of another customer: {got}"
