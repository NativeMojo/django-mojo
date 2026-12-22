"""The printed invoice and receipt: what is on them, and that an old one never changes."""
import datetime
from pathlib import Path

from testit import helpers as th
from tests.test_billing import _helpers as bt

EXPECTED = Path(__file__).with_name("invoice_v1.expected.html")
LOOK = {"logo_url": "https://cdn.example.com/logo.png", "brand_color": "#0f766e",
        "footer": "Acme Ltd, registered in Wales\nCompany 01234567"}
HOME = {"line1": "1 High Street", "city": "Cardiff", "postal_code": "CF10 1AA", "country": "GB"}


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


@th.django_unit_test("printed invoice: version 1 is exactly the stored page")
def test_version_one(opts):
    from mojo.apps.billing.services import documents
    pages = documents.render(_full(_world(opts, "doc-one")))
    got = "\n".join((pages["invoice"], pages["receipt"]))
    assert got == EXPECTED.read_text(), \
        "invoice_v1.html changed, so old invoices would print differently. Add invoice_v2.html instead."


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
        "subtotal_amount", "discount_amount", "shipping_list_amount", "shipping_amount", "total_amount",
        "credited_amount", "goodwill_amount", "paid_amount", "closed_amount", "balance_amount", "payments",
        "credit_notes"}, f"{sorted(got)}"
    inside = {name: set(got[name][0] if isinstance(got[name], list) else got[name])
              for name in ("business", "bill_to", "lines", "payments", "credit_notes")}
    assert inside == {
        "business": {"name", "address", "email", "footer", "logo_url", "brand_color", "text_color"},
        "bill_to": {"name", "address"},
        "lines": {"description", "period", "quantity", "unit_amount", "list_amount", "discount_amount", "net_amount"},
        "payments": {"received_on", "method", "amount"},
        "credit_notes": {"number", "issued_on", "total_amount", "customer_note"}}, f"{inside}"
    for private in ("ap@example.com", bill.uuid, bill.account.uuid, "-BOOKS"):
        assert private not in str(got), f"a printed page would have {private}"
    assert got["bill_to"]["address"] == ["5 Main St", "Floor 2", "Austin, TX 78701", "US"], f"{got['bill_to']}"


@th.django_unit_test("printed invoice: text people typed is never markup")
def test_escaped(opts):
    from mojo.apps.billing.services import documents, invoices
    bad = "<script>alert(1)</script>"
    w = _world(opts, "doc-escape", legal_name=bad, address={"line1": bad}, footer=bad, payment_instructions=bad)
    account = w.account(name=bad, billing_address={"city": bad})
    draft = invoices.create_invoice(account, bt.lines(100, description=bad), reference=bad, po_number=bad,
                                    customer_note=bad)
    page = documents.render(bt.fresh(invoices.issue(draft)))["invoice"]
    assert "<script" not in page and page.count("&lt;script&gt;") == 10, \
        f"each of the ten is shown as typed: {page.count('&lt;script&gt;')}"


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
    for currency, text in (("USD", "USD 1,234.56"), ("JPY", "JPY 123,456"), ("KWD", "KWD 123.456")):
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
