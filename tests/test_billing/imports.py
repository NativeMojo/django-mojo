"""Invoices that another system sent already: they come in once, as they were, and quietly."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt

DAY = datetime.timedelta(days=1)
PLACE = {"line1": "1 Dock Road", "city": "Northport", "region": "NO", "country": "XA"}


def _values(number="1042", **values):
    """Two readers, a free cable and shipping: 270.50 in all."""
    return {"number": number, "issued_on": "2026-01-15", "due_on": "2026-02-14", "lines": [
        {"description": "Reader", "quantity": 2, "unit_amount": 12500, "accounting_code": "4000"},
        {"description": "Cable", "quantity": 2, "unit_amount": 0}],
        "shipping": {"name": "Ground", "amount": 2050}, "ship_to": PLACE, "total_amount": 27050,
        "reference": "ORDER-7", **values}


def _import(account, number="1042", **values):
    from mojo.apps.billing.services import invoices
    return invoices.import_issued(account, **_values(number, **values))


def _plain(account, number, amount=100, **values):
    """One line, no shipping."""
    return _import(account, number, lines=bt.lines(amount), shipping=None, total_amount=amount, **values)


def _kinds(account):
    from mojo.apps.billing.models import BillingEvent
    return list(BillingEvent.objects.filter(account=account).order_by("pk").values_list("kind", flat=True))


@th.django_unit_test("import: the invoice is here as it was sent, and it is owed")
def test_as_it_was(opts):
    from mojo.apps.billing.models import BillingEvent
    w = bt.World(opts, "imp-same", payment_instructions="Pay by wire")
    account = w.account(billing_address=PLACE, po_number="PO of today")
    before = _kinds(account)
    bill = bt.fresh(_import(account, " 1042 ", po_number="PO 9", customer_note="Thanks"))
    assert (bill.state, bill.number, bill.issued_on, bill.due_on) == (
        "issued", "1042", datetime.date(2026, 1, 15), datetime.date(2026, 2, 14)), "its own number and days"
    assert (bill.subtotal_amount, bill.shipping_amount, bill.discount_amount, bill.tax_amount, bill.total_amount,
            bill.balance_amount) == (25000, 2050, 0, 0, 27050, 27050), "all of it is owed"
    assert (bill.reference, bill.po_number, bill.customer_note, bill.ship_to) == (
        "ORDER-7", "PO 9", "Thanks", PLACE), "and what it said"
    assert [(row.kind, row.description, str(row.quantity.normalize()), row.unit_amount, row.net_amount)
            for row in bill.lines.order_by("position")] == [
        ("item", "Reader", "2", 12500, 25000), ("item", "Cable", "2", 0, 0),
        ("shipping", "Ground", "1", 2050, 2050)], "line by line"
    assert (bill.bill_to["name"], bill.bill_to["address"], bill.issued_by_profile["name"], bill.payment_instructions,
            bill.shown_status()) == ("Customer", PLACE, "Issuer", "Pay by wire", "overdue"), "ready to print and to pay"
    assert _import(w.account(), "1043", po_number="").po_number == "", "never the customer's number of today"
    assert _kinds(account) == before + ["invoice.imported"], "one event, and not that of a new invoice"
    event = BillingEvent.objects.get(invoice=bill)
    assert event.data == {"number": "1042", "total_amount": 27050}, f"{event.data}"
    bt.assert_books(account)


@th.django_unit_test("import: what does not fit is refused, and nothing is kept")
def test_refused(opts):
    from mojo.apps.billing.models import Invoice
    w = bt.World(opts, "imp-no")
    account = w.account()
    for why, values in (
            ("another total", {"total_amount": 27049}), ("no total", {"total_amount": None}),
            ("no number", {"number": " "}), ("no day", {"issued_on": None}), ("no due date", {"due_on": None}),
            ("due before it was issued", {"due_on": "2026-01-14"}), ("no lines", {"lines": []}),
            ("shipping without a name", {"shipping": {"amount": 2050}}),
            ("a shipping option of ours", {"shipping": {"option": "ground"}})):
        assert bt.refusal(_import, account, **values) == "invalid_field", why
    assert not Invoice.objects.filter(account=account).exists(), "nothing was saved"


@th.django_unit_test("import: a number comes in once for each business, also when two do it together")
def test_once(opts):
    w = bt.World(opts, "imp-once")
    group, key = w.group(), bt.new_key()
    account, other = w.account(group), w.account()
    bill = _import(account, key=key)
    assert _import(account, key=key).pk == bill.pk, "the same request again is the same invoice"
    for why, where, number in (("again", account, "1042"), ("for somebody else", other, "1042"),
                               ("with spaces", account, "1042 ")):
        assert bt.refusal(_import, where, number) == "already_exists", why
    ours = w.issued(account)
    assert bt.refusal(_import, other, ours.number) == "already_exists", "a number that we gave out"
    accounts = [w.account() for _ in range(4)]
    got = bt.at_once(4, lambda n: _import(accounts[n], "2000").number)
    assert sorted(got) == ["2000"] + ["already_exists"] * 3, f"one of four: {got}"
    assert _import(w.account(issuer=w.new_issuer())).number == "1042", "another business has its own"
    assert _import(w.account(group, mode="test")).number == "1042", "and so do test records"


@th.django_unit_test("import: our own numbers go on, and pass over one that came in")
def test_series(opts):
    w = bt.World(opts, "imp-series")
    account = w.account()
    assert w.issued(account).number == "INV-00001", "ours"
    for number in ("9000", "INV-00002", "INV-00003", "INV-00005"):
        _plain(account, number)
    got = [w.issued(account).number for _ in range(3)]
    assert got == ["INV-00004", "INV-00006", "INV-00007"], f"none twice, and none is left out: {got}"
    accounts = [w.account() for _ in range(4)]
    got = bt.at_once(4, lambda n: _plain(accounts[n], "INV-00008").number if n % 2 else w.issued(accounts[n]).number)
    assert len(set(got) - {"already_exists"}) == 4 - got.count("already_exists"), f"at the same time: {got}"
    assert "INV-00008" in got, f"somebody has it: {got}"


@th.django_unit_test("import: only what is on the bill, whatever the business and the customer have today")
def test_nothing_is_added(opts):
    from mojo.apps.billing.models import TaxRecord
    from mojo.apps.billing.services import credits, discounts, invoices, pending
    w = bt.World(opts, "imp-only", tax="fake", terms_days=30)
    account = w.account(mode="test", billing_address=PLACE)
    discounts.add_discount(account, name="Off", percent_bps=1000, reason="x")
    waits = pending.add_pending(account, "Overage", 500, reason="x")
    bill = bt.fresh(_import(account))
    assert (bill.total_amount, bill.tax_amount, bill.tax_status, bill.discounts) == (27050, 0, "", []), \
        "no tax and no discount"
    assert bt.fresh(waits).line_id is None, "a charge still waits"
    credits.credit(bill, "Late", lines=[{"line": bill.lines.first().pk, "amount": 1000}])
    invoices.undo_import(_import(account, "1043"), "Wrong customer")
    told = TaxRecord.objects.filter(invoice__account=account)
    assert not told.exists(), "no tax service hears of it"
    w.issued(account)
    assert told.exists(), "as it does of a bill of ours"
    bt.assert_books(account)


@th.django_unit_test("import: its pay page has the way back to the project")
def test_way_back(opts):
    from mojo.apps.billing.models import Invoice, IssuerProfile
    from mojo.apps.billing.services import links
    w = bt.World(opts, "imp-back")
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(return_origins=["https://shop.example.com"])
    w.issuer.refresh_from_db()
    group = w.group()
    account, key = w.account(group), bt.new_key()
    back = {"back_url": "https://shop.example.com/?group=1#/orders/7", "back_label": "Back to your order"}
    bill = _import(account, key=key, **back)
    assert (bt.fresh(bill).back_url, bt.fresh(bill).back_label) == tuple(back.values()), "it is on the invoice"
    _, url = links.make(bt.fresh(bill), page="https://shop.example.com/pay")
    got = opts.client.post("/api/billing/guest/invoice", {"token": url.split("#")[1]}, headers={"Authorization": ""})
    assert got.json["data"]["back"] == {"url": back["back_url"], "label": back["back_label"]}, f"{got.json}"
    assert _import(account, key=key, **back).pk == bill.pk, "a repeat"
    assert bt.refusal(_import, account, key=key) == "idempotency_conflict", "the same key without it"
    assert bt.refusal(_import, account, "1043", back_url="https://other.example.com/") == "invalid_field", \
        "only a page of the issuer"
    staff = w.key(group, "manage_billing")
    for name, value in back.items():
        got = staff.post("invoice/import", {
            "account": account.pk, "idempotency_key": bt.new_key(), **_values("1043"), name: value})
        assert bt.answer(got) == (400, "invalid_field"), f"REST does not take {name}: {got.json}"
    assert Invoice.objects.filter(account=account).count() == 1, "nothing else came in"


@th.django_unit_test("import: several of one account come in together or not at all, while others are billed")
def test_all_or_nothing(opts):
    import time
    from django.db import transaction
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "imp-batch")
    account, other = w.account(), w.account()
    taken = _plain(other, "4")
    drafts = [w.draft(each) for each in (account, other, account, other)]

    def together():
        with transaction.atomic():
            rows = []
            for number in "1234":
                rows.append(_plain(account, number))
                time.sleep(0.05)        # the others wait for their number
            return rows

    def both(index):
        return together() if index == 0 else invoices.issue(drafts[index - 1]).state
    assert bt.refusal(together) == "already_exists", "the last number is taken"
    assert not Invoice.objects.filter(account=account, state="issued").exists(), "so none came in"
    invoices.undo_import(taken, "Wrong customer")
    rows, *states = bt.at_once(5, both)
    assert states == ["issued"] * 4, f"nobody was cancelled: {states}"
    assert [row.number for row in rows] == list("1234"), f"{rows}"
    with transaction.atomic():
        for row in rows:
            invoices.undo_import(row, "Wrong customer")
    bt.assert_books(account)
    assert not Invoice.objects.filter(account=account, number__in="1234").exists(), "and out together"


@th.django_unit_test("import: no email, and never a reminder, however late it is")
def test_quiet(opts):
    from mojo.apps.billing.models.notice import KINDS
    from mojo.apps.billing.services import autopay, invoices, payments, schedule
    w = bt.World(opts, "imp-quiet", reminder_days=[-3, 0, 7])
    account = w.account(mode="test")
    w.save_method(w.provider(), account)
    w.agree(account)
    today = w.issuer.local_day()
    late = _plain(account, "1", issued_on="2026-01-01", due_on="2026-01-31")
    soon = _plain(account, "2", issued_on=today - DAY, due_on=today + DAY * 20)
    assert not {"invoice.imported"} & set(KINDS), "no email is about it"
    schedule.count_anew(w.issuer)               # the business chose other days
    payments.return_payment(w.pay(account, 100, late), "Bounced")
    for days in range(0, 40):
        schedule.remind(account.pk, today + DAY * days)
    assert "account.reminder_due" not in _kinds(account), "nobody is reminded"
    assert not schedule.over().filter(account=account).exists(), "and it is not on the list to follow up"
    for bill in (late, soon):
        bill = bt.fresh(bill)
        assert (bill.remind_from, bill.remind_on, autopay.will_charge(bill), bill.autopay_state) == (
            None, None, None, ""), f"{bill.number}: no reminder, and autopay leaves it"
    assert invoices.status(soon).status == "open", "it is an open bill all the same"


@th.django_unit_test("import: it is paid, credited and replaced like any other")
def test_like_any_other(opts):
    from mojo.apps.billing.services import credits, invoices, replacements
    w = bt.World(opts, "imp-any")
    account = w.account()
    bill = _import(account)
    w.pay(account, 20000, bill)
    assert (bt.fresh(bill).balance_amount, bt.fresh(bill).shown_status()) == (7050, "overdue"), "a part is paid"
    credits.credit(bill, "Late", lines=[{"line": bill.lines.first().pk, "amount": 50}])
    w.pay(account, 7000, bill)
    assert bt.fresh(bill).shown_status() == "paid", "and then all of it"
    second = _import(account, "1043")
    draft = replacements.start(second, ship_to={**PLACE, "city": "Southport"})
    assert (draft.total_amount, draft.shipping_amount) == (27050, 2050), "the same prices, and the same shipping"
    new = invoices.issue(draft, reason="Moved")
    assert (new.number, new.balance_amount) == ("INV-00001", 27050), "the new one has our number"
    assert bt.fresh(second).shown_status() == "credited", "in place of the old one"
    bt.assert_books(account)


@th.django_unit_test("import: a mistake is undone, also when it was paid, and the number can come in again")
def test_undo_and_again(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import credits, invoices, payments
    w = bt.World(opts, "imp-undo")
    wrong, right = w.account(), w.account()
    first = _import(wrong)
    paid = w.pay(wrong, 30000, first)
    assert bt.refusal(invoices.void, first, "Order canceled") == "wrong_state", "void has another meaning"
    invoices.undo_import(first, "Wrong customer")
    first, paid = bt.fresh(first), bt.fresh(paid)
    assert (first.state, first.number, first.imported_number()) == ("void", None, "1042"), "its number is free"
    assert (paid.state, paid.unused_amount, bt.fresh(wrong).credit_amount) == ("cleared", 30000, 30000), \
        "what was paid is credit, and not returned"
    assert _kinds(wrong)[-1] == "invoice.import_undone", f"an event of its own: {_kinds(wrong)}"
    event = BillingEvent.objects.get(invoice=first, kind="invoice.import_undone")
    assert (event.reason, event.data["number"]) == ("Wrong customer", "1042"), f"{event.data}"
    second = _import(right)
    assert (second.number, second.balance_amount) == ("1042", 27050), "the right customer has it now"
    again = _import(wrong, "1024")
    payments.use_credit(again)
    assert bt.fresh(again).shown_status() == "paid", "and the credit pays another one"
    for account in (wrong, right):
        bt.assert_books(account)

    credits.credit(second, "x", lines=[{"line": second.lines.first().pk, "amount": 5}])
    ours, draft = w.issued(right), w.draft(right)
    for why, invoice in (("it has a credit note", second), ("it is undone already", first), ("it is ours", ours),
                         ("it is a draft", draft)):
        assert bt.refusal(invoices.undo_import, invoice, "x") == "wrong_state", why
    assert bt.refusal(invoices.undo_import, again) == "invalid_field", "somebody has to say why"
    invoices.void(ours, "x")
    invoices.void(draft, "x")
    assert (bt.fresh(ours).number, bt.fresh(draft).number) == ("INV-00001", None), "void is as it was for ours"


@th.django_unit_test("import: over REST, for staff who can make an invoice there")
def test_rest(opts):
    from mojo.apps.billing.models import Invoice
    w = bt.World(opts, "imp-rest")
    group = w.group()
    account = w.account(group)
    body = {"account": account.pk, "idempotency_key": bt.new_key(), **_values()}
    for who, caller in (
            ("a customer", w.signed_in(w.member(group, "view_account_billing", "pay_account_billing"))),
            ("a bookkeeper", w.staff("record_payments", "view_billing")),
            ("staff of another group", w.signed_in(w.member(w.group(), *bt.STAFF))),
            ("a key of another group", w.key(w.group(), *bt.STAFF))):
        assert caller.post("invoice/import", body).status_code in (403, 404), f"{who} must not import"
    boss = w.staff("manage_billing")
    for why, values, expected in (
            ("no request ID", {"idempotency_key": None}, (400, "idempotency_key_required")),
            ("a field that is not there", {"tax_amount": 5}, (400, "invalid_field")),
            ("a discount", {"discounts": []}, (400, "invalid_field")),
            ("another total", {"total_amount": 1}, (400, "invalid_field"))):
        got = boss.post("invoice/import", {**body, **values})
        assert bt.answer(got) == expected, f"{why}: {got.status_code} {got.json}"
    assert not Invoice.objects.filter(account=account).exists(), "nothing yet"
    made = boss.post("invoice/import", body)
    assert made.status_code == 200, f"{made.json}"
    data = made.json["data"]
    assert (data["number"], data["issued_on"], data["due_on"], data["status"], data["balance_amount"],
            len(data["lines"])) == ("1042", "2026-01-15", "2026-02-14", "overdue", 27050, 3), f"{data}"
    assert data["imported_number"] == "1042", "staff see that it came from elsewhere"
    assert boss.post("invoice/import", body).json["data"]["id"] == data["id"], "sent twice, made once"
    again = boss.post("invoice/import", {**body, "idempotency_key": bt.new_key()})
    assert bt.answer(again) == (409, "already_exists"), f"{again.json}"
    key = w.key(group, "manage_billing").post(
        "invoice/import", {**body, "idempotency_key": bt.new_key(), "number": "1043"})
    assert key.status_code == 200, f"the group's own key may, for its own accounts: {key.json}"
    path, undo = f"invoice/{data['id']}", {"undo_import": bt.action(Invoice.objects.get(pk=data["id"]), reason="x")}
    assert w.signed_in(w.member(w.group(), *bt.STAFF)).post(path, undo).status_code in (403, 404), "nor undo it"
    undone = boss.post(path, undo).json["data"]
    assert (undone["status"], undone["number"], undone["imported_number"]) == ("void", None, "1042"), f"{undone}"


@th.django_unit_test("import: its own customer sees it, and nobody else")
def test_customer(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "imp-mine")
    group = w.group()
    bill = _import(w.account(group))
    mine = w.signed_in(w.member(group, "view_account_billing"))
    other = w.signed_in(w.member(w.group(), "view_account_billing"))

    def numbers(caller):
        return [row["number"] for row in caller.get("my/invoices").json["data"]]
    assert (numbers(mine), numbers(other)) == (["1042"], []), "in the list of its own customer"
    assert other.get(f"my/invoice/{bill.uuid}").status_code == 404, "not for another one"
    invoices.undo_import(bill, "Wrong customer")
    assert numbers(mine) == [], "one that was a mistake is gone"
