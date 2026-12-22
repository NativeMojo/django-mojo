"""Shipping options: how each rule prices, where it serves, and the copy a draft keeps."""
from testit import helpers as th
from tests.test_billing import _helpers as bt

HOME = {"line1": "1 Main St", "region": "CA", "country": "us"}


@th.django_unit_test("shipping: every price rule")
def test_rules(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "ship-rule")
    account = w.account(shipping_address=HOME)
    w.option("flat", amount=750, unit_amount=9)
    w.option("each", rule="quantity", amount=500, unit_amount=100)
    w.option("heavy", rule="weight", amount=500, unit_amount=101)
    w.option("quote", rule="quoted", amount=1, unit_amount=1)
    w.option("free", amount=750, free_over_amount=10000)
    lines = [*bt.lines(4000, quantity=2), *bt.lines(2000), *bt.lines(50, kind="charge", quantity=9)]

    def cost(choice, rows=lines):
        bill = invoices.create_invoice(account, rows, shipping=choice)
        assert bill.lines.last().kind == "shipping", "shipping is a line of its own"
        return bill.shipping_amount
    for choice, expected, why in (
            ({"option": "flat"}, 750, "flat"),
            ({"option": "each"}, 800, "3 items, charges do not count"),
            ({"option": "heavy", "weight": "1.5"}, 652, "1.5 x 101 rounds up"),
            ({"option": "quote", "amount": 4200}, 4200, "the quoted amount only"),
            ({"option": "free"}, 0, "items are 10,000")):
        got = cost(choice)
        assert got == expected, f"{why}: expected {expected}, got {got}"
    assert cost({"option": "free"}, bt.lines(9999)) == 750, "one cent short of free"
    for choice, code in (({"option": "heavy"}, "invalid_field"), ({"option": "flat", "weight": 1}, "invalid_field"),
                         ({"option": "quote"}, "invalid_field"), ({"option": "flat", "amount": 5}, "invalid_field"),
                         ({"option": "heavy", "weight": 0}, "invalid_field"),
                         ({"option": "heavy", "weight": "NaN"}, "invalid_field"),
                         ({"option": "heavy", "weight": 1.23456}, "invalid_field"),
                         ({}, "invalid_field"), ({"slug": "flat"}, "invalid_field"), ("flat", "invalid_field"),
                         ({"option": "nope"}, "not_found")):
        got = bt.refusal(invoices.create_invoice, account, bt.lines(5), shipping=choice)
        assert got == code, f"{choice}: expected {code}, got {got}"


@th.django_unit_test("shipping: regions, currency and issuer decide what an address can use")
def test_where(opts):
    from mojo.apps.billing.services import drafts, invoices
    w = bt.World(opts, "ship-where")
    account = w.account(shipping_address=HOME, billing_address={"country": "GB"})
    w.option("us", regions=["US"])
    w.option("ca", regions=["US-CA"])
    w.option("ny", regions=["US-NY", "GB"])
    w.option("euro", currency="EUR")
    w.option("off", is_active=False)

    def use(option, **values):
        return bt.refusal(invoices.create_invoice, account, bt.lines(5), shipping={"option": option}, **values)
    for option, expected in (("us", None), ("ca", None), ("ny", "invalid_field"), ("euro", "invalid_field"),
                             ("off", "not_found")):
        assert use(option) == expected, f"{option} from {HOME}: {use(option)}"
    assert use("ny", ship_to={"country": "GB"}) is None, "an address on the invoice comes first"
    assert use("us", ship_to={"country": "GB"}) == "invalid_field", "and is checked"
    assert use("us", ship_to={"zip": "1"}) == "invalid_field", "an address has known fields only"
    other = w.account(issuer=w.new_issuer())
    assert bt.refusal(invoices.create_invoice, other, bt.lines(5), shipping={"option": "us"}) == "not_found", \
        "another company's option is unknown"
    bill = invoices.create_invoice(account, bt.lines(5), shipping={"option": "us"})
    assert bill.ship_to == HOME, "the draft keeps the address it was priced for"
    drafts.set_shipping(bill, "ny", ship_to={"country": "GB"})
    assert bt.fresh(bill).ship_to == {"country": "GB"} and bt.fresh(bill).shipping["option"] == "ny", \
        "both change together"
    assert bt.refusal(drafts.set_shipping, bill, "us") == "invalid_field", "the draft's own address is used next"
    billed = w.account(billing_address={"country": "GB"})
    bill = invoices.create_invoice(billed, bt.lines(5), shipping={"option": "ny"})
    assert bill.ship_to == {"country": "GB"}, "without a shipping address it goes to the billing address"


@th.django_unit_test("shipping: staff set the options, and a draft keeps its copy")
def test_records(opts):
    from mojo.apps.billing.models import BillingEvent, ShippingOption
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "ship-rest")
    boss, body = w.staff("manage_billing"), {"issuer": w.issuer.slug, "slug": "air", "name": "Air",
                                             "speed": "expedited", "amount": 2500, "regions": ["US"]}
    made = boss.post("shipping_option", body)
    assert made.status_code == 200 and made.json["data"]["currency"] == "USD", f"created: {made.json}"
    path, row = f"shipping_option/{made.json['data']['id']}", ShippingOption.objects.get(pk=made.json["data"]["id"])
    assert BillingEvent.objects.get(issuer=w.issuer, kind="shipping_option.created").data["shipping_option"] == \
        row.pk, "the event names the option"
    assert bt.answer(boss.post("shipping_option", body)) == (409, "already_exists"), "a slug is used once"
    for bad in ({"slug": "Not A Slug"}, {"regions": "US"}, {"regions": ["usa"]}, {"amount": -1}, {"rule": "magic"},
                {"currency": "usd"}, {"min_days": 5, "max_days": 2}, {"issuer": "nobody"}):
        got = bt.answer(boss.post("shipping_option", {**body, "slug": "new", **bad}))
        assert got == (400, "invalid_field"), f"{bad}: {got}"
    bill = invoices.create_invoice(w.account(shipping_address=HOME), bt.lines(5), shipping={"option": "air"})
    edit = {"amount": 9, "expected_revision": 1}
    assert boss.post(path, edit).json["data"]["amount"] == 9, "an edit works"
    assert bt.answer(boss.post(path, {**edit, "amount": 8})) == (409, "record_changed"), \
        "an old revision is refused"
    assert bt.fresh(bill).shipping_amount == 2500, "the draft keeps the price it was given"
    forgot = {"set_shipping": bt.action(bill, ship_to={"country": "CA"})}
    assert bt.answer(boss.post(f"invoice/{bill.pk}", forgot)) == (400, "invalid_field"), \
        "without an option it would take the shipping off by accident"
    reader = w.staff("view_billing")
    assert reader.get(path).status_code == 200 and reader.post(path, edit).status_code == 403, "readers only read"
    member = w.signed_in(w.member(w.group(), *bt.STAFF))
    assert member.get(path).status_code == 403, "a group member does not read a company's options"
