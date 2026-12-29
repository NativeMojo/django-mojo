"""Documents as records of a QuickBooks Online company. The company is a stand-in."""
import copy
import datetime

from testit import helpers as th
from tests.test_billing import _accounting_suite as suite
from tests.test_billing import _helpers as bt
from tests.test_billing._quickbooks_stand_in import ACCOUNTS, POSTS_TO, Office, StandIn, cents, ref

NORTH = {"country": "XA", "region": "NO"}
RATES = [{"region": "XA-NO", "name": "Sales tax", "percent": "8.25"},
         {"region": "XA-NO", "category": "delivery", "name": "Sales tax", "percent": "0",
          "zero_reason": "product_exempt"}]


def _bill_line(amount, item, words, **priced):
    return {"DetailType": "SalesItemLineDetail", "Amount": amount, "Description": words,
            "SalesItemLineDetail": {"ItemRef": {"value": item}, "TaxCodeRef": {"value": "NON"}, **priced}}


def _entry_line(side, amount, account, customer=None):
    entity = {"Entity": {"Type": "Customer", "EntityRef": {"value": customer}}} if customer else {}
    return {"DetailType": "JournalEntryLineDetail", "Amount": amount, "JournalEntryLineDetail": {
        "PostingType": side, "AccountRef": {"value": POSTS_TO[account]}, **entity}}


def _payout(w, provider, name, arrives_on, *items):
    """A payout of (kind, gross, fee) items."""
    from mojo.apps.billing.models import Payout, PayoutItem
    from mojo.apps.billing.services import ledger
    payout = Payout.objects.create(
        provider=provider, provider_ref=name, amount=sum(gross - fee for _, gross, fee in items),
        currency="USD", status="paid", contents="complete", arrives_on=arrives_on)
    PayoutItem.objects.bulk_create([PayoutItem(
        payout=payout, provider_ref=str(i), kind=kind, gross_amount=gross, fee_amount=fee,
        net_amount=gross - fee) for i, (kind, gross, fee) in enumerate(items)])
    ledger.record(None, issuer_id=w.issuer.pk, kind="payout.paid", data={"payout": payout.pk, "mode": "test"})


def _card(w, sandbox, bill):
    from mojo.apps.billing.services import attempts
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "succeeded")
    return attempts.sync(attempt)


class Driver:
    """The shared checks see a document as sent only while the record there says the same."""

    def __init__(self, office):
        self.office, self.sent = office, []
        self.connector = self.at("test")

    def at(self, mode):
        from mojo.apps.billing.services.accounting.quickbooks import QuickBooksConnector
        sent = self.sent

        class Watched(QuickBooksConnector):
            def _send(self, document):
                sent.append((copy.deepcopy(document), super()._send(document)))
                return sent[-1][1]
        return Watched(mode=mode, ref=str(self.office.row.pk), row=self.office.row, transport=self.office.qbo)

    def add_older(self, number, total_amount):
        self.office.qbo.add_invoice(number, total_amount)

    def read(self):
        found = {document.reference: document for document, remote in self.sent if self._same(document, remote)}
        return list(found.values())

    def _same(self, document, remote):
        kinds = {"invoice": "Invoice", "void": "CreditMemo", "credit_note": "CreditMemo", "payment": "Payment"}
        record = kinds.get(document.kind, "JournalEntry")
        row = self.office.qbo.records[record][remote]
        if row["TxnDate"] != document.date or document.reference not in row["PrivateNote"]:
            return False
        if record == "JournalEntry":
            top = {"payout": "bank"}.get(document.kind, "receivable")
            moved = self.office.qbo.moves
            return sum(m[3] for m in moved if m[0] == remote and m[1] == POSTS_TO[top]) == document.total_amount
        lines = [cents(line["Amount"]) for line in row.get("Line", ())]
        return cents(row["TotalAmt"]) == abs(document.total_amount) and (
            record == "Payment" or lines == [abs(line.amount) for line in document.lines])


@th.django_unit_test("quickbooks: it does what every accounting connector must do")
def test_suite(opts):
    for i, check in enumerate(suite.CHECKS):        # a company of its own for each business
        check(Driver(Office(opts, f"qbo-suite-{i}")), bt.World(opts, f"qbo-suites-{i}"))


@th.django_unit_test("quickbooks: an invoice says who, when, what for, and how each amount was made")
def test_invoice(opts):
    from mojo.apps.billing.services import invoices
    office = Office(opts, "qbo-bill")
    w, account = office.w, office.account()
    suite._options(w)
    bill = suite._order(w, account, po_number="PO 7", reference="Lobby")
    office.run()
    (row,) = office.qbo.made("Invoice")
    sent = next(fields for name, fields in office.qbo.calls if name == "create Invoice")
    link = office.links().get()
    assert (link.status, link.remote_ref) == ("sent", row["Id"]), f"its ID there is kept: {link.__dict__}"
    assert sent["params"] == {"requestid": f"{link.event.uuid}-0", "minorversion": "75"}, f"{sent['params']}"
    (customer,) = office.qbo.made("Customer")
    assert sent["json"] == {
        "DocNumber": bill.number, "CustomerRef": {"value": customer["Id"]}, "TxnDate": bill.issued_on.isoformat(),
        "DueDate": bill.due_on.isoformat(),
        "PrivateNote": f"Billing invoice {bill.number}; PO PO 7; project Lobby; ref {link.event.uuid}",
        "Line": [
            _bill_line(90.0, "31", "Kiosk; 2 x 50.00; less 10.00 (Order)"),
            _bill_line(18.0, "34", "Stand; 1 x 20.00; less 2.00 (Order)"),
            _bill_line(13.5, "36", "Overage; 1.5 x 10.00; less 1.50 (Usage)"),
            _bill_line(7.5, "32", "Ground", Qty=1.0, UnitPrice=7.5)]}, f"the invoice: {sent['json']}"
    assert customer["DisplayName"] == "Harbor Kiosks" and "PrimaryEmailAddr" not in customer, \
        f"the customer has no email address, so nothing is mailed from there: {customer}"
    suite._order(w, account, {"option": "free"})
    office.run()
    assert office.qbo.made("Invoice")[1]["Line"][-1] == _bill_line(0.0, "32", "Free; 1 x 7.50; 7.50 waived"), \
        "free shipping still says what it would cost"
    invoices.issue(invoices.create_invoice(account, [
        {"description": "Support", "quantity": "2.25", "unit_amount": 3333}]))
    office.run()
    assert office.qbo.made("Invoice")[2]["Line"] == [_bill_line(74.99, "34", "Support; 2.25 x 33.33")], \
        "a price that was only rounded is not for a part of the time"


@th.django_unit_test("quickbooks: a part of a month has its own amount and not the price of all of it")
def test_part_month(opts):
    from mojo.apps.billing.services import invoices
    office = Office(opts, "qbo-month")
    account = office.account()
    bill = suite._part_month(office.w, account)
    invoices.void(bill, "Wrong plan")
    office.run()
    (row,), (void,) = office.qbo.made("Invoice"), office.qbo.made("CreditMemo")
    part, whole = row["Line"]
    assert part["Amount"] == 70.26 and part["Description"].endswith("1 x 99.00; for part of the time 70.26"), f"{part}"
    assert (whole["Amount"], whole["SalesItemLineDetail"]["Qty"], whole["SalesItemLineDetail"]["UnitPrice"]) == (
        99.0, 1.0, 99.0), f"a whole month is one at its price: {whole}"
    assert void["Line"] == row["Line"], f"what is void has the same lines, on a credit memo: {void['Line']}"
    assert void["DocNumber"] == f"VOID {bill.number}", f"it names the invoice: {void['DocNumber']}"
    assert office.qbo.balance("receivable") == 0, "together they are nothing"


@th.django_unit_test("quickbooks: a tax is a line on the tax product, for each rate, and nothing is added to it")
def test_tax(opts):
    from mojo.apps.billing.services import credits, invoices
    office = Office(opts, "qbo-tax", tax="fixed")
    account = office.account(billing_address={"country": "XA", "region": "SO"}, shipping_address=NORTH)
    bill = invoices.issue(invoices.create_invoice(account, [
        {"description": "Stand", "quantity": 1, "unit_amount": 10000, "accounting_code": "4000"},
        {"description": "Setup", "kind": "charge", "quantity": 1, "unit_amount": 2000}]))
    credits.credit(bill, "Late", lines=[{"line": bill.lines.first().pk, "amount": 4000}])
    office.run()
    (row,), (note,) = office.qbo.made("Invoice"), office.qbo.made("CreditMemo")
    assert row["Line"][2:] == [_bill_line(8.25, "33", "Sales tax 8.25%"), _bill_line(2.0, "33", "Sales tax 10%")], \
        f"each rate has a line: {row['Line']}"
    assert row["TotalAmt"] == 130.25, f"QuickBooks added no tax of its own: {row}"
    assert note["Line"] == [_bill_line(40.0, "31", "Stand"), _bill_line(3.3, "33", "Sales tax 8.25%")], \
        f"a credit gives its tax back too: {note['Line']}"
    assert office.qbo.balance("19") == -695, "8.25 and 2.00, less 3.30"


@th.django_unit_test("quickbooks: a long invoice number keeps its void apart by our reference")
def test_long_numbers(opts):
    from mojo.apps.billing.services import invoices
    office = Office(opts, "qbo-long", invoice_prefix="ABCDEFGHIJ-")
    first, second = (office.w.issued(office.account()) for _ in range(2))
    assert len(f"VOID {first.number}") > 21, f"or this proves nothing: {first.number}"
    for bill in (first, second):
        invoices.void(bill, "Typed twice")
    office.run()
    links = {link.event.uuid[:21] for link in office.links(event__kind="invoice.voided")}
    assert {row["DocNumber"] for row in office.qbo.made("CreditMemo")} == links and len(links) == 2, \
        "a number that was cut would be the same for both"
    assert all(first.number in row["PrivateNote"] or second.number in row["PrivateNote"]
               for row in office.qbo.made("CreditMemo")), "the note says which invoice"


@th.django_unit_test("quickbooks: a payment is all of the money, linked to the invoices it paid")
def test_payment(opts):
    office = Office(opts, "qbo-pay")
    w, account = office.w, office.account()
    sandbox = w.provider()
    first, second = w.issued(account, 100), w.issued(account, 200)
    w.pay(account, 500, first, second, reference="CHK 9")
    _card(w, sandbox, w.issued(account, 5000))
    office.run()
    assert set(office.states()) == {"sent"}, f"{list(office.links().values_list('error', flat=True))}"
    one, two, three = office.qbo.made("Invoice")
    check, card = office.qbo.made("Payment")
    assert (check["TxnDate"], check["TotalAmt"], ref(check, "DepositToAccountRef"), check["PaymentRefNum"]) == (
        "2026-12-01", 5.0, POSTS_TO["manual"], "CHK 9"), f"a check: {check}"
    assert check["Line"] == [
        {"Amount": 1.0, "LinkedTxn": [{"TxnId": one["Id"], "TxnType": "Invoice"}]},
        {"Amount": 2.0, "LinkedTxn": [{"TxnId": two["Id"], "TxnType": "Invoice"}]}], f"what it paid: {check}"
    assert check["UnappliedAmt"] == 2.0, "and the rest is the customer's credit"
    assert (card["TotalAmt"], ref(card, "DepositToAccountRef")) == (50.0, POSTS_TO["clearing"]), \
        f"a card payment waits at the provider: {card}"
    assert [row["Balance"] for row in (one, two, three)] == [0, 0, 0], "every invoice is paid"
    assert f"for {first.number}, {second.number}; payment CHK 9" in check["PrivateNote"], f"{check['PrivateNote']}"


@th.django_unit_test("quickbooks: what a person did to an invoice there does not stop its payment")
def test_payment_links(opts):
    office = Office(opts, "qbo-link")
    w, account = office.w, office.account()
    bills = [w.issued(account, 1000) for _ in range(4)]
    office.run()
    paid, part, gone, moved = office.qbo.made("Invoice")
    paid["Balance"], part["Balance"] = 0, 4.0
    office.qbo.delete("Invoice", gone["Id"])
    moved["CustomerRef"] = {"value": office.qbo.add("Customer", DisplayName="Somebody")["Id"]}
    w.pay(account, 4000, *bills)
    office.run()
    (payment,) = office.qbo.made("Payment")
    assert payment["TotalAmt"] == 40.0 and set(office.states()) == {"sent"}, "the money arrives whole"
    assert payment["Line"] == [{"Amount": 4.0, "LinkedTxn": [{"TxnId": part["Id"], "TxnType": "Invoice"}]}], \
        f"linked to no more than is open, and to none that is gone, paid or another customer's: {payment['Line']}"


@th.django_unit_test("quickbooks: a payment that somebody entered there too is not booked twice")
def test_paid_there(opts):
    from mojo.apps.billing.services import payments
    from mojo.apps.billing.services.accounting import queue
    office = Office(opts, "qbo-twice")
    w, qbo, account = office.w, office.qbo, office.account()
    older = qbo.add_invoice("1042", 1000)
    typed = qbo.add_payment(older, 1000)
    w.pay(account, 1000, w.imported(account, "1042", 1000))
    office.run()
    assert office.error() == f"Invoice 1042 has a payment there, with ID {typed['Id']}, that billing did not " \
        "send. If it is this one, mark this one as booked. If not, enter this one there and then mark it.", \
        f"{office.error()}"
    queue.booked(office.links(status="failed").get())
    bill = w.issued(account, 1000)
    office.run()
    assert not qbo.made("Payment") and set(office.states()) == {"sent"}, "it is there once, and the next bill goes"
    first = w.pay(account, 1000, bill)
    office.run()
    payments.return_payment(first, "Bounced", key=bt.new_key())
    w.pay(account, 1000, bill)
    office.run()
    assert set(office.states()) == {"sent"}, f"{list(office.links().values_list('error', flat=True))}"
    assert [row["UnappliedAmt"] for row in qbo.made("Payment")] == [0, 10.0], \
        "after one of ours came back, the next is money again"
    customer = ref(older, "CustomerRef")
    assert qbo.balance("receivable", customer) == _owed(account) - 1000 == -1000, \
        "the older bill itself was never posted here, only its payment"
    second = office.account("Second")
    bill = w.issued(second, 1000)
    office.run()
    typed = qbo.add_payment(qbo.made("Invoice")[-1], 400)
    w.pay(second, 400, (bill, 400))
    office.run()
    assert f"with ID {typed['Id']}, that billing did not send" in office.error(), "a part that is there too"
    queue.booked(office.links(status="failed").get(), typed["Id"])
    w.pay(second, 600, bill)
    office.run()
    assert set(office.states()) == {"sent"} and qbo.made("Invoice")[-1]["Balance"] == 0, "then the rest is new"


@th.django_unit_test("quickbooks: a credit that was matched to an invoice there does not stop its payment")
def test_credit_matched(opts):
    from mojo.apps.billing.services import credits, invoices
    office = Office(opts, "qbo-credit")
    w, qbo, account = office.w, office.qbo, office.account()
    first, second = w.issued(account, 1000), w.issued(account, 10000)
    invoices.void(first, "Not needed")
    office.run()
    qbo.match_credit(qbo.made("Invoice")[1], 1000)
    w.pay(account, 10000, second)
    office.run()
    payment = qbo.made("Payment")[0]
    assert set(office.states()) == {"sent"}, f"{list(office.links().values_list('error', flat=True))}"
    assert (payment["TotalAmt"], payment["Line"][0]["Amount"]) == (100.0, 90.0), "all the money, linked to what is open"
    assert qbo.balance("receivable", ref(payment, "CustomerRef")) == 0 == _owed(account), "nobody owes anything"


@th.django_unit_test("quickbooks: goodwill, a returned payment and a payout are entries that balance")
def test_entries(opts):
    from mojo.apps.billing.services import payments
    office = Office(opts, "qbo-entry")
    w, account = office.w, office.account()
    provider = w.provider().row
    w.pay(account, 100, w.issued(account, 60), method_kind="goodwill", reason="Outage for Pat")
    payments.return_payment(w.pay(account, 70, w.issued(account, 70)), "Bounced")
    _payout(w, provider, "po_1", datetime.date(2026, 12, 4), ("payment", 5000, 175), ("refund", -2000, 0))
    _payout(w, provider, "po_2", datetime.date(2026, 12, 5), ("fee", -300, 0), ("other", -50, 5))
    office.run()
    (customer,) = office.qbo.made("Customer")
    goodwill, back, payout, below = office.qbo.made("JournalEntry")
    assert goodwill["Line"] == [_entry_line("Credit", 1.0, "receivable", customer["Id"]),
                                _entry_line("Debit", 1.0, "goodwill")], f"goodwill is a cost: {goodwill['Line']}"
    assert back["Line"] == [_entry_line("Debit", 0.7, "receivable", customer["Id"]),
                            _entry_line("Credit", 0.7, "manual")], f"they owe it again: {back['Line']}"
    assert payout["Line"] == [
        _entry_line("Debit", 28.25, "bank"), _entry_line("Credit", 50.0, "clearing"),
        _entry_line("Debit", 20.0, "clearing"), _entry_line("Debit", 1.75, "fees")], \
        f"what arrived in the bank, with its fees: {payout['Line']}"
    assert below["Line"] == [
        _entry_line("Credit", 3.55, "bank"), _entry_line("Debit", 0.5, "clearing"),
        _entry_line("Debit", 3.05, "fees")], f"and one that the provider took: {below['Line']}"
    for row in (goodwill, back, payout, below):
        link = office.links(remote_ref=row["Id"]).get()
        assert row["DocNumber"] == link.event.uuid[:21] and row["PrivateNote"].endswith(link.event.uuid), f"{row}"
    assert "Pat" not in goodwill["PrivateNote"], f"why it was given stays with us: {goodwill['PrivateNote']}"
    assert (payout["TxnDate"], "provider po_1" in payout["PrivateNote"]) == ("2026-12-04", True), f"{payout}"


@th.django_unit_test("quickbooks: a whole story of two customers, and what the books say after each step")
def test_story(opts):
    from mojo.apps.billing.services import attempts, credits, invoices, refunds
    office = Office(opts, "qbo-story", tax_provider="fixed", tax_rates=RATES)
    w, qbo = office.w, office.qbo
    sandbox = w.provider()
    w.option("ground", amount=1000, accounting_code="4900", tax_category="delivery")
    one, two = office.account("One", billing_address=NORTH, shipping_address=NORTH), office.account(
        "Two", billing_address={"country": "XA", "region": "ZZ"})
    story = []

    def step():
        assert office.run() is None and set(office.states()) == {"sent"}, \
            f"step {len(story) + 1}: {list(office.links().values_list('status', 'error'))}"
        customer = qbo.made("Customer")[0]["Id"]
        story.append((qbo.balance("receivable", customer), qbo.balance("clearing")))

    bill = invoices.issue(invoices.create_invoice(one, [
        {"description": "Kiosk", "quantity": 1, "unit_amount": 10000, "accounting_code": "4000"}],
        shipping={"option": "ground"}))
    assert bill.total_amount == 11825, f"100.00, shipping 10.00 and tax 8.25: {bill.total_amount}"
    step()
    attempt = _card(w, sandbox, bill)
    step()
    _payout(w, sandbox.row, "po_1", datetime.date(2026, 12, 4), ("payment", 11825, 373))
    step()
    credits.credit(bill, "Late", lines=[{"line": bill.lines.first().pk, "amount": 2000}])
    step()
    refunds.send(refunds.create(attempt.payment, "Late", bt.new_key()))
    step()
    dispute = sandbox.dispute(attempt.provider_ref, 9660)
    attempts.sync(attempt)
    step()
    _card(w, sandbox, w.issued(two, 20000))
    step()
    _payout(w, sandbox.row, "po_2", datetime.date(2026, 12, 11), ("payment", 20000, 610), ("refund", -2165, 0),
            ("return", -9660, 1500))
    step()
    assert (qbo.balance("bank"), qbo.balance("fees")) == (17517, 2483), "114.52 and 60.65 arrived, and the fees"
    sandbox.settle_dispute(dispute, "won")
    attempts.sync(attempt)
    _payout(w, sandbox.row, "po_3", datetime.date(2026, 12, 18), ("return", 9660, 0))
    step()
    assert story == [(11825, 0), (0, 11825), (0, 0), (-2165, 0), (0, -2165), (9660, -11825), (9660, 8175),
                     (9660, 0), (0, 0)], f"what the first customer owes, and what is at the provider: {story}"
    assert {name: qbo.balance(name) for name in ("17", "18", "19", "bank", "fees", "receivable")} == {
        "17": -28000, "18": -1000, "19": -660, "bank": 27177, "fees": 2483, "receivable": 0}, \
        "sales 280.00, shipping 10.00, tax 6.60, and nobody owes anything"
    assert (_owed(one), _owed(two)) == (0, 0), "and so says billing"


@th.django_unit_test("quickbooks: when the answer is lost, what arrived is found and nothing is made twice")
def test_lost_answers(opts):
    office = Office(opts, "qbo-lost")
    w, qbo, account = office.w, office.qbo, office.account()
    makes = {
        "Invoice": lambda: w.issued(account, 1000),
        "CreditMemo": lambda: _credit(w, account),
        "Payment": lambda: w.pay(account, 300),
        "JournalEntry": lambda: w.pay(account, 200, method_kind="goodwill", reason="Outage")}
    for record, make in makes.items():
        for arrived in (True, False):
            make()
            before = len(qbo.made(record))
            qbo.lose(f"create {record}", arrived)
            office.run()
            assert office.links().last().status == "unknown", f"{record}: nobody knows yet"
            assert len(qbo.made(record)) == before + arrived, f"{record}: it arrived, or not"
            qbo.answers.clear()         # what QuickBooks remembers of a request can be gone
            office.later()
            office.run()
            assert set(office.states()) == {"sent"}, f"{record}: {list(office.links().values_list('error', flat=True))}"
            assert len(qbo.made(record)) == before + 1, f"{record}: one, whether it arrived ({arrived}) or not"
    assert qbo.balance("receivable") == _owed(account), "both say the same"


def _owed(account):
    """What the account owes, less its credit."""
    from django.db.models import Sum
    from mojo.apps.billing.models import Invoice
    owed = Invoice.objects.filter(account=account).aggregate(owed=Sum("balance_amount"))["owed"] or 0
    return owed - bt.fresh(account).credit_amount


def _credit(w, account):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import credits
    bill = Invoice.objects.filter(account=account).first()
    credits.credit(bill, "Late", lines=[{"line": bill.lines.get().pk, "amount": 100}])


@th.django_unit_test("quickbooks: a customer whose answer is lost is found")
def test_lost_customer(opts):
    office = Office(opts, "qbo-lostc")
    office.w.issued(office.account())
    office.qbo.lose("create Customer")
    office.run()
    office.later()
    office.run()
    assert office.states() == ["sent"] and len(office.qbo.made("Customer")) == 1, "one customer, one invoice"


@th.django_unit_test("quickbooks: another total there is refused, until somebody corrects or deletes it")
def test_wrong_total(opts):
    office = Office(opts, "qbo-wrong", tax="fixed")
    qbo, account = office.qbo, office.account(billing_address=NORTH, shipping_address=NORTH)
    office.w.issued(account, 10000)

    class Adds(StandIn):
        def _make_invoice(self, values):
            extra, moves = super()._make_invoice(values)
            return {**extra, "TotalAmt": extra["TotalAmt"] + 1}, moves
    qbo.__class__ = Adds
    office.run()
    (row,) = qbo.made("Invoice")
    assert office.error() == f"Invoice {row['Id']} in QuickBooks is 109.25, not 108.25. Correct or delete it " \
        "there, then retry.", f"it says what to do: {office.error()}"
    office.retry()
    assert office.states() == ["failed"], "it is still wrong"
    row["TotalAmt"] = 108.25
    office.retry()
    assert (office.states(), len(qbo.made("Invoice"))) == (["sent"], 1), "corrected there, it is found"
    office.w.issued(account, 10000)
    office.run()
    qbo.__class__ = StandIn
    qbo.delete("Invoice", qbo.made("Invoice")[1]["Id"])
    office.retry()
    assert (office.states(), len(qbo.made("Invoice"))) == (["sent", "sent"], 2), \
        "deleted there, it is made again, and not answered from memory"


@th.django_unit_test("quickbooks: a number that a person used there is refused, and what comes later can go on")
def test_booked(opts):
    from mojo.apps.billing.services.accounting import queue
    office = Office(opts, "qbo-typed")
    w, account = office.w, office.account()
    bill = w.issued(account, 1000)
    typed = office.qbo.add_invoice(bill.number, 1000)
    w.pay(account, 1000, bill)
    office.run()
    assert office.error() == f"QuickBooks has {bill.number} already, with ID {typed['Id']}, and billing did " \
        "not send it", f"{office.error()}"
    assert office.states() == ["failed"] and not office.qbo.made("Payment"), "its payment waits"

    def say(link, key):
        return bt.refusal(queue.booked, link, key, transport=office.qbo)
    assert say(office.links().get(), "999") == "invalid_field", "there is no such invoice"
    other = office.qbo.add_invoice("7001", 1000)
    assert say(office.links().get(), other["Id"]) == "invalid_field", "that is somebody else's invoice"
    assert say(office.links().get(), typed["Id"]) is None, "this is the one"
    office.run()
    assert office.states() == ["sent", "sent"] and len(office.qbo.made("Payment")) == 1, "now the payment goes"
    assert typed["Balance"] == 0 and not office.qbo.made("Customer"), "to the customer and the invoice it is for"
    assert not office.qbo.made("Invoice"), "and no second invoice was made"
    for whose, why in ((office.account("Other"), "already_exists"), (account, "wrong_state")):
        bill = w.issued(whose, 1000)
        there = ref(typed, "CustomerRef") if whose != account else None
        again = office.qbo.add_invoice(bill.number, 1000, there)
        office.run()
        assert say(office.links(status="failed", event__account=whose).get(), again["Id"]) == why, \
            "an account is one customer, and a customer is one account"


@th.django_unit_test("quickbooks: two accounts are never one customer")
def test_customers(opts):
    office = Office(opts, "qbo-cust")
    w, qbo = office.w, office.qbo
    same = [office.account("Kiosk: Co", email=email) for email in ("a@example.com", "b@example.com", "a@example.com")]
    known = qbo.add("Customer", DisplayName="Lakeside Cafe", PrimaryEmailAddr={"Address": "Pat@example.com"})
    qbo.add("Customer", DisplayName="Corner Store", PrimaryEmailAddr={"Address": "x@example.com"})
    qbo.add("Customer", DisplayName="Bare Name")
    for account in (*same, office.account("Lakeside Cafe", email="pat@example.com")):
        w.issued(account)
    office.run()
    assert set(office.states()) == {"sent"}, f"{list(office.links().values_list('error', flat=True))}"
    assert [row["DisplayName"] for row in qbo.made("Customer")] == [
        "Kiosk Co", f"Kiosk Co ({same[1].uuid[:8]})", f"Kiosk Co ({same[2].uuid[:8]})"], "each has its own"
    assert ref(qbo.made("Invoice")[3], "CustomerRef") == known["Id"], "the same name and email is the same customer"
    again = office.account("Lakeside Cafe", email="pat@example.com")
    w.issued(again)
    office.run()
    assert ref(qbo.made("Invoice")[4], "CustomerRef") != known["Id"], "but only for one account"
    for name, email in (("Corner Store", "ap@example.com"), ("Bare Name", "")):
        account = office.account(name, email=email)
        w.issued(account)
        office.run()
        link = office.links(event__account=account).get()
        assert link.error == f"QuickBooks has a customer named {name} that billing does not know. " \
            "Say which customer this is.", f"with another email address, or none, a person decides: {link.error}"
    qbo.suppliers.append("Paper Mill")
    account = office.account("Paper Mill")
    w.issued(account)
    office.run()
    assert qbo.made("Customer")[-1]["DisplayName"] == f"Paper Mill ({account.uuid[:8]})", \
        "a supplier has the name already"


@th.django_unit_test("quickbooks: two runs that make a customer at once agree on it")
def test_customer_race(opts):
    office = Office(opts, "qbo-race")
    account = office.account()
    bills = [office.w.issued(account) for _ in range(2)]
    documents = [_document(bill) for bill in bills]
    connectors = [office.connector() for _ in bills]
    found = bt.at_once(2, lambda i: connectors[i].send(documents[i]))
    assert len(set(found)) == 2 and len(office.qbo.made("Customer")) == 1, f"two invoices, one customer: {found}"


def _document(bill):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services.accounting import documents
    return documents.build([BillingEvent.objects.get(invoice=bill, kind="invoice.issued")])[0]


@th.django_unit_test("quickbooks: a person says which customer an account is, and what failed goes again")
def test_set_customer(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services.accounting import queue
    office = Office(opts, "qbo-set")
    w, qbo = office.w, office.qbo
    first, second = office.account("Corner Store"), office.account("Other")
    there = qbo.add("Customer", DisplayName="Corner Store")
    for account in (first, second):
        w.issued(account)
    office.run()
    link = office.links(status="failed").get()

    def say(link, name):
        return bt.refusal(queue.set_customer, link, name, transport=qbo)
    assert say(link, "Corner") == "invalid_field", "there is none with this name"
    assert say(link, "") == "invalid_field", "nor without one"
    assert say(link, "Other") == "already_exists", "it is another account"
    assert say(link, "corner store") is None, "this is the one"
    office.run()
    assert office.states() == ["sent", "sent"], f"{list(office.links().values_list('error', flat=True))}"
    assert ref(qbo.made("Invoice")[1], "CustomerRef") == there["Id"], "the invoice is on it"
    event = BillingEvent.objects.get(kind="accounting.customer_set", account=first)
    assert event.data == {"accounting": office.row.pk, "remote_ref": there["Id"]}, f"{event.data}"
    w.pay(first, 100)
    qbo.lose("create Payment")
    office.run()
    assert say(link, "corner store") == "wrong_state", "not while a payment has no answer: it is found by its customer"


@th.django_unit_test("quickbooks: an accounting code is the name of one product there")
def test_products(opts):
    from mojo.apps.billing.services import invoices
    from mojo.apps.billing.services.accounting import queue
    office = Office(opts, "qbo-prod")
    w, qbo = office.w, office.qbo
    for code in ("5000", "Boxes", "4000", "4000"):
        invoices.issue(invoices.create_invoice(office.account(), bt.lines(100, 200, accounting_code=code)))
    office.run()
    assert office.states() == ["failed", "failed", "sent", "sent"], "a code without a product, and one with stock"
    assert office.links()[0].error == "QuickBooks needs one service or non-inventory product named 5000", \
        f"{office.links()[0].error}"
    assert qbo.names("query Item") == ["query Item"] * 3, f"each is asked once in a run: {qbo.names('query')}"
    qbo.add("Item", Name="5000", Type="Service", Active=True, IncomeAccountRef={"value": "17"})
    qbo.add("Item", Name="Boxes", Type="Service", Active=True, IncomeAccountRef={"value": "17"})
    queue.retry_all(office.links()[0])
    office.run()
    assert set(office.states()) == {"sent"}, "every one of them goes again"
    assert bt.refusal(queue.retry_all, office.links()[0]) == "wrong_state", "now there is none"


@th.django_unit_test("quickbooks: a closed month is not opened, and the note says the real day")
def test_closed_month(opts):
    office = Office(opts, "qbo-closed")
    account = office.account()
    office.qbo.prefs["AccountingInfoPrefs"]["BookCloseDate"] = "2037-01-31"
    bill = office.w.issued(account)
    office.w.pay(account, 100, bill)
    office.run()
    (row,), (payment,) = office.qbo.made("Invoice"), office.qbo.made("Payment")
    assert (row["TxnDate"], row["DueDate"], payment["TxnDate"]) == ("2037-02-01",) * 3, f"{row} {payment}"
    assert f"dated {bill.issued_on}" in row["PrivateNote"] and "dated 2026-12-01" in payment["PrivateNote"], f"{row}"


@th.django_unit_test("quickbooks: another currency than the company's is refused")
def test_currency(opts):
    office = Office(opts, "qbo-cur")
    office.qbo.prefs["CurrencyPrefs"]["HomeCurrency"]["value"] = "CAD"
    office.w.issued(office.account())
    office.run()
    assert office.error() == "This QuickBooks company does not keep USD", f"{office.error()}"
    assert not office.qbo.names("create"), "nothing was made"


@th.django_unit_test("quickbooks: a letter that QuickBooks does not know becomes a question mark")
def test_letters(opts):
    office = Office(opts, "qbo-text")
    account = office.account("Café “Łódź”")
    office.w.issued(account, reference="5 €")
    office.run()
    assert office.qbo.made("Customer")[0]["DisplayName"] == "Café ??ód??", f"{office.qbo.made('Customer')}"
    assert "project 5 ?;" in office.qbo.made("Invoice")[0]["PrivateNote"], f"{office.qbo.made('Invoice')}"
    office.w.issued(account)
    office.run()
    assert len(office.qbo.made("Customer")) == 1 and office.states() == ["sent", "sent"], "and it is found again"


@th.django_unit_test("quickbooks: an imported bill tells which customer an account is")
def test_imported(opts):
    office = Office(opts, "qbo-imp")
    w, qbo, account = office.w, office.qbo, office.account()
    older = qbo.add_invoice("1042", 500)
    bill = w.imported(account, "1042", 500)
    w.pay(account, 500, bill)
    w.issued(account, 100)
    office.run()
    assert set(office.states()) == {"sent"}, f"{list(office.links().values_list('error', flat=True))}"
    assert older["Balance"] == 0 and not qbo.made("Customer"), "the payment closed the older invoice"
    assert ref(qbo.made("Invoice")[0], "CustomerRef") == ref(older, "CustomerRef"), "a new one is on the same customer"
    qbo.add_invoice("1043", 500)
    w.imported(account, "1043", 500)
    office.run()
    assert office.error() == "Invoice 1043 is on another customer there", f"{office.error()}"
    other = office.account("Other")
    qbo.add_invoice("1044", 500, ref(older, "CustomerRef"))
    w.imported(other, "1044", 500)
    office.run()
    link = office.links(event__account=other).get()
    assert "belongs to another account" in link.error, f"nor can two accounts be one customer: {link.error}"
    for _ in range(2):
        qbo.add_invoice("1045", 500)
    w.imported(office.account("Third"), "1045", 500)
    office.run()
    assert office.links().last().error == "There are 2 invoices 1045 with this total", "nobody guesses"


@th.django_unit_test("quickbooks: until an imported bill is found, nothing makes a second customer")
def test_imported_first(opts):
    from mojo.apps.billing.services import invoices
    office = Office(opts, "qbo-first")
    w, qbo, account = office.w, office.qbo, office.account()
    older = qbo.add_invoice("1042", 501)
    w.imported(account, "1042", 500)
    w.issued(account, 100)
    office.run()
    assert (office.states(), office.error()) == (["failed"], "Invoice 1042 has another total there"), \
        "the new bill waits, without a mark"
    older["TotalAmt"] = older["Balance"] = 5.0
    office.retry()
    assert office.states() == ["sent", "sent"] and not qbo.made("Customer"), "one customer, and it is the older one"
    second = office.account("Second")
    there = qbo.add_invoice("1043", 500)
    typo = w.imported(second, "1043", 500)
    office.run()
    w.pay(second, 500, typo)
    invoices.undo_import(typo, "Wrong due date")
    w.imported(second, "1043", 500, due_on="2026-03-01")
    office.run()
    assert set(office.states()) == {"sent"} and not qbo.made("Customer"), "it is looked up before the payment goes"
    assert ref(qbo.made("Payment")[0], "CustomerRef") == ref(there, "CustomerRef"), "so the money is on that customer"


@th.django_unit_test("quickbooks: an import that is undone during a run leaves nothing behind")
def test_undone_meanwhile(opts):
    from mojo.apps.billing.models import AccountingCustomer
    from mojo.apps.billing.services import invoices
    from mojo.apps.billing.services.accounting import queue
    office = Office(opts, "qbo-mean")
    w, qbo, account = office.w, office.qbo, office.account()
    qbo.add_invoice("1042", 500)
    for number in ("1042", "1024"):     # one that is there, and one that is not
        qbo.add_invoice(f"9{number}", 500)
        w.imported(office.account("Another"), f"9{number}", 500)
        typo = w.imported(account, number, 500)
        connector = office.connector()
        match = connector.match

        def slow(document):
            if document.number != number:       # the run has both already
                invoices.undo_import(typo, "Another customer")
            return match(document)
        connector.match = slow
        queue.run(office.row, connector=connector)
        assert not office.links(event__account=account).exists(), f"nobody has to do anything about {number}"
        assert not AccountingCustomer.objects.filter(account=account).exists(), "the account is not that customer"


@th.django_unit_test("quickbooks: a bill imported for the wrong account leaves nothing behind")
def test_import_undone(opts):
    from mojo.apps.billing.services import invoices
    office = Office(opts, "qbo-undo")
    w, qbo = office.w, office.qbo
    wrong, right = office.account("Wrong"), office.account("Right")
    older = qbo.add_invoice("1042", 500)
    typo = w.imported(wrong, "1042", 500)
    office.run()
    invoices.undo_import(typo, "Another customer")
    w.imported(right, "1042", 500)
    w.issued(right)
    w.issued(wrong)
    office.run()
    assert set(office.states()) == {"sent"}, f"{list(office.links().values_list('error', flat=True))}"
    first, second = qbo.made("Invoice")
    assert ref(first, "CustomerRef") == ref(older, "CustomerRef"), "the right account is that customer"
    assert ref(second, "CustomerRef") == qbo.made("Customer")[0]["Id"], "and the wrong one is a new one"
    qbo.add_invoice("1043", 500, ref(older, "CustomerRef"))
    typo = w.imported(right, "1043", 500)
    office.run()
    invoices.undo_import(typo, "Not owed")
    w.issued(right)
    office.run()
    assert ref(qbo.made("Invoice")[2], "CustomerRef") == ref(older, "CustomerRef"), \
        "with other documents there, the account stays that customer"


@th.django_unit_test("quickbooks: while anything is missing, no document is marked")
def test_not_ready(opts):
    from mojo.apps.billing.models import AccountingConnection
    from mojo.apps.billing.services import accounting
    office = Office(opts, "qbo-wait")
    office.w.issued(office.account())
    rows = AccountingConnection.objects.filter(pk=office.row.pk)
    rows.update(posts_to={**POSTS_TO, "bank": "", "fees": ""})
    assert office.run() == "Choose bank; Choose fees", "it says what to choose"
    rows.update(posts_to=POSTS_TO)
    office.qbo.prefs["SalesFormsPrefs"] = {}
    assert office.run() == "Turn on custom transaction numbers in QuickBooks", "or our numbers would be lost"
    office.qbo.prefs["SalesFormsPrefs"] = {"CustomTxnNumbers": True}
    for status in (401, 429, 500):
        office.qbo.fail(status, "query Preferences")
        assert office.run() is None, f"status {status} is no news for staff"
    office.qbo.lose("query Preferences")
    office.run()
    assert not office.links().exists() and not office.qbo.names("create"), "nothing was marked, and nothing sent"
    office.run()
    assert office.states() == ["sent"], "then it goes"
    assert bt.refusal(accounting.check_ready, bt.fresh(office.row), transport=office.qbo) is None, \
        "and it could be switched on"


@th.django_unit_test("quickbooks: what a name in posts_to may be, and nothing else")
def test_choices(opts):
    from mojo.apps.billing.services import accounting
    office = Office(opts, "qbo-choose")
    qbo, row = office.qbo, office.row
    qbo.add("Account", Name="Old bank", AccountType="Bank", Active=False)
    found = {name: [each["id"] for each in rows] for name, rows in accounting.choices(row, qbo).items()}
    assert found == {
        "receivable": ["11"], "clearing": ["12", "13", "14"], "bank": ["13"], "manual": ["12", "13", "14"],
        "fees": ["15", "16"], "goodwill": ["15", "16", "17", "18"], "tax_item": ["31", "32", "33", "34", "36", "37"],
        "other_item": ["31", "32", "33", "34", "36", "37"]}, f"{found}"
    assert accounting.choices(row, qbo)["bank"] == [{"id": "13", "name": ACCOUNTS["13"][0]}], "with its name"

    def choose(**names):
        row.refresh_from_db()
        row.set_posts_to(names)
        return bt.refusal(accounting.check_choices, row, names, transport=qbo)
    assert choose(bank="13", fees="16") is None, "these are right"
    assert row.posts_to == {**POSTS_TO, "fees": "16"}, f"only what was sent changes: {row.posts_to}"
    for wrong in ({"bank": "15"}, {"bank": "99"}, {"tax_item": "35"}, {"fees": 15}, {"clearing": "13"}):
        assert choose(**wrong) == "invalid_field", f"{wrong} must be refused"
    assert bt.refusal(row.set_posts_to, {"rent": "15"}) == "invalid_field", "an unknown name"
    qbo.fail(500, "query Account")
    assert bt.refusal(accounting.choices, row, qbo) == "provider_unavailable", "no answer is no refusal"
