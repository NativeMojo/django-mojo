"""Plan changes where two rules meet: offers and staff, credits, discounts, many at once."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing import plan_offers as po
from tests.test_billing.plan_changes import (
    _april, _bills, _calendar, _change, _lines, _preview, _world, day)

SEE, CHANGE = "view_account_billing", "change_account_plan"
ONE = datetime.timedelta(days=1)


def _lower(account, row, plan):
    from mojo.apps.billing.services import attempts, plan_changes
    return attempts.run(lambda: plan_changes.start(
        account, [{"subscription": row.pk, "plan": plan.slug}], when="now", reason="x", key=bt.new_key()))


@th.django_unit_test("plan change: days that an offer paid for are not billed again after a change by staff")
def test_paid_part_month(opts):
    from mojo.apps.billing.services import plan_changes, pricing
    w, sandbox = po._world(opts, "px-part")
    basic, pro = (po._plan(w, name, price, calendar_month=True) for name, price in (("Basic", 9900), ("Pro", 14900)))
    account = w.account(mode="test")
    row = w.subscribe(account, basic)
    offer = po._ask(account, {"subscription": row.uuid, "plan": pro.slug})
    po._pay(w, sandbox, offer.invoice)
    assert bt.refusal(_lower, account, row, basic) == "wrong_state", "what it paid is not lost: this waits for the bill"
    plan_changes.start(account, [{"subscription": row.pk, "quantity": 2}], key=bt.new_key())
    first = offer.items.get()
    w.run(account, first.charge_end.isoformat())
    paid = sum(line.net_amount for bill in _bills(account) for line in bill.lines.all()
               if line.period_start < first.charge_end)
    right = pricing.ratio(2 * 14900, pricing.days(first.charge_start, first.charge_end), first.charge_days)
    assert abs(paid - right) <= 2, f"two seats of Pro, once: {paid} {right}"
    bt.assert_books(account)


@th.django_unit_test("offer: it is over before any of its subscriptions gets another period")
def test_offer_ends_in_time(opts):
    from mojo.apps.billing.models import Subscription
    w, _ = po._world(opts, "px-until")
    basic, pro = po._plan(w, "Basic", 9900), po._plan(w, "Pro", 14900)
    account, row = po._started(w, basic)
    _, other = po._started(w, basic, account)
    today = account.issuer.local_day()
    Subscription.objects.filter(pk=other.pk).update(period_end=today + ONE, bills_on=today + ONE)
    later = w.subscribe(account, basic, (today + ONE).isoformat(), today=today)
    dearer = {"subscription": row.uuid, "plan": pro.slug}
    for why, second in (("one that ends", {"subscription": other.uuid, "ends": True}),
                        ("one that starts tomorrow", {"subscription": later.uuid, "plan": pro.slug})):
        offer = po._ask(account, dearer, second)
        assert offer.invoice.pay_by <= account.issuer.end_of_day(today), f"{why}: {offer.invoice.pay_by}"
    assert po._ask(account, dearer).invoice.pay_by > account.issuer.end_of_day(today), "alone it has a day"


@th.django_unit_test("plan change: a credit that staff gave before counts against an early lower plan")
def test_credited_before(opts):
    from mojo.apps.billing.services import credits
    w = _world(opts, "px-credit")
    small, large = (w.plan(price, name=name, interval="year") for name, price in (("Small", 99000), ("Large", 149000)))
    account = w.account()
    row = w.subscribe(account, small, "2037-01-15")
    w.run(account, "2037-01-15")
    _change(account, "2037-07-01", {"subscription": row.pk, "plan": large.slug})
    w.run(account, "2037-07-01")
    credits.credit(_bills(account)[1], "By mistake", key=bt.new_key())
    down = _change(account, "2037-07-02", {"subscription": row.pk, "plan": small.slug}, when="now", reason="x")
    assert down.credit_amount == 0, f"the difference is not given back twice: {down.credit_amount}"
    bt.assert_books(account)


@th.django_unit_test("plan change: an early lower plan counts only the part of the period that was billed")
def test_early_part(opts):
    from mojo.apps.billing.services import subscriptions
    w = _world(opts, "px-early")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
    account = w.account()
    row = w.subscribe(account, pro, "2037-04-01")
    subscriptions.cancel(row, ends_on="2037-04-21")
    w.run(account, "2037-04-01")
    subscriptions.undo_cancel(bt.fresh(row))
    down = _change(account, "2037-04-11", {"subscription": row.pk, "plan": basic.slug}, when="now", reason="x")
    assert abs(down.credit_amount - 1667) <= 1, f"10 days of 50.00 a month: {down.credit_amount}"
    w.run(account, "2037-05-01")
    assert _lines(_bills(account)[1])[0] == ("Basic (10 of 30 days)", 3300, 0, 3300), f"{_lines(_bills(account)[1])}"
    bt.assert_books(account)


@th.django_unit_test("plan change: a discount that a move to yearly ended counts in nothing after it")
def test_ended_discount(opts):
    from mojo.apps.billing.services import discounts
    w = _world(opts, "px-discount")
    monthly = _calendar(w, name="Monthly")
    small, large = (w.plan(price, name=name, interval="year") for name, price in (("Small", 99000), ("Large", 149000)))
    account, row = _april(w, monthly)
    old = {"percent_bps": 2000, "starts_on": "2020-01-01", "reason": "x"}
    discounts.add_discount(account, name="Welcome", ends_on="2037-03-31", **old)
    discounts.add_discount(account, name="Dated", ends_on="2037-12-31", **old)
    discounts.add_discount(account, name="Fixed", fixed_amount=1000, reason="x")
    move = {"subscription": row.pk, "plan": small.slug}
    shown = _preview(account, "2037-04-11", move)["ended_discounts"]
    assert [each["name"] for each in shown] == ["Dated", "Fixed"], f"one that was over is not lost by moving: {shown}"
    _change(account, "2037-04-11", move)
    w.run(account, "2037-05-01")
    up = _change(account, "2037-08-01", {"subscription": row.pk, "plan": large.slug})
    assert (up.items.get().net_amount, up.items.get().discounts) == (37397, []), f"{up.items.get().net_amount}"
    w.run(account, "2037-08-01")
    down = _change(account, "2037-08-01", {"subscription": row.pk, "plan": small.slug}, when="now", reason="x")
    assert abs(down.credit_amount - 37397) <= 1, f"and the same goes back: {down.credit_amount}"
    back = _preview(account, "2037-08-01", {"subscription": row.pk, "plan": monthly.slug})["ended_discounts"]
    assert back == [], f"the first move ended it already: {back}"
    bt.assert_books(account)


@th.django_unit_test("plan change: a lasting discount that gets its end after a move to monthly runs until then")
def test_end_set_later(opts):
    from mojo.apps.billing.services import discounts
    w = _world(opts, "px-end-later")
    yearly, monthly = w.plan(99000, name="Yearly", interval="year"), _calendar(w, 10000, name="Monthly")
    account = w.account()
    row = w.subscribe(account, yearly, "2036-05-01")
    w.run(account, "2036-05-01")
    lasting = discounts.add_discount(account, name="Partner", percent_bps=2000, reason="x")
    _change(account, "2037-04-11", {"subscription": row.pk, "plan": monthly.slug})
    w.run(account, "2037-05-01")
    discounts.end_discount(lasting, reason="x", ends_on="2037-06-30")
    w.run(account, "2037-06-01", "2037-07-01")
    totals = [bill.total_amount for bill in _bills(account)][-3:]
    assert totals == [8000, 8000, 10000], f"20% off through June: {totals}"


@th.django_unit_test("offer: while it is open, or credited, staff can lower the plan, and it gives nothing back")
def test_offer_and_staff(opts):
    from mojo.apps.billing.services import credits, plan_changes
    w, _ = po._world(opts, "px-open")
    basic, pro, top = (po._plan(w, *each) for each in (("Basic", 9900), ("Pro", 14900), ("Top", 19900)))
    for why in ("open", "credited"):
        account, row = po._started(w, pro)
        offer = po._ask(account, {"subscription": row.uuid, "plan": top.slug})
        if why == "credited":
            credits.credit(offer.invoice, "x", key=bt.new_key())
        right = po._part(row, 14900) - po._part(row, 9900)
        shown = plan_changes.preview(account, [{"subscription": row.pk, "plan": basic.slug}], when="now")
        assert abs(shown["credit_amount"] - right) <= 1, f"{why}: {shown['credit_amount']} {right}"
        change = _lower(account, row, basic)
        assert po._plan_of(row)[0] == "Basic" and abs(change.credit_amount - right) <= 1, f"{why}: it goes through"
        bt.assert_books(account)


@th.django_unit_test("customer change: the service follows what the business allows, and tells no names of discounts")
def test_by_customer(opts):
    from mojo.apps.billing.services import discounts
    w, _ = po._world(opts, "px-off", customer_can_change=False, customer_can_cancel=False)
    account, row = po._started(w, po._plan(w, "Basic", 9900))
    for asked in ({"quantity": 3}, {"ends": True}):
        assert bt.refusal(po._ask, account, {"subscription": row.uuid, **asked}) == "not_supported", f"{asked}"
    w, _ = po._world(opts, "px-name")
    account, row = po._started(w, po._plan(w, "Basic", 9900))
    yearly = po._plan(w, "Yearly", 99000, interval="year")
    ends = account.issuer.local_day() + datetime.timedelta(days=60)
    discounts.add_discount(account, name="Threatened to leave", percent_bps=2000, ends_on=ends.isoformat(), reason="x")
    shown = po._preview(account, {"subscription": row.uuid, "plan": yearly.slug})
    assert shown["ended_discounts"] == [{"percent_bps": 2000, "fixed_amount": None, "ends_on": ends.isoformat()}], \
        f"the name is for staff: {shown['ended_discounts']}"


@th.django_unit_test("cancel: again, after a lost answer, and while a change by staff waits")
def test_cancel(opts):
    from mojo.apps.billing.services import plan_changes
    w, _ = po._world(opts, "px-cancel")
    group, basic = w.group(), po._plan(w, "Basic", 9900)
    account, row = po._started(w, basic, w.account(group, mode="test"))
    caller = w.signed_in(w.member(group, SEE, CHANGE))

    def cancel(row, key=None):
        done = caller.post(f"my/cancel/{row.uuid}", {"idempotency_key": key or bt.new_key()})
        assert done.status_code == 200, f"{bt.answer(done)}"
        return done.json["data"]
    first = cancel(row)
    assert cancel(row) == first and first["ends_on"] == row.period_end.isoformat(), "a second press changes nothing"
    signup, key = w.subscribe(account, basic, pay_first=True), bt.new_key()
    assert cancel(signup, key) == cancel(signup, key), "a retry gets the same answer"
    _, planned = po._started(w, basic, account)
    dearer = {"subscription": planned.pk, "custom_unit_amount": 11900}
    waits = plan_changes.start(account, [dearer], when="next_period", key=bt.new_key())
    ended = cancel(planned)
    assert (bt.fresh(planned).ends_on, bt.fresh(planned).bills_on) == (planned.period_end, None), \
        "a price for the next period does not keep them"
    assert (ended["changes"], bt.fresh(waits).state) == ([], "canceled"), "and there is nothing they could undo"


@th.django_unit_test("staff change: what was planned after the preview, or while it waits for approval, stays")
def test_planned_since(opts):
    from mojo.apps.billing.models import ApprovalRequest
    from mojo.apps.billing.services import plan_changes
    w, _ = po._world(opts, "px-since", second_approval_amount=100)
    basic, pro = po._plan(w, "Basic", 9900), po._plan(w, "Pro", 14900)
    account, row = po._started(w, pro, w.account(w.group(), mode="test"))
    asker, boss = w.staff(*bt.STAFF, "approve_money"), w.staff(*bt.STAFF, "approve_money")
    lower = [{"subscription": row.pk, "plan": basic.slug}]
    shown = plan_changes.preview(account, lower, when="now")
    asker.post("subscription_change", {"account": account.pk, "changes": lower, "when": "now", "reason": "x",
                                       "idempotency_key": bt.new_key()})
    waiting = ApprovalRequest.objects.get(account=account)
    po._ask(account, {"subscription": row.uuid, "ends": True})
    ends = bt.fresh(row).ends_on
    old = bt.refusal(plan_changes.start, account, lower, when="now", reason="x", version=shown["version"], key=bt.new_key())
    assert old == "record_changed", f"the preview did not say that an end goes away: {old}"
    got = boss.post(f"approval/{waiting.pk}", {"approve": bt.action(waiting)}).json["data"]["status"]
    assert (got, bt.fresh(row).ends_on) == ("failed", ends), "what the customer ended since stays ended"

    account, row = po._started(w, pro, w.account(w.group(), mode="test"))
    offer = po._ask(account, {"subscription": row.uuid, "plan": po._plan(w, "Top", 19900).slug})
    asker.post("subscription_change", {
        "account": account.pk, "changes": [{"subscription": row.pk, "plan": basic.slug}], "when": "now",
        "reason": "x", "idempotency_key": bt.new_key()})
    waiting = ApprovalRequest.objects.get(account=account)
    plan_changes.undo(offer, key=bt.new_key())
    got = boss.post(f"approval/{waiting.pk}", {"approve": bt.action(waiting)}).json["data"]
    assert (got["status"], po._plan_of(row)[0]) == ("approved", "Basic"), f"an offer that is gone is in nobody's way: {got}"


@th.django_unit_test("many subscriptions: a discount of each, one change read back, and many lowered early")
def test_many(opts):
    from django.db import connection, transaction
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.billing.models import SubscriptionChange
    from mojo.apps.billing.services import discounts, plan_changes
    w = _world(opts, "px-many")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
    yearly = w.plan(99000, name="Yearly", interval="year")
    took = {}
    for count in (2, 10):
        account = w.account()
        rows = [w.subscribe(account, basic, "2037-04-01") for _ in range(count)]
        w.run(account, "2037-04-01")
        change = _change(account, "2037-04-11", *[{"subscription": row.pk, "plan": pro.slug} for row in rows])
        lower = plan_changes._read([{"subscription": row.pk, "plan": basic.slug} for row in rows], False)
        with CaptureQueriesContext(connection) as read:
            SubscriptionChange.objects.get(pk=change.pk).to_dict("default")
        with transaction.atomic(), CaptureQueriesContext(connection) as worked:
            plan_changes._work_out(account, lower, plan_changes._rules(account, lower, "now", False, day("2037-04-21")))
        took[count] = len(read), len(worked)
    assert took[2] == took[10], f"no query for each one: {took}"
    for row in rows[:2]:
        discounts.add_discount(account, name="Own", percent_bps=5000, starts_on="2020-01-01", ends_on="2038-12-31",
                               subscription=row.pk, reason="x")
    _change(account, "2037-04-12", *[{"subscription": row.pk, "plan": yearly.slug} for row in rows[:2]])
    w.run(account, "2037-05-01")
    skips = [list(copy.get("skips", {})) for copy in _bills(account)[1].discounts]
    assert skips == [[str(row.pk)] for row in rows[:2]], f"each says only when its own subscription moved: {skips}"
    bt.assert_books(account)


@th.django_unit_test("plan change: what was taken off a dearer plan before its bill counts right in a later early lower plan")
def test_taken_back(opts):
    from mojo.apps.billing.models import CreditNote
    from mojo.apps.billing.services import pricing
    w = _world(opts, "px-back", tax="fixed")
    small, large, middle, top = (w.plan(price, name=name, interval="year") for price, name in (
        (99000, "Small"), (149000, "Large"), (174000, "Middle"), (199000, "Top")))
    costs = {small: 99000, large: 149000, middle: 174000, top: 199000}
    first, march, july, end = day("2037-01-15"), day("2037-03-01"), day("2037-07-01"), day("2038-01-15")
    # What staff do on March 1, where None is the run, and the lower plan of July 1.
    ways = {
        "nothing before": ((), small), "at once": ((top, large), small),
        "in two steps": ((top, middle, large), small), "in part": ((top, middle), small),
        "in part, and less later": ((top, middle), large), "twice": ((top, large, top, large), small),
        "after its bill": ((top, None, large), small), "one of two billed": ((middle, None, top, middle), small)}
    for why, (steps, lower) in ways.items():
        account = w.account(billing_address={"country": "XB"})
        row, now = w.subscribe(account, large, first.isoformat()), large
        w.run(account, first.isoformat())
        for plan in steps:
            if plan is None:
                w.run(account, march.isoformat())
                continue
            _change(account, march.isoformat(), {"subscription": row.pk, "plan": plan.slug}, when="now", reason="x")
            now = plan
        w.run(account, march.isoformat())
        asked, notes = {"subscription": row.pk, "plan": lower.slug}, CreditNote.objects.filter(account=account)
        before = set(notes.values_list("pk", flat=True))
        shown = _preview(account, july.isoformat(), asked, when="now")["credit_amount"]
        down = _change(account, july.isoformat(), asked, when="now", reason="x").credit_amount
        net = pricing.prorate(costs[now] - costs[lower], july, first, end)
        given = sum(note.total_amount for note in notes.exclude(pk__in=before))
        assert abs(down - net * 12 // 10) <= 3, f"{why}: what is left of the difference, with its tax: {down} {net}"
        assert shown == down == given, f"{why}: the preview, the change and the credit note agree: {shown} {down} {given}"
        paid = sum(bill.subtotal_amount - bill.discount_amount for bill in _bills(account)) - sum(
            line.net_amount for note in notes for line in note.lines.all())
        right = costs[large] + pricing.prorate(costs[now] - costs[large], march, first, end) - net
        assert abs(paid - right) <= 3, f"{why}: each day at the price of its plan: {paid} {right}"
        bt.assert_books(account)
