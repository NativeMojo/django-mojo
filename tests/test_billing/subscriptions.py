"""When a subscription starts, what each period costs, and how it ends.

The days are in years to come, because an invoice is issued on the real day."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt

day = datetime.date.fromisoformat


def _kinds(account):
    from mojo.apps.billing.models import BillingEvent
    return list(BillingEvent.objects.filter(account=account).order_by("pk").values_list("kind", flat=True))[1:]


def _lines(row, until):
    from mojo.apps.billing.services import subscriptions
    return [(line.period_start.isoformat(), line.period_end.isoformat(), line.list_amount)
            for line in subscriptions.unbilled(row, day(until))]


def _calendar(w, *prices, **fields):
    return w.plan(*prices, calendar_month=True, **fields)


@th.django_unit_test("subscription: when it starts and when it is billed first")
def test_first_day(opts):
    w = bt.World(opts, "sub-first")
    plans = {"calendar": _calendar(w), "monthly": w.plan(), "yearly": w.plan(interval="year")}
    for kind, starts_on, today, state, bills_on in (
            ("calendar", "2037-01-10", "2037-01-10", "active", "2037-02-01"),
            ("calendar", "2037-02-01", "2037-02-01", "active", "2037-02-01"),
            ("calendar", "2037-01-10", "2037-02-20", "active", "2037-03-01"),
            ("calendar", "2037-01-10", "2037-02-01", "active", "2037-02-01"),
            ("calendar", "2037-02-10", "2037-01-20", "pending", "2037-03-01"),
            ("monthly", "2037-01-10", "2037-01-10", "active", "2037-01-10"),
            ("monthly", "2037-01-10", "2037-02-20", "active", "2037-01-10"),
            ("yearly", "2037-01-31", "2037-01-20", "pending", "2037-01-31")):
        account = w.account()
        row = bt.fresh(w.subscribe(account, plans[kind], starts_on, today=day(today)))
        got = row.state, row.bills_on.isoformat(), row.period_start
        assert got == (state, bills_on, None), f"{kind} from {starts_on} typed in on {today}: {got}"
        assert _kinds(account) == ["subscription.created", "subscription.started"][:1 + (state == "active")], \
            f"a service that has not started must not be announced: {_kinds(account)}"


@th.django_unit_test("subscription: what cannot be sold is refused")
def test_refused(opts):
    from mojo.apps.billing.models import Subscription
    from mojo.apps.billing.services import subscriptions
    w = bt.World(opts, "sub-no")
    account, plan = w.account(), w.plan((9900, "2037-02-01"))
    foreign, off = w.plan(issuer=w.new_issuer()), w.plan(is_active=False)
    euro = w.account(currency="EUR")
    for why, call, expected in (
            ("before its first price", lambda: w.subscribe(account, plan, "2037-01-31"), "invalid_field"),
            ("in another currency", lambda: w.subscribe(euro, plan, "2037-02-01"), "invalid_field"),
            ("another issuer's plan", lambda: w.subscribe(account, foreign), "not_found"),
            ("another issuer's slug", lambda: w.subscribe(account, foreign.slug), "not_found"),
            ("a plan that is off", lambda: w.subscribe(account, off), "not_found"),
            ("no plan", lambda: w.subscribe(account, None), "invalid_field"),
            ("none of them", lambda: w.subscribe(account, plan, "2037-02-01", quantity=0), "invalid_field"),
            ("pay first, start later", lambda: subscriptions.subscribe(
                account, plan, starts_on="2037-02-02", today=day("2037-02-01"), pay_first=True), "invalid_field")):
        got = bt.refusal(call)
        assert got == expected, f"{why}: expected {expected}, got {got}"
    assert not Subscription.objects.filter(account__in=(account, euro)).exists(), "a refused one leaves nothing"
    assert w.subscribe(euro, plan, "2037-01-31", custom_unit_amount=0).state == "active", \
        "an agreed price needs no price on the plan"
    assert w.subscribe(account, plan.slug, "2037-02-01").plan_id == plan.pk, "a slug names the plan"


@th.django_unit_test("subscription: each period from anchor to anchor, and its share of the price")
def test_periods(opts):
    w = bt.World(opts, "sub-period")
    account = w.account()
    row = w.subscribe(account, _calendar(w), "2027-01-10", today=day("2027-02-20"))
    assert _lines(row, "2027-01-09") == [], "nothing before it starts"
    assert _lines(row, "2027-03-01") == [
        ("2027-01-10", "2027-02-01", 7026), ("2027-02-01", "2027-03-01", 9900),
        ("2027-03-01", "2027-04-01", 9900)], f"typed in late, three lines: {_lines(row, '2027-03-01')}"
    row.period_end, row.ends_on = day("2027-03-01"), day("2027-03-15")
    assert _lines(row, "2027-06-01") == [("2027-03-01", "2027-03-15", 4471)], "14 of 31 days, and no more"
    row.period_end, row.ends_on = day("2027-03-15"), day("2027-05-01")
    assert _lines(row, "2027-04-01") == [("2027-03-15", "2027-04-01", 5429), ("2027-04-01", "2027-05-01", 9900)], \
        f"moved to a later end, the rest of March first: {_lines(row, '2027-04-01')}"

    row = w.subscribe(account, w.plan(), "2027-01-31")
    assert [line[1:] for line in _lines(row, "2027-04-30")] == [
        ("2027-02-28", 9900), ("2027-03-31", 9900), ("2027-04-30", 9900), ("2027-05-31", 9900)], \
        f"the 31st comes back after a shorter month: {_lines(row, '2027-04-30')}"
    row = w.subscribe(account, w.plan(120000, interval="year"), "2028-02-29")
    assert [line[1:] for line in _lines(row, "2031-02-28")] == [
        ("2029-02-28", 120000), ("2030-02-28", 120000), ("2031-02-28", 120000), ("2032-02-29", 120000)], \
        f"and so does 29 February: {_lines(row, '2031-02-28')}"
    row = w.subscribe(account, w.plan(120000, interval="year"), "2027-01-31")
    row.period_end, row.ends_on = day("2028-01-31"), day("2028-03-15")
    assert _lines(row, "2029-01-01") == [("2028-01-31", "2028-03-15", 14426)], "44 of 366 days"
    row.period_end, row.ends_on = day("2028-03-15"), None
    assert _lines(row, "2029-01-01") == [("2028-03-15", "2029-01-31", 105574)], "and the other 322"


@th.django_unit_test("subscription: the price on each period's first day, or the agreed one")
def test_prices(opts):
    w = bt.World(opts, "sub-price")
    account, plan = w.account(), _calendar(w, 9900, (10900, "2027-03-01"))
    row = w.subscribe(account, plan, "2027-02-20", quantity=3)
    assert [line[2] for line in _lines(row, "2027-03-01")] == [9546, 32700], \
        "9 of 28 days of 3 at the old price, rounded once, then the new price"
    row = w.subscribe(account, plan, "2027-02-20", custom_unit_amount=8900)
    assert [line[2] for line in _lines(row, "2027-03-01")] == [2861, 8900], "an agreed price does not rise"
    row = w.subscribe(account, w.plan(9900, (10900, "2027-03-01")), "2027-02-15")
    assert [line[2] for line in _lines(row, "2027-03-15")] == [9900, 10900], "a period that began keeps its price"


@th.django_unit_test("subscription: one draft for a billing date, billed once and priced once")
def test_bill(opts):
    from django.db import IntegrityError, transaction
    from mojo.apps.billing.models import InvoiceLine
    from mojo.apps.billing.services import drafts, invoices, subscriptions
    w = bt.World(opts, "sub-bill")
    account = w.account(po_number="PO-7")
    plan = _calendar(w, tax_category="saas")
    first = w.subscribe(account, plan, "2027-02-01", reference="K-1")
    second = w.subscribe(account, plan, "2027-01-10", reference="K-2", detail={"site": 4})
    bill = subscriptions.bill(account, [first, second], day("2027-02-01"))
    rows = list(bill.lines.all())
    assert [(line.position, line.kind, line.description, line.net_amount) for line in rows] == [
        (1, "subscription", "Kiosk plan: K-1", 9900), (2, "subscription", "Kiosk plan: K-2 (22 of 31 days)", 7026),
        (3, "subscription", "Kiosk plan: K-2", 9900)], f"a line for each period: {[line.__dict__ for line in rows]}"
    assert (rows[1].tax_category, rows[1].detail, rows[1].unit_amount, rows[1].quantity) == \
        ("saas", {"site": 4}, 9900, 1), "each with what the plan and the subscription say"
    assert (bill.total_amount, bill.state, bill.recurring_on, bill.po_number) == \
        (26826, "draft", day("2027-02-01"), "PO-7"), f"one draft: {bill.total_amount} {bill.state}"
    shown = [bt.fresh(bill).to_dict(graph)["lines"][1] for graph in ("default", "customer_detail")]
    assert [(line.get("subscription_id"), str(line["period_start"]), str(line["period_end"])) for line in shown] == [
        (second.pk, "2027-01-10", "2027-02-01"), (None, "2027-01-10", "2027-02-01")], \
        f"staff see which one, customers only its days: {shown}"
    for row in (first, second):
        row = bt.fresh(row)
        assert (row.period_start, row.period_end, row.bills_on) == \
            (day("2027-02-01"), day("2027-03-01"), day("2027-03-01")), "both are next billed on 1 March"
    assert subscriptions.unbilled(bt.fresh(second), day("2027-02-28")) == [], "nothing is left to bill"
    try:
        with transaction.atomic():
            InvoiceLine.objects.create(invoice=bill, position=9, quantity=1, subscription=second,
                                       period_start=day("2027-02-01"))
        assert False, "the database must refuse a period that is billed"
    except IntegrityError:
        pass
    bill = drafts.add_line(bill, "Rush", description="Setup", quantity=1, unit_amount=1000)
    assert bill.total_amount == 27826, f"pricing it again keeps the part month: {bill.total_amount}"
    bt.assert_books(account)
    invoices.void(bill, "Wrong")
    assert set(bill.lines.values_list("is_void", flat=True)) == {True}, "a voided line frees its period"
    InvoiceLine.objects.create(invoice=w.draft(account), position=9, quantity=1, subscription=second,
                               period_start=day("2027-02-01")).delete()
    assert _kinds(account)[-3:] == ["invoice.line_added", "invoice.voided", "invoice.created"], f"{_kinds(account)}"


def _signup(w, account, **fields):
    row = w.subscribe(account, w.plan(), pay_first=True, **fields)
    return row, row.lines.get().invoice


@th.django_unit_test("sign-up: the service starts when the first invoice is paid")
def test_pay_first(opts):
    from mojo.apps.billing.services import attempts, payments
    w = bt.World(opts, "sub-pay")
    sandbox = w.provider()
    today = w.issuer.local_day()
    for how in ("card", "bank", "credit", "free"):
        account = w.account(mode="test")
        if how == "credit":
            w.pay(account, 10000)
        before = len(_kinds(account))
        row, bill = _signup(w, account, **({"custom_unit_amount": 0} if how == "free" else {}))
        created, last = ["subscription.created", "invoice.created", "invoice.issued"], "payment.cleared"
        if how == "free":           # nothing is owed, so issuing it pays it
            last = created.pop()
        else:
            assert (row.state, row.period_start, row.bills_on) == ("pending", today, None), f"{how}: it waits: {row.__dict__}"
            assert (bill.state, bill.due_on, bill.recurring_on, bill.balance_amount) == ("issued", today, today, 9900), \
                f"{how}: the first period is due today"
            assert _kinds(account)[before:] == created, f"{how}: and nothing has started: {_kinds(account)}"
        if how in ("card", "bank"):
            created.append("payment.started")
            attempt = w.start(bill)
            if how == "bank":
                sandbox.complete(attempt.provider_ref, "submitted", method_kind="bank")
                attempts.sync(attempt)
                assert bt.fresh(row).state == "pending", "money on its way is not paid"
                created.append("payment.pending")
            sandbox.complete(attempt.provider_ref, "succeeded")
            attempts.sync(attempt)
        elif how == "credit":
            payments.use_credit(bill)
            last = "invoice.credit_used"
        row = bt.fresh(row)
        assert (row.state, row.bills_on) == ("active", row.period_end), f"{how}: paid, it starts: {row.__dict__}"
        expected = [*created, "invoice.paid", "subscription.started", last]
        assert _kinds(account)[before:] == expected, f"{how}: {_kinds(account)[before:]}"
        bt.assert_books(account)


@th.django_unit_test("sign-up: closed unpaid it is never billed, paid in time it stays")
def test_close_signup(opts):
    from mojo.apps.billing.services import attempts, credits, invoices, subscriptions
    w = bt.World(opts, "sub-close")
    sandbox, account = w.provider(), w.account(mode="test")
    plan = _calendar(w)
    row = w.subscribe(account, plan, "2037-01-30", pay_first=True)
    bill = row.lines.get().invoice
    assert (bill.total_amount, row.lines.get().description) == (639, "Kiosk plan (2 of 31 days)"), \
        f"a calendar plan starts with a part month: {bill.total_amount}"
    page = w.start(bill)
    row = attempts.run(lambda: subscriptions.cancel(row, today=day("2037-02-02")))
    assert (row.state, row.ends_on, row.bills_on) == ("ended", row.starts_on, None), f"it ended: {row.__dict__}"
    assert bt.fresh(bill).state == "void" and bt.fresh(page).status == "canceled", "with its page and its invoice"
    assert subscriptions.unbilled(row, day("2037-05-01")) == [], "the days it waited are not billed"
    assert _kinds(account)[-2:] == ["invoice.voided", "subscription.ended"], f"{_kinds(account)}"
    row, bill = _signup(w, account)
    invoices.void(bill, "By staff")
    assert subscriptions.cancel(row).state == "ended", "also when staff voided the invoice first"

    row, bill = _signup(w, account)
    sandbox.complete(w.start(bill).provider_ref, "succeeded")
    got = bt.refusal(attempts.run, lambda: subscriptions.cancel(row, expected_revision=row.revision))
    assert got == "record_changed", f"the customer paid while it was being closed: {got}"
    assert (bt.fresh(row).state, bt.fresh(bill).shown_status()) == ("active", "paid"), "so nothing is voided"

    row, bill = _signup(w, account)
    page = w.start(bill, amount=100)
    sandbox.complete(page.provider_ref, "succeeded")
    attempts.sync(page)
    assert bt.refusal(subscriptions.cancel, row) == "wrong_state", "a part was paid online, so it cannot be voided"
    credits.credit(bill, "Never started", [{"line": bill.lines.get().pk, "amount": 5000}])
    assert bt.refusal(subscriptions.cancel, row) == "wrong_state", "nor when a part was credited"
    credits.credit(bill, "Never started")
    row = subscriptions.cancel(row)
    assert (row.state, row.bills_on, bt.fresh(bill).shown_status(), bt.fresh(account).credit_amount) == \
        ("ended", None, "credited", 100), f"all of it credited, it ends, and the money is their credit: {row.__dict__}"
    bt.assert_books(account)


@th.django_unit_test("sign-up: paid after its first period, the days before that are not billed")
def test_paid_late(opts):
    from mojo.apps.billing.services import invoices, payments, pricing, recurring, subscriptions
    w = bt.World(opts, "sub-late")
    today = w.issuer.local_day()
    first = today - datetime.timedelta(days=40)
    end = pricing.anchors(first, 1, first)[1]
    account = w.account()
    w.pay(account, 9900)
    row, bill = _signup(w, account)
    for rows in (type(row).objects.filter(pk=row.pk), row.lines.all()):      # as if it was made 40 days ago
        rows.update(period_start=first, period_end=end)
    type(row).objects.filter(pk=row.pk).update(starts_on=first)
    payments.use_credit(bill)
    row = bt.fresh(row)
    assert (row.state, row.period_end, row.bills_on) == ("active", today, today), \
        f"it is next billed from the day it starts: {row.__dict__}"
    assert subscriptions.unbilled(row, today)[0].period_start == today, "and for no day before"
    recurring.rebill(invoices.void(bill, "Wrong address"))
    assert bt.fresh(row).period_end == today, "also when its first bill is made again"
    bt.assert_books(account)


@th.django_unit_test("subscription: an end can be set, moved, reached and taken back")
def test_cancel(opts):
    from mojo.apps.billing.services import subscriptions
    w = bt.World(opts, "sub-end")
    account, plan = w.account(), _calendar(w)

    def cancel(row, today, ends_on=None):
        row = subscriptions.cancel(row, "x", ends_on=ends_on, today=day(today))
        return row.state, row.ends_on.isoformat(), row.bills_on and row.bills_on.isoformat(), _kinds(account)[-1]
    row = w.subscribe(account, plan, "2027-02-01")
    subscriptions.bill(account, [row], day("2027-02-01"))
    for today, ends_on, expected in (
            ("2027-02-20", "2027-03-15", ("active", "2027-03-15", "2027-03-01", "subscription.end_set")),
            ("2027-02-20", None, ("active", "2027-03-01", None, "subscription.end_set")),
            ("2027-02-20", "2027-02-25", ("active", "2027-02-25", None, "subscription.end_set"))):
        got = cancel(row, today, ends_on)
        assert got == expected, f"ends_on {ends_on}: expected {expected}, got {got}"
    row = subscriptions.undo_cancel(row, "Stays")
    assert (row.ends_on, row.bills_on, _kinds(account)[-1]) == (None, day("2027-03-01"), "subscription.end_cleared"), \
        f"taken back, it goes on: {row.__dict__}"
    assert bt.refusal(subscriptions.undo_cancel, row) == "wrong_state", "there is no end to take back"
    subscriptions.cancel(row, ends_on="2027-03-15", today=day("2027-02-20"))
    row = bt.fresh(row)
    subscriptions.bill(account, [row], day("2027-03-01"))
    assert (row.period_end, row.bills_on) == (day("2027-03-15"), None), "billed up to its end, and no further"
    assert cancel(row, "2027-03-10", "2027-05-01")[2] == "2027-04-01", "moved, the rest is billed on the next 1st"
    assert cancel(row, "2027-03-20", "2027-03-15") == ("ended", "2027-03-15", None, "subscription.ended"), \
        "a day already reached ends it"
    for call in (subscriptions.cancel, subscriptions.undo_cancel):
        assert bt.refusal(call, row) == "wrong_state", f"{call.__name__}: what has ended stays ended"

    row = w.subscribe(account, plan, "2027-03-01")
    subscriptions.bill(account, [row], day("2027-03-01"))
    cancel(row, "2027-03-10", "2027-03-15")
    assert cancel(row, "2027-03-12")[:2] == ("active", "2027-03-15"), "without a day, an end that is set never moves later"
    row = w.subscribe(account, plan, "2027-03-01")
    subscriptions.cancel(row, ends_on="2027-03-15", today=day("2027-03-01"))
    row = bt.fresh(row)
    subscriptions.bill(account, [row], day("2027-03-01"))
    subscriptions.undo_cancel(row)
    assert cancel(row, "2027-03-25")[:3] == ("ended", "2027-03-25", "2027-04-01"), \
        "the paid days are over: it ends today, and the days since are still billed"
    assert _lines(bt.fresh(row), "2027-04-01") == [("2027-03-15", "2027-03-25", 3194)], "10 of 31 days"

    late = w.subscribe(account, plan, "2027-01-10", today=day("2027-02-20"))
    assert cancel(late, "2027-02-21")[:3] == ("ended", "2027-02-21", "2027-03-01"), \
        "nothing billed yet: it ends today, and the days it ran are still billed"
    assert [line[2] for line in _lines(bt.fresh(late), "2027-03-01")] == [7026, 7071], "both of them"
    future = w.subscribe(account, w.plan(interval="year"), "2027-01-31", today=day("2027-01-20"))
    assert cancel(future, "2027-01-25")[:3] == ("ended", "2027-01-25", None), "before its first day: nothing"
    late = w.subscribe(account, plan, "2027-01-10", today=day("2027-02-20"))
    subscriptions.cancel(late, ends_on="2027-04-10", today=day("2027-02-21"))
    assert subscriptions.undo_cancel(late).bills_on == day("2027-03-01"), "no change ever makes a bill come sooner"


@th.django_unit_test("subscription: a repeat and two at once make one")
def test_once(opts):
    from mojo.apps.billing.models import Invoice, Subscription
    from mojo.apps.billing.services import subscriptions
    w = bt.World(opts, "sub-once")
    account, plan, key = w.account(), w.plan(), bt.new_key()
    got = bt.at_once(3, lambda n: w.subscribe(account, plan, pay_first=True, key=key).pk)
    assert len(set(got)) == 1 and Subscription.objects.filter(account=account).count() == 1, f"one sign-up: {got}"
    assert Invoice.objects.filter(account=account).count() == 1, "with one invoice"
    assert bt.refusal(w.subscribe, account, plan, quantity=2, key=key) == "idempotency_conflict", \
        "the same request ID for something else is refused"
    row, key = w.subscribe(account, plan), bt.new_key()
    got = bt.at_once(2, lambda n: subscriptions.cancel(row, ends_on=f"209{n}-01-01", expected_revision=row.revision).pk)
    assert sorted(map(str, got)) == sorted([str(row.pk), "record_changed"]), f"one end is set: {got}"
    done = subscriptions.undo_cancel(row, key=key)
    subscriptions.cancel(row, ends_on="2099-01-01")
    assert subscriptions.undo_cancel(row, key=key).ends_on == day("2099-01-01") and done.ends_on is None, \
        "a late repeat changes nothing"
    bt.assert_books(account)


@th.django_unit_test("subscription over REST: create, edit, find, and what the status says")
def test_rest(opts):
    from mojo.apps.billing.models import BillingEvent, Invoice, Subscription
    w = bt.World(opts, "sub-rest")
    boss = w.staff("manage_billing")
    account, plan = w.account(name="Zebra Laundry"), w.plan()
    body = {"account": account.pk, "idempotency_key": bt.new_key(), "plan": plan.slug, "quantity": 2,
            "starts_on": "2020-01-15", "custom_unit_amount": 8900, "reference": "K-9", "detail": {"site": 4}}
    made = boss.post("subscription", body)
    data = made.json["data"]
    assert made.status_code == 200 and {k: data[k] for k in ("quantity", "starts_on", "custom_unit_amount",
                                                             "reference", "detail")} == \
        {k: body[k] for k in ("quantity", "starts_on", "custom_unit_amount", "reference", "detail")}, f"{made.json}"
    assert (data["status"], data["unit_amount"], data["currency"], data["bills_on"], data["plan"]["slug"],
            data["account"]["name"]) == ("active", 8900, "USD", "2020-01-15", plan.slug, "Zebra Laundry"), f"{data}"
    assert boss.post("subscription", body).json["data"]["id"] == data["id"], "a retry returns the same one"
    for bad in ({"uuid": "x"}, {"state": "active"}, {"quantity": "two"}, {"pay_first": "yes"}, {"detail": [1]}):
        got = bt.answer(boss.post("subscription", {**body, "idempotency_key": bt.new_key(), **bad}))
        assert got == (400, "invalid_field"), f"{bad} must be refused, got {got}"
    path = f"subscription/{data['id']}"
    refused = bt.answer(boss.post(path, {"custom_unit_amount": None, "expected_revision": data["revision"]}))
    assert refused == (400, "invalid_field"), f"a new price is a change, or it would not be billed: {refused}"
    edited = boss.post(path, {"custom_unit_amount": 8900, "reference": "K-10", "quantity": 50, "bills_on": None,
                              "expected_revision": data["revision"]}).json["data"]
    assert (edited["custom_unit_amount"], edited["reference"], edited["quantity"], edited["bills_on"]) == \
        (8900, "K-10", 2, "2020-01-15"), f"only the names: {edited}"
    event = BillingEvent.objects.filter(account=account).latest("pk")
    assert (event.kind, event.data) == ("subscription.updated", {
        "fields": ["reference"], "subscription": data["id"]}), f"{event.kind} {event.data}"

    signup = boss.post("subscription", {"account": account.pk, "idempotency_key": bt.new_key(), "plan": plan.slug,
                                        "pay_first": True}).json["data"]
    bill = Invoice.objects.get(account=account)
    assert (signup["status"], signup["pay_invoice"], signup["bills_on"]) == ("pending", bill.uuid, None), \
        f"a sign-up says which invoice to pay: {signup}"

    def status(name):
        shown = [row for row in boss.get("subscription", search=name).json["data"] if row["id"] == signup["id"]]
        return [row["status"] for row in shown], boss.get(f"subscription/{signup['id']}").json["data"]["status"]
    assert status("zebra") == (["pending"], "pending"), f"found by its customer: {status('zebra')}"
    Invoice.objects.filter(pk=bill.pk).update(due_on="2020-01-01")
    assert status("zebra") == (["pending"], "pending"), "an overdue sign-up has not started"
    Subscription.objects.filter(pk=signup["id"]).update(state="active")
    assert status("zebra") == (["past_due"], "past_due"), f"an overdue bill shows: {status('zebra')}"
    w.pay(account, 9900, bill)
    assert status("zebra") == (["active"], "active"), "and paid it is gone"
    customer = Subscription.objects.get(pk=signup["id"]).to_dict("customer")
    assert customer["plan"] == {
        "slug": plan.slug, "name": plan.name, "description": "", "interval": "month"}, f"{customer}"
    assert set(customer) == {
        "uuid", "revision", "plan", "quantity", "unit_amount", "currency", "status", "reference", "starts_on",
        "period_start", "period_end", "bills_on", "ends_on", "pay_invoice", "changes"}, f"a customer sees no more: {customer}"
