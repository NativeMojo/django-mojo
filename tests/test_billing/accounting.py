"""Accounting: both connectors do the same, who may connect one, and how a code reaches a line."""
import csv
import datetime
import io
from decimal import Decimal

from objict import objict
from testit import helpers as th
from tests.test_billing import _accounting_suite as suite
from tests.test_billing import _helpers as bt


class FakeDriver:
    def __init__(self, w):
        self.books = w.books()
        self.connector = self.books.connector

    def at(self, mode):
        from mojo.apps.billing.services.accounting import fake
        return fake.FakeConnector(mode=mode, ref=self.connector.ref)

    def read(self):
        return self.books.documents()

    def add_older(self, number, total_amount):
        self.books.add_older(number, total_amount)


class CsvDriver:
    """Reads the file back, so what is checked is what a person downloads."""

    def __init__(self):
        self.connector = self.at("test")

    def at(self, mode):
        from mojo.apps.billing.services.accounting import export
        return export.CsvExport(mode)

    def read(self):
        found = {}
        for row in csv.DictReader(io.StringIO(self.connector.text().removeprefix("\ufeff"))):
            row = objict(row)
            on_line = row.line_kind in ("applied", "credit", "returned")
            document = found.setdefault(row.reference, objict(
                {name: row[name] for name in (
                    "kind", "reference", "mode", "currency", "recorded_on", "date", "number", "corrects",
                    "customer_ref", "customer_name", "due_on", "po_number", "project_reference", "method_kind",
                    "payment_reference", "provider_ref", "reason")},
                invoice_number="" if on_line else row.invoice_number,
                total_amount=self._amount(row.document_total), lines=[]))
            document.lines.append(objict(
                kind=row.line_kind, invoice_number=row.invoice_number if on_line else "",
                discounts=row.discounts.split("; ") if row.discounts else [],
                **{name: row[name] for name in ("description", "accounting_code", "period_start", "period_end",
                                                "quantity", "tax_name", "tax_percent", "zero_tax_reason")},
                **{name: self._amount(row[name]) for name in (
                    "amount", "unit_amount", "list_amount", "discount_amount", "waived_amount",
                    "taxable_amount")}))
        return list(found.values())

    def _amount(self, text):
        return int(Decimal(text) * 100) if text else None


@th.django_unit_test("fake accounting system: every check of the shared suite")
def test_fake_suite(opts):
    suite.run(FakeDriver(bt.World(opts, "acc-fake")), opts, "accf")


@th.django_unit_test("accounting spreadsheet: every check of the shared suite")
def test_csv_suite(opts):
    suite.run(CsvDriver(), opts, "accc")


@th.django_unit_test("accounting: the fake is only for test records, and only where it is allowed")
def test_connect_rules(opts):
    from mojo.apps.billing.models import AccountingConnection
    from mojo.apps.billing.services import accounting

    def refused(allowed=True, **fields):
        row = AccountingConnection(pk=7, **{"kind": "fake", "mode": "test", **fields})
        return bt.refusal(accounting.connect, row, fake_allowed=allowed)
    assert refused(mode="live") == "not_supported", "never for live records"
    assert refused(allowed=False) == "not_supported", "never without the setting"
    assert refused(kind="nobody") == "invalid_field", "an unknown system"
    assert refused() is None, "with both it works"


def _new(w, **values):
    return {"issuer": w.issuer.slug, "kind": "fake", "mode": "test", "starts_on": "2026-12-01", **values}


@th.django_unit_test("accounting connection: who makes one, what can change, and its history")
def test_connection_record(opts):
    from mojo.apps.billing.models import AccountingConnection, BillingEvent
    w = bt.World(opts, "acc-row")
    boss, group = w.staff("configure_billing"), w.group()
    for who, caller, code in (
            ("office staff", w.staff(), 403), ("an old login", w.staff("configure_billing", age=1000), 440),
            ("a member", w.signed_in(w.member(group, "configure_billing")), 403),
            ("a group's key", w.key(group, "configure_billing"), 403)):
        assert caller.post("accounting", _new(w)).status_code == code, f"{who} must get {code}"
    for why, values, expected in (
            ("an unknown system", {"kind": "nobody"}, (400, "invalid_field")),
            ("live records in the fake", {"mode": "live"}, (400, "not_supported")),
            ("no first day", {"starts_on": None}, (400, "invalid_field")),
            ("a moment", {"starts_on": "2026-12-01T10:00:00Z"}, (400, "invalid_field")),
            ("a field that is not there", {"company": "x"}, (400, "invalid_field"))):
        got = boss.post("accounting", _new(w, **values))
        assert bt.answer(got) == expected, f"{why}: {got.status_code} {got.json}"
    made = boss.post("accounting", _new(w))
    assert made.status_code == 200, f"made: {made.json}"
    data = made.json["data"]
    assert (data["kind"], data["mode"], data["starts_on"], data["is_active"], data["issuer"]["slug"]) == (
        "fake", "test", "2026-12-01", True, w.issuer.slug), f"{data}"
    assert data["queue"] == {"waiting": 0, "unknown": 0, "failed": 0}, f"nothing waits yet: {data['queue']}"
    assert bt.answer(boss.post("accounting", _new(w))) == (409, "already_exists"), "one for each issuer, system and mode"
    path, revision = f"accounting/{data['id']}", data["revision"]
    boss.post(path, {"kind": "x", "mode": "live", "issuer": w.new_issuer().slug, "expected_revision": revision})
    row = AccountingConnection.objects.get(pk=data["id"])
    assert (row.kind, row.mode, row.issuer_id) == ("fake", "test", w.issuer.pk), "these never change"
    got = boss.post(path, {"starts_on": "2026-11-05", "is_active": False,
                           "expected_revision": bt.fresh(row).revision})
    assert (got.json["data"]["starts_on"], got.json["data"]["is_active"]) == ("2026-11-05", False), f"{got.json}"
    assert w.staff("configure_billing", age=1000).post(
        path, {"is_active": True, "expected_revision": bt.fresh(row).revision}).status_code == 440, "a recent login"
    assert bt.answer(boss.post("accounting", _new(w))) == (409, "already_exists"), "also while it is off"
    assert w.staff().get(path).json["data"]["id"] == row.pk, "office staff read it"
    kinds = BillingEvent.objects.filter(issuer=w.issuer, data__accounting=row.pk).values_list("kind", flat=True)
    assert set(kinds) == {"accounting.created", "accounting.updated"}, f"its history: {list(kinds)}"
    row.set_starts_on("2026-11-06")
    assert row.starts_on == datetime.date(2026, 11, 6), \
        f"a plain day, not a moment that can be the day before elsewhere: {row.starts_on!r}"


@th.django_unit_test("accounting code: every way it reaches a line of a bill")
def test_code_reaches_the_line(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import drafts, invoices, recurring
    w = bt.World(opts, "acc-code", terms_days=10)
    account, boss = w.account(w.group()), w.staff()

    def codes(invoice):
        return [line.accounting_code for line in invoice.lines.order_by("position")]
    ship = boss.post("shipping_option", {
        "issuer": w.issuer.slug, "slug": "ground", "name": "Ground", "currency": "USD", "rule": "flat",
        "amount": 750, "accounting_code": "4900"}).json["data"]
    item = boss.post("pending_item", {
        "account": account.pk, "description": "Overage", "quantity": 1, "unit_amount": 50, "reason": "x",
        "accounting_code": "4100", "idempotency_key": bt.new_key()}).json["data"]
    assert (ship["accounting_code"], item["accounting_code"]) == ("4900", "4100"), f"both keep it: {ship} {item}"
    body = {"account": account.pk, "lines": bt.lines(100, accounting_code="4000"), "shipping": {"option": "ground"},
            "include_pending": True}
    shown = boss.post("preview", body).json["data"]
    assert [line["accounting_code"] for line in shown["lines"]] == ["4000", "4100", "4900"], f"a preview: {shown}"
    draft = Invoice.objects.get(pk=boss.post("invoice", {**body, "idempotency_key": bt.new_key()}).json["data"]["id"])
    assert codes(draft) == ["4000", "4100", "4900"], f"posted, waiting and shipping: {codes(draft)}"
    added = boss.post(f"invoice/{draft.pk}", {"add_line": bt.action(
        draft, description="Rush", quantity=1, unit_amount=5, accounting_code="4001", reason="x")})
    assert added.status_code == 200 and "4001" in codes(draft), f"an added line: {codes(draft)}"

    stored = bt.fresh(draft)
    del stored.shipping["accounting_code"]
    stored.save(update_fields=["shipping"])
    drafts.add_line(stored, "x", description="More", quantity=1, unit_amount=5)
    assert codes(draft)[-1] == "" and bt.fresh(draft).shipping_amount == 750, "a draft from before still changes"

    plan = w.plan(calendar_month=True)
    answer = boss.post(f"plan/{plan.pk}", {"accounting_code": "4200", "expected_revision": plan.revision})
    assert answer.json["data"]["accounting_code"] == "4200", f"a plan has one: {answer.json}"
    payer = w.account()
    w.subscribe(payer, bt.fresh(plan), "2037-02-01")
    w.run(payer, "2037-02-01")
    bill = invoices.issue(Invoice.objects.get(account=payer))
    assert codes(bill) == ["4200"], f"a billing run: {codes(bill)}"
    invoices.void(bill, "x")
    assert codes(recurring.rebill(bill)) == ["4200"], "and the same period billed again"
    type(plan).objects.filter(pk=plan.pk).update(accounting_code="4201")
    assert codes(bill) == ["4200"], "a bill keeps the code it was made with"


@th.django_unit_test("missing codes: which lines are listed, page by page, and for whom")
def test_missing_list(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "acc-miss")
    group = w.group()
    account, other = w.account(group), w.account(issuer=w.new_issuer())
    first = w.issued(account, 100)
    second = invoices.issue(invoices.create_invoice(
        account, [*bt.lines(200, 300), *bt.lines(400, accounting_code="4000"), *bt.lines(0)]))
    w.draft(account)
    w.issued(other)
    trial = w.issued(w.account(mode="test"), 700)
    w.imported(account, "1042", 900)        # it is booked already, and nobody could add a code
    boss, where = w.staff("view_billing"), {"issuer": w.issuer.slug, "mode": "live"}
    got = boss.get("accounting/missing", **where)
    assert got.status_code == 200 and (got.json["count"], got.json["start"], got.json["size"]) == (3, 0, 10), \
        f"three lines: {got.json}"
    line = first.lines.get()
    assert got.json["data"][0] == {
        "invoice": first.pk, "number": first.number, "line": line.pk, "kind": "item", "description": "Work",
        "net_amount": 100, "currency": "USD"}, f"what each says: {got.json['data'][0]}"
    assert [(row["invoice"], row["net_amount"]) for row in got.json["data"]] == [
        (first.pk, 100), (second.pk, 200), (second.pk, 300)], \
        "no draft, no line of nothing, no other issuer, and no line that has one"
    page = boss.get("accounting/missing", start=1, size=1, **where).json
    assert (page["count"], [row["net_amount"] for row in page["data"]]) == (3, [200]), f"one page: {page}"
    trials = boss.get("accounting/missing", **{**where, "mode": "test"}).json["data"]
    assert [row["invoice"] for row in trials] == [trial.pk], "test bills by themselves"
    for who, caller in (("a member", w.signed_in(w.member(group, "view_billing"))),
                        ("a group's key", w.key(group, "view_billing"))):
        assert caller.get("accounting/missing", **where).status_code == 403, f"{who} is refused"

    w.option("coded", accounting_code="4900")
    plans = [w.plan(), w.plan(accounting_code="4200")]
    option = w.option("bare")
    boss = w.staff()
    for path, row in (("plan", plans[0]), ("shipping_option", option)):
        for name, value in (("accounting_code", ""), ("accounting_code__in", ",")):
            rows = boss.get(path, issuer=w.issuer.pk, is_active="true", **{name: value}).json["data"]
            assert [found["id"] for found in rows] == [row.pk], f"{path}?{name}={value} finds those without one: {rows}"
