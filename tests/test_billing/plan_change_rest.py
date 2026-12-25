"""Changing plans over REST: who may, what they send, and what they get back."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing.plan_offers import _part, _pay, _plan, _started, _world

SEE, PAY, CHANGE = "view_account_billing", "pay_account_billing", "change_account_plan"


def _body(account, *rows, **values):
    return {"account": account.uuid, "changes": list(rows), "idempotency_key": bt.new_key(), **values}


@th.django_unit_test("customer change: preview it, agree, pay, and see it started")
def test_customer(opts):
    from mojo.apps.billing.models import BillingEvent
    w, sandbox = _world(opts, "pr-flow")
    basic, pro = _plan(w, "Basic", 9900), _plan(w, "Pro", 14900)
    w.plan(29900, name="Private")
    group = w.group()
    account, row = _started(w, basic, w.account(group, mode="test"))
    person = w.member(group, SEE, PAY, CHANGE)
    caller = w.signed_in(person)
    offered = caller.get("my/plans", account=account.uuid).json["data"]
    assert [(plan["name"], plan["unit_amount"]) for plan in offered] == [("Basic", 9900), ("Pro", 14900)], f"{offered}"
    asked = {"subscription": row.uuid, "plan": pro.slug}
    shown = caller.post("my/change_preview", {"account": account.uuid, "changes": [asked]})
    assert shown.status_code == 200, f"{shown.json}"
    shown = shown.json["data"]
    assert set(shown) == {
        "currency", "bills", "groups", "before", "after", "credit_amount", "ended_discounts", "replaces", "refused",
        "card_only", "expires_at", "over_limit", "version"}, f"{sorted(shown)}"
    for why, body, expected in (
            ("no version", _body(account, asked), (400, "invalid_field")),
            ("an old version", _body(account, asked, version="x"), (409, "record_changed")),
            ("a price of their own", _body(account, {**asked, "custom_unit_amount": 1}, version="x"), (400, "invalid_field")),
            ("a day of their own", _body(account, asked, version="x", when="now"), (400, "invalid_field")),
            ("a number for a subscription", _body(account, {**asked, "subscription": row.pk}, version="x"),
             (400, "invalid_field")),
            ("no request ID", {**_body(account, asked, version="x"), "idempotency_key": None},
             (400, "idempotency_key_required"))):
        got = bt.answer(caller.post("my/change", body))
        assert got == expected, f"{why}: expected {expected}, got {got}"
    assert w.signed_in(person, age=1000).post("my/change", _body(account, asked, version="x")).status_code == 440, \
        "a recent login"
    body = _body(account, asked, version=shown["version"], reason="We grew")
    done = caller.post("my/change", body)
    assert done.status_code == 200, f"{done.json}"
    change = done.json["data"]
    assert set(change) == {"uuid", "revision", "created", "by_customer", "state", "counts", "groups", "expires_at",
                           "pay_invoice"}, f"{sorted(change)}"
    assert (change["state"], change["groups"][0]["to"]["name"]) == ("unpaid", "Pro"), f"{change}"
    assert caller.post("my/change", body).json["data"] == change, "a retry gets the same answer"
    bill = caller.get(f"my/invoice/{change['pay_invoice']}").json["data"]
    assert (bill["total_amount"], bill["pay_by"]) == (_part(row, 5000), change["expires_at"]), f"{bill}"
    assert bill["lines"][0]["title"] == "Change from Basic to Pro", f"{bill['lines']}"
    from mojo.apps.billing.models import Invoice
    _pay(w, sandbox, Invoice.objects.get(uuid=bill["uuid"]))
    listed = caller.get("my/changes", account=account.uuid).json["data"]
    assert [(one["state"], one["pay_invoice"], one["counts"]) for one in listed] == [("done", None, {"started": 1})], f"{listed}"
    assert caller.get("my/changes", open=1).json["data"] == [], "nothing is open"
    event = BillingEvent.objects.get(account=account, kind="subscription.change_scheduled")
    assert (event.user_id, event.reason) == (person.pk, "We grew"), "history shows who asked"
    down = caller.post("my/change_preview", {"account": account.uuid, "changes": [{**asked, "plan": basic.slug}]}).json["data"]
    waits = caller.post("my/change", _body(account, {**asked, "plan": basic.slug}, version=down["version"])).json["data"]
    mine = caller.get("my/subscriptions", account=account.uuid).json["data"][0]["changes"]
    assert (waits["state"], mine[0]["change"], mine[0]["to"]["name"]) == ("waiting", waits["uuid"], "Basic"), f"{mine}"
    back = caller.post(f"my/change_undo/{waits['uuid']}", {"idempotency_key": bt.new_key()})
    assert back.status_code == 200 and back.json["data"]["state"] == "canceled", f"{back.json}"
    bt.assert_books(account)


@th.django_unit_test("customer change: while it waits for payment, every page and list has it, and until when")
def test_unpaid(opts):
    from mojo.apps.billing.models import Subscription
    from mojo.helpers import dates
    # It ends with the business's day, so take one whose day is not nearly over.
    zone = "America/New_York" if dates.utcnow().hour in (13, 14, 15) else "Asia/Tokyo"
    w, _ = _world(opts, "pr-unpaid", timezone=zone)
    basic, pro = _plan(w, "Basic", 9900), _plan(w, "Pro", 14900)
    group = w.group()
    account, row = _started(w, basic, w.account(group, mode="test"))
    today = account.issuer.local_day()
    tomorrow = today + datetime.timedelta(days=1)
    Subscription.objects.filter(pk=row.pk).update(period_end=tomorrow, bills_on=tomorrow)
    caller, staff = w.signed_in(w.member(group, SEE, PAY, CHANGE)), w.staff()
    asked = {"subscription": row.uuid, "plan": pro.slug}
    shown = caller.post("my/change_preview", {"account": account.uuid, "changes": [asked]}).json["data"]
    change = caller.post("my/change", _body(account, asked, version=shown["version"])).json["data"]
    until = caller.get(f"my/invoice/{change['pay_invoice']}").json["data"]["pay_by"]
    assert until == int(account.issuer.end_of_day(today).timestamp()), f"until its next period: {until}"
    assert [(type(row["expires_at"]), row["expires_at"]) for row in (shown, change)] == [(int, until)] * 2, \
        f"in seconds, as every time: {shown['expires_at']} {change['expires_at']} {until}"
    pk = staff.get("subscription_change", account=account.pk).json["data"][0]["id"]
    for who, path, find in (
            (caller, "my/changes", lambda data: data[0]),
            (caller, "my/subscriptions", lambda data: data[0]["changes"][0]),
            (staff, "subscription_change", lambda data: data[0]),
            (staff, f"subscription_change/{pk}", lambda data: data),
            (staff, f"subscription/{row.pk}", lambda data: data["changes"][0])):
        got = who.get(path, account=account.uuid if who is caller else account.pk)
        assert got.status_code == 200, f"{path}: {got.status_code} {got.json}"
        found = find(got.json["data"])
        assert (found["state"], found["expires_at"]) == ("unpaid", until), f"{path}: {found}"
    assert caller.get("my/subscriptions", open=1).json["data"][0]["changes"][0]["pay_invoice"] == change["pay_invoice"], \
        "and what to pay"


@th.django_unit_test("customer change: who may, what the business allows, and only their own")
def test_who(opts):
    from mojo.apps.billing.models import IssuerProfile
    from mojo.apps.billing.services import plan_changes
    w, _ = _world(opts, "pr-who")
    basic = _plan(w, "Basic", 9900)
    group = w.group()
    account, row = _started(w, basic, w.account(group, mode="test"))
    change = plan_changes.start(account, [{"subscription": row.pk, "quantity": 2}], when="next_period", key=bt.new_key())
    asked = {"subscription": row.uuid, "quantity": 3}
    may = w.signed_in(w.member(group, SEE, CHANGE))
    refused = {
        "a member who may only look and pay": w.signed_in(w.member(group, SEE, PAY)),
        "another group's member": w.signed_in(w.member(w.group(), SEE, PAY, CHANGE)),
        "a parent's member": w.signed_in(w.member(w.group(), CHANGE)),
        "staff": w.staff()}
    for who, caller in refused.items():
        for path, body in (("my/change_preview", {"account": account.uuid, "changes": [asked]}),
                           ("my/change", _body(account, asked, version="x")),
                           (f"my/change_undo/{change.uuid}", {"idempotency_key": bt.new_key()})):
            got = bt.answer(caller.post(path, body))
            assert got == (404, "not_found"), f"{who} must not {path}: {got}"
    got = bt.answer(refused["another group's member"].get("my/plans", account=account.uuid))
    assert got == (404, "not_found"), f"nor see the plans: {got}"
    foreign = w.subscribe(w.account(mode="test"), basic)
    got = bt.answer(may.post("my/change_preview", {
        "account": account.uuid, "changes": [{**asked, "subscription": foreign.uuid}]}))
    assert got == (404, "not_found"), f"another account's subscription: {got}"
    shown = may.post("my/change_preview", {"account": account.uuid, "changes": [asked]}).json["data"]
    assert "business" in shown["refused"][0]["reason"], f"what staff agreed stays: {shown['refused']}"
    undo = bt.answer(may.post(f"my/change_undo/{change.uuid}", {"idempotency_key": bt.new_key()}))
    assert undo == (400, "not_supported"), f"and they cannot take it back: {undo}"
    ends = {"account": account.uuid, "changes": [{"subscription": row.uuid, "ends": True}]}
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(customer_can_cancel=False)
    assert bt.answer(may.post("my/change_preview", ends)) == (400, "not_supported"), "ending has its own switch"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(customer_can_change=False)
    assert bt.answer(may.post("my/change_preview", {**ends, "changes": [asked]})) == (400, "not_supported"), "and so has changing"
    assert may.get("my/plans", account=account.uuid).json["data"] == [], "then there is nothing to choose"
    key = w.key(group, SEE, CHANGE)
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(customer_can_change=True)
    assert key.post("my/change_preview", {"account": account.uuid, "changes": [asked]}).status_code == 200, "a group's key may"


@th.django_unit_test("customer change: ending with the old button can be taken back")
def test_cancel(opts):
    w, _ = _world(opts, "pr-cancel", customer_can_change=False)
    group = w.group()
    account, row = _started(w, _plan(w, "Basic", 9900), w.account(group, mode="test"))
    caller = w.signed_in(w.member(group, SEE, CHANGE))
    done = caller.post(f"my/cancel/{row.uuid}", {"idempotency_key": bt.new_key()}).json["data"]
    assert done["ends_on"] == row.period_end.isoformat() and done["changes"][0]["ends"] is True, f"{done}"
    back = caller.post(f"my/change_undo/{done['changes'][0]['change']}", {"idempotency_key": bt.new_key()})
    assert back.status_code == 200 and bt.fresh(row).ends_on is None, f"{back.json}"


@th.django_unit_test("staff change: over REST, and with a second person for the money it gives back")
def test_staff(opts):
    from mojo.apps.billing.models import ApprovalRequest, CreditNote, IssuerProfile, SubscriptionChange
    w, _ = _world(opts, "pr-staff", second_approval_amount=100)
    basic, pro = _plan(w, "Basic", 9900), _plan(w, "Pro", 14900)
    account, row = _started(w, pro, w.account(w.group(), mode="test"))
    asker, boss = w.staff(*bt.STAFF, "approve_money"), w.staff(*bt.STAFF, "approve_money")
    asked = {"account": account.pk, "changes": [{"subscription": row.pk, "plan": basic.slug}], "when": "now"}
    shown = asker.post("subscription_change/preview", asked).json["data"]
    assert shown["credit_amount"] == _part(row, 14900) - _part(row, 9900), f"{shown}"
    body = {**asked, "idempotency_key": bt.new_key(), "reason": "Too large", "version": shown["version"]}
    got = asker.post("subscription_change", body)
    assert got.status_code == 200 and got.json["data"]["approval"], f"it waits for a second person: {got.json}"
    first = ApprovalRequest.objects.get(account=account)
    assert (first.kind, first.amount, bt.fresh(row).plan.name) == (
        "subscription_change", shown["credit_amount"], "Pro"), f"{first.kind} {first.amount}"
    assert not SubscriptionChange.objects.filter(account=account).exists(), "nothing happened yet"

    def approve(ask, amount):
        ApprovalRequest.objects.filter(pk=ask.pk).update(amount=amount)
        return boss.post(f"approval/{ask.pk}", {"approve": bt.action(ask)}).json["data"]["status"]
    assert approve(first, first.amount - 1) == "failed", "more than was asked for needs a new request"
    assert not SubscriptionChange.objects.filter(account=account).exists(), "and nothing happened"
    asker.post("subscription_change", {**body, "idempotency_key": bt.new_key()})
    # A day later there is less left to give back.
    assert approve(ApprovalRequest.objects.latest("pk"), first.amount + 160) == "approved", "less is fine"
    assert bt.fresh(row).plan.name == "Basic", "and it is done"
    note = CreditNote.objects.get(account=account)
    assert (note.total_amount, note.reason) == (shown["credit_amount"], "Too large"), f"{note.total_amount}"
    plain = asker.post("subscription_change", {**asked, "when": "next_period", "idempotency_key": bt.new_key(),
                                               "changes": [{"subscription": row.pk, "quantity": 2}]})
    assert plain.json["data"]["state"] == "waiting", f"without money nobody else is needed: {plain.json}"
    shown = asker.get(f"subscription_change/{plain.json['data']['id']}").json["data"]
    assert shown["groups"][0]["to"]["quantity"] == 2 and shown["counts"] == {"waiting": 1}, f"{shown}"
    both = asker.post("subscription_change", {**asked, "idempotency_key": bt.new_key(), "by_customer": True})
    assert bt.answer(both) == (400, "invalid_field"), "nobody says who they are"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(second_approval_amount=None)
    bt.assert_books(account)


@th.django_unit_test("many subscriptions: one request, one preview, one bill, and it all adds up")
def test_many(opts):
    import time
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.billing.models import Invoice, Subscription, SubscriptionChange
    from mojo.apps.billing.services import discounts, plan_changes
    w = bt.World(opts, "pr-many", auto_issue_days=0, tax="fixed")
    basic = w.plan(1200, name="Basic", calendar_month=True)
    pro = w.plan(1900, name="Pro", calendar_month=True)
    first, middle, later = (datetime.date(2037, month, day) for month, day in ((4, 1), (4, 11), (5, 1)))

    def fleet(count):
        account = w.account(billing_address={"country": "XB"})
        discounts.add_discount(account, name="Fleet", percent_bps=700, starts_on="2020-01-01", reason="x")
        Subscription.objects.bulk_create([Subscription(
            account=account, plan=basic, state="active", starts_on=first, bills_on=first, reference=f"K-{i}")
            for i in range(count)])
        w.run(account, first.isoformat())
        return account, [{"subscription": pk} for pk in Subscription.objects.filter(
            account=account).values_list("pk", flat=True)]

    def queries(call):
        connection.queries_log.clear()
        with CaptureQueriesContext(connection) as found:
            result = call()
        return len(found), result
    took, counts = {}, {}
    for count in (50, 500):
        account, rows = fleet(count)
        asked = [{**row, "plan": pro.slug} for row in rows[:-1]] + [{**rows[-1], "ends": True}]
        clock = time.monotonic()
        shown_in, shown = queries(lambda: plan_changes.preview(account, asked, today=middle))
        done_in, change = queries(lambda: plan_changes.start(
            account, asked, version=shown["version"], today=middle, key=bt.new_key()))
        assert change.counts() == {"started": count - 1, "waiting": 1}, f"{change.counts()}"
        run_in, _ = queries(lambda: w.run(account, later.isoformat()))
        took[count], counts[count] = time.monotonic() - clock, (shown_in, done_in, run_in)
        same = [group["count"] for group in change.groups()]
        assert same == [count - 1, 1], f"one row for one kind of change: {same}"
        bill = Invoice.objects.filter(account=account).latest("pk")
        assert Invoice.objects.filter(account=account).count() == 2 and bill.lines.count() == 2 * (count - 1), \
            "one bill for all of them, with a line for each"
        assert bill.total_amount == shown["bills"][0]["total_amount"] + bill.tax_amount, "as the preview said, before tax"
        bt.assert_books(account)
    assert took[500] < 30, f"500 took {took[500]:.1f} s"
    few, many = counts[50], counts[500]
    # Each one that changes has events of its own to write, and nothing is read per row.
    assert all(b - a <= 450 * 6 for a, b in zip(few, many)) and many[0] < 1200, f"queries: {counts}"
    print(f"      50 and 500: {took} {counts}")
    ends = [{**row, "ends": True} for row in rows[:-1]]
    bad = w.subscribe(w.account(), basic)
    assert bt.refusal(plan_changes.start, account, [*ends, {"subscription": bad.pk, "ends": True}], today=later,
                      key=bt.new_key()) == "not_found", "one that is wrong"
    assert Subscription.objects.filter(account=account, ends_on=None).count() == 499, "stops all of it"
    change = plan_changes.start(account, ends, today=later, key=bt.new_key())
    assert SubscriptionChange.objects.filter(account=account).count() == 2 and change.counts() == {"waiting": 499}, "one request"
    plan_changes.undo(change, key=bt.new_key())
    assert Subscription.objects.filter(account=account, ends_on=None).count() == 499, "and one undo"
