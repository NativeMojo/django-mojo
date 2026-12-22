"""Standing discounts and charges that wait for the next invoice."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt


@th.django_unit_test("discount: applies between its dates, in the issuer's time zone")
def test_dates(opts):
    from mojo.apps.billing.services import discounts, invoices
    from mojo.helpers import dates
    w = bt.World(opts, "disc-dates")
    issuer = w.new_issuer(timezone="Pacific/Kiritimati")
    account = w.account(issuer=issuer)
    today = dates.get_local_time(issuer.timezone).date()
    day = datetime.timedelta(days=1)
    for name, start, end in (("past", None, today - day), ("last day", None, today), ("future", today + day, None),
                             ("first day", today, None), ("always", None, None)):
        discounts.add_discount(account, starts_on=start and start.isoformat(), ends_on=end and end.isoformat(),
                               name=name, percent_bps=100, reason="x")
    bill = invoices.create_invoice(account, bt.lines(10000))
    assert [row["name"] for row in bill.discounts] == ["last day", "first day", "always"], \
        f"both end days count: {bill.discounts}"
    assert bill.discount_amount == 300, f"three of 1%: {bill.discount_amount}"
    for bad in ({"starts_on": "2026-02-02", "ends_on": "2026-02-01"}, {"starts_on": "soon"},
                {"next_invoice_only": "yes"}, {"name": ""}, {"reason": None}, {"percent_bps": None}):
        got = bt.refusal(discounts.add_discount, account, **{"name": "x", "percent_bps": 1, "reason": "x", **bad})
        assert got == "invalid_field", f"{bad} must be refused, got {got}"


@th.django_unit_test("discount: ending it now or on a day leaves drafts alone")
def test_end(opts):
    from mojo.apps.billing.services import discounts, invoices
    w = bt.World(opts, "disc-end")
    account = w.account()
    first, second = (discounts.add_discount(account, name=name, percent_bps=1000, reason="x") for name in "ab")
    draft = invoices.create_invoice(account, bt.lines(1000))
    discounts.end_discount(first, "Over")
    discounts.end_discount(second, "Later", ends_on="2020-01-01")
    assert bt.fresh(draft).discount_amount == 200, "the draft keeps its copies"
    assert invoices.create_invoice(account, bt.lines(1000)).discount_amount == 0, "a new one has neither"
    assert bt.refusal(discounts.end_discount, first, "Again") == "wrong_state", "it has ended already"
    assert bt.fresh(second).is_active and bt.fresh(second).revision == 2, "an end date is a change like any other"
    dated = discounts.add_discount(account, name="c", percent_bps=1000, starts_on="2099-02-01",
                                   ends_on="2099-03-01", reason="x")
    for row, day, why in ((second, "2099-01-01", "one that is over cannot be revived"),
                          (dated, "2099-03-02", "it cannot be made longer"),
                          (dated, "2099-01-31", "it cannot end before it starts")):
        assert bt.refusal(discounts.end_discount, row, "x", ends_on=day) == "invalid_field", why
    assert discounts.end_discount(dated, "x", ends_on="2099-02-15").ends_on.day == 15, "sooner is fine"


@th.django_unit_test("next invoice: waiting charges and one-time discounts go on once, and come back")
def test_next_invoice(opts):
    from mojo.apps.billing.models import Discount, PendingItem
    from mojo.apps.billing.services import discounts, drafts, invoices, pending
    w = bt.World(opts, "disc-next")
    account = w.account()
    charge = pending.add_pending(account, "Overage", 333, quantity="1.5", reason="Used more",
                                 tax_category="usage", detail={"month": "2026-11"})
    once = discounts.add_discount(account, name="Sorry", percent_bps=5000, covers=["charge"],
                                  next_invoice_only=True, reason="Outage")
    plain = invoices.create_invoice(account, bt.lines(100))
    assert plain.total_amount == 100, "an unrelated order must not pick them up"
    assert bt.refusal(invoices.create_invoice, account) == "invalid_field", "an invoice needs a line"
    assert bt.refusal(invoices.create_invoice, account, include_pending="yes") == "invalid_field", "true or false"
    bill = invoices.create_invoice(account, include_pending=True)
    line = bill.lines.get()
    assert (line.kind, line.list_amount, line.discount_amount, line.tax_category, line.detail) == \
        ("charge", 500, 250, "usage", {"month": "2026-11"}), f"the charge became a line: {line.__dict__}"
    assert (bt.fresh(charge).line_id, bt.fresh(once).used_on_id) == (line.pk, bill.pk), "both are used"
    assert bt.refusal(invoices.create_invoice, account, include_pending=True) == "invalid_field", \
        "nothing is left for a second invoice"
    assert bt.refusal(pending.remove_pending, charge, "x") == "wrong_state", "a billed charge stays"
    drafts.remove_line(bill, line.pk)
    drafts.remove_discount(bill, 1)
    assert (bt.fresh(charge).line_id, bt.fresh(once).used_on_id) == (None, None), "taken off, both wait again"
    bill = invoices.issue(invoices.create_invoice(account, include_pending=True))
    assert bill.total_amount == 250, "and go on the next one"
    invoices.void(bill, "Wrong")
    assert (bt.fresh(charge).line_id, bt.fresh(once).used_on_id) == (None, None), "voiding frees them too"
    pending.remove_pending(charge, "Forgiven")
    assert bt.refusal(pending.remove_pending, charge, "Again") == "wrong_state", "removed once"
    assert not bt.fresh(charge).is_active, "a removed charge is kept, not deleted"
    assert bt.refusal(invoices.create_invoice, account, include_pending=True) == "invalid_field", \
        "a removed charge is never billed"
    assert PendingItem.objects.filter(account=account).count() == Discount.objects.filter(
        account=account).count() == 1, "one of each in the end"
    bt.assert_books(account)


@th.django_unit_test("next invoice: a one-time discount that takes nothing off is not used up")
def test_unused(opts):
    from mojo.apps.billing.services import discounts, invoices, pending
    w = bt.World(opts, "disc-unused")
    account = w.account()
    pending.add_pending(account, "Overage", 1000, reason="Used more")
    once = discounts.add_discount(account, name="Once", percent_bps=2000, next_invoice_only=True, reason="x")
    kept = discounts.add_discount(account, name="Kept", percent_bps=500, reason="x")
    bill = invoices.create_invoice(account, include_pending=True)
    assert bt.fresh(once).used_on_id == bill.pk, "the draft may still get a line it covers"
    bill = invoices.issue(bill)
    assert (bill.total_amount, [row["discount"] for row in bill.discounts]) == (1000, [kept.pk]), \
        f"it covers no charge: {bill.total_amount} {bill.discounts}"
    assert bt.fresh(once).used_on_id is None, "so it waits for the next invoice"
    bill = invoices.issue(invoices.create_invoice(account, bt.lines(10000), include_pending=True))
    assert bill.discount_amount == 2500 and bt.fresh(once).used_on_id == bill.pk, \
        f"which it does take something off: {bill.discount_amount}"
    bt.assert_books(account)


@th.django_unit_test("next invoice: two invoices at once bill a charge once")
def test_one_charge_two_invoices(opts):
    from mojo.apps.billing.models import InvoiceLine
    from mojo.apps.billing.services import invoices, pending
    w = bt.World(opts, "disc-race")
    account = w.account()
    pending.add_pending(account, "Overage", 500, reason="Used more")
    got = bt.at_once(2, lambda i: invoices.create_invoice(account, bt.lines(100), include_pending=True))
    assert sorted(row.total_amount for row in got) == [100, 600], f"only one may bill it: {got}"
    assert InvoiceLine.objects.filter(invoice__account=account, kind="charge").count() == 1, "one charge line"


@th.django_unit_test("retry: the same request ID returns the first record")
def test_retry(opts):
    from mojo.apps.billing.services import discounts, pending
    w = bt.World(opts, "disc-retry")
    account = w.account()
    for call, values, change in (
            (discounts.add_discount, {"name": "x", "percent_bps": 5, "reason": "x"}, {"percent_bps": 6}),
            (pending.add_pending, {"description": "x", "unit_amount": 5, "reason": "x"}, {"unit_amount": 6})):
        key = bt.new_key()
        first, again = call(account, key=key, **values), call(account, key=key, **values)
        assert first.pk == again.pk, f"{call.__name__} must not make a second record"
        assert bt.refusal(call, account, key=key, **{**values, **change}) == "idempotency_conflict", \
            f"{call.__name__} with other input must be refused"
