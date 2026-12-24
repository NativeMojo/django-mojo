"""Changing the plan, the seats or the price of subscriptions, and what that costs.

The days are in 2037, a year with the same months as 2027, because an invoice is issued on
the real day. The numbered cases are those of docs/django_developer/billing/pricing.md."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt

day = datetime.date.fromisoformat


def _world(opts, name, **issuer):
    return bt.World(opts, name, **{"auto_issue_days": 0, "terms_days": 10, **issuer})


def _calendar(w, *prices, **fields):
    return w.plan(*prices, **{"calendar_month": True, **fields})


def _april(w, plan, **fields):
    """An account with one subscription, and its bill for April."""
    account = w.account()
    row = w.subscribe(account, plan, "2037-04-01", **fields)
    w.run(account, "2037-04-01")
    return account, bt.fresh(row)


def _change(account, today, *rows, **fields):
    from mojo.apps.billing.services import plan_changes
    return plan_changes.start(account, list(rows), today=day(today), **{"key": bt.new_key(), **fields})


def _preview(account, today, *rows, **fields):
    from mojo.apps.billing.services import plan_changes
    return plan_changes.preview(account, list(rows), today=day(today), **fields)


def _bills(account):
    from mojo.apps.billing.models import Invoice
    return list(Invoice.objects.filter(account=account).order_by("pk"))


def _lines(invoice):
    return [(line.description, line.list_amount, line.discount_amount, line.net_amount)
            for line in invoice.lines.all()]


def _terms(row):
    row = bt.fresh(row)
    return row.plan.name, row.quantity, row.custom_unit_amount, row.bills_on and row.bills_on.isoformat()


def _states(change):
    return bt.fresh(change).state, [item.state for item in change.items.all()]


def _kinds(account, since):
    from mojo.apps.billing.models import BillingEvent
    return list(BillingEvent.objects.filter(account=account, pk__gt=since).order_by("pk").values_list("kind", flat=True))


def _last(account):
    from mojo.apps.billing.models import BillingEvent
    return BillingEvent.objects.filter(account=account).latest("pk").pk


@th.django_unit_test("plan change, case 11: a dearer plan starts now, and the difference is on the next bill")
def test_upgrade(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import discounts
    w = _world(opts, "pc-up")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
    account, row = _april(w, basic, reference="K-1")
    discounts.add_discount(account, name="Ten off", percent_bps=1000, starts_on="2020-01-01", reason="x")
    since = _last(account)
    change = _change(account, "2037-04-11", {"subscription": row.pk, "plan": pro.slug}, reason="They asked")
    assert _terms(row) == ("Pro", 1, None, "2037-05-01") and _states(change) == ("done", ["started"]), \
        f"the service changes at once: {_terms(row)} {_states(change)}"
    assert _kinds(account, since) == ["subscription.changed", "subscription.change_scheduled"], f"{_kinds(account, since)}"
    event = BillingEvent.objects.get(account=account, kind="subscription.changed")
    assert (event.data["subscription"], event.data["from"], event.data["to"], event.data["starts_on"]) == (
        row.pk, {"plan": basic.slug, "quantity": 1}, {"plan": pro.slug, "quantity": 1}, "2037-04-11"), f"{event.data}"
    assert len(_bills(account)) == 1, "a monthly difference waits for the next bill"
    # What comes later changes nothing about the difference.
    discounts.add_discount(account, name="Later", percent_bps=5000, starts_on="2037-04-20", ends_on="2037-04-30", reason="x")
    w.run(account, "2037-04-12", "2037-05-01")
    assert len(_bills(account)) == 2 and _lines(_bills(account)[1]) == [
        ("Pro: K-1", 14900, 1490, 13410),
        ("Change from Basic to Pro: K-1 (20 of 30 days)", 3333, 333, 3000)], f"{_lines(_bills(account)[-1])}"
    w.run(account, "2037-05-02", "2037-06-01")
    assert _lines(_bills(account)[2]) == [("Pro: K-1", 14900, 1490, 13410)], "and it is billed once"
    bt.assert_books(account)


@th.django_unit_test("plan change, case 12: more seats cost what the others do")
def test_seats(opts):
    w = _world(opts, "pc-seats")
    plan = _calendar(w, 1500, (2000, "2037-04-10"), name="Pro")
    account, row = _april(w, plan, quantity=5)
    _change(account, "2037-04-16", {"subscription": row.pk, "quantity": 7})
    w.run(account, "2037-05-01")
    assert _lines(_bills(account)[1]) == [
        ("Pro", 14000, 0, 14000), ("2 more seats of Pro (15 of 30 days)", 1500, 0, 1500)], \
        f"a price that rose since April 1 counts from May 1: {_lines(_bills(account)[1])}"
    agreed = w.subscribe(account, plan, "2037-05-01", quantity=2, custom_unit_amount=1000)
    w.run(account, "2037-05-01")
    _change(account, "2037-05-16", {"subscription": agreed.pk, "quantity": 3})
    assert _terms(agreed)[:3] == ("Pro", 3, 1000), "a change of seats keeps the agreed price"
    bt.assert_books(account)


@th.django_unit_test("plan change, case 13: a second one in the same period starts from the plan of that day")
def test_twice(opts):
    w = _world(opts, "pc-twice")
    one, two, three = (_calendar(w, price, name=name) for price, name in ((14900, "One"), (19900, "Two"), (24900, "Three")))
    account, row = _april(w, one)
    _change(account, "2037-04-11", {"subscription": row.pk, "plan": two.slug})
    _change(account, "2037-04-21", {"subscription": row.pk, "plan": three.slug})
    w.run(account, "2037-05-01")
    assert _lines(_bills(account)[1]) == [
        ("Three", 24900, 0, 24900), ("Change from One to Two (20 of 30 days)", 3333, 0, 3333),
        ("Change from Two to Three (10 of 30 days)", 1667, 0, 1667)], f"{_lines(_bills(account)[1])}"
    bt.assert_books(account)


@th.django_unit_test("plan change, case 14: a cheaper plan waits for the next period, and can be taken back")
def test_downgrade(opts):
    from mojo.apps.billing.services import plan_changes
    w = _world(opts, "pc-down")
    pro, basic = _calendar(w, 14900, name="Pro"), _calendar(w, name="Basic")
    account, row = _april(w, pro)
    change = _change(account, "2037-04-11", {"subscription": row.pk, "plan": basic.slug})
    assert _terms(row)[0] == "Pro" and _states(change) == ("waiting", ["waiting"]), "nothing now"
    since = _last(account)
    plan_changes.undo(change, "They stay", key=bt.new_key())
    assert _states(change) == ("canceled", ["canceled"]) and _kinds(account, since) == ["subscription.change_ended"], \
        f"{_states(change)} {_kinds(account, since)}"
    assert bt.refusal(plan_changes.undo, change, key=bt.new_key()) == "wrong_state", "once"
    change = _change(account, "2037-04-12", {"subscription": row.pk, "plan": basic.slug})
    w.run(account, "2037-04-30")
    assert _terms(row)[0] == "Pro", "not a day early"
    since = _last(account)
    w.run(account, "2037-05-01")
    assert _terms(row)[0] == "Basic" and _states(change) == ("done", ["started"]), "on the 1st"
    assert _kinds(account, since)[0] == "subscription.changed", f"{_kinds(account, since)}"
    assert _lines(_bills(account)[1]) == [("Basic", 9900, 0, 9900)], f"{_lines(_bills(account)[1])}"
    assert bt.refusal(plan_changes.undo, change, key=bt.new_key()) == "wrong_state", "it has started"
    bt.assert_books(account)


@th.django_unit_test("plan change, cases 15 and 16: staff lower a plan now, and a credit note gives back what is left")
def test_early_downgrade(opts):
    from mojo.apps.billing.models import CreditNote
    from mojo.apps.billing.services import discounts
    w = _world(opts, "pc-early", tax="fixed")
    pro, basic = _calendar(w, 14900, name="Pro"), _calendar(w, name="Basic")
    account = w.account(billing_address={"country": "XB"})
    discounts.add_discount(account, name="Ten off", percent_bps=1000, starts_on="2020-01-01", reason="x")
    row = w.subscribe(account, pro, "2037-04-01")
    w.run(account, "2037-04-01")
    asked = {"subscription": row.pk, "plan": basic.slug}
    assert bt.refusal(_change, account, "2037-04-11", asked, when="now") == "invalid_field", "it needs a reason"
    assert not CreditNote.objects.filter(account=account).exists() and _terms(row)[0] == "Pro", "or nothing happens"
    shown = _preview(account, "2037-04-11", asked, when="now")
    change = _change(account, "2037-04-11", asked, when="now", reason="Too large")
    note = CreditNote.objects.get(account=account)
    assert (note.total_amount - note.tax_amount, note.tax_amount) == (3000, 600), f"{note.total_amount} {note.tax_amount}"
    assert (change.credit_amount, shown["credit_amount"]) == (3600, 3600), "with its tax, as the preview said"
    assert _terms(row)[0] == "Basic" and note.reason == "Too large", f"{_terms(row)} {note.reason}"
    w.run(account, "2037-05-01")
    assert _lines(_bills(account)[1]) == [("Basic", 9900, 990, 8910)], f"{_lines(_bills(account)[1])}"
    bt.assert_books(account)


@th.django_unit_test("plan change, cases 21 and 25: a difference that is not billed yet is given back first")
def test_early_downgrade_waiting(opts):
    from mojo.apps.billing.models import CreditNote
    w = _world(opts, "pc-early-wait")
    pro, basic, small = (_calendar(w, price, name=name) for price, name in ((14900, "Pro"), (9900, "Basic"), (4900, "Small")))
    account, row = _april(w, basic)
    _change(account, "2037-04-11", {"subscription": row.pk, "plan": pro.slug})
    down = _change(account, "2037-04-21", {"subscription": row.pk, "plan": basic.slug}, when="now", reason="x")
    assert down.credit_amount == 1667 and not CreditNote.objects.filter(account=account).exists(), \
        f"nothing billed is given back: {down.credit_amount}"
    more = _change(account, "2037-04-26", {"subscription": row.pk, "plan": small.slug}, when="now", reason="x")
    assert more.credit_amount == 832, f"{more.credit_amount}"
    w.run(account, "2037-05-01")
    assert _lines(_bills(account)[1]) == [
        ("Small", 4900, 0, 4900), ("Change from Basic to Pro (20 of 30 days)", 834, 0, 834)], f"{_lines(_bills(account)[1])}"
    bt.assert_books(account)


@th.django_unit_test("plan change, case 22: a second early downgrade gives no day back twice")
def test_early_downgrade_twice(opts):
    from mojo.apps.billing.models import CreditNote
    w = _world(opts, "pc-early-twice")
    pro, basic, small = (_calendar(w, price, name=name) for price, name in ((14900, "Pro"), (9900, "Basic"), (4900, "Small")))
    account, row = _april(w, pro)
    first = _change(account, "2037-04-11", {"subscription": row.pk, "plan": basic.slug}, when="now", reason="x")
    second = _change(account, "2037-04-21", {"subscription": row.pk, "plan": small.slug}, when="now", reason="x")
    assert (first.credit_amount, second.credit_amount) == (3333, 1667), f"{first.credit_amount} {second.credit_amount}"
    # And up again: one more day of the dearer plan is paid for, whatever was given back.
    _change(account, "2037-04-26", {"subscription": row.pk, "plan": pro.slug})
    w.run(account, "2037-05-01")
    assert _lines(_bills(account)[1])[1] == ("Change from Small to Pro (5 of 30 days)", 1667, 0, 1667), \
        f"{_lines(_bills(account)[1])}"
    assert CreditNote.objects.filter(account=account).count() == 2, "two notes"
    bt.assert_books(account)


@th.django_unit_test("plan change, cases 17 and 18: yearly plans, and a switch from monthly")
def test_yearly(opts):
    from mojo.apps.billing.services import discounts
    w = _world(opts, "pc-year")
    small, large = w.plan(99000, interval="year", name="Small year"), w.plan(149000, interval="year", name="Large year")
    account = w.account()
    row = w.subscribe(account, small, "2037-01-15")
    w.run(account, "2037-01-15")
    _change(account, "2037-07-01", {"subscription": row.pk, "plan": large.slug})
    w.run(account, "2037-07-01")
    assert _lines(_bills(account)[1]) == [("Change from Small year to Large year (198 of 365 days)", 27123, 0, 27123)], \
        f"a yearly difference is billed at once: {_lines(_bills(account)[-1])}"
    assert _terms(row)[3] == "2038-01-15", "the renewal stays where it was"

    monthly = _calendar(w, name="Month")
    account, row = _april(w, monthly)
    fixed = discounts.add_discount(account, name="Fixed", fixed_amount=500, starts_on="2020-01-01",
                                   ends_on="2039-01-01", reason="x")
    discounts.add_discount(account, name="Always", percent_bps=1000, starts_on="2020-01-01", reason="x")
    asked = {"subscription": row.pk, "plan": small.slug}
    assert bt.refusal(_change, account, "2037-04-11", asked, when="now") == "wrong_state", "a switch always waits"
    shown = _preview(account, "2037-04-11", asked)
    assert [row["name"] for row in shown["ended_discounts"]] == ["Fixed"], f"{shown['ended_discounts']}"
    assert (shown["before"], shown["after"]) == ({"month": 9900, "year": 0}, {"month": 0, "year": 99000}), f"{shown}"
    _change(account, "2037-04-11", asked)
    other = w.subscribe(account, monthly, "2037-05-01", reference="K-2")
    w.run(account, "2037-05-01")
    assert _lines(_bills(account)[1]) == [("Small year", 99000, 9900, 89100), ("Month: K-2", 9900, 1490, 8410)], \
        f"the fixed discount stays on the other one: {_lines(_bills(account)[1])}"
    assert _terms(row)[3] == "2038-05-01" and _terms(other)[3] == "2037-06-01", "a whole year from May 1"
    assert bt.fresh(fixed).is_active, "a discount is not ended"
    _change(account, "2037-08-01", {"subscription": row.pk, "plan": monthly.slug})
    assert _terms(row)[0] == "Small year", "back to monthly waits for the paid year"
    bt.assert_books(account)


@th.django_unit_test("plan change: each business says when changes start")
def test_timing(opts):
    from mojo.apps.billing.models import IssuerProfile
    w = _world(opts, "pc-when")
    basic, pro, same = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro"), _calendar(w, name="Same")
    account, row = _april(w, basic)
    waits = _change(account, "2037-04-11", {"subscription": row.pk, "plan": pro.slug}, when="next_period")
    assert _states(waits)[0] == "waiting" and _terms(row)[0] == "Basic", "staff can let a dearer plan wait"
    equal = _change(account, "2037-04-11", {"subscription": row.pk, "plan": same.slug})
    assert _states(equal)[0] == "waiting" and _states(waits)[0] == "canceled", "an equal one waits, and takes its place"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(change_timing="next_period")
    account.refresh_from_db()
    held = _change(bt.fresh(account), "2037-04-12", {"subscription": row.pk, "plan": pro.slug})
    assert _states(held)[0] == "waiting", "the business holds every change"
    now = _change(bt.fresh(account), "2037-04-12", {"subscription": row.pk, "plan": pro.slug}, when="now")
    assert _states(now)[0] == "done" and _terms(row)[0] == "Pro", "but staff can still do it now"
    for why, rows, fields in (
            ("another when", [{"subscription": row.pk, "quantity": 2}], {"when": "later"}),
            ("nothing new", [{"subscription": row.pk, "quantity": 1}], {}),
            ("no rows", [], {}), ("twice", [{"subscription": row.pk, "quantity": 2}] * 2, {}),
            ("no seats", [{"subscription": row.pk, "quantity": 0}], {}),
            ("ends with a plan", [{"subscription": row.pk, "ends": True, "quantity": 2}], {}),
            ("an unknown field", [{"subscription": row.pk, "price": 2}], {})):
        assert bt.refusal(_change, account, "2037-04-13", *rows, **fields) == "invalid_field", why
    foreign = w.subscribe(w.account(), basic)
    assert bt.refusal(_change, account, "2037-04-13", {"subscription": foreign.pk, "quantity": 2}) == "not_found", \
        "another account's"


@th.django_unit_test("plan change: before the period was ever billed it is split, without a difference")
def test_not_billed(opts):
    w = _world(opts, "pc-unbilled")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
    account = w.account()
    row = w.subscribe(account, basic, "2037-04-10")
    _change(account, "2037-04-20", {"subscription": row.pk, "plan": pro.slug})
    assert _terms(row)[3] == "2037-05-01", "the bill comes when it would have"
    w.run(account, "2037-05-01")
    assert _lines(_bills(account)[0]) == [
        ("Basic (10 of 30 days)", 3300, 0, 3300), ("Pro (11 of 30 days)", 5463, 0, 5463), ("Pro", 14900, 0, 14900)], \
        f"{_lines(_bills(account)[0])}"
    later = w.subscribe(account, basic, "2037-06-10", today=day("2037-05-02"))
    _change(account, "2037-05-03", {"subscription": later.pk, "plan": pro.slug})
    assert (_terms(later)[0], bt.fresh(later).state) == ("Basic", "pending"), "one that starts later can change too"
    w.run(account, "2037-06-10")
    assert (_terms(later)[0], bt.fresh(later).state) == ("Pro", "active"), "on its first day"
    bt.assert_books(account)


@th.django_unit_test("plan change: a run that comes late bills each period on its own terms")
def test_late(opts):
    w = _world(opts, "pc-late")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
    account, row = _april(w, basic)
    _change(account, "2037-04-11", {"subscription": row.pk, "plan": pro.slug}, when="next_period")
    w.run(account, "2037-06-20")
    assert [_lines(bill) for bill in _bills(account)[1:]] == [[("Pro", 14900, 0, 14900)]] * 2, \
        f"{[_lines(bill) for bill in _bills(account)]}"
    _change(account, "2037-06-20", {"subscription": row.pk, "plan": basic.slug})
    assert bt.refusal(_change, account, "2037-06-21", {"subscription": row.pk, "ends": True, "plan": "x"}) == "invalid_field"
    from mojo.apps.billing.services import invoices, recurring
    voided = invoices.void(_bills(account)[-1], "x")
    w.run(account, "2037-07-01")
    again = recurring.rebill(bt.fresh(voided))
    assert _lines(again) == [("Pro", 14900, 0, 14900)] and _terms(row)[0] == "Basic", \
        f"June again, as it was: {_lines(again)}"
    bt.assert_books(account)


@th.django_unit_test("plan change: a difference that was voided comes back only with a rebill")
def test_rebill(opts):
    from mojo.apps.billing.services import drafts, invoices, recurring, replacements
    w = _world(opts, "pc-rebill")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
    account, row = _april(w, basic)
    _change(account, "2037-04-11", {"subscription": row.pk, "plan": pro.slug})
    w.run(account, "2037-05-01")
    bill = _bills(account)[1]
    before = _lines(bill)
    refused = bt.refusal(replacements.start, bill, key=bt.new_key())
    assert refused == "not_supported", f"a bill of subscriptions is not replaced: {refused}"
    invoices.void(bill, "x")
    w.run(account, "2037-05-02")
    assert len(_bills(account)) == 2, "not by itself"
    again = recurring.rebill(bt.fresh(bill))
    assert _lines(again) == before, f"the same: {_lines(again)}"
    drafts.remove_line(again, again.lines.last().pk)
    w.run(account, "2037-05-03")
    assert len(_bills(account)) == 3, "staff took it off, so it stays off"
    bt.assert_books(account)


@th.django_unit_test("plan change: staff cannot lower a plan early while its bill is a draft or voided")
def test_early_refused(opts):
    from mojo.apps.billing.services import invoices
    w = _world(opts, "pc-early-no", auto_issue_days=None)
    pro, basic = _calendar(w, 14900, name="Pro"), _calendar(w, name="Basic")
    account, row = _april(w, pro)
    asked = {"subscription": row.pk, "plan": basic.slug}
    draft = _bills(account)[0]
    shown = _preview(account, "2037-04-11", asked, when="now")
    assert draft.state == "draft" and str(draft.pk) in shown["refused"][0]["reason"], f"it names the bill: {shown['refused']}"
    assert bt.refusal(_change, account, "2037-04-11", asked, when="now", reason="x") == "wrong_state", "a draft"
    bill = invoices.void(invoices.issue(draft), "x")
    shown = _preview(account, "2037-04-11", asked, when="now")
    assert bill.number in shown["refused"][0]["reason"] and not shown["bills"] and shown["version"] is None, f"{shown}"
    assert _states(_change(account, "2037-04-11", asked, when="next_period"))[0] == "waiting", "but it can wait"


@th.django_unit_test("plan change: ending, with the paid period or today, and taking it back")
def test_ends(opts):
    from mojo.apps.billing.services import plan_changes, subscriptions
    w = _world(opts, "pc-end")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
    account, row = _april(w, basic)
    change = _change(account, "2037-04-11", {"subscription": row.pk, "ends": True}, reason="Moving")
    assert (bt.fresh(row).ends_on, _terms(row)[3], _states(change)[0]) == (day("2037-05-01"), None, "waiting"), "paid until then"
    plan_changes.undo(change, key=bt.new_key())
    assert (bt.fresh(row).ends_on, _terms(row)[3]) == (None, "2037-05-01"), "as before"
    _change(account, "2037-04-11", {"subscription": row.pk, "ends": True})
    stays = _change(account, "2037-04-12", {"subscription": row.pk, "quantity": 1})
    assert bt.fresh(row).ends_on is None and _states(stays)[0] == "done", "today's terms take it out of what waits"
    # An end by the older call stays, and a change of plan goes until then.
    subscriptions.cancel(bt.fresh(row), ends_on="2037-06-15")
    _change(account, "2037-04-13", {"subscription": row.pk, "plan": pro.slug})
    assert (bt.fresh(row).ends_on, _terms(row)[0]) == (day("2037-06-15"), "Pro"), "both hold"
    waits = _change(account, "2037-04-14", {"subscription": row.pk, "plan": basic.slug})
    subscriptions.cancel(bt.fresh(row), ends_on="2037-05-01")
    assert _states(waits)[0] == "canceled", "a cancel takes it out of a change that waits"
    assert bt.refusal(_change, account, "2037-04-15", {"subscription": row.pk, "plan": basic.slug}) == "wrong_state", \
        "it ends before another period starts"
    now = _change(account, "2037-04-20", {"subscription": row.pk, "ends": True}, when="now")
    assert (bt.fresh(row).state, bt.fresh(row).ends_on, _states(now)[0]) == ("ended", day("2037-04-20"), "done"), "today"
    assert bt.refusal(_change, account, "2037-04-21", {"subscription": row.pk, "quantity": 2}) == "wrong_state", "it has ended"
    bt.assert_books(account)


@th.django_unit_test("plan change: a waiting end is done by the run, and one package follows another at an agreed price")
def test_on_the_first(opts):
    w = _world(opts, "pc-first")
    old, new = _calendar(w, name="Old package"), _calendar(w, 5000, name="New package")
    account, row = _april(w, old)
    gone = w.subscribe(account, old, "2037-04-01")
    w.run(account, "2037-04-01")
    change = _change(account, "2037-04-11", {"subscription": row.pk, "plan": new.slug, "custom_unit_amount": 2500},
                     {"subscription": gone.pk, "ends": True}, when="next_period")
    assert [group["count"] for group in change.groups()] == [1, 1], f"{change.groups()}"
    before = len(_bills(account))
    w.run(account, "2037-05-01")
    assert _terms(row)[:3] == ("New package", 1, 2500) and bt.fresh(gone).state == "ended", "both on the 1st"
    assert _states(change) == ("done", ["started", "started"]), f"{_states(change)}"
    assert [_lines(bill) for bill in _bills(account)[before:]] == [[("New package", 2500, 0, 2500)]], "one bill, no day twice"
    bt.assert_books(account)


@th.django_unit_test("plan change: a retry does it once, two at once do one, and an old preview nothing")
def test_once(opts):
    from mojo.apps.billing.models import SubscriptionChange
    w = _world(opts, "pc-once")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
    account, row = _april(w, basic)
    asked, key = {"subscription": row.pk, "plan": pro.slug}, bt.new_key()
    made = bt.at_once(3, lambda _: _change(account, "2037-04-11", asked, key=key).pk)
    assert len(set(made)) == 1 and SubscriptionChange.objects.filter(account=account).count() == 1, f"{made}"
    other = bt.refusal(_change, account, "2037-04-11", {**asked, "quantity": 2}, key=key)
    assert other == "idempotency_conflict", f"another request with that ID: {other}"
    more = {"subscription": row.pk, "quantity": 3}
    shown = _preview(account, "2037-04-11", more)
    assert shown["bills"] == [{"date": "2037-05-01", "due_on": "2037-05-11", "tax_amount": 0, "plus_tax": False,
                               "total_amount": 3333 + 19867 + 3 * 14900}], f"{shown['bills']}"
    assert bt.refusal(_change, account, "2037-04-12", more, version=shown["version"]) == "record_changed", "a day later"
    assert _terms(row)[1] == 1, "then nothing changes"
    done = _change(account, "2037-04-11", more, version=shown["version"])
    assert done.state == "done" and _terms(row)[1] == 3, "the same day it is as shown"
    w.run(account, "2037-05-01")
    assert _bills(account)[1].total_amount == shown["bills"][0]["total_amount"], f"{_lines(_bills(account)[1])}"
    results = bt.at_once(2, lambda i: _change(account, "2037-05-02", {"subscription": row.pk, "quantity": 5 + i}).pk)
    assert all(isinstance(result, int) for result in results), f"both go through, one after the other: {results}"
    w.run(account, "2037-06-01")
    bt.assert_books(account)


@th.django_unit_test("plan change: a part that was billed, and a discount of one subscription, count in its difference")
def test_parts(opts):
    from mojo.apps.billing.services import discounts, subscriptions
    w = _world(opts, "pc-part")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
    account = w.account()
    row = w.subscribe(account, basic, "2037-04-01")
    subscriptions.cancel(row, ends_on="2037-04-21")
    w.run(account, "2037-04-01")
    subscriptions.undo_cancel(bt.fresh(row))
    _change(account, "2037-04-11", {"subscription": row.pk, "plan": pro.slug})
    w.run(account, "2037-05-01")
    assert _lines(_bills(account)[0]) == [("Basic (20 of 30 days)", 6600, 0, 6600)], f"{_lines(_bills(account)[0])}"
    assert _lines(_bills(account)[1]) == [
        ("Pro (10 of 30 days)", 4967, 0, 4967), ("Pro", 14900, 0, 14900),
        ("Change from Basic to Pro (10 of 30 days)", 1667, 0, 1667)], \
        f"the difference is for the billed days, as a part of the whole month: {_lines(_bills(account)[1])}"
    other, own = w.subscribe(account, basic, "2037-05-01"), w.subscribe(account, basic, "2037-05-01")
    discounts.add_discount(account, subscription=own.pk, name="Half", percent_bps=5000, starts_on="2037-05-01",
                           ends_on="2037-05-31", reason="x")
    w.run(account, "2037-05-01")
    change = _change(account, "2037-05-01", {"subscription": other.pk, "plan": pro.slug},
                     {"subscription": own.pk, "plan": pro.slug})
    assert [(item.net_amount, item.discount_amount) for item in change.items.all()] == [(5000, 0), (2500, 2500)], \
        "a discount of one subscription covers its own difference, and no other"
    bt.assert_books(account)


@th.django_unit_test("plan change: from a calendar month to one of its own, every day is billed once")
def test_leaves_the_first(opts):
    w = _world(opts, "pc-leave")
    basic, own = _calendar(w, name="Basic"), w.plan(14900, name="Own")
    account, row = _april(w, basic)
    _change(account, "2037-04-11", {"subscription": row.pk, "plan": own.slug}, when="next_period")
    late = w.subscribe(account, basic, "2037-04-10", today=day("2037-04-10"))
    _change(account, "2037-04-20", {"subscription": late.pk, "plan": own.slug})
    before = len(_bills(account))
    w.run(account, *[f"2037-04-{number}" for number in (20, 21, 30)])
    assert len(_bills(account)) == before, "nothing is billed before its day"
    w.run(account, "2037-05-01", "2037-05-20", "2037-06-01", "2037-06-20")
    assert len(_bills(account)) - before <= 5, f"no pile of bills: {[_lines(bill) for bill in _bills(account)]}"
    for each in (row, late):
        found = sorted((line.period_start, line.period_end) for bill in _bills(account)
                       for line in bill.lines.all() if line.subscription_id == each.pk)
        assert all(one[1] == two[0] for one, two in zip(found, found[1:])) and found[-1][1] > day("2037-06-20"), \
            f"no day twice and none left out: {found}"
    bt.assert_books(account)


@th.django_unit_test("plan change: undo takes back the rest, a cancel taken back ends a change, and its bill is not replaced")
def test_rest(opts):
    from mojo.apps.billing.services import plan_changes, replacements, subscriptions
    w = _world(opts, "pc-rest")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
    account, up = _april(w, basic)
    down = w.subscribe(account, pro, "2037-04-01")
    w.run(account, "2037-04-01")
    change = _change(account, "2037-04-11", {"subscription": up.pk, "plan": pro.slug},
                     {"subscription": down.pk, "plan": basic.slug})
    plan_changes.undo(change, key=bt.new_key())
    assert (bt.fresh(change).state, bt.fresh(change).counts()) == ("done", {"canceled": 1, "started": 1}), f"what started stays: {_states(change)}"
    assert (_terms(up)[0], _terms(down)[0]) == ("Pro", "Pro"), "and the other goes on as it was"
    ends = _change(account, "2037-04-12", {"subscription": down.pk, "ends": True}, {"subscription": up.pk, "ends": True})
    subscriptions.undo_cancel(bt.fresh(down))
    assert (bt.fresh(down).ends_on, _states(ends)) == (None, ("waiting", ["waiting", "canceled"])), \
        f"one can be taken out: {_states(ends)}"
    subscriptions.undo_cancel(bt.fresh(up))
    assert _states(ends)[0] == "canceled", "and then nothing is left of it"
    small, large = w.plan(99000, interval="year", name="Small year"), w.plan(149000, interval="year", name="Large year")
    account = w.account()
    row = w.subscribe(account, small, "2037-01-15")
    w.run(account, "2037-01-15")
    _change(account, "2037-07-01", {"subscription": row.pk, "plan": large.slug})
    w.run(account, "2037-07-01")
    assert bt.refusal(replacements.start, _bills(account)[1], None, None, bt.new_key(), None, None) == "not_supported", \
        "a bill with only a difference on it"
    bt.assert_books(account)


@th.django_unit_test("plan change: a line billed before there were plan changes keeps the plan it was for")
def test_older_lines(opts):
    from importlib import import_module
    from django.apps import apps
    from mojo.apps.billing.models import InvoiceLine
    w = _world(opts, "chg-old")
    account, row = _april(w, _calendar(w, 1200, name="Pro"), reference="Desk 1")
    line = InvoiceLine.objects.get(invoice__account=account)
    InvoiceLine.objects.filter(pk=line.pk).update(plan=None, title="")
    import_module("mojo.apps.billing.migrations.0013_plan_changes").fill_plans(apps, None)
    line = bt.fresh(line)
    assert (line.plan_id, line.title, line.description) == (row.plan_id, "Pro", "Pro: Desk 1"), \
        f"it says what it was for: {(line.plan_id, line.title, line.description)}"
