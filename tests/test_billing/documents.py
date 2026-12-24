"""The printed invoice and receipt: what is on them, and that an old one never changes."""
import datetime
from pathlib import Path

from testit import helpers as th
from tests.test_billing import _helpers as bt

LOOK = {"logo_url": "https://cdn.example.com/logo.png", "brand_color": "#0f766e",
        "footer": "Acme Ltd, registered in Wales\nCompany 01234567"}
HOME = {"line1": "1 High Street", "city": "Cardiff", "postal_code": "CF10 1AA", "country": "GB"}
# Two rates in one place. In the other the customer accounts for the tax.
TAX = {
    "tax_ids": [{"name": "VAT number", "value": "XB 999 9999 73"}],
    "tax_rates": [{"region": "XA-NO", "name": "Sales tax", "percent": "8.25"},
                  {"region": "XA-NO", "category": "food", "name": "Sales tax", "percent": "2"},
                  {"region": "XB", "name": "VAT", "percent": "20", "reverse_charge": True}],
    "tax_exchange_rates": [{"country": "XA", "from": "USD", "to": "GBP", "rate": "0.8"}]}


def _world(opts, name, **issuer):
    return bt.World(opts, name, **{"legal_name": "Acme & Sons Ltd", "email": "billing@acme.example.com",
                                   "address": HOME, "payment_instructions": "Bank: 12-34-56\nAccount: 12345678",
                                   **LOOK, **issuer})


def _full(w):
    """An invoice with one of everything, on fixed days far ahead."""
    from mojo.apps.billing.models import CreditNote, Invoice
    from mojo.apps.billing.services import credits, invoices
    account = w.account(name="Customer <Co>", billing_address={
        "line1": "5 Main St", "line2": "Floor 2", "city": "Austin", "region": "TX", "postal_code": "78701",
        "country": "US"}, po_number="PO-5", mode="test")
    w.option(name="Courier", free_over_amount=50000, accounting_code="4900-BOOKS")
    draft = invoices.create_invoice(
        account, bt.lines(120000, description="Site survey", quantity="1.5", accounting_code="4000-BOOKS"),
        discounts=[{"name": "Partner", "percent_bps": 1000, "reason": "x"}], shipping={"option": "ground"},
        reference="ORDER-7", customer_note="Thank you.\nSee you soon <3")
    bill = invoices.issue(draft)
    Invoice.objects.filter(pk=bill.pk).update(issued_on="2037-01-01", due_on="2037-01-31")
    credits.credit(bill, "x", [{"line": bill.lines.first().pk, "amount": 10000}], customer_note="One hour less")
    CreditNote.objects.filter(invoice=bill).update(issued_on="2037-01-05")
    w.pay(account, 2000, bill, method_kind="goodwill", reason="x", received_on="2037-01-06")
    w.pay(account, 50000, bill, method_kind="bank", received_on="2037-01-07")
    return bt.fresh(bill)


def _taxed(w):
    """Goods and food for one place, and a service for a business in another, whose number
    staff confirmed. On fixed days far ahead."""
    from mojo.apps.billing.models import CreditNote, Invoice
    from mojo.apps.billing.services import credits, invoices, taxes
    account = w.account(name="Customer & Co", mode="test", tax_number="XB123456789", billing_address={
        "line1": "5 Station Road", "city": "Newtown", "postal_code": "N1 1AA", "country": "XB"}, shipping_address={
            "line1": "Unit 3", "city": "Northville", "region": "NO", "postal_code": "10001", "country": "XA"})
    taxes.confirm_number(account, "Looked it up")
    w.option(name="Courier", amount=1500)
    bill = invoices.issue(invoices.create_invoice(bt.fresh(account), [
        {"description": "Kiosk", "quantity": 2, "unit_amount": 50000},
        {"description": "Coffee, 10 kg", "quantity": 1, "unit_amount": 8000, "tax_category": "food"},
        {"description": "Remote setup", "kind": "charge", "quantity": 1, "unit_amount": 20000}],
        discounts=[{"name": "Partner", "percent_bps": 1000, "covers": ["item"], "reason": "x"}],
        shipping={"option": "ground"}, supplied_on="2036-12-30"))
    Invoice.objects.filter(pk=bill.pk).update(issued_on="2037-01-01", due_on="2037-01-31")
    credits.credit(bill, "x", [{"line": bill.lines.first().pk, "amount": 10000}], customer_note="One was scratched")
    CreditNote.objects.filter(invoice=bill).update(issued_on="2037-01-05")
    w.pay(account, 50000, bill, method_kind="bank", received_on="2037-01-07")
    return bt.fresh(bill)


def _many(w):
    """Four subscriptions on one bill: two alike, one more with a part month, and one alone."""
    from mojo.apps.billing.models import CreditNote, Invoice, Payment
    from mojo.apps.billing.services import credits, discounts, invoices, subscriptions
    account = w.account(name="Customer & Co", mode="test", billing_address={
        "line1": "Unit 3", "city": "Northville", "region": "NO", "postal_code": "10001", "country": "XA"})
    pro, basic = (w.plan(price, name=name, calendar_month=True) for price, name in ((1200, "Pro"), (610, "Basic & more")))
    discounts.add_discount(account, name="Partner", percent_bps=1000, reason="x")
    rows = [w.subscribe(account, plan, start, reference=name) for name, plan, start in (
        ("Harbor 1", pro, "2037-02-01"), ("Harbor 2", pro, "2037-02-01"), ("Harbor 3", pro, "2037-01-20"),
        ("Zoo <1>", basic, "2037-02-01"))]
    bill = invoices.issue(subscriptions.bill(account, rows, datetime.date(2037, 2, 1)))
    Invoice.objects.filter(pk=bill.pk).update(issued_on="2037-02-01", due_on="2037-02-15", supplied_on="2037-02-01")
    credits.credit(bill, "x", [{"line": bill.lines.first().pk, "amount": 100}], customer_note="Closed for a day")
    CreditNote.objects.filter(invoice=bill).update(issued_on="2037-02-05")
    paid = w.pay(account, 1000, bill, method_kind="bank", received_on="2037-02-07")
    Payment.objects.filter(pk=paid.pk).update(method_kind="card", paid_with="card", brand="visa", last4="4242")
    return bt.fresh(bill)


def _check_page(version, bill):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import documents
    Invoice.objects.filter(pk=bill.pk).update(template_version=version)
    pages = documents.render(bt.fresh(bill))
    expected = Path(__file__).with_name(f"invoice_v{version}.expected.html")
    assert "\n".join((pages["invoice"], pages["receipt"])) == expected.read_text(), \
        f"invoice_v{version}.html changed, so old invoices would print differently. Add a new version instead."


@th.django_unit_test("printed invoice: version 1 is exactly the stored page")
def test_version_one(opts):
    _check_page(1, _full(_world(opts, "doc-one")))


@th.django_unit_test("printed invoice: version 2 is exactly the stored page, with two rates and a reverse charge")
def test_version_two(opts):
    _check_page(2, _taxed(_world(opts, "doc-two", tax="fixed", **TAX)))


@th.django_unit_test("printed invoice: version 3 is exactly the stored page, with many subscriptions as one row")
def test_version_three(opts):
    _check_page(3, _many(_world(opts, "doc-three", tax="fixed", **TAX)))


@th.django_unit_test("printed invoice: the tax of each line, of each rate, and in another currency")
def test_tax(opts):
    from mojo.apps.billing.services import documents
    bill = _taxed(_world(opts, "doc-tax", tax="fixed", **TAX))
    got = documents.values(bill)
    # 90000 and 1500 at 8.25% are 7549, 7200 at 2% is 144
    assert [(line["tax_percent"], line["tax_amount"]) for line in got["lines"]] == [
        ("8.25", 7425), ("2", 144), ("", 0)], f"a line without tax has no rate: {got['lines']}"
    assert got["taxes"] == [{"name": "Sales tax", "percent": "8.25", "taxable_amount": 91500, "amount": 7549},
                            {"name": "Sales tax", "percent": "2", "taxable_amount": 7200, "amount": 144}], \
        f"shipping is in its rate: {got['taxes']}"
    assert got["total_amount"] == sum(got[f"{name}_amount"] for name in ("subtotal", "shipping", "tax")) \
        - got["discount_amount"] == 126393, f"the page adds up: {got}"
    assert (got["tax_date"].isoformat(), got["tax_notes"], got["bill_to"]["tax_number"], got["business"]["tax_ids"]) \
        == ("2036-12-30", ["Reverse charge: the customer accounts for the tax."], "XB123456789", TAX["tax_ids"]), \
        f"what a VAT invoice needs: {got}"
    assert got["tax_converted"] == [{"country": "XA", "currency": "GBP", "rate": "0.8", "amount": 6154}], \
        f"76.93 at 0.8 is 61.54: {got['tax_converted']}"
    assert (got["credit_notes"][0]["tax_amount"], got["credit_notes"][0]["total_amount"]) == (825, 10825), "8.25%"


@th.django_unit_test("printed invoice: without tax there is not a word about it")
def test_no_tax(opts):
    from mojo.apps.billing.services import documents, invoices
    w = _world(opts, "doc-none")
    page = documents.render(bt.fresh(w.issued(w.account())))["invoice"].partition("</style>")[2]
    assert "tax" not in page.lower(), f"this business adds none: {page}"
    w = _world(opts, "doc-none", tax="fixed", tax_rates=[
        {"region": "XB", "name": "VAT", "percent": "0", "zero_reason": "zero_rated"}])
    zero, exempt = (documents.render(bt.fresh(invoices.issue(w.draft(w.account(billing_address={"country": country}))))
                                     )["invoice"].partition("</style>")[2] for country in ("XB", "XC"))
    assert "VAT 0%" in zero and "Tax 0%: $0.00" in zero, f"a rate of 0 is shown: {zero}"
    assert "tax" not in exempt.lower(), f"a place where the business is not registered is not: {exempt}"


@th.django_unit_test("printed invoice: an old one keeps its look and its version")
def test_old_look(opts):
    from django.template import TemplateDoesNotExist
    from mojo.apps.billing.models import BillingAccount, IssuerProfile, Invoice
    from mojo.apps.billing.services import documents
    w = _world(opts, "doc-old")
    bill = w.issued(w.account())
    before = documents.render(bt.fresh(bill))["invoice"]
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(
        legal_name="New", address={}, email="new@example.com", logo_url="https://new.example.com/n.png",
        brand_color="#ffffff", footer="New", payment_instructions="New")
    BillingAccount.objects.filter(pk=bill.account_id).update(name="New", billing_address={})
    assert documents.render(bt.fresh(bill))["invoice"] == before, "an issued invoice changed"
    assert "#0f766e" in before and "registered in Wales<br>Company 01234567" in before, "with its colour and footer"
    w.issuer.refresh_from_db()
    new = documents.render(bt.fresh(w.issued(w.account(w.group()))))["invoice"]
    assert "https://new.example.com/n.png" in new and "#ffffff" in new, "a new one has the new look"
    assert bill.template_version == documents.VERSION, "it keeps the version it was issued with"
    Invoice.objects.filter(pk=bill.pk).update(template_version=99)
    try:
        documents.render(bt.fresh(bill))
        raise AssertionError("the invoice's own version was not used")
    except TemplateDoesNotExist as err:
        assert str(err) == "billing/invoice_v99.html", f"its version picks the page: {err}"
    plain = bt.fresh(w.issued(w.account(w.group())))        # issued before a look was kept
    for name in LOOK:
        plain.issued_by_profile.pop(name)
    page = documents.render(plain)["invoice"]
    assert "<img" not in page and "<footer>" not in page, "one from before prints plain"


@th.django_unit_test("printed invoice: a template sees these values and no others")
def test_values(opts):
    from mojo.apps.billing.services import documents
    bill = _full(_world(opts, "doc-values"))
    got = documents.values(bill)
    assert set(got) == {
        "number", "status", "is_test", "currency", "issued_on", "due_on", "po_number", "reference",
        "customer_note", "payment_instructions", "business", "bill_to", "ship_to", "shipping_name", "lines",
        "subscriptions", "on_its_way",
        "tax_date", "tax_amount", "taxes", "tax_notes", "tax_converted",
        "subtotal_amount", "discount_amount", "shipping_list_amount", "shipping_amount", "total_amount",
        "credited_amount", "goodwill_amount", "paid_amount", "closed_amount", "balance_amount", "payments",
        "credit_notes"}, f"{sorted(got)}"
    inside = {name: set(got[name][0] if isinstance(got[name], list) else got[name])
              for name in ("business", "bill_to", "lines", "payments", "credit_notes")}
    assert inside == {
        "business": {"name", "address", "email", "footer", "logo_url", "brand_color", "text_color", "tax_ids"},
        "bill_to": {"name", "address", "tax_number"},
        "lines": {"description", "period", "quantity", "unit_amount", "list_amount", "discount_amount", "net_amount",
                  "tax_amount", "tax_percent"},
        "payments": {"received_on", "method", "name", "amount"},
        "credit_notes": {"number", "issued_on", "tax_amount", "total_amount", "customer_note"}}, f"{inside}"
    for private in ("ap@example.com", bill.uuid, bill.account.uuid, "-BOOKS"):
        assert private not in str(got), f"a printed page would have {private}"
    assert got["bill_to"]["address"] == ["5 Main St", "Floor 2", "Austin, TX 78701", "US"], f"{got['bill_to']}"


@th.django_unit_test("printed invoice: text people typed is never markup")
def test_escaped(opts):
    from mojo.apps.billing.services import documents, invoices, taxes
    bad = "<script>alert(1)</script>"
    w = _world(opts, "doc-escape", legal_name=bad, address={"line1": bad}, footer=bad, payment_instructions=bad,
               tax="fixed", tax_ids=[{"name": bad, "value": bad}], reverse_charge_note=bad, tax_rates=[
                   {"region": "XB", "name": bad, "percent": "20"},
                   {"region": "XB", "category": "x", "name": bad, "percent": "20", "reverse_charge": True}])
    account = w.account(name=bad, billing_address={"city": bad, "country": "XB"}, tax_number=bad)
    taxes.confirm_number(account, "x")
    draft = invoices.create_invoice(
        bt.fresh(account), [*bt.lines(100, description=bad), *bt.lines(100, description=bad, tax_category="x")],
        reference=bad, po_number=bad, customer_note=bad)
    page = documents.render(bt.fresh(invoices.issue(draft)))["invoice"]
    assert "<script" not in page and page.count("&lt;script&gt;") == 16, \
        f"each of the sixteen is shown as typed: {page.count('&lt;script&gt;')}"


@th.django_unit_test("printed invoice: the amounts add up, and goodwill is not money paid")
def test_amounts(opts):
    from mojo.apps.billing.services import documents, invoices
    w = _world(opts, "doc-sum")
    bill = _full(w)

    def shown(row):
        got = documents.values(bt.fresh(row))
        taken = sum(got[f"{name}_amount"] for name in ("credited", "goodwill", "paid", "closed"))
        assert got["total_amount"] - taken == got["balance_amount"], f"it does not add up: {got}"
        assert got["subtotal_amount"] == sum(line["list_amount"] for line in got["lines"]), "nor do its lines"
        assert got["paid_amount"] == sum(row["amount"] for row in got["payments"]), "nor its payments"
        return [got[f"{name}_amount"] for name in (
            "total", "credited", "goodwill", "paid", "closed", "balance")]
    assert shown(bill) == [162000, 10000, 2000, 50000, 0, 100000], f"{shown(bill)}"
    invoices.write_off(bill, "x")
    assert shown(bill) == [162000, 10000, 2000, 50000, 100000, 0], f"{shown(bill)}"
    page = documents.render(bt.fresh(bill))["invoice"]
    assert "No longer due" in page and "ritten" not in page and "Bank: 12" not in page, \
        "a customer is not told why, nor how to pay nothing"
    gift = w.issued(w.account(w.group()), 100)
    w.pay(gift.account, 100, gift, method_kind="goodwill", reason="x")
    assert documents.render(bt.fresh(gift))["receipt"] == "", "a gift has no receipt"


@th.django_unit_test("printed invoice: each currency has its own decimals, and a period its last day")
def test_currencies_and_periods(opts):
    from mojo.apps.billing.services import documents, invoices, subscriptions
    w = _world(opts, "doc-money")
    for currency, text in (("USD", "$1,234.56"), ("JPY", "JPY 123,456"), ("KWD", "KWD 123.456")):
        bill = w.issued(w.account(w.group(), currency=currency), 123456)
        page = documents.render(bt.fresh(bill))["invoice"]
        assert page.count(text) == 6, f"{currency}: {page.count(text)} times {text}"
    account = w.account(w.group())
    row = w.subscribe(account, w.plan(), "2037-02-01")
    bill = invoices.issue(subscriptions.bill(account, [row], datetime.date(2037, 2, 1)))
    line = documents.values(bt.fresh(bill))["lines"][0]
    assert line["period"] == {"first": datetime.date(2037, 2, 1), "last": datetime.date(2037, 2, 28)}, \
        f"February ends on the 28th: {line['period']}"


@th.django_unit_test("printed invoice: text on the brand colour can be read")
def test_text_color(opts):
    from mojo.apps.billing.services import documents
    for color, text in (("", ""), ("#000000", "#ffffff"), ("#ffffff", "#000000"), ("#1D4ED8", "#ffffff"),
                        ("#facc15", "#000000"), ("#ff0000", "#000000"), ("#0f766e", "#ffffff")):
        assert documents.text_on(color) == text, f"on {color}: {documents.text_on(color)}"


@th.django_unit_test("issuer: a logo needs https, and a colour is six digits")
def test_issuer_look(opts):
    w = bt.World(opts, "doc-look")
    boss, path = w.staff("configure_billing"), f"issuer/{w.issuer.pk}"

    def save(**values):
        return boss.post(path, {**values, "expected_revision": bt.fresh(w.issuer).revision})
    for bad in ({"logo_url": "http://cdn.example.com/x.png"}, {"logo_url": "javascript:alert(1)"},
                {"logo_url": "data:image/png;base64,AA"}, {"brand_color": "red"}, {"brand_color": "#fff"},
                {"brand_color": "#ffffff;x"}, {"footer": "x" * 1001}):
        assert bt.answer(save(**bad)) == (400, "invalid_field"), f"{bad} was accepted"
    got = save(**LOOK)
    assert got.status_code == 200 and {name: got.json["data"][name] for name in LOOK} == LOOK, f"{got.json}"
