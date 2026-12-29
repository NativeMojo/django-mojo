"""The accounting spreadsheet: it adds up to billing, and holds only what was asked for."""
import collections
import csv
import io
from decimal import Decimal

from testit import helpers as th
from tests.test_billing import _helpers as bt


def _file(w, starts_on, ends_on, mode="live", issuer=None):
    from mojo.apps.billing.services.accounting import export
    text = export.export(issuer or w.issuer, mode, starts_on, ends_on)
    return list(csv.DictReader(io.StringIO(text.removeprefix("\ufeff"))))


def _on(row, moment, **match):
    """Say that the row's events happened then."""
    from mojo.apps.billing.models import BillingEvent
    name = {"Invoice": "invoice", "Payment": "payment"}[type(row).__name__]
    assert BillingEvent.objects.filter(**{name: row}, **match).update(created=moment), "there is an event to move"


@th.django_unit_test("accounting export: who may download it, and what it needs")
def test_access(opts):
    from mojo.apps.billing.models import IssuerProfile
    w = bt.World(opts, "exp-who")
    group = w.group()
    account = w.account(group)
    w.issued(account, 100)
    boss = w.staff("view_billing")
    today = w.issuer.local_day()
    where = {"issuer": w.issuer.slug, "mode": "live", "starts_on": today.replace(day=1).isoformat(),
             "ends_on": today.isoformat()}
    got = boss.get("accounting/export", **where)
    headers = {name.lower(): value for name, value in boss.client.last_response.headers.items()}
    assert got.status_code == 200 and headers["content-type"] == "text/csv; charset=utf-8", f"{got} {headers}"
    assert headers["content-disposition"] == (
        f'attachment; filename="accounting-{w.issuer.slug}-live-{where["starts_on"]}-{where["ends_on"]}.csv"'), \
        f"the file says what is in it: {headers}"
    assert got.text.startswith("\ufeffmode,kind,reference,") and got.text.count("\r\n") == 2, f"one bill: {got.text!r}"
    for path in ("accounting/export", "accounting/summary"):
        for who, caller in (
                ("a member", w.signed_in(w.member(group, *bt.STAFF, "configure_billing"))),
                ("a group's key", w.key(group, *bt.STAFF)), ("a customer", w.signed_in(w.member(group))),
                ("other staff", w.staff("record_payments"))):
            assert caller.get(path, **where).status_code == 403, f"{who} must not get {path}"
        for name, value in (("mode", None), ("mode", "both"), ("starts_on", None), ("ends_on", "soon"),
                            ("starts_on", "2020-01-01"), ("starts_on", "2099-01-01"), ("issuer", "nobody")):
            refused = boss.get(path, **{**where, name: value})
            assert bt.answer(refused) == (400, "invalid_field"), f"{path} with {name}={value}: {refused.json}"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(is_active=False)
    assert boss.get("accounting/summary", **where).json["data"] == [
        {"kind": "invoice", "currency": "USD", "count": 1, "total_amount": 100}], "a closed business keeps its books"


@th.django_unit_test("accounting export: the file, the summary and billing's own rows agree")
def test_totals_match_billing(opts):
    from django.db import transaction
    from django.db.models import Sum
    from mojo.apps.billing.models import CreditNote, Invoice, Payment
    from mojo.apps.billing.services import credits, invoices, payments
    w = bt.World(opts, "exp-sum", tax="fixed")
    w.option(free_over_amount=100000)
    account = w.account(billing_address={"country": "XA", "region": "NO"})
    euro = w.account(currency="EUR", billing_address={"country": "XB"})
    off = [{"name": "Off", "percent_bps": 1000, "reason": "x"}]
    bill = invoices.issue(invoices.create_invoice(
        account, bt.lines(10000, 333), discounts=off, shipping={"option": "ground"}))
    w.pay(account, 5000, bill)
    credits.credit(bill, "x", lines=[{"line": bill.lines.first().pk, "amount": 700}])
    invoices.void(w.issued(account, 4000), "x")
    w.pay(account, 250, method_kind="goodwill", reason="x")
    payments.return_payment(w.pay(account, 900, w.issued(account, 800)), "x")
    payments.return_payment(w.pay(account, 80, method_kind="goodwill", reason="x"), "x")
    invoices.write_off(w.issued(account, 60), "x")
    w.pay(euro, 20, w.issued(euro, 70))
    day = w.issuer.local_day().isoformat()
    rows = _file(w, day, day)
    with transaction.atomic():
        assert _file(w, day, day) == rows, "the same file inside a transaction, because nobody is called"
    found, documents, taxed = (collections.defaultdict(int) for _ in range(3))
    for row in rows:
        found[row["kind"], row["currency"]] += int(Decimal(row["amount"]) * 100)
        taxed[row["kind"]] += int(Decimal(row["amount"]) * 100) if row["line_kind"] == "tax" else 0
        documents[row["kind"], row["currency"]] += int(Decimal(row["document_total"] or 0) * 100)
    assert found == documents, "a document's total is on its first row only"
    data = w.staff().get("accounting/summary", issuer=w.issuer.slug, mode="live", starts_on=day, ends_on=day).json["data"]
    assert {(row["kind"], row["currency"]): row["total_amount"] for row in data} == found, f"{data} {dict(found)}"
    assert [(row["kind"], row["currency"], row["count"]) for row in data] == [
        ("invoice", "EUR", 1), ("invoice", "USD", 4), ("void", "USD", 1), ("credit_note", "USD", 1),
        ("payment", "EUR", 1), ("payment", "USD", 2), ("payment_return", "USD", 1), ("goodwill", "USD", 2),
        ("goodwill_return", "USD", 1)], f"in a fixed order: {data}"

    def total(rows, name="total_amount"):
        return rows.aggregate(total=Sum(name))["total"]
    bills, paid = Invoice.objects.filter(account=account), Payment.objects.filter(account=account)
    money = paid.exclude(method_kind="goodwill")
    assert found["invoice", "USD"] == total(bills), "every invoice, also the one that is void"
    assert found["void", "USD"] == -total(bills.filter(state="void")), "and what is void once more, the other way"
    notes = CreditNote.objects.filter(account=account)
    assert found["credit_note", "USD"] == -total(notes), "credit notes"
    every = Invoice.objects.filter(issuer=w.issuer)
    assert (taxed["invoice"], taxed["void"], taxed["credit_note"]) == (
        total(every, "tax_amount"), -total(every.filter(state="void"), "tax_amount"), -total(notes, "tax_amount")), \
        f"and the tax lines are all of the tax: {dict(taxed)}"
    assert found["payment", "USD"] == -total(money, "amount"), "money"
    assert found["payment_return", "USD"] == total(money.filter(state="returned"), "amount"), "money that went back"
    for each in (account, euro):
        bt.assert_books(each)


@th.django_unit_test("accounting export: a day is a day at the business")
def test_days_follow_issuer_timezone(opts):
    w = bt.World(opts, "exp-zone", timezone="Pacific/Auckland")
    account = w.account()
    for amount, moment in ((1, "2026-06-30T11:59Z"), (2, "2026-06-30T12:00Z"),      # midnight there
                           (3, "2026-07-31T11:59Z"), (4, "2026-07-31T12:00Z")):
        _on(w.issued(account, amount), moment)
    for first, last, expected in (
            ("2026-06-01", "2026-06-30", [("0.01", "2026-06-30")]),
            ("2026-07-01", "2026-07-31", [("0.02", "2026-07-01"), ("0.03", "2026-07-31")]),
            ("2026-08-01", "2026-08-01", [("0.04", "2026-08-01")])):
        rows = [(row["amount"], row["recorded_on"]) for row in _file(w, first, last)]
        assert rows == expected, f"{first} to {last}, both included: {rows}"


@th.django_unit_test("accounting export: a payment typed in late is in the next file, once, with both dates")
def test_late_payment_is_in_the_next_file_once(opts):
    w = bt.World(opts, "exp-late")
    account = w.account()
    paid = w.pay(account, 100, received_on="2026-01-20")
    _on(paid, "2026-02-03T12:00Z")
    assert _file(w, "2026-01-01", "2026-01-31") == [], "January was sent already"
    rows = _file(w, "2026-02-01", "2026-02-28")
    assert [(row["date"], row["recorded_on"], row["amount"]) for row in rows] == [
        ("2026-01-20", "2026-02-03", "-1.00")], f"{rows}"


@th.django_unit_test("accounting export: one issuer and one mode in a file")
def test_modes_and_issuers_never_mix(opts):
    w = bt.World(opts, "exp-mix")
    other = w.new_issuer()
    for amount, fields in ((1, {}), (2, {"mode": "test"}), (3, {"issuer": other})):
        w.issued(w.account(**fields), amount)
    day = w.issuer.local_day().isoformat()
    for mode, issuer, expected in (("live", w.issuer, "0.01"), ("test", w.issuer, "0.02"), ("live", other, "0.03")):
        rows = _file(w, day, day, mode, issuer)
        assert [(row["amount"], row["mode"]) for row in rows] == [(expected, mode)], f"{mode} of {issuer.slug}: {rows}"
    boss = w.staff()
    data = boss.get("accounting/summary", issuer=other.slug, mode="live", starts_on=day, ends_on=day).json["data"]
    assert [row["total_amount"] for row in data] == [3], f"nor in the summary: {data}"


@th.django_unit_test("accounting export: text that a spreadsheet would run stays text")
def test_text_cells(opts):
    from mojo.apps.billing.services import credits, invoices
    w = bt.World(opts, "exp-text")
    account = w.account(name="=1+1")
    bill = invoices.issue(invoices.create_invoice(
        account, bt.lines(500, description="-5% \"offer\", one\nmore line", accounting_code="0040"), reference="@home",
        discounts=[{"name": name, "fixed_amount": 1, "reason": "x"} for name in ("+one", "two")]))
    credits.credit(bill, "\tlate", lines=[{"line": bill.lines.get().pk, "amount": 98}])
    day = w.issuer.local_day().isoformat()
    first, second = _file(w, day, day)
    assert [first[name] for name in ("customer_name", "description", "project_reference", "discounts",
                                     "accounting_code")] == \
        ["'=1+1", "'-5% \"offer\", one\nmore line", "'@home", "'+one; two", "0040"], f"{first}"
    assert (second["reason"], second["amount"], second["document_total"], second["quantity"]) == (
        "'\tlate", "-0.98", "-0.98", ""), f"our own numbers are left alone: {second}"


@th.django_unit_test("accounting export: every currency with its own decimals")
def test_yen_and_dinar(opts):
    w = bt.World(opts, "exp-yen")
    for code, amount, expected in (("JPY", 3500, "3500"), ("KWD", 1234, "1.234"), ("USD", 5, "0.05")):
        account = w.account(currency=code)
        w.pay(account, amount, w.issued(account, amount))
    day = w.issuer.local_day().isoformat()
    rows = [(row["currency"], row["amount"]) for row in _file(w, day, day)]
    assert rows == [("JPY", "3500"), ("JPY", "-3500"), ("KWD", "1.234"), ("KWD", "-1.234"),
                    ("USD", "0.05"), ("USD", "-0.05")], f"{rows}"


@th.django_unit_test("accounting export: a part that went back counts as that part")
def test_parts_that_went_back(opts):
    from mojo.apps.billing.services import attempts
    from mojo.apps.billing.services.accounting import export
    w = bt.World(opts, "exp-parts")
    sandbox, account = w.provider(), w.account(mode="test")
    attempt = w.start(w.issued(account, 10000))
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempts.sync(attempt)
    ref = sandbox.dispute(attempt.provider_ref, 4000)
    attempts.sync(attempt)
    sandbox.settle_dispute(ref, "won")
    sandbox.complete(attempt.provider_ref, "refunded", 1500)
    attempts.sync(attempt)
    day = w.issuer.local_day().isoformat()
    found = collections.defaultdict(int)
    for row in _file(w, day, day, "test"):
        found[row["kind"]] += int(Decimal(row["amount"]) * 100)
    assert found == {"invoice": 10000, "payment": -10000, "payment_return": 4000,
                     "payment_return_reversed": -4000, "refund": 1500}, f"{dict(found)}"
    data = export.totals(w.issuer, "test", day, day)
    assert {row["kind"]: row["total_amount"] for row in data} == found, f"the summary says the same: {data}"
    bt.assert_books(account)


@th.django_unit_test("accounting export: an imported bill has a kind of its own, so nobody books it twice")
def test_imported_bill(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "exp-imp")
    account, day = w.account(), w.issuer.local_day().isoformat()
    bill = w.imported(account, "1042", 500)
    w.issued(account, 100)
    w.pay(account, 700, bill)

    def totals():
        from mojo.apps.billing.services.accounting import export
        return [(row["kind"], row["count"], row["total_amount"])
                for row in export.totals(w.issuer, "live", day, day)]
    rows = [(row["kind"], row["number"], row["date"], row["recorded_on"], row["amount"]) for row in _file(w, day, day)]
    assert rows == [("imported_invoice", "1042", "2026-01-15", day, "5.00"),
                    ("invoice", "INV-00001", day, day, "1.00"),
                    ("payment", "", "2026-12-01", day, "-5.00"), ("payment", "", "2026-12-01", day, "-2.00")], f"{rows}"
    assert totals() == [("invoice", 1, 100), ("imported_invoice", 1, 500), ("payment", 1, -700)], f"{totals()}"
    before = _file(w, day, day)
    assert [row["invoice_number"] for row in before[2:]] == ["1042", ""], "a part of the payment went to it"
    invoices.undo_import(bill, "Wrong customer")
    *after, undone = _file(w, day, day)
    assert after == before, f"every row that was in a file stays: {after}"
    assert (undone["kind"], undone["invoice_number"], undone["amount"], undone["corrects"]) == (
        "import_undone", "1042", "-5.00", before[0]["reference"]), f"and another one takes it away: {undone}"
    assert sorted(totals()) == [("import_undone", 1, -500), ("imported_invoice", 1, 500), ("invoice", 1, 100),
                                ("payment", 1, -700)], f"{totals()}"
