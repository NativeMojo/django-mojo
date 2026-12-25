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


@th.django_unit_test("plan change: the old price is the one that was billed, also when the plan got another for that day")
def test_billed_price(opts):
    from mojo.apps.billing.services import plans, pricing
    w = _world(opts, "px-billed", tax="fixed")
    pro, middle = _calendar(w, 14900, name="Pro"), _calendar(w, 11000, name="Middle")

    def left(amount, days=20):
        return pricing.ratio(amount, days, 30)
    for first, then, is_billed in ((9900, 12900, True), (12900, 9900, True), (9900, 12900, False), (12900, 9900, False)):
        basic, account = _calendar(w, first, name="Basic"), w.account(billing_address={"country": "XB"})
        up, seats, agreed, near, back = rows = [w.subscribe(account, basic, "2037-04-01", **fields) for fields in (
            {}, {"quantity": 2}, {"custom_unit_amount": 8000}, {}, {})]
        steps = [lambda: w.run(account, "2037-04-01"), lambda: plans.add_price(basic, "USD", then, "2037-04-01")]
        for step in steps if is_billed else reversed(steps):
            step()
        paid, why = first if is_billed else then, f"{first} to {then}, {'after' if is_billed else 'before'} the bill"
        assert [line.unit_amount for line in _bills(account)[0].lines.all()] == [paid, paid, 8000, paid, paid], why
        asked = [{"subscription": up.pk, "plan": pro.slug}, {"subscription": seats.pk, "quantity": 3},
                 {"subscription": agreed.pk, "plan": pro.slug}, {"subscription": near.pk, "plan": middle.slug}]
        for some in (asked[:1], asked):         # one, and many at once
            shown = _preview(account, "2037-04-11", *some)
            assert {group["from"]["unit_amount"] for group in shown["groups"]} == ({paid, 8000} if some[1:] else {paid}), \
                f"{why}: {shown['groups']}"
        change = _change(account, "2037-04-11", *asked, version=shown["version"])
        assert [(item.old_unit_amount, item.net_amount) for item in change.items.order_by("pk")] == [
            (paid, left(14900 - paid)), (paid, left(paid)), (8000, left(6900)), (paid, left(max(0, 11000 - paid)))], \
            f"{why}: {[(item.old_unit_amount, item.net_amount) for item in change.items.order_by('pk')]}"
        assert shown["before"]["month"] == 5 * paid + 8000, f"{why}: what is paid now: {shown['before']}"
        rest = paid if paid < 11000 else then           # a cheaper one has all of it start on May 1
        assert shown["after"]["month"] == 2 * 14900 + 11000 + 4 * rest, f"{why}: and then: {shown['after']}"
        _change(account, "2037-04-11", {"subscription": back.pk, "plan": pro.slug})
        lower = {"subscription": back.pk, "plan": middle.slug}
        shown = _preview(account, "2037-04-16", lower, when="now")
        lowered = _change(account, "2037-04-16", lower, when="now", reason="x", version=shown["version"])
        net = {"line" in credit: credit["net"] for credit in lowered.items.get().credits}
        assert sum(net.values()) == left(14900 - 11000, 15), f"{why}: the days left of Pro, less those of Middle: {net}"
        assert net[False] == min(1950, left(14900 - paid)), f"{why}: first from the difference that waits: {net}"
        assert lowered.credit_amount == 1950 + pricing.ratio(net.get(True, 0), 20, 100) == shown["credit_amount"], \
            f"{why}: with the 20% tax of what is on the bill: {lowered.credit_amount} {shown['credit_amount']} {net}"
        w.run(account, "2037-05-01")
        found = {row.pk: 0 for row in rows}
        for line in [line for bill in _bills(account) for line in bill.lines.all() if line.period_start < day("2037-05-01")]:
            found[line.subscription_id or line.change_item.subscription_id] += line.net_amount - sum(
                credit.net_amount for credit in line.credits.all())
        right = [left(paid, 10) + left(14900), 2 * paid + left(paid), left(8000, 10) + left(14900),
                 left(paid, 10) + left(max(paid, 11000)), left(paid, 10) + left(14900, 5) + left(11000, 15)]
        assert all(abs(got - value) <= 2 for got, value in zip(found.values(), right)), \
            f"{why}: each day of April once, at the price of its plan: {list(found.values())} {right}"
        bt.assert_books(account)


@th.django_unit_test("plan change: a price that was corrected with a credit note counts, and a credit for something else does not")
def test_corrected_price(opts):
    from mojo.apps.billing.services import credits, plans, pricing
    w = _world(opts, "px-corrected")
    pro = _calendar(w, 14900, name="Pro")
    for then, given, price in ((9900, 3000, 9900), (9900, 500, 12900), (12900, 3000, 12900), (13900, 3000, 12900),
                               (9900, 0, 12900)):
        basic, account = _calendar(w, 12900, name="Basic"), w.account()
        seat, up, lower = [w.subscribe(account, basic, "2037-04-01", quantity=count) for count in (1, 1, 2)]
        w.run(account, "2037-04-01")
        plans.add_price(basic, "USD", then, "2037-04-01")
        bill, = _bills(account)
        if given:
            credits.credit(bill, "Wrong price", lines=[
                {"line": line.pk, "amount": given * int(line.quantity)} for line in bill.lines.all()])
        change = _change(account, "2037-04-11", {"subscription": seat.pk, "quantity": 2},
                         {"subscription": up.pk, "plan": pro.slug})
        found = [item.net_amount for item in change.items.order_by("pk")]
        assert found == [pricing.ratio(more, 20, 30) for more in (price, 14900 - price)], \
            f"from 12900 to {then} with {given} back, one costs {price}: {found}"
        back = _change(account, "2037-04-11", {"subscription": lower.pk, "quantity": 1}, when="now", reason="x").credit_amount
        right = pricing.ratio(2 * (12900 - given), 20, 30) - pricing.ratio(price, 20, 30)
        assert abs(back - right) <= 1, f"{then} {given}: one seat less gives back {back}, and not {right}"
        bt.assert_books(account)


@th.django_unit_test("plan change: the account's total has the price of that day for one that starts later or is not paid")
def test_total_of_others(opts):
    from mojo.apps.billing.services import plans
    w = _world(opts, "px-others")
    basic, middle, pro = (_calendar(w, price, name=name) for name, price in (("Basic", 9900), ("Middle", 11000), ("Pro", 14900)))
    account, row = _april(w, pro)
    later = w.subscribe(account, basic, "2037-04-25", today=day("2037-04-20"))
    plans.add_price(basic, "USD", 12900, "2037-05-01")
    shown = _preview(account, "2037-04-20", {"subscription": row.pk, "plan": middle.slug})
    assert (later.state, shown["before"]["month"], shown["after"]["month"]) == ("pending", 14900, 11000 + 12900), \
        f"from May 1, the other one at its price of May: {shown['before']} {shown['after']}"
    account, row = _april(w, pro)
    unpaid = w.subscribe(account, middle, "2037-04-01", pay_first=True)
    plans.add_price(middle, "USD", 13900, "2037-04-01")
    shown = _preview(account, "2037-04-01", {"subscription": row.pk, "quantity": 2})
    assert (unpaid.state, shown["before"]["month"]) == ("pending", 14900 + 11000), f"as its bill says: {shown['before']}"


@th.django_unit_test("plan change: the account's total has each at the price that its own period is billed at")
def test_total_by_period(opts):
    from mojo.apps.billing.services import plan_changes, plans
    w = _world(opts, "px-periods")

    def check(account, before, after, *asked):
        shown = _preview(account, "2037-04-11", *asked)
        assert (shown["before"], shown["after"]) == (before, after), f"{shown['before']} {shown['after']}"
        change = _change(account, "2037-04-11", *asked)
        waits = [item for item in change.items.select_related("plan", "old_plan", "subscription") if item.state == "waiting"]
        if len(waits) == len(asked):
            assert plan_changes.totals(account, waits, day("2037-04-11")) == (before, after), "the email says the same"
    basic, year = w.plan(9900, name="Basic"), w.plan(99000, interval="year", name="Yearly")
    plans.add_price(year, "USD", 109000, "2037-05-01")
    account = w.account()
    rows = [w.subscribe(account, basic, start) for start in ("2037-03-20", "2037-03-05")]
    for each in ("2037-03-05", "2037-03-20", "2037-04-05"):
        w.run(account, each)
    check(account, {"month": 2 * 9900, "year": 0}, {"month": 0, "year": 99000 + 109000},      # April 20 and May 5
          *[{"subscription": row.pk, "plan": year.slug} for row in rows])
    small, pro = _calendar(w, name="Small"), _calendar(w, 14900, name="Pro")
    account = w.account()
    stays, lower = [w.subscribe(account, pro, "2037-04-01") for _ in range(2)]
    w.run(account, "2037-04-01")
    _change(account, "2037-04-10", {"subscription": stays.pk, "plan": small.slug})
    plans.add_price(pro, "USD", 15900, "2037-05-01")
    check(account, {"month": 2 * 14900, "year": 0}, {"month": 15900 + 9900, "year": 0},
          {"subscription": stays.pk, "plan": pro.slug}, {"subscription": lower.pk, "plan": small.slug})
    account = w.account()
    later = w.subscribe(account, pro, "2037-06-01", today=day("2037-04-01"))
    _change(account, "2037-04-10", {"subscription": later.pk, "plan": small.slug})
    check(account, {"month": 15900, "year": 0}, {"month": 15900, "year": 0}, {"subscription": later.pk, "plan": pro.slug})


@th.django_unit_test("plan change: a period keeps the price that a difference in it was counted from")
def test_price_kept(opts):
    from mojo.apps.billing.services import invoices, plans, recurring
    w = _world(opts, "px-kept")
    for then in (12900, 7900):
        basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
        account = w.account()
        row, _ = [w.subscribe(account, basic, "2037-04-01") for _ in range(2)]
        w.run(account, "2037-04-01")
        _change(account, "2037-04-11", {"subscription": row.pk, "plan": pro.slug})
        plans.add_price(basic, "USD", then, "2037-04-01")
        found = []
        for bill in _bills(account):
            invoices.void(bill, "x")
            found += _lines(recurring.rebill(bt.fresh(bill)))
        assert found == [("Basic", 9900, 0, 9900), ("Basic", then, 0, then)], \
            f"billed again, only the other one has the corrected price: {found}"
        w.run(account, "2037-05-01")
        assert ("Change from Basic to Pro (20 of 30 days)", 3333, 0, 3333) in _lines(_bills(account)[-1]), \
            f"{_lines(_bills(account)[-1])}"
