"""Many subscriptions on one bill: the rows people read, the list behind them, and who may open
it. The page that shows the list is in hosted_page.py."""
import csv
import datetime
import io

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing.notices import _event, _says, _tell, _world
from tests.test_billing.tax import NORTH

day = datetime.date.fromisoformat
SEE = "view_account_billing"
MONTH, NEXT = "2037-02-01", "2037-03-01"
SUMS = ("list_amount", "discount_amount", "waived_amount", "net_amount", "tax_amount")
ROW = {"row", "kind", "title", "description", "count", "quantity", "unit_amount", "each_amount", "interval",
       "is_part", "period_start", "period_end", "tax_name", "tax_percent", "zero_tax_reason", "detail", *SUMS}
ENTRY = {"row", "name", "title", "facts", "note", "detail", "quantity", "unit_amount", "period_start", "period_end",
         "currency", "amount_text", *SUMS}


def _fill(account, plan, count, name="Kiosk", start=MONTH):
    """Many subscriptions at once, as `subscribe` would make them."""
    from mojo.apps.billing.models import Subscription
    return Subscription.objects.bulk_create([Subscription(
        account=account, plan=plan, state="active", starts_on=day(start), bills_on=day(MONTH),
        reference=f"{name} {number}", detail={"serial_number": str(9000 + number)})
        for number in range(1, count + 1)])


def _bill(w, account):
    w.run(account, MONTH)
    return _event(account, "invoice.issued").invoice


def _guest(opts, token, **body):
    return opts.client.post("/api/billing/guest/lines", {"token": token, **body}, headers={"Authorization": ""})


def _token(bill):
    from mojo.apps.billing.services import links
    return links.make(bt.fresh(bill), page=bt.PAGE)[1].split("#")[1]


@th.django_unit_test("bill lines: 500 subscriptions are a few rows that add up, on the page, on paper and in the email")
def test_many(opts):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.billing.models import Subscription
    from mojo.apps.billing.services import bill_lines, discounts, documents
    w = _world(opts, "rows-many", tax="fake", auto_issue_days=0)
    account = w.account(mode="test", billing_address=NORTH)
    pro, ads = (w.plan(price, name=name, calendar_month=True) for price, name in ((1200, "Pro"), (1800, "Pro + Ads")))
    discounts.add_discount(account, name="Partner", percent_bps=1000, reason="x")
    _fill(account, pro, 300), _fill(account, ads, 188, "Stand"), _fill(account, ads, 12, "New", "2037-01-20")
    with CaptureQueriesContext(connection) as queries:
        w.run(account, MONTH)
    assert len(queries) < 600, f"one short update for each, and nothing else: {len(queries)}"
    bill = _event(account, "invoice.issued").invoice
    lines = list(bill.lines.all())
    assert len(lines) == 512, f"one stored line for each period of each: {len(lines)}"
    rows = bill_lines.groups(bill_lines.of(bill))
    assert [(row["description"], row["count"], row["quantity"], row["unit_amount"]) for row in rows] == [
        ("Pro", 300, "300", 1200), ("Pro + Ads", 200, "200", 1800), ("Pro + Ads, part month", 12, "12", 1800)], f"{rows}"
    assert all(set(row) == ROW for row in rows), f"{sorted(rows[0])}"
    for name in SUMS:
        assert sum(row[name] for row in rows) == sum(getattr(line, name) for line in lines), f"{name} must add up"
    assert sum(row["net_amount"] + row["tax_amount"] for row in rows) == bill.total_amount, "and make the total"

    with CaptureQueriesContext(connection) as queries:
        pages = documents.render(bt.fresh(bill))
    assert len(queries) < 15 and len(pages["invoice"]) < 9000, f"{len(queries)} queries, {len(pages['invoice'])} letters"
    for text in ("See all 500 subscriptions on this bill", "This bill covers 500 subscriptions.", "Pro + Ads, part month",
                 "20 January 2037 to 31 January 2037", "$3,600.00"):
        assert text in pages["invoice"], f"the page must say {text!r}: {pages['invoice']}"
    assert "Kiosk 7" not in pages["invoice"], "each one is only in the list"
    mail, = _tell(_event(bill, "invoice.issued"))
    _says(mail, "300 × Pro", "$12.00 each", "$3,600.00", "200 × Pro + Ads", "12 × Pro + Ads", "Discount")
    assert len(mail.body_html) < 6000, f"a short email: {len(mail.body_html)}"

    with CaptureQueriesContext(connection) as queries:
        found = bill_lines.listed(bill)
    assert len(found) == 512 and len(queries) == 1, f"{len(found)} in {len(queries)} queries"
    assert sum(each["net_amount"] for each in found) == bill.total_amount - bill.tax_amount, "the list adds up too"
    assert len(bill_lines.listed(bill, row=3)) == 12, "and one row has its own"
    assert documents.listed(bill) == {
        "count": 500, "lines": 512, "period": "20 January 2037 to 28 February 2037", "titles": ["Pro", "Pro + Ads"]}, \
        f"{documents.listed(bill)}"
    assert Subscription.objects.filter(account=account, bills_on=day(NEXT)).count() == 500, "each goes on by itself"


@th.django_unit_test("bill lines: what differs in price, days or tax is a row of its own, and so is anything else")
def test_rows(opts):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.billing.services import bill_lines, documents, emails, pending, plan_changes, plans
    w = _world(opts, "rows-each", auto_issue_days=0)
    account, plan = w.account(), w.plan(3000, name="Pro", calendar_month=True)
    first, second = (w.subscribe(account, plan, MONTH, reference=name) for name in ("Desk 1", "Desk 2"))
    w.subscribe(account, plan, MONTH, reference="Desk 3", custom_unit_amount=2500)
    pending.add_pending(account, "Setup", 700, reason="x")
    pending.add_pending(account, "Setup", 700, reason="x")
    bill = _bill(w, account)
    rows = bill_lines.groups(bill_lines.of(bill))
    assert [(row["description"], row["count"], row["list_amount"]) for row in rows] == [
        ("Pro", 2, 6000), ("Pro: Desk 3", 1, 2500), ("Setup", 1, 700), ("Setup", 1, 700)], f"{rows}"
    assert [row["row"] for row in rows] == [1, 2, 3, 4], "numbered as on the page"
    assert [each["name"] for each in bill_lines.listed(bill)] == ["Desk 1", "Desk 2", "Desk 3"], "work is not in the list"

    w.pay(account, bill.total_amount, bill)
    plan_changes.start(account, [{"subscription": row.pk, "quantity": 3} for row in (first, second)],
                       today=day("2037-02-15"), key=bt.new_key())
    plans.add_price(plan, "USD", 4000, NEXT)
    w.run(account, NEXT)
    bill = _event(account, "invoice.issued").invoice
    rows = [(row["description"], row["quantity"], row["each_amount"], row["list_amount"])
            for row in bill_lines.groups(bill_lines.of(bill))]
    assert ("Extra seat of Pro", "4", 1500, 6000) in rows, f"14 of 28 days, for two more each: {rows}"
    assert ("Pro", "6", 4000, 24000) in rows, f"at the new price: {rows}"
    with CaptureQueriesContext(connection) as queries:
        emails._bill_rows(bt.fresh(bill))
    asked = [query["sql"] for query in queries if query["sql"].startswith('SELECT "billing_subscriptionchangeitem"')]
    assert not asked, f"the email does not look up each change by itself: {asked}"
    names = [each["name"] for each in bill_lines.listed(bill, title="Extra seat of Pro")]
    assert names == ["2 more seats of Pro: Desk 1", "2 more seats of Pro: Desk 2"], f"{names}"

    single = w.account()
    w.subscribe(single, plan, MONTH, reference="Desk 9", detail={"serial_number": "9009"})
    bill = _bill(w, single)
    row, = bill_lines.groups(bill_lines.of(bill))
    assert (row["description"], row["detail"]) == ("Pro: Desk 9", {"serial_number": "9009"}), f"one is itself: {row}"
    assert documents.listed(bill) is None and "See all" not in documents.render(bill)["invoice"], "and needs no list"
    bill.lines.update(plan=None, title="")
    assert [(row["title"], row["interval"]) for row in bt.fresh(bill).rows()] == [("Pro", "month")], \
        "a line that an older version added after the upgrade is shown too"
    for quantity in (2, 3):
        plan_changes.start(single, [{"subscription": line.subscription_id, "quantity": quantity} for line in bill.lines.all()],
                           today=day("2037-02-15"), key=bt.new_key())
    w.run(single, NEXT)
    bill = _event(single, "invoice.issued").invoice
    rows = [(row["description"], row["count"], row["quantity"], row["list_amount"]) for row in bt.fresh(bill).rows()]
    assert ("Extra seat of Pro", 1, "2", 3000) in rows, f"two changes on one day are still one subscription: {rows}"
    assert documents.listed(bill) is None, "so there is no list of one"


@th.django_unit_test("bill lines: two whole months on one bill are told apart in the list")
def test_two_months(opts):
    from mojo.apps.billing.services import bill_lines
    w = _world(opts, "rows-late", auto_issue_days=0)
    account, plan = w.account(), w.plan(1200, name="Pro", calendar_month=True)
    for number in (1, 2):
        w.subscribe(account, plan, "2037-01-01", today=day("2037-01-03"), reference=f"Kiosk {number}")
    w.subscribe(account, plan, MONTH, today=day("2037-01-03"), reference="Later")
    shown = [(each["name"], each["note"]) for each in bill_lines.listed(_bill(w, account))]
    january, february = "Pro, 1 January 2037 to 31 January 2037", "Pro, 1 February 2037 to 28 February 2037"
    assert shown == [("Kiosk 1", january), ("Kiosk 1", february), ("Kiosk 2", january), ("Kiosk 2", february),
                     ("Later", "Pro")], f"{shown}"


@th.django_unit_test("bill lines: a bill from before keeps a row for each line, on the page and on paper")
def test_older(opts):
    from mojo.apps.billing.services import documents
    w = _world(opts, "rows-old", auto_issue_days=0)
    account = w.account()
    _fill(account, w.plan(1200, name="Pro", calendar_month=True), 3)
    bill = _bill(w, account)
    type(bill).objects.filter(pk=bill.pk).update(template_version=2)
    bill = bt.fresh(bill)
    page = documents.render(bill)["invoice"]
    assert "Pro: Kiosk 2" in page and "USD 12.00" in page and "See all" not in page, f"as it was printed: {page}"
    assert documents.listed(bill) is None, "so its page offers no list"


@th.django_unit_test("bill lines: the list is in order, in pages, can be searched, and is a file")
def test_list(opts):
    w = _world(opts, "rows-list", tax="fixed", auto_issue_days=0)
    group = w.group()
    account = w.account(group, billing_address=NORTH)
    pro, basic = (w.plan(price, name=name, calendar_month=True) for price, name in ((1200, "Pro"), (600, "Basic")))
    _fill(account, pro, 12), _fill(account, basic, 1, "=Bistro"), _fill(account, basic, 1, "Zoo \"north\", gate")
    bill = _bill(w, account)
    caller = w.signed_in(w.member(group, SEE))

    def ask(**values):
        got = caller.get(f"my/invoice_lines/{bill.uuid}", **values)
        assert got.status_code == 200, f"{values}: {got.status_code} {got.json}"
        return got.json
    got = ask()
    assert (got["count"], got["start"], got["size"], len(got["data"])) == (14, 0, 10, 10), f"{got}"
    assert [row["name"] for row in got["data"]][:3] == ["=Bistro 1", "Kiosk 1", "Kiosk 2"], "2 comes before 10"
    assert set(got["data"][1]) == ENTRY, f"{sorted(got['data'][1])}"
    assert {name: got["data"][1][name] for name in ("note", "facts", "amount_text", "net_amount", "tax_amount")} == {
        "note": "Pro, serial number 9001", "facts": "serial number 9001", "amount_text": "$12.00", "net_amount": 1200,
        "tax_amount": 99}, f"{got['data'][1]}"
    assert [row["name"] for row in ask(start=10, size=3)["data"]] == ["Kiosk 10", "Kiosk 11", "Kiosk 12"], "the next page"
    for values, count in (({"search": "kiosk 1"}, 4), ({"search": "9012"}, 1), ({"title": "Basic"}, 2), ({"row": 1}, 12),
                          ({"title": "Pro", "search": "zoo"}, 0), ({"search": "", "title": ""}, 14)):
        assert ask(**values)["count"] == count, f"{values}: {ask(**values)}"

    got = caller.get(f"my/invoice_lines/{bill.uuid}", download_format="csv")
    text = got.text
    assert text.startswith("\ufeff") or text.startswith("ï»¿"), f"Excel needs it for accents: {text[:20]!r}"
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeffï»¿"))))
    assert rows[0] == ["Name", "Plan", "Details", "Quantity", "First day", "Last day", "Price", "Amount", "Discount",
                       "Before tax", "Tax", "Currency"], f"{rows[0]}"
    assert len(rows) == 15 and rows[2] == ["Kiosk 1", "Pro", "serial number 9001", "1", "2037-02-01", "2037-02-28",
                                           "12.00", "12.00", "0.00", "12.00", "0.99", "USD"], f"all of them: {rows}"
    assert rows[1][0] == "'=Bistro 1" and rows[14][0] == "Zoo \"north\", gate 1", f"text is never a formula: {rows}"
    headers = {name.lower(): value for name, value in opts.client.last_response.headers.items()}
    assert headers["content-disposition"] == f"attachment; filename={bill.number}.csv", f"named after the bill: {headers}"


@th.django_unit_test("bill lines: who may open the bill may open its list, and nobody else")
def test_access(opts):
    w = _world(opts, "rows-who", auto_issue_days=0)
    plan, bills, groups = w.plan(1200, name="Pro", calendar_month=True), [], [w.group(), w.group()]
    for number, group in enumerate(groups):
        account = w.account(group)
        _fill(account, plan, 3, f"Shop {number}")
        bills.append(_bill(w, account))
    mine, other = bills
    draft = w.draft(mine.account)
    member, stranger = w.signed_in(w.member(groups[0], SEE)), w.signed_in(w.member(groups[1], SEE))
    assert member.get(f"my/invoice_lines/{mine.uuid}").json["count"] == 3, "their own"
    assert w.key(groups[0], SEE).get(f"my/invoice_lines/{mine.uuid}").json["count"] == 3, "and so may a key"
    for who, caller, row in (("another customer", stranger, mine), ("no permission", w.signed_in(w.member(groups[0])), mine),
                             ("the other bill", member, other), ("a draft", member, draft), ("staff", w.staff(), mine)):
        for more in ({}, {"download_format": "csv"}):
            assert bt.answer(caller.get(f"my/invoice_lines/{row.uuid}", **more)) == (404, "not_found"), f"{who} {more}"
    assert opts.client.get(f"/api/billing/my/invoice_lines/{mine.uuid}", headers={"Authorization": ""}).status_code in (
        401, 403), "nor somebody who is not signed in"

    got = w.staff("view_billing").get(f"invoice_lines/{mine.pk}")
    assert got.json["count"] == 3 and set(got.json["data"][0]) == ENTRY | {"line", "subscription"}, f"{got.json}"
    assert w.staff("view_billing").get(f"invoice_lines/{draft.pk}").json["count"] == 0, "staff see a draft too"
    local = w.signed_in(w.member(groups[0], "view_billing"))
    assert local.get(f"invoice_lines/{mine.pk}").status_code == 200, "staff of the group"
    for who, caller, row in (("staff of another group", local, other), ("a customer", member, mine)):
        for more in ({}, {"download_format": "csv"}):
            got = caller.get(f"invoice_lines/{row.pk}", **more)
            assert got.status_code == 403, f"{who} {more}: {got.status_code}"

    token = _token(mine)
    got = _guest(opts, token, search="shop 0", size=2).json
    assert (got["count"], len(got["data"]), set(got["data"][0])) == (3, 2, ENTRY), f"{got}"
    for private in (mine.uuid, mine.account.uuid, other.number, "Shop 1"):
        assert private not in str(got), f"whoever holds the link is told {private}"
    got = _guest(opts, "x" * 43)
    assert (got.status_code, got.json.get("error_code")) == (404, "not_found"), f"a wrong link: {got.json}"
    got = _guest(opts, token, invoice=other.pk)
    assert (got.status_code, got.json["error_code"]) == (400, "invalid_field"), f"it is for one bill: {got.json}"
    got = opts.client.post("/api/billing/guest/lines", {"token": token, "download_format": "csv"},
                           headers={"Authorization": ""})
    assert got.text.count("Shop 0") == 3 and "Shop 1" not in got.text, f"{got.text}"
