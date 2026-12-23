"""The billing run: one invoice for each billing date, once, also after an outage.

The worked cases of 2027 use 2037, a year with the same months, because an invoice is
issued on the real day. Those with a leap year use 2035 and 2036."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt

day = datetime.date.fromisoformat
RUN = bt.JOBS + "run_account"


def _world(opts, name, **issuer):
    return bt.World(opts, name, **{"auto_issue_days": 0, "terms_days": 10, **issuer})


def _kinds(account, since=0):
    from mojo.apps.billing.models import BillingEvent
    return list(BillingEvent.objects.filter(account=account).order_by("pk").values_list("kind", flat=True))[since:]


def _bills(account):
    from mojo.apps.billing.models import Invoice
    return list(Invoice.objects.filter(account=account).order_by("pk"))


def _nets(invoice):
    return [line.net_amount for line in invoice.lines.all()]


def _periods(invoice):
    return [(line.period_start.isoformat(), line.period_end.isoformat())
            for line in invoice.lines.filter(subscription__isnull=False)]


def _refused(call, *args):
    """Whether the run ends with an error of any kind."""
    try:
        call(*args)
    except Exception as err:
        return type(err).__name__
    return None


@th.django_unit_test("run, case 1: a start after the month's invoice goes on the next one, with its part month")
def test_added_later(opts):
    from mojo.apps.billing.services import discounts
    w = _world(opts, "run-later")
    plan = w.plan(calendar_month=True)
    for why, typed_in, half, amounts, total in (
            ("on the day", "2037-01-10", False, [[9900, 7026, 9900], [9900, 9900]], [26826, 19800]),
            ("with half off January", "2037-01-10", True, [[9900, 3513, 9900], [9900, 9900]], [23313, 19800]),
            ("typed in on 20 February", "2037-02-20", False, [[9900], [9900, 7026, 9900, 9900]], [9900, 36726])):
        account = w.account()
        w.subscribe(account, plan, "2037-01-01", reference="K-1")
        w.run(account, "2037-01-01")
        if typed_in > "2037-02-01":
            w.run(account, "2037-02-01")
        before = len(_kinds(account))
        second = w.subscribe(account, plan, "2037-01-10", reference="K-2", today=day(typed_in))
        assert _kinds(account, before) == ["subscription.created", "subscription.started"], f"{why}: it starts at once"
        assert (second.state, second.bills_on) == ("active", day("2037-02-01" if typed_in < "2037-02-01" else "2037-03-01")), \
            f"{why}: and waits for the next 1st: {second.bills_on}"
        if half:
            discounts.add_discount(account, name="Half", percent_bps=5000, subscription=second.pk,
                                   ends_on="2037-01-31", reason="x")
        before = len(_kinds(account))
        w.run(account, "2037-01-31")
        assert _kinds(account, before) == [], f"{why}: nothing to do in between"
        w.run(account, "2037-02-01", "2037-02-01", "2037-02-28", "2037-03-01", "2037-03-01")
        bills = _bills(account)[1:]
        assert [_nets(bill) for bill in bills] == amounts, f"{why}: {[_nets(bill) for bill in bills]}"
        assert [bill.total_amount for bill in bills] == total, f"{why}: {[bill.total_amount for bill in bills]}"
        assert [bill.recurring_on.isoformat() for bill in bills] == ["2037-02-01", "2037-03-01"], f"{why}: on each 1st"
        assert all(bill.state == "issued" and bill.due_on == bill.issued_on + datetime.timedelta(days=10)
                   for bill in bills), f"{why}: issued by itself, with the issuer's terms"
        assert _kinds(account)[-2:] == ["invoice.created", "invoice.issued"], f"{why}: told once: {_kinds(account)}"
        bt.assert_books(account)


@th.django_unit_test("run, case 2: a sign-up that is paid goes on, one that is not is closed after 3 days")
def test_signup(opts):
    from mojo.apps.billing.services import attempts
    w = _world(opts, "run-signup")
    sandbox = w.provider()
    for calendar, first, then in ((False, ("2037-01-10", "2037-02-10", 9900), ("2037-02-10", "2037-03-10", 9900)),
                                  (True, ("2037-01-10", "2037-02-01", 7026), ("2037-02-01", "2037-03-01", 9900))):
        account, plan = w.account(mode="test"), w.plan(calendar_month=calendar)
        row = w.subscribe(account, plan, "2037-01-10", pay_first=True)
        lost = w.subscribe(account, plan, "2037-01-10", pay_first=True)
        bill, unpaid = _bills(account)
        assert (_periods(bill), bill.total_amount) == ([first[:2]], first[2]), f"the first period: {_periods(bill)}"
        paid = w.start(bill)
        sandbox.complete(paid.provider_ref, "succeeded")
        attempts.sync(paid)
        row = bt.fresh(row)
        assert (row.state, row.bills_on) == ("active", day(first[1])), f"paid, it is next billed then: {row.bills_on}"
        page = w.start(unpaid)
        w.run(account, "2037-01-10", "2037-01-12")
        assert (bt.fresh(lost).state, bt.fresh(unpaid).state) == ("pending", "issued"), "it has 3 days to be paid"
        before = len(_kinds(account))
        w.run(account, "2037-01-13")
        assert _kinds(account, before) == ["invoice.voided", "subscription.ended"], f"then it ends: {_kinds(account, before)}"
        assert (bt.fresh(unpaid).state, bt.fresh(page).status) == ("void", "canceled"), "with its bill and its open page"
        w.run(account, "2037-02-11")
        bills = _bills(account)[2:]
        assert [(_periods(bill), bill.total_amount) for bill in bills] == [([then[:2]], then[2])], \
            f"only the paid one is billed again: {[_periods(bill) for bill in bills]}"
        bt.assert_books(account)


@th.django_unit_test("run: a sign-up stays while money came in or is on its way, or a person made its bill again")
def test_signup_kept(opts):
    from mojo.apps.billing.models import Invoice, PaymentAttempt
    from mojo.apps.billing.services import attempts, credits, invoices, payments, recurring
    w = _world(opts, "run-kept", bank_transfer_min_amount=0)
    sandbox, plan = w.provider(), w.plan()

    def on_its_way(account, bill):
        attempt = w.start(bill)
        sandbox.complete(attempt.provider_ref, "submitted", method_kind="bank")
        attempts.sync(attempt)

    def part_credit(account, bill):
        w.pay(account, 100)
        payments.use_credit(bill)

    def by_transfer(account, bill):
        attempt = w.start(bill)
        sandbox.complete(attempt.provider_ref, "transfer")
        attempts.sync(attempt)
        PaymentAttempt.objects.filter(invoice=bill).update(expires_at="2037-01-13T12:00Z")

    def late_transfer(account, bill):
        by_transfer(account, bill)
        PaymentAttempt.objects.filter(invoice=bill).update(expires_at="2037-01-12T12:00Z")

    def in_time(account, bill):     # nobody told us yet, so the run finds out
        sandbox.complete(w.start(bill).provider_ref, "succeeded")

    def new_bill(account, bill):    # issued by a person two days ago
        Invoice.objects.filter(pk=bill.pk).update(issued_on="2037-01-11")
    for why, change, state in (
            ("part paid", lambda account, bill: w.pay(account, 100, bill), "pending"),
            ("part paid with credit", part_credit, "pending"),
            ("part credited", lambda account, bill: credits.credit(
                bill, "x", [{"line": bill.lines.get().pk, "amount": 5}]), "pending"),
            ("on its way", on_its_way, "pending"),
            ("waits for a transfer", by_transfer, "pending"), ("its time is over", late_transfer, "ended"),
            ("paid in time", in_time, "active"),
            ("a new bill", new_bill, "pending"),
            ("billed again", lambda account, bill: recurring.rebill(invoices.void(bill, "x")), "pending"),
            ("voided by staff", lambda account, bill: invoices.void(bill, "x"), "ended"),
            ("written off", lambda account, bill: invoices.write_off(bill, "x"), "ended")):
        account = w.account(mode="test")
        row = w.subscribe(account, plan, "2037-01-10", pay_first=True)
        change(account, _bills(account)[0])
        w.run(account, "2037-01-13", "2037-01-13")
        row = bt.fresh(row)
        assert row.state == state, f"{why}: expected {state}, got {row.state}"
        assert (row.ends_on is None) == (state != "ended"), f"{why}: it has an end only when it was closed: {row.ends_on}"
        assert (_bills(account)[-1].state == "void") == (state == "ended"), f"{why}: its bill goes with it, or stays"
        bt.assert_books(account)


@th.django_unit_test("run, case 3: a yearly plan bills in advance from its first day, and keeps its month")
def test_yearly(opts):
    from mojo.apps.billing.services import subscriptions
    w = _world(opts, "run-year")
    account, plan = w.account(), w.plan(120000, interval="year")
    row = w.subscribe(account, plan, "2035-01-31", today=day("2035-01-20"))
    dropped = w.account()
    subscriptions.cancel(w.subscribe(dropped, plan, "2035-01-31", today=day("2035-01-20")), ends_on="2035-01-25",
                         today=day("2035-01-20"))
    w.run(dropped, "2035-02-01")
    assert (_kinds(dropped)[-1], len(_kinds(dropped))) == ("subscription.ended", 4), \
        f"one that ended before its first day never starts: {_kinds(dropped)}"
    w.run(account, "2035-01-30")
    before = len(_kinds(account))
    w.run(account, "2035-01-31")
    assert _kinds(account, before) == ["subscription.started", "invoice.created", "invoice.issued"], \
        f"it starts and is billed on its day: {_kinds(account, before)}"
    row = bt.fresh(row)
    assert (_periods(_bills(account)[0]), row.state) == ([("2035-01-31", "2036-01-31")], "active"), "for a year ahead"
    subscriptions.cancel(row, ends_on="2036-03-15", today=day("2036-01-10"))
    w.run(account, "2036-01-31")
    subscriptions.undo_cancel(row)
    w.run(account, "2036-03-14", "2036-03-15")
    assert [(_periods(bill)[0][1], bill.total_amount) for bill in _bills(account)[1:]] == \
        [("2036-03-15", 14426), ("2037-01-31", 105574)], f"44 of 366 days, then the other 322: {_bills(account)}"
    monthly = w.account()
    w.subscribe(monthly, w.plan(), "2035-01-31")
    w.run(monthly, "2035-05-01")
    assert [(bill.recurring_on.isoformat(), bill.total_amount, _periods(bill)[0][1]) for bill in _bills(monthly)] == [
        ("2035-01-31", 9900, "2035-02-28"), ("2035-02-28", 9900, "2035-03-31"), ("2035-03-31", 9900, "2035-04-30"),
        ("2035-04-30", 9900, "2035-05-31")], "from the 31st, always on the last day"
    bt.assert_books(account)
    bt.assert_books(monthly)


@th.django_unit_test("run, case 4: after an outage each missed date gets its own invoice, oldest first")
def test_outage(opts):
    from mojo.apps.billing.services import discounts, pending
    w = _world(opts, "run-outage")
    account, plan = w.account(), w.plan()
    for first in ("2036-12-30", "2037-01-01", "2037-01-02"):
        w.subscribe(account, plan, first)
    w.run(account, "2037-01-02")
    late = w.subscribe(account, w.plan(500), "2037-01-30", today=day("2037-01-20"))
    discounts.add_discount(account, name="January", percent_bps=1000, ends_on="2037-01-31", reason="x")
    pending.add_pending(account, "Setup", 700, reason="x")
    w.run(account, "2037-02-03")
    bills = _bills(account)[3:]
    assert [(bill.recurring_on.isoformat(), [p[1] for p in _periods(bill)], bill.total_amount) for bill in bills] == [
        ("2037-01-30", ["2037-02-28", "2037-02-28"], 8910 + 450 + 700), ("2037-02-01", ["2037-03-01"], 9900),
        ("2037-02-02", ["2037-03-02"], 9900)], \
        f"the charge and January's discount are on the first only: {[(b.recurring_on, b.total_amount) for b in bills]}"
    assert [bill.number for bill in bills] == ["INV-00004", "INV-00005", "INV-00006"], "numbered in that order"
    assert bt.fresh(late).state == "active", "and what should have started has"
    before = _kinds(account)
    w.run(account, "2037-02-03")
    assert _kinds(account) == before, "an hour later there is nothing to do"
    bt.assert_books(account)


@th.django_unit_test("run, case 5: a voided invoice is billed again only by a person, and once")
def test_rebill(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import drafts, invoices, pending, recurring
    w = _world(opts, "run-again", auto_issue_days=None)
    account, plan = w.account(), w.plan(calendar_month=True)
    row = w.subscribe(account, plan, "2037-01-10", reference="K-1")
    item = pending.add_pending(account, "Setup", 700, reason="x")
    w.run(account, "2037-02-01")
    bill = invoices.issue(drafts.add_line(_bills(account)[0], "Rush", description="Rush", quantity=1, unit_amount=50))
    assert bt.refusal(recurring.rebill, bill) == "wrong_state", "only a void one can be billed again"
    invoices.void(bill, "Wrong address")
    type(w.issuer).objects.filter(pk=w.issuer.pk).update(auto_issue_days=0)
    w.run(account, "2037-02-05", "2037-02-28")
    assert len(_bills(account)) == 1 and bt.fresh(row).bills_on == day("2037-03-01"), "the run makes nothing"

    boss, key = w.staff("manage_billing"), bt.new_key()
    body = {"rebill": {"idempotency_key": key, "expected_revision": bt.fresh(bill).revision}}
    made = boss.post(f"invoice/{bill.pk}", body)
    again = boss.post(f"invoice/{bill.pk}", body)
    assert made.status_code == 200 and made.json["data"]["id"] == again.json["data"]["id"] != bill.pk, \
        f"the answer is the new draft, also for a repeat: {made.json}"
    draft = _bills(account)[1]
    assert (draft.pk, draft.state, draft.recurring_on, _nets(draft)) == (
        made.json["data"]["id"], "draft", day("2037-02-01"), [7026, 9900, 700]), \
        f"the same periods and the waiting charge, not the line typed by hand: {_nets(draft)}"
    assert bt.fresh(item).line_id in draft.lines.values_list("pk", flat=True), "the charge is used again"
    event = BillingEvent.objects.get(invoice=draft)
    assert (event.kind, event.data) == ("invoice.created", {
        "total_amount": 17626, "recurring_on": "2037-02-01", "rebill_of": bill.pk}), f"{event.data}"
    assert bt.refusal(recurring.rebill, bill) == "wrong_state", "its periods are billed"
    w.run(account, "2037-02-28")
    assert bt.fresh(draft).state == "draft", "the run never issues it"
    draft = invoices.issue(draft)
    assert (draft.number, draft.due_on) == ("INV-00002", draft.issued_on + datetime.timedelta(days=10)), "a person does"
    w.run(account, "2037-03-01")
    assert _nets(_bills(account)[2]) == [9900], "and March follows as usual"
    invoices.void(draft, "Again")
    got = bt.at_once(2, lambda n: recurring.rebill(draft).pk)
    assert sorted(type(one).__name__ for one in got) == ["int", "str"], f"two at once make one: {got}"
    assert bt.refusal(recurring.rebill, invoices.void(w.issued(account), "x")) == "wrong_state", "nothing to bill again"
    bt.assert_books(account)


@th.django_unit_test("rebill: cut at a new end, and nothing is lost or billed twice when that is taken back")
def test_rebill_cut(opts):
    from mojo.apps.billing.services import invoices, recurring, subscriptions
    w = _world(opts, "run-cut")
    plan = w.plan(calendar_month=True)

    def march(ends_on):
        account = w.account()
        row = w.subscribe(account, plan, "2037-03-01")
        w.run(account, "2037-03-01")
        bill = invoices.void(_bills(account)[0], "x")
        subscriptions.cancel(row, ends_on=ends_on, today=day("2037-03-05"))
        return account, row, bill
    account, row, bill = march("2037-03-15")
    cut = recurring.rebill(bill)
    row = bt.fresh(row)
    assert (_periods(cut), cut.total_amount) == ([("2037-03-01", "2037-03-15")], 4471), f"14 of 31 days: {_periods(cut)}"
    assert (row.period_end, row.bills_on) == (day("2037-03-15"), None), f"billed up to its end: {row.period_end}"
    assert bt.refusal(recurring.rebill, bill) == "wrong_state", "the old one is billed again"
    subscriptions.undo_cancel(row)
    invoices.void(cut, "x")
    cut = recurring.rebill(bill)
    assert (_periods(cut), cut.total_amount) == ([("2037-03-01", "2037-03-15")], 4471), \
        f"the days that were cut are billed on 1 April, so not here too: {_periods(cut)}"
    invoices.void(cut, "x")
    w.run(account, "2037-04-01")
    april = _bills(account)[-1]
    assert (_periods(april), _nets(april)) == (
        [("2037-03-15", "2037-04-01"), ("2037-04-01", "2037-05-01")], [5429, 9900]), f"{_periods(april)} {_nets(april)}"
    assert bt.refusal(recurring.rebill, bill) == "wrong_state", "the whole of March would bill 17 days twice"
    assert _nets(recurring.rebill(cut)) == [4471], "the part that is missing can still be billed"
    bt.assert_books(account)

    account, row, bill = march("2037-03-01")
    assert (bt.fresh(row).state, bt.refusal(recurring.rebill, bill)) == ("ended", "wrong_state"), \
        "nothing is left before that end"


@th.django_unit_test("run, case 6: a new price counts from the first period that starts on its day")
def test_new_price(opts):
    from mojo.apps.billing.services import plans
    w = _world(opts, "run-price")
    account, plan = w.account(), w.plan(calendar_month=True)
    own_day = w.account()
    w.subscribe(account, plan, "2037-02-01", reference="K-1")
    w.subscribe(own_day, w.plan(9900, (10900, "2037-03-01")), "2037-02-15")
    w.run(account, "2037-02-01")
    plans.add_price(plan, "USD", 10900, "2037-03-01")
    w.subscribe(account, plan, "2037-02-20", reference="K-3")
    w.run(account, "2037-03-01")
    bill = _bills(account)[1]
    assert (_nets(bill), bill.total_amount) == ([10900, 3182, 10900], 24982), f"9 days at the old price: {_nets(bill)}"
    agreed = w.account()
    w.subscribe(agreed, plan, "2037-02-20", custom_unit_amount=8900)
    w.run(agreed, "2037-03-01")
    assert _nets(_bills(agreed)[0]) == [2861, 8900], f"an agreed price stays: {_nets(_bills(agreed)[0])}"
    w.run(own_day, "2037-02-15", "2037-03-14", "2037-03-15")
    assert [bill.total_amount for bill in _bills(own_day)] == [9900, 10900], "a period that began keeps its price"


@th.django_unit_test("run, case 7: an end in the middle of a month, moved, set late and taken back")
def test_end(opts):
    from mojo.apps.billing.services import subscriptions
    w = _world(opts, "run-end")
    plan = w.plan(calendar_month=True)

    def world(ends_on=None):
        account = w.account()
        row = w.subscribe(account, plan, "2037-02-01")
        w.run(account, "2037-02-01")
        if ends_on:
            subscriptions.cancel(row, ends_on=ends_on, today=day("2037-02-20"))
        w.run(account, "2037-03-01")
        return account, row, len(_kinds(account))
    account, row, before = world("2037-03-15")
    assert (_nets(_bills(account)[1]), bt.fresh(row).bills_on) == ([4471], None), "March up to its end, and no more"
    w.run(account, "2037-03-14")
    assert _kinds(account, before) == [], "it runs until its last day is over"
    w.run(account, "2037-03-15", "2037-04-01")
    assert (_kinds(account, before), bt.fresh(row).state) == (["subscription.ended"], "ended"), "then it ends, once"

    for why, change in (("moved", lambda row: subscriptions.cancel(row, ends_on="2037-05-01", today=day("2037-03-10"))),
                        ("taken back", lambda row: subscriptions.undo_cancel(row))):
        account, row, _ = world("2037-03-15")
        change(row)
        assert bt.fresh(row).bills_on == day("2037-04-01"), f"{why}: next billed on 1 April"
        w.run(account, "2037-03-15", "2037-04-01")
        assert _nets(_bills(account)[2]) == [5429, 9900], f"{why}: the rest of March, then April: {_nets(_bills(account)[2])}"

    account, row, before = world()
    subscriptions.cancel(row, ends_on="2037-03-15", today=day("2037-03-10"))
    w.run(account, "2037-03-15", "2037-04-01")
    assert [bill.total_amount for bill in _bills(account)] == [9900, 9900], "set after March was billed: no change"
    assert _kinds(account, before) == ["subscription.end_set", "subscription.ended"], f"{_kinds(account, before)}"

    account = w.account()
    row = w.subscribe(account, plan, "2037-01-10", today=day("2037-02-20"))
    subscriptions.cancel(row, today=day("2037-02-21"))
    w.run(account, "2037-03-01")
    assert _nets(_bills(account)[0]) == [7026, 7071], "days that ran before it ended are still billed"


@th.django_unit_test("run: two at the same moment, and a billing date that is wrong, bill nothing twice")
def test_once(opts):
    from mojo.apps.billing.models import Subscription
    w = _world(opts, "run-once")
    account, plan = w.account(), w.plan(calendar_month=True)
    row = w.subscribe(account, plan, "2037-01-10")
    w.subscribe(account, w.plan(), "2037-01-15", today=day("2037-01-12"))
    before = len(_kinds(account))
    bt.at_once(4, lambda n: w.run(account, "2037-02-01"))
    bills = _bills(account)
    assert [bill.recurring_on.isoformat() for bill in bills] == ["2037-01-15", "2037-02-01"], f"one for each date: {bills}"
    assert sorted(bill.number for bill in bills) == ["INV-00001", "INV-00002"], "each issued once"
    assert _kinds(account, before) == ["subscription.started"] + ["invoice.created"] * 2 + ["invoice.issued"] * 2, \
        f"and told once: {_kinds(account, before)}"
    Subscription.objects.filter(pk=row.pk).update(bills_on="2037-02-01", period_end="2037-02-01")
    before = _kinds(account)
    got = _refused(w.run, account, "2037-02-01")
    assert (got, _kinds(account), len(_bills(account))) == ("IntegrityError", before, 2), \
        f"the database refuses a period that is billed: {got}"
    bt.assert_books(account)


@th.django_unit_test("run: drafts are held for some days, or until staff issue them")
def test_hold(opts):
    w = _world(opts, "run-hold", auto_issue_days=3)
    account = w.account()
    w.subscribe(account, w.plan())
    today = w.issuer.local_day()

    def state(days):
        w.run(account, (today + datetime.timedelta(days=days)).isoformat())
        return [bill.state for bill in _bills(account)]
    assert (state(0), state(2)) == (["draft"], ["draft"]), "staff have 3 days to look at it"
    w.issuer.auto_issue_days = None
    w.issuer.save()
    assert state(20) == ["draft"], "without a number of days it waits for staff"
    w.issuer.auto_issue_days = 3
    w.issuer.save()
    assert state(3) == ["issued"], "on the third day it goes out"


@th.django_unit_test("run: a draft that a person touched waits for a person")
def test_touched(opts):
    from mojo.apps.billing.services import drafts, invoices, ledger, recurring
    w = _world(opts, "run-touch", auto_issue_days=None)
    boss, plan = w.staff("manage_billing"), w.plan()
    changes = {
        "a line": lambda bill: drafts.add_line(bill, "x", description="x", quantity=1, unit_amount=5),
        "its text": lambda bill: boss.post(f"invoice/{bill.pk}", {
            "po_number": "PO-1", "expected_revision": bill.revision}),
        "emptied": lambda bill: drafts.remove_line(bill, bill.lines.get().pk),
        "approval asked": lambda bill: ledger.record(
            None, issuer_id=bill.issuer_id, account_id=bill.account_id, invoice=bill, kind="approval.requested"),
        "billed again": lambda bill: recurring.rebill(invoices.void(bill, "x")),
        "untouched": lambda bill: None}
    accounts = {}
    for why, change in changes.items():
        accounts[why] = w.account()
        w.subscribe(accounts[why], plan, "2037-01-10")
        w.run(accounts[why], "2037-01-10")
        change(_bills(accounts[why])[0])
    w.issuer.auto_issue_days = 0
    w.issuer.save()
    due = recurring.due_accounts(datetime.datetime(2037, 1, 20, 12, tzinfo=datetime.timezone.utc))
    for why, account in accounts.items():
        assert (account.pk in due) == (why == "untouched"), f"{why}: a draft that waits is not looked at every hour"
        w.run(account, "2037-01-20")
        got = _bills(account)[-1].state
        assert got == ("issued" if why == "untouched" else "draft"), f"{why}: {got}"


@th.django_unit_test("run: one bad invoice stops neither the next one nor the issuing")
def test_one_bad(opts):
    from mojo.apps.billing.models import InvoiceLine, PlanPrice
    from mojo.apps.billing.services import plans
    w = _world(opts, "run-bad", auto_issue_days=None)
    account, broken, plan = w.account(), w.plan(), w.plan()
    w.subscribe(account, plan, "2037-01-01")
    w.run(account, "2037-01-01")
    InvoiceLine.objects.filter(invoice=_bills(account)[0]).delete()     # it cannot be issued
    w.issuer.auto_issue_days = 0
    w.issuer.save()
    w.subscribe(account, broken, "2037-01-05")
    w.subscribe(account, plan, "2037-01-06")
    PlanPrice.objects.filter(plan=broken).delete()                      # it cannot be billed
    assert _refused(w.run, account, "2037-01-06") == "TypeError", "the first failure is raised at the end"
    assert [(bill.recurring_on.isoformat(), bill.state) for bill in _bills(account)] == [
        ("2037-01-01", "draft"), ("2037-01-06", "issued")], "after the others were billed and issued"
    plans.add_price(broken, "USD", 100, "2020-01-01")
    assert _refused(w.run, account, "2037-01-06") == "BillingError", "the empty draft still waits for a person"
    assert (_bills(account)[2].recurring_on, _bills(account)[2].state) == (day("2037-01-05"), "issued"), \
        "and an hour later the missing one is made"


@th.django_unit_test("line source: a project's own lines, and a broken one stops only its own account")
def test_line_source(opts):
    from mojo.apps import billing
    from mojo.apps.incident.models import Event
    from mojo.apps.billing import asyncjobs
    from mojo.apps.billing.services import invoices, recurring, sources
    w = _world(opts, "run-source")
    account, bad, plan = w.account(), w.account(), w.plan(calendar_month=True)
    rows = [w.subscribe(account, plan, "2037-01-10", reference=name) for name in ("K-1", "K-2")]
    asked = []

    def usage(who, on, periods):
        if who.pk == bad.pk:
            raise ValueError("no usage today")
        if who.pk != account.pk:
            return None
        asked.append((on, [(p.subscription.pk, p.start, p.end) for p in periods]))
        return [{"description": f"Usage {p.subscription.reference}", "quantity": 2, "unit_amount": 50}
                for p in periods if p.start.day == 1]
    billing.add_line_source(usage)
    try:
        estimate = recurring.upcoming(account)
        w.run(account, "2037-02-01")
        bill = _bills(account)[0]
        assert [(line.description, line.net_amount) for line in bill.lines.all()][-2:] == [
            ("Usage K-1", 100), ("Usage K-2", 100)], f"after the plans' own lines: {_nets(bill)}"
        assert (estimate, bill.state) == ((day("2037-02-01"), bill.total_amount), "issued"), \
            f"it was in the estimate, and nobody has to look at it: {estimate} {bill.total_amount}"
        parts = [(row.pk, *days) for row in rows for days in (
            (day("2037-01-10"), day("2037-02-01")), (day("2037-02-01"), day("2037-03-01")))]
        assert asked == [(day("2037-02-01"), parts)] * 2, f"it is told each period: {asked}"
        again = recurring.rebill(invoices.void(bill, "x"))
        assert again.total_amount == bill.total_amount, f"and asked again for a new bill: {again.total_amount}"
        for who in (bad, w.account()):
            w.subscribe(who, w.plan())
            job = th.objict(payload={"account": who.pk})
            failed = [_refused(asyncjobs.run_account, job) for _ in range(2)]
            expected = ["ValueError"] * 2 if who == bad else [None] * 2
            assert failed == expected and len(_bills(who)) == (who != bad), f"only its account waits: {failed}"
        found = Event.objects.filter(category="billing:run_failed", metadata__account=bad.pk)
        assert found.count() == 1 and found[0].group_id is None, f"one incident, without a group: {found.count()}"
    finally:
        sources.remove(usage)
    asyncjobs.run_account(th.objict(payload={"account": bad.pk}))
    assert [bill.total_amount for bill in _bills(bad)] == [9900], "it is billed when the source works again"


@th.django_unit_test("run: which accounts have something to do, on their issuer's own day")
def test_due(opts):
    from mojo.apps.billing import asyncjobs
    from mojo.apps.billing.services import recurring, subscriptions
    w = _world(opts, "run-due")
    plan, noon = w.plan(), datetime.datetime(2037, 1, 20, 12, tzinfo=datetime.timezone.utc)
    accounts = {name: w.account() for name in ("starts", "ends", "bills", "unpaid", "idle", "new sign-up", "none")}
    w.subscribe(accounts["starts"], w.plan(calendar_month=True), "2037-01-20", today=day("2037-01-10"))
    for name, first in (("ends", "2037-01-10"), ("bills", "2036-12-20"), ("idle", "2037-01-19")):
        row = w.subscribe(accounts[name], plan, first)
        w.run(accounts[name], first)
        if name == "ends":
            subscriptions.cancel(row, ends_on="2037-01-20", today=day("2037-01-11"))
    w.subscribe(accounts["unpaid"], plan, "2037-01-17", pay_first=True)
    w.subscribe(accounts["new sign-up"], plan, "2037-01-18", pay_first=True)
    due = recurring.due_accounts(noon)
    assert {name for name, account in accounts.items() if account.pk in due} == {"starts", "ends", "bills", "unpaid"}, \
        f"only those: {[name for name, account in accounts.items() if account.pk in due]}"
    for account in accounts.values():
        w.run(account, "2037-01-20")
    assert not {account.pk for account in accounts.values()} & set(recurring.due_accounts(noon)), "and then none"

    places = {}
    for zone in ("Pacific/Auckland", "UTC", "America/Los_Angeles"):
        issuer = w.new_issuer(timezone=zone)
        places[zone] = w.account(issuer=issuer)
        w.subscribe(places[zone], w.plan(issuer=issuer), "2037-02-01", today=day("2037-01-20"))
    for hour, expected in (("2037-01-31T12:00", 1), ("2037-02-01T00:30", 2), ("2037-02-01T08:30", 3)):
        due = recurring.due_accounts(datetime.datetime.fromisoformat(hour + "+00:00"))
        got = [zone for zone, account in places.items() if account.pk in due]
        assert got == list(places)[:expected], f"at {hour} UTC it is 1 February in {got}"
    type(w.issuer).objects.filter(pk=places["UTC"].issuer_id).update(is_active=False)
    assert places["UTC"].pk not in recurring.due_accounts(noon + datetime.timedelta(days=30)), "not for one that is off"

    w.subscribe(accounts["none"], plan)
    with th.capture_publishes(lambda call: call["func"] == RUN) as calls:
        asyncjobs.run_due(th.objict(payload={}))
    mine = [call for call in calls if call["payload"] == {"account": accounts["none"].pk}]
    assert len(mine) == 1 and mine[0]["idempotency_key"].startswith(f"billing-run-{accounts['none'].pk}-"), \
        f"one job an hour for each: {mine}"


@th.django_unit_test("upcoming: the date and the total of the next invoice, and nothing is saved")
def test_upcoming(opts):
    from mojo.apps.billing.services import discounts, pending, recurring
    w = _world(opts, "run-next")
    account, plan = w.account(), w.plan(calendar_month=True)
    assert recurring.upcoming(account) is None, "without a plan there is none"
    w.subscribe(account, plan, "2037-01-10")
    w.subscribe(account, w.plan(), "2037-02-03", today=day("2037-01-10"))
    pending.add_pending(account, "Setup", 700, reason="x")
    discounts.add_discount(account, name="Tenth", percent_bps=1000, next_invoice_only=True, reason="x")
    before = _kinds(account)
    got = recurring.upcoming(account)
    assert got == (day("2037-02-01"), 15233 + 700), f"both periods with their discount, and the charge: {got}"
    assert (_kinds(account), _bills(account)) == (before, []), "it is only an estimate"
    w.run(account, "2037-02-01")
    assert _bills(account)[0].total_amount == got[1], "and it comes true"
    assert recurring.upcoming(account) == (day("2037-02-03"), 9900), "then the next one"
