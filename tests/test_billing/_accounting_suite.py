"""What every accounting connector must do, whoever it is.

A driver stands between these checks and one set of books:

    driver.connector      the AccountingConnector, for test documents
    driver.at(mode)       the same one for `live` or `test` documents
    driver.read()         the documents it holds, in the order they arrived
    driver.add_older(number, total_amount)
                          put an invoice in the books that billing did not send. Not needed
                          for a connector that calls nobody

Every check makes its own bills in the World it is given.
"""
from tests.test_billing import _helpers as bt

SHIP = {"option": "ground"}
AMOUNTS = ("total_amount", "list_amount", "discount_amount", "waived_amount", "amount")
NORTH, SOUTH = {"country": "XA", "region": "NO"}, {"country": "XA", "region": "SO"}


def _raises(error, call, *args):
    try:
        call(*args)
    except error:
        return True
    return False


def _built(account, kind):
    """The account's last document of this kind."""
    from mojo.apps.billing.services.accounting import documents
    names = {name: event for event, (name, _) in documents.KINDS.items()}
    event = documents.events(account.issuer, account.mode).filter(
        account=account, kind=names[kind]).last()
    return documents.build([event])[0]


def _sent(driver, account, kind):
    """That document as the books hold it, which is as it was sent."""
    return _send(driver, _built(account, kind))


def _send(driver, document):
    remote = driver.connector.send(document)
    assert remote, f"sending a {document.kind} must give its reference there"
    held = [row for row in driver.read() if row.reference == document.reference]
    assert held == [document], f"the books hold {held}, sent was {document}"
    return held[0]


def _head(document, *names):
    return {name: document[name] for name in names}


def _day(w):
    return w.issuer.local_day().isoformat()


def _order(w, account, option=SHIP, **fields):
    """Two products and a charge, with a discount on the charge and one on the products."""
    from mojo.apps.billing.services import invoices
    return invoices.issue(invoices.create_invoice(account, [
        {"description": "Kiosk", "quantity": 2, "unit_amount": 5000, "accounting_code": "4000"},
        {"description": "Stand", "quantity": 1, "unit_amount": 2000},
        {"description": "Overage", "kind": "charge", "quantity": "1.5", "unit_amount": 1000,
         "accounting_code": "4100"}], shipping=option, discounts=[
            {"name": "Usage", "percent_bps": 1000, "covers": ["charge"], "reason": "x"},
            {"name": "Order", "fixed_amount": 1200, "reason": "x"}], **fields))


def _options(w):
    w.option("ground", accounting_code="4900")
    w.option("free", name="Free", free_over_amount=10000, accounting_code="4900")


def _part_month(w, account):
    """22 days of January and the whole of February, for 9900 a month."""
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import invoices
    plan = w.plan(9900, calendar_month=True, accounting_code="4200")
    w.subscribe(account, plan, "2037-01-10")
    w.run(account, "2037-02-01")
    return invoices.issue(Invoice.objects.get(account=account))


def check_invoice(driver, w):
    account = w.account(name="Account name", mode="test")
    _options(w)
    bill = _order(w, account, po_number="PO 7", reference="Lobby")
    held = _sent(driver, account, "invoice")
    assert _head(held, "kind", "mode", "currency", "date", "due_on", "number", "customer_ref", "customer_name",
                 "po_number", "project_reference", "total_amount") == {
        "kind": "invoice", "mode": "test", "currency": "USD", "date": bill.issued_on.isoformat(),
        "due_on": bill.due_on.isoformat(), "number": bill.number, "customer_ref": account.uuid,
        "customer_name": bill.bill_to["name"], "po_number": "PO 7", "project_reference": "Lobby",
        "total_amount": 12900}, f"the invoice: {held}"
    assert _head(held, "corrects", "invoice_number", "method_kind", "payment_reference", "provider_ref") == \
        dict.fromkeys(("corrects", "invoice_number", "method_kind", "payment_reference", "provider_ref"), ""), \
        f"what does not apply is empty: {held}"
    rows = [(line.kind, line.description, line.accounting_code, line.quantity, line.unit_amount, line.list_amount,
             line.discount_amount, line.waived_amount, line.amount, line.discounts) for line in held.lines]
    assert rows == [
        ("item", "Kiosk", "4000", "2", 5000, 10000, 1000, 0, 9000, ["Order"]),
        ("item", "Stand", "", "1", 2000, 2000, 200, 0, 1800, ["Order"]),
        ("charge", "Overage", "4100", "1.5", 1000, 1500, 150, 0, 1350, ["Usage"]),
        ("shipping", "Ground", "4900", "1", 750, 750, 0, 0, 750, [])], f"each line: {rows}"
    assert {(line.period_start, line.period_end) for line in held.lines} == {("", "")}, "none has a period"
    _order(w, account, {"option": "free"})
    line = _sent(driver, account, "invoice").lines[-1]
    assert (line.kind, line.list_amount, line.waived_amount, line.amount) == ("shipping", 750, 750, 0), \
        f"free shipping still says what it would cost: {line}"


def check_part_month(driver, w):
    from mojo.apps.billing.services import credits, invoices
    account = w.account(mode="test")
    bill = _part_month(w, account)

    def rows(document):
        return [(line.quantity, line.unit_amount, line.list_amount, line.amount, line.period_start,
                 line.period_end, line.accounting_code) for line in document.lines]
    held = _sent(driver, account, "invoice")
    assert (held.total_amount, rows(held)) == (16926, [
        ("1", 9900, 7026, 7026, "2037-01-10", "2037-02-01", "4200"),
        ("1", 9900, 9900, 9900, "2037-02-01", "2037-03-01", "4200")]), f"22 of 31 days is 7026: {held}"
    invoices.void(bill, "Wrong plan")
    held = _sent(driver, account, "void")
    assert (held.total_amount, rows(held)[0]) == (
        -16926, ("-1", 9900, -7026, -7026, "2037-01-10", "2037-02-01", "4200")), f"and so is its void: {held}"
    other = w.account(mode="test")
    bill = _part_month(w, other)
    credits.credit(bill, "Late", lines=[{"line": bill.lines.first().pk, "amount": 1000}])
    held = _sent(driver, other, "credit_note")
    assert rows(held) == [("", None, None, -1000, "2037-01-10", "2037-02-01", "4200")], \
        f"a credit for a part of it: {held}"


def check_credit_note(driver, w):
    from mojo.apps.billing.services import credits
    account = w.account(mode="test")
    _options(w)
    bill = _order(w, account, po_number="PO 7")
    first, second, *_ = bill.lines.all()
    note = credits.credit(bill, "Late", lines=[{"line": first.pk, "amount": 400}, {"line": second.pk, "amount": 100}])
    held = _sent(driver, account, "credit_note")
    assert _head(held, "number", "invoice_number", "corrects", "date", "due_on", "reason", "po_number",
                 "total_amount") == {
        "number": note.number, "invoice_number": bill.number, "corrects": _built(account, "invoice").reference,
        "date": note.issued_on.isoformat(), "due_on": "", "reason": "Late", "po_number": "PO 7",
        "total_amount": -500}, f"the credit note: {held}"
    rows = [(line.description, line.accounting_code, line.quantity, line.discount_amount, line.amount)
            for line in held.lines]
    assert rows == [("Kiosk", "4000", "", None, -400), ("Stand", "", "", None, -100)], \
        f"one line for each it credits: {rows}"


def check_void(driver, w):
    from mojo.apps.billing.services import invoices
    account = w.account(mode="test")
    _options(w)
    bill = _order(w, account)
    invoice = _sent(driver, account, "invoice")
    invoices.void(bill, "Typed twice")
    held = _sent(driver, account, "void")
    assert _head(held, "number", "invoice_number", "corrects", "date", "due_on", "reason") == {
        "number": "", "invoice_number": bill.number, "corrects": invoice.reference, "date": _day(w),
        "due_on": "", "reason": "Typed twice"}, f"the void: {held}"
    assert _built(account, "invoice") == invoice, "the invoice's document stays as it was"
    assert held.total_amount == -invoice.total_amount, "together they are nothing"
    for before, after in zip(invoice.lines, held.lines, strict=True):
        assert (after.unit_amount, after.quantity) == (before.unit_amount, f"-{before.quantity}"), \
            f"the price stays, the quantity turns: {after}"
        for name in AMOUNTS[1:]:
            assert after[name] == -before[name], f"{name} of {before.description} turns: {after[name]}"


def check_tax(driver, w):
    """8.25% on goods in one place, 10% on services in another, which does not tax software."""
    from mojo.apps.billing.models import IssuerProfile
    from mojo.apps.billing.services import credits, invoices
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(tax_provider="fixed", tax_rates=bt.TAX_RATES)
    account = w.account(mode="test", billing_address=SOUTH, shipping_address=NORTH)

    def order():
        return invoices.issue(invoices.create_invoice(account, [
            {"description": "Stand", "quantity": 1, "unit_amount": 10000, "accounting_code": "4000"},
            {"description": "Software", "kind": "charge", "quantity": 1, "unit_amount": 5000,
             "tax_category": "software"},
            {"description": "Setup", "kind": "charge", "quantity": 1, "unit_amount": 2000}]))

    def rows(document):
        return [(line.kind, line.description, line.amount, line.tax_name, line.tax_percent, line.taxable_amount,
                 line.zero_tax_reason) for line in document.lines]
    bill = order()
    held = _sent(driver, account, "invoice")
    assert (held.total_amount, rows(held)) == (18025, [
        ("item", "Stand", 10000, "", "", None, ""), ("charge", "Software", 5000, "", "", None, "product_exempt"),
        ("charge", "Setup", 2000, "", "", None, ""),
        ("tax", "Sales tax 8.25%", 825, "Sales tax", "8.25", 10000, ""),
        ("tax", "Sales tax 10%", 200, "Sales tax", "10", 2000, "")]), \
        f"what was sold is before tax, and each rate has a line: {held}"
    assert [(line.quantity, line.unit_amount, line.accounting_code) for line in held.lines[3:]] == [
        ("", None, "")] * 2, f"a tax has no quantity, price or code: {held.lines[3:]}"
    invoices.void(bill, "Typed twice")
    held = _sent(driver, account, "void")
    assert held.total_amount == -18025 and [row[2] for row in rows(held)] == [-10000, -5000, -2000, -825, -200], \
        f"a void takes the tax back too: {held}"
    assert [row[3:6] for row in rows(held)[3:]] == [("Sales tax", "8.25", -10000), ("Sales tax", "10", -2000)], \
        f"and turns what was taxed: {held}"
    bill = order()
    stand, software, _ = bill.lines.all()
    credits.credit(bill, "Late", lines=[{"line": stand.pk, "amount": 4000}, {"line": software.pk, "amount": 1000}])
    held = _sent(driver, account, "credit_note")
    assert (held.total_amount, rows(held)) == (-5330, [
        ("item", "Stand", -4000, "", "", None, ""), ("charge", "Software", -1000, "", "", None, "product_exempt"),
        ("tax", "Sales tax 8.25%", -330, "Sales tax", "8.25", None, "")]), \
        f"a part gives back its own tax: {held}"


def check_payment(driver, w):
    from mojo.apps.billing.services import payments
    account = w.account(name="Account name", mode="test")
    first, second = w.issued(account, 100), w.issued(account, 200)
    w.pay(account, 500, first, second, reference="CHK 9")
    held = _sent(driver, account, "payment")
    assert _head(held, "date", "recorded_on", "customer_name", "method_kind", "payment_reference", "number",
                 "invoice_number", "due_on", "total_amount") == {
        "date": "2026-12-01", "recorded_on": _day(w), "customer_name": "Account name", "method_kind": "check",
        "payment_reference": "CHK 9", "number": "", "invoice_number": "", "due_on": "",
        "total_amount": -500}, f"the payment: {held}"
    rows = [(line.kind, line.description, line.invoice_number, line.amount, line.accounting_code) for line in held.lines]
    assert rows == [("applied", f"Applied to {first.number}", first.number, -100, ""),
                    ("applied", f"Applied to {second.number}", second.number, -200, ""),
                    ("credit", "Kept as credit", "", -200, "")], f"what it paid, and the rest: {rows}"
    payments.use_credit(w.issued(account, 50))
    assert _built(account, "payment") == held, "credit used later does not change it"


def check_goodwill(driver, w):
    account = w.account(mode="test")
    bill = w.issued(account, 60)
    w.pay(account, 100, bill, method_kind="goodwill", reason="Outage")
    held = _sent(driver, account, "goodwill")
    assert _head(held, "kind", "method_kind", "reason", "total_amount") == {
        "kind": "goodwill", "method_kind": "goodwill", "reason": "Outage", "total_amount": -100}, \
        f"goodwill has its own kind, so nobody counts it as money: {held}"
    assert [(line.kind, line.amount) for line in held.lines] == [("applied", -60), ("credit", -40)], f"{held.lines}"


def _taken_back(driver, w, kind, **fields):
    from mojo.apps.billing.services import payments
    account = w.account(mode="test")
    paid = w.pay(account, 100, w.issued(account, 60), **fields)
    before = _sent(driver, account, kind)
    payments.return_payment(paid, "Bounced")
    held = _sent(driver, account, f"{kind}_return")
    assert _head(held, "corrects", "date", "reason", "total_amount") == {
        "corrects": before.reference, "date": _day(w), "reason": "Bounced", "total_amount": 100}, \
        f"a document of its own, on the day it came back: {held}"
    assert [(line.kind, line.amount) for line in held.lines] == [("returned", 100)], f"{held.lines}"
    assert _built(account, kind) == before, "the first one stays as it was"


def check_returned_payment(driver, w):
    _taken_back(driver, w, "payment")


def check_goodwill_taken_back(driver, w):
    _taken_back(driver, w, "goodwill", method_kind="goodwill", reason="Outage")


def check_disputed_payment(driver, w):
    """Case 7: what goes back and comes again has documents of its own."""
    from mojo.apps.billing.services import attempts, credits, refunds
    sandbox, account = w.provider(), w.account(mode="test")
    bill = w.issued(account, 5000)
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempts.sync(attempt)
    before = _sent(driver, account, "payment")

    def sent(kind, line_kind, amount):
        attempts.sync(attempt)
        held = _sent(driver, account, kind)
        assert _head(held, "corrects", "date", "total_amount") == {
            "corrects": before.reference, "date": _day(w), "total_amount": amount}, f"{kind}: {held}"
        assert [(line.kind, line.amount) for line in held.lines] == [(line_kind, amount)], f"{kind}: {held.lines}"
        assert _built(account, "payment") == before, f"{kind}: the payment stays one of 50.00"
    ref = sandbox.dispute(attempt.provider_ref, 3000)
    sent("payment_return", "returned", 3000)
    sandbox.settle_dispute(ref, "won")
    sent("payment_return_reversed", "returned", -3000)
    sandbox.complete(attempt.provider_ref, "refunded", 2000)
    sent("refund", "refunded", 2000)
    sandbox.settle_refund(attempts.sync(attempt).payment.refunds.get().provider_ref, "failed")
    sent("refund_failed", "refunded", -2000)
    credits.credit(bill, "Late", lines=[{"line": bill.lines.get().pk, "amount": 1500}])
    refunds.send(refunds.create(attempt.payment, "Late", bt.new_key()))
    sent("refund", "refunded", 1500)


def check_payout(driver, w):
    """Case 9, and one that the provider took from the bank."""
    import datetime
    from mojo.apps.billing.models import Payout, PayoutItem
    from mojo.apps.billing.services import ledger
    from mojo.apps.billing.services.accounting import documents
    provider = w.provider().row

    def sent(ref, *items):
        payout = Payout.objects.create(
            provider=provider, provider_ref=ref, amount=sum(gross - fee for _, gross, fee in items), currency="USD",
            status="paid", contents="complete", arrives_on=datetime.date(2026, 12, 4))
        PayoutItem.objects.bulk_create([PayoutItem(
            payout=payout, provider_ref=str(i), kind=kind, gross_amount=gross, fee_amount=fee, net_amount=gross - fee)
            for i, (kind, gross, fee) in enumerate(items)])
        ledger.record(None, issuer_id=w.issuer.pk, kind="payout.paid", data={"payout": payout.pk, "mode": "test"})
        held = _send(driver, documents.build([documents.events(w.issuer, "test").last()])[0])
        return held, [(line.kind, line.description, line.amount) for line in held.lines]
    held, rows = sent("po_1", ("payment", 5000, 175), ("payment", 21000, 168), ("payment", 13000, 104),
                      ("payment", -13000, 296), ("refund", -2000, 0), ("return", -5000, 1500))
    assert _head(held, "kind", "mode", "currency", "date", "recorded_on", "provider_ref", "customer_ref",
                 "customer_name", "corrects", "total_amount") == {
        "kind": "payout", "mode": "test", "currency": "USD", "date": "2026-12-04", "recorded_on": _day(w),
        "provider_ref": "po_1", "customer_ref": "", "customer_name": "", "corrects": "", "total_amount": 16757}, \
        f"money that reached the bank, and no customer's: {held}"
    assert rows == [("payment", "Payments", 26000), ("refund", "Refunds", -2000), ("return", "Taken back", -5000),
                    ("fee", "Fees", -2243)], f"what was in it, then its fees: {rows}"
    held, rows = sent("po_2", ("fee", -300, 0), ("other", -50, 5))
    assert (held.total_amount, rows) == (-355, [("other", "Other", -50), ("fee", "Fees", -305)]), f"{rows}"


def check_imported(driver, w):
    """A bill that another system sent. Books that have it already are asked for it, and get
    no second one."""
    from mojo.apps.billing.services import credits
    from mojo.apps.billing.services.accounting.base import AccountingRefused
    account = w.account(name="Account name", mode="test")
    number = bt.new_key()[:20]
    bill = w.imported(account, number, 5000, shipping={"name": "Ground", "amount": 750}, total_amount=5750,
                      reference="Lobby")
    document = _built(account, "imported_invoice")
    assert _head(document, "number", "date", "due_on", "customer_ref", "customer_name", "project_reference",
                 "total_amount") == {
        "number": number, "date": "2026-01-15", "due_on": "2026-02-14", "customer_ref": account.uuid,
        "customer_name": "Account name", "project_reference": "Lobby", "total_amount": 5750}, f"{document}"
    assert [(line.kind, line.amount) for line in document.lines] == [("item", 5000), ("shipping", 750)], f"{document}"
    credits.credit(bill, "Late", lines=[{"line": bill.lines.first().pk, "amount": 500}])
    note = _built(account, "credit_note")
    assert (note.corrects, note.invoice_number) == (document.reference, number), f"a credit names it: {note}"
    if not driver.connector.calls_out:
        assert _send(driver, document), "a file has it too, under its own kind"
        return
    before = driver.read()
    connector = driver.connector
    assert _raises(AccountingRefused, connector.send, document), "it is never sent"
    assert _raises(AccountingRefused, connector.match, document), "it is not there"
    driver.add_older(number, 5749)
    assert _raises(AccountingRefused, connector.match, document), "another total is another bill"
    driver.add_older(number, 5750)
    assert _raises(AccountingRefused, driver.at("live").match, document), "not in live books"
    remote = connector.match(document)
    assert remote and connector.match(document) == remote, "found by its number, each time the same"
    assert driver.read() == before, "and nothing was made there"


def check_once(driver, w):
    account = w.account(mode="test")
    w.issued(account)
    document, before = _built(account, "invoice"), len(driver.read())
    refs = {driver.connector.send(document) for _ in range(2)}
    assert len(refs) == 1 and len(driver.read()) == before + 1, f"sent twice is one record: {refs}"


def check_find(driver, w):
    account = w.account(mode="test")
    w.issued(account)
    document = _built(account, "invoice")
    assert driver.connector.find(document.reference) is None, "it is not there yet"
    remote = driver.connector.send(document)
    assert driver.connector.find(document.reference) == remote, "found by our own reference"


def check_mode(driver, w):
    from mojo.apps.billing.services.accounting.base import AccountingRefused
    for mode, other in (("test", "live"), ("live", "test")):
        account = w.account(mode=mode)
        w.issued(account)
        document = _built(account, "invoice")
        assert _raises(AccountingRefused, driver.at(other).send, document), f"a {mode} document in {other} books"
        assert document not in driver.read(), "and it is not kept"


def check_total(driver, w):
    from django.db import transaction
    from mojo.apps.billing.services.accounting.base import AccountingRefused
    account = w.account(mode="test")
    w.issued(account)
    document = _built(account, "invoice")
    document.total_amount += 1
    assert _raises(AccountingRefused, driver.connector.send, document), "lines that do not add up are refused"
    document.total_amount -= 1
    if driver.connector.calls_out:
        with transaction.atomic():
            assert _raises(RuntimeError, driver.connector.send, document), "never inside a transaction"
    assert document.reference not in [row.reference for row in driver.read()], "neither is kept"


CHECKS = [check_invoice, check_part_month, check_credit_note, check_void, check_tax, check_payment, check_goodwill,
          check_returned_payment, check_goodwill_taken_back, check_disputed_payment, check_payout,
          check_imported, check_once, check_find, check_mode, check_total]


def run(driver, opts, name):
    for check in CHECKS:
        check(driver, bt.World(opts, f"{name}-{check.__name__[6:].replace('_', '-')}"))
