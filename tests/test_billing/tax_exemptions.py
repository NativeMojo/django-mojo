"""Exemptions: a customer who pays no tax in one place, until the certificate ends, and who
reads what about it."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing.tax import ELSEWHERE, NORTH, SOFTWARE, SOUTH, STAND, VAT, _tax_of

DAY = datetime.timedelta(days=1)


def _body(account, **values):
    return {"account": account.pk, "region": "XA-NO", "reason": "Reseller", "certificate_number": "C-SECRET",
            "starts_on": "2020-01-01", **values}


def _make(staff, account, **values):
    """An exemption, made as staff do."""
    from mojo.apps.billing.models import TaxExemption
    got = staff.post("tax_exemption", _body(account, **values))
    assert got.status_code == 200, f"{values}: {got.json}"
    return TaxExemption.objects.get(pk=got.json["data"]["id"])


def _edit(staff, row, **values):
    return staff.post(f"tax_exemption/{row.pk}", {"expected_revision": bt.fresh(row).revision, **values})


def _why(invoice):
    return [(line.tax_amount, line.zero_tax_reason) for line in invoice.lines.all()]


@th.django_unit_test("exemption, case 6: it counts on its last day, and a draft from before that is asked again after it")
def test_expiry(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import drafts, invoices, taxes
    w = bt.World(opts, "exempt-end", tax="fixed")
    account, staff, today = w.account(billing_address=NORTH), w.staff(), w.issuer.local_day()
    row = _make(staff, account, starts_on=today.isoformat(), expires_on=today.isoformat())
    bill = invoices.issue(invoices.create_invoice(account, [STAND]))
    assert (_why(bill), bill.total_amount) == ([(0, "customer_exempt")], 10000), f"on its last day: {_why(bill)}"
    assert bill.tax_facts["parts"][0]["exemption"] == row.pk, "the bill keeps which one it was"

    invoice, lines = drafts.build(account, [STAND])
    days = {name: taxes.question(invoice, lines, today + step).parts[0].is_exempt
            for name, step in (("before", -DAY), ("on", 0 * DAY), ("after", DAY))}
    assert days == {"before": False, "on": True, "after": False}, f"its days, both included: {days}"

    draft = taxes.prepare(invoices.create_invoice(account, [STAND]))
    assert _tax_of(draft) == ("ready", "", 0, 10000), f"made while it counts: {_tax_of(draft)}"
    got = _edit(staff, row, starts_on=(today - 9 * DAY).isoformat(), expires_on=(today - DAY).isoformat())
    assert got.status_code == 200, f"now it ended yesterday: {got.json}"
    assert bt.refusal(invoices.issue, draft, expected_revision=draft.revision) == "record_changed", \
        "who saw only 10000 is told"
    assert _tax_of(bt.fresh(draft)) == ("ready", "", 825, 10825), "and the draft shows the new total"
    assert invoices.issue(draft).total_amount == 10825, "which goes out"
    assert bt.fresh(bill).total_amount == 10000, "what was issued before stays as it was"
    events = BillingEvent.objects.filter(account=account, kind__startswith="exemption.").order_by("pk")
    assert [(event.kind, event.data) for event in events] == [
        ("exemption.created", {"fields": [], "exemption": row.pk}),
        ("exemption.updated", {"fields": ["starts_on", "expires_on"], "exemption": row.pk})], \
        f"who changed what is kept, without the values: {[event.data for event in events]}"


@th.django_unit_test("exemption: only in its place, a country with all its regions, and only while it is on")
def test_only_its_place(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "exempt-place", tax="fixed")
    staff = w.staff()

    def bill(account, *lines):
        return _why(invoices.issue(invoices.create_invoice(account, lines or [STAND])))
    account = w.account(billing_address=NORTH, shipping_address=SOUTH)
    service = {**SOFTWARE, "tax_category": ""}
    _make(staff, account, region="XA-SO")
    assert bill(account, STAND, service) == [(0, "customer_exempt"), (413, "")], \
        f"the goods go to its place, and the service does not: {bill(account, STAND, service)}"
    _make(staff, account, region="XA")
    assert bill(account, STAND, service) == [(0, "customer_exempt")] * 2, "a whole country"
    account = w.account(billing_address=SOUTH)
    for place, expected in (("XB", [(1000, "")]), ("XA-NO", [(1000, "")]), ("XA-SO", [(0, "customer_exempt")])):
        last = _make(staff, account, region=place)
        assert bill(account) == expected, f"{place}: {bill(account)}"
    assert _edit(staff, last, is_active=False).status_code == 200, "it can be ended at once"
    assert bill(account) == [(1000, "")], "and then it no longer counts"
    late = w.account(billing_address=VAT)
    _make(staff, late, region="XB", starts_on=(w.issuer.local_day() + DAY).isoformat())
    assert bill(late) == [(2000, "")], "one that starts tomorrow does not count today"


@th.django_unit_test("exemption: a posted day is that day, also where it is another day than in UTC")
def test_dates_keep_the_posted_day(opts):
    w = bt.World(opts, "exempt-day", tax="fixed", timezone="America/Los_Angeles")
    account, staff = w.account(), w.staff()
    row = _make(staff, account, starts_on="2026-01-08", expires_on="2037-01-08")
    assert (row.starts_on, row.expires_on) == (datetime.date(2026, 1, 8), datetime.date(2037, 1, 8)), \
        f"{row.starts_on} {row.expires_on}"
    shown = staff.get(f"tax_exemption/{row.pk}").json["data"]
    got = _edit(staff, row, starts_on=shown["starts_on"], expires_on=shown["expires_on"], reason="Farm")
    row = bt.fresh(row)
    assert got.status_code == 200 and (row.reason, row.starts_on, row.expires_on) == (
        "Farm", datetime.date(2026, 1, 8), datetime.date(2037, 1, 8)), f"sent back as it was read: {got.json}"
    assert _edit(staff, row, expires_on=None).status_code == 200 and bt.fresh(row).expires_on is None, "or without an end"
    for name, value in (("starts_on", "08.01.2037"), ("starts_on", None), ("expires_on", "soon")):
        assert bt.answer(_edit(staff, row, **{name: value})) == (400, "invalid_field"), f"{name} {value!r}"
    for name, value in (("region", "Texas"), ("region", None), ("reason", ""), ("precent", 5)):
        got = staff.post("tax_exemption", _body(account, **{name: value}))
        assert bt.answer(got) == (400, "invalid_field"), f"{name} {value!r}: {got.json}"
    assert bt.answer(staff.post(f"tax_exemption/{row.pk}", {"reason": "x"}))[1] == "invalid_field", "and a revision is needed"


@th.django_unit_test("exemption: another group's staff and key, and the customer, are refused")
def test_group_scope(opts):
    from mojo.apps.billing.models import BillingEvent, TaxExemption
    w = bt.World(opts, "exempt-scope", tax="fixed")
    group, other = w.group(), w.group()
    account, theirs = w.account(group, billing_address=NORTH), w.account(other)
    row = _make(w.staff(), account)
    before = [list(model.objects.filter(account__in=(account, theirs)).order_by("pk").values())
              for model in (TaxExemption, BillingEvent)]
    for who, caller in (("another group's staff", w.signed_in(w.member(other, *bt.STAFF))),
                        ("another group's key", w.key(other, *bt.STAFF)),
                        ("the customer", w.signed_in(w.member(group, "view_account_billing", "pay_account_billing"))),
                        ("who only records payments", w.signed_in(w.member(group, "record_payments")))):
        for sent in (group, other):
            listed = caller.get("tax_exemption", group=sent.pk)
            assert listed.status_code == 403 or not listed.json["data"], f"{who} must not list it: {listed.json}"
        for got in (caller.get(f"tax_exemption/{row.pk}"), _edit(caller, row, is_active=False),
                    caller.post("tax_exemption", _body(account)),
                    caller.post("tax_exemption", {**_body(account), "group": other.pk})):
            assert got.status_code in (403, 404), f"{who} must be refused: {got.status_code} {got.json}"
    assert [list(model.objects.filter(account__in=(account, theirs)).order_by("pk").values())
            for model in (TaxExemption, BillingEvent)] == before, "a refused request changed something"
    clerk = w.signed_in(w.member(group, "view_billing"))
    assert clerk.get(f"tax_exemption/{row.pk}").status_code == 200, "its own staff read it"
    assert _edit(clerk, row, reason="x").status_code == 403, "and need manage_billing to change it"
    for caller in (w.signed_in(w.member(group, *bt.STAFF)), w.key(group, *bt.STAFF)):
        got = _edit(caller, row, reason="Farm", account=theirs.pk, region="XB")
        assert got.status_code == 200, f"which they and their key may: {got.json}"
        assert (bt.fresh(row).account_id, bt.fresh(row).region) == (account.pk, "XA-NO"), "but its place and customer stay"


@th.django_unit_test("exemption: the certificate is in its own record, and nowhere else")
def test_certificate_number_only_in_its_record(opts):
    from mojo.apps.billing.services import invoices
    from mojo.apps.fileman.models import File, FileManager
    w = bt.World(opts, "exempt-cert", tax="fixed")
    group = w.group()
    account, staff = w.account(group, billing_address=NORTH), w.staff(*bt.STAFF, "view_fileman")
    row = _make(staff, account)
    bill = invoices.issue(invoices.create_invoice(account, [STAND]))
    assert _why(bill) == [(0, "customer_exempt")], f"{_why(bill)}"
    cashier, customer = w.staff("record_payments"), w.signed_in(w.member(group, "view_account_billing"))
    for who, caller, path, params in (
            ("who records payments", cashier, f"invoice/{bill.pk}", {}), ("staff", staff, f"invoice/{bill.pk}", {}),
            ("staff", staff, "invoice", {"account": account.pk}), ("staff", staff, "event", {"account": account.pk}),
            ("staff", staff, "tax_exemption", {"account": account.pk}),
            ("staff", staff, "tax_exemption", {"account": account.pk, "graph": "basic"}),
            ("staff", staff, "tax_exemption", {"account": account.pk, "download_format": "csv"}),
            ("the customer", customer, f"my/invoice/{bill.uuid}", {}), ("the customer", customer, "my/accounts", {})):
        got = caller.get(path, **params)
        assert got.status_code == 200 and "C-SECRET" not in str(got.response), f"{who} reading {path} {params}: {got.response}"
    assert staff.get(f"tax_exemption/{row.pk}").json["data"]["certificate_number"] == "C-SECRET", "here it is"

    store = FileManager.objects.create(name=w._next(), group=group, backend_type="file", backend_url="/tmp/none")
    paper = File.objects.create(filename="certificate.pdf", file_manager=store, group=group, content_type="application/pdf",
                                storage_filename="certificate.pdf", storage_file_path="/tmp/none/certificate.pdf")
    assert _edit(w.staff(), row, certificate_file=paper.pk).status_code == 403, "nobody attaches a file they cannot see"
    got = _edit(staff, row, certificate_file=paper.pk).json["data"]
    assert (got["certificate_file_id"], "certificate.pdf" in str(got)) == (paper.pk, False), \
        f"the record names the file, and fileman opens it: {got}"


@th.django_unit_test("exemption: a customer reads its place and its end, and only of those that count")
def test_customer_sees_place_and_end_only(opts):
    from django.db import connection
    from django.test import Client
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "exempt-seen", tax="fixed")
    group, staff, today = w.group(), w.staff(), w.issuer.local_day()
    account = w.account(group, billing_address=NORTH, shipping_address=ELSEWHERE, tax_number="XB1")
    _make(staff, account, reason="WHY-SECRET", expires_on="2037-01-08")
    _make(staff, account, region="XB", reason="WHY-SECRET")
    for hidden in ({"is_active": False}, {"expires_on": (today - DAY).isoformat()}, {"starts_on": (today + DAY).isoformat()}):
        _make(staff, account, region="XA-ZE", **hidden)
    _make(staff, w.account(), region="XA-SO")
    caller = w.signed_in(w.member(group, "view_account_billing"))
    got = caller.get("my/accounts")
    row, = got.json["data"]
    assert row["tax_exemptions"] == [{"region": "XA-NO", "expires_on": "2037-01-08"}, {"region": "XB", "expires_on": None}], \
        f"{row['tax_exemptions']}"
    assert "SECRET" not in str(got.response), "why is staff's own"
    assert (row["billing_address"], row["shipping_address"], row["tax_number"], row["tax_number_confirmed"]) == (
        NORTH, ELSEWHERE, "XB1", False), f"what their tax depends on: {row}"
    bill = invoices.issue(invoices.create_invoice(account, [STAND, {**SOFTWARE, "tax_category": ""}]))
    seen = caller.get(f"my/invoice/{bill.uuid}").json["data"]
    assert [line["zero_tax_reason"] for line in seen["lines"]] == ["", "customer_exempt"], \
        f"they read that they are exempt, and nothing of a missing registration: {seen['lines']}"
    assert "not_registered" not in str(seen), f"nor anywhere else: {seen}"

    for _ in range(4):
        _make(staff, w.account(group, issuer=w.new_issuer()))
    client = Client(HTTP_AUTHORIZATION=caller.headers["Authorization"])

    def count(size):
        url = f"/api/billing/my/accounts?size={size}"
        client.get(url)             # the first request also fills caches
        connection.queries_log.clear()   # a full log (9000 queries) captures nothing
        with CaptureQueriesContext(connection) as queries:
            rows = client.get(url).json()["data"]
        assert len(rows) == size and all(row["tax_exemptions"] for row in rows), f"{rows}"
        return len(queries)
    assert count(1) == count(5), "5 accounts take as many queries as one"
