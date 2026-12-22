"""Changing and pricing a draft. What staff see is what is issued."""
from testit import helpers as th
from tests.test_billing import _helpers as bt

AMOUNTS = ("subtotal_amount", "discount_amount", "shipping_amount", "total_amount")


def _amounts(row):
    row = bt.fresh(row)
    return tuple(getattr(row, name) for name in AMOUNTS)


@th.django_unit_test("draft: lines, discounts and shipping can be added and taken off")
def test_edit_draft(opts):
    from mojo.apps.billing.services import drafts
    w = bt.World(opts, "draft")
    w.option(amount=500)
    account = w.account(billing_address={"country": "US", "region": "CA"})
    bill = w.draft(account, 10000)
    line = drafts.add_line(bill, "Rush job", kind=None, description="Rush", quantity="1.5", unit_amount=1001)
    assert _amounts(bill) == (11502, 0, 0, 11502), f"1.5 x 1001 rounds up to 1502: {_amounts(bill)}"
    assert line.lines.get(position=2).kind == "charge", "an added line is a charge, also when the kind is null"
    drafts.set_shipping(bill, "ground")
    drafts.add_discount(bill, "Sorry", name="Ten", percent_bps=1000)
    assert _amounts(bill) == (11502, 1000, 500, 11002), \
        f"a discount leaves charges and shipping alone unless it covers them: {_amounts(bill)}"
    drafts.add_discount(bill, "Sorry", name="Charge", fixed_amount=2, covers=["charge"])
    drafts.add_discount(bill, "Sorry", name="Freight", percent_bps=5000, covers=["shipping"])
    assert _amounts(bill) == (11502, 1002, 250, 10750), \
        f"shipping_amount is after its discount, discount_amount is for the rest: {_amounts(bill)}"
    drafts.add_line(bill, "Forgot it", kind="item", description="Late", quantity=1, unit_amount=1000)
    rows = list(bill.lines.all())
    assert [row.kind for row in rows] == ["item", "charge", "item", "shipping"], \
        f"shipping stays last: {[row.kind for row in rows]}"
    assert [share["name"] for share in rows[0].discounts] == ["Ten"], "a line names what discounted it"
    bt.assert_books(account)
    drafts.remove_line(bill, rows[1].pk)
    assert _amounts(bill) == (11000, 1100, 250, 10150), f"the charge and its discount are gone: {_amounts(bill)}"
    drafts.remove_discount(bill, 1)
    drafts.set_shipping(bill, None)
    assert _amounts(bill) == (11000, 0, 0, 11000), f"back to the lines alone: {_amounts(bill)}"
    drafts.set_shipping(bill, "ground")
    assert _amounts(bill)[2] == 250, "a shipping discount on the draft waits for shipping to come back"
    bt.assert_books(account)


@th.django_unit_test("draft: only a draft changes, and only as asked")
def test_refused(opts):
    from mojo.apps.billing.services import drafts, invoices
    w = bt.World(opts, "draft-no")
    account = w.account()
    w.option()
    bill = w.draft(account)
    other = w.draft(account).lines.get()
    price = {"description": "x", "quantity": 1, "unit_amount": 5}
    for why, call, args, values, code in (
            ("a line without a reason", drafts.add_line, (None,), price, "invalid_field"),
            ("a shipping line", drafts.add_line, ("x",), {**price, "kind": "shipping"}, "invalid_field"),
            ("an unknown kind", drafts.add_line, ("x",), {**price, "kind": "gift"}, "invalid_field"),
            ("a negative price", drafts.add_line, ("x",), {**price, "unit_amount": -5}, "invalid_field"),
            ("a line of another draft", drafts.remove_line, (other.pk,), {}, "not_found"),
            ("a discount without a reason", drafts.add_discount, (None,), {"name": "x", "fixed_amount": 5},
             "invalid_field"),
            ("two kinds of discount", drafts.add_discount, ("x",),
             {"name": "x", "fixed_amount": 5, "percent_bps": 5}, "invalid_field"),
            ("more than 100%", drafts.add_discount, ("x",), {"name": "x", "percent_bps": 10001}, "invalid_field"),
            ("a discount on shipping and items", drafts.add_discount, ("x",),
             {"name": "x", "percent_bps": 5, "covers": ["item", "shipping"]}, "invalid_field"),
            ("covers that is text", drafts.add_discount, ("x",),
             {"name": "x", "percent_bps": 5, "covers": "item"}, "invalid_field"),
            ("a discount it does not have", drafts.remove_discount, (7,), {}, "not_found"),
            ("an unknown shipping option", drafts.set_shipping, ("pigeon",), {}, "not_found")):
        got = bt.refusal(call, bill, *args, **values)
        assert got == code, f"{why}: expected {code}, got {got}"
    assert bt.fresh(bill).revision == 1, "a refused change must not touch the draft"
    empty = drafts.remove_line(drafts.set_shipping(bill, "ground"), bill.lines.get(kind="item").pk)
    assert bt.refusal(invoices.issue, empty) == "wrong_state", "a draft with only shipping cannot be issued"
    issued = w.issued(account)
    for call, args in ((drafts.add_line, ("x",)), (drafts.remove_line, (1,)), (drafts.set_shipping, ("ground",)),
                       (drafts.add_discount, ("x",)), (drafts.remove_discount, (1,))):
        values = price if call is drafts.add_line else {}
        assert bt.refusal(call, issued, *args, **values) == "wrong_state", \
            f"{call.__name__} must not change an issued invoice"


@th.django_unit_test("draft: issuing never prices it again")
def test_issue_keeps_price(opts):
    from mojo.apps.billing.models import ShippingOption
    from mojo.apps.billing.services import discounts, drafts, invoices
    w = bt.World(opts, "draft-keep")
    w.option()
    account = w.account()
    kept = discounts.add_discount(account, name="Ten", percent_bps=1000, reason="Deal")
    bill = invoices.create_invoice(account, bt.lines(10000), shipping={"option": "ground"})
    seen = _amounts(bill)
    assert seen == (10000, 1000, 750, 9750), f"priced with the standing discount: {seen}"
    discounts.end_discount(kept, "Over")
    ShippingOption.objects.filter(issuer=w.issuer).update(amount=99999, is_active=False)
    drafts.add_line(bill, "x", kind="item", description="More", quantity=1, unit_amount=1000)
    seen = _amounts(bill)
    assert seen == (11000, 1100, 750, 10650), f"another edit keeps the draft's own discount and shipping: {seen}"
    invoices.issue(bill)
    assert _amounts(bill) == seen, "what was seen is what is issued"
    assert bt.fresh(bill).balance_amount == 10650, "and what is owed"
    assert _amounts(invoices.create_invoice(account, bt.lines(10000)))[1] == 0, "a new draft has no discount"
    bt.assert_books(account)


@th.django_unit_test("preview: the price of an invoice that is not saved")
def test_preview(opts):
    from mojo.apps.billing.models import BillingEvent, Invoice
    from mojo.apps.billing.services import discounts, pending
    w = bt.World(opts, "draft-preview")
    w.option()
    account = w.account(w.group())
    discounts.add_discount(account, name="Ten", percent_bps=1000, reason="Deal")
    pending.add_pending(account, "Overage", 300, reason="Used more")
    body = {"account": account.pk, "lines": bt.lines(10000), "shipping": {"option": "ground"},
            "include_pending": True,
            "discounts": [{"name": "Once", "fixed_amount": 100, "reason": "Sorry"}]}
    boss, before = w.signed_in(w.member(account.group, "manage_billing")), BillingEvent.objects.filter(
        account=account).count()
    got = boss.post("preview", {**body, "group": account.group_id})
    assert got.status_code == 200, f"preview: {got.status_code} {got.json}"
    data = got.json["data"]
    assert [data[name] for name in AMOUNTS] == [10300, 1100, 750, 9950], f"the amounts: {data}"
    assert [line["kind"] for line in data["lines"]] == ["item", "charge", "shipping"], f"the lines: {data}"
    assert not Invoice.objects.filter(account=account).exists() and before == BillingEvent.objects.filter(
        account=account).count(), "a preview saves nothing"
    made = boss.post("invoice", {**body, "group": account.group_id, "idempotency_key": bt.new_key()})
    assert made.status_code == 200, f"the same body creates it: {made.json}"
    assert [made.json["data"][name] for name in AMOUNTS] == [data[name] for name in AMOUNTS], "for the same price"
    outsider = w.signed_in(w.member(w.group(), "manage_billing"))
    reader = w.signed_in(w.member(account.group, "view_billing"))
    for who, caller in (("another group", outsider), ("a reader", reader)):
        assert caller.post("preview", body).status_code in (403, 404), f"{who} must not get a price"
    assert bt.answer(boss.post("preview", {**body, "line": []})) == (400, "invalid_field"), "a misspelled field"
