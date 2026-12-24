from django.db import transaction

from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import Invoice, Payment
from mojo.apps.billing.services import inputs, ledger, schedule


def _pay(account, payment, values, left):
    """Put money on one invoice. Returns what is left of the payment."""
    values = inputs.only(values, "invoice", "amount")
    invoice = Invoice.objects.filter(
        pk=inputs.pk(values.get("invoice"), "invoice"), account=account).first()
    if invoice is None:
        raise BillingError("not_found", "Invoice not found on this account")
    ledger.check(invoice, None, "issued")
    ledger.check_no_offer(invoice)
    limit = min(left, invoice.balance_amount + invoice.written_off_amount)
    amount = values.get("amount")
    amount = limit if amount is None else inputs.amount(amount)
    if not 0 < amount <= limit:
        raise BillingError("over_limit", "More than the invoice owes or the payment has left")
    ledger.check_no_attempt(invoice)
    ledger.move(payment, invoice, amount, "payment")
    ledger.recount_invoice(invoice)
    return left - amount


@transaction.atomic
def record_payment(account, amount, method_kind, received_on, key, invoices=(), reference="",
                   hold_until=None, reason="", expected_revision=None, request=None):
    """Record money received. `invoices` is [{"invoice": id, "amount": n}], paid
    in that order. What is left over is the account's credit.

    `method_kind="goodwill"` gives credit instead. It needs a reason, and its
    event is `credit.granted`, so nobody books it as money received."""
    key = inputs.request_key(key)
    kind = "credit.granted" if method_kind == "goodwill" else "payment.cleared"
    account, event, fingerprint = ledger.begin(account.pk, kind, key, {
        "account": account.pk, "amount": amount, "method_kind": method_kind,
        "received_on": received_on, "invoices": invoices, "reference": reference,
        "hold_until": hold_until, "reason": reason})
    if event:
        return event.payment
    ledger.check(account, expected_revision)
    if method_kind == "goodwill":
        inputs.text(reason, "reason")
    if method_kind == "card":
        raise BillingError("invalid_field", "A card payment comes from the payment provider")
    payment = Payment(
        account=account, amount=inputs.amount(amount),
        currency=account.currency, method_kind=method_kind, reference=reference,
        received_on=inputs.day(received_on, "received_on"),
        hold_until=inputs.moment(hold_until, "hold_until"))
    inputs.clean(payment)
    payment.save()
    left = amount
    for values in inputs.rows(invoices, "invoices"):
        left = _pay(account, payment, values, left)
    ledger.recount_payment(payment)
    ledger.recount_account(account)
    ledger.finish(account, kind, fingerprint, key, request, reason=reason, payment=payment,
                  amount=amount)
    return payment


@transaction.atomic
def use_credit(invoice, amount=None, key=None, expected_revision=None, request=None):
    """Pay an invoice from the account's credit, oldest payment first."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "invoice.credit_used", key, {"invoice": invoice.pk, "amount": amount})
    if event:
        return event.invoice
    row = Invoice.objects.get(pk=invoice.pk)
    ledger.check(row, expected_revision, "issued")
    ledger.check_no_offer(row)
    limit = min(row.balance_amount, account.credit_amount)
    amount = limit if amount is None else inputs.amount(amount)
    if not 0 < amount <= limit:
        raise BillingError("over_limit", "More than the balance or the credit")
    ledger.check_no_attempt(row)
    left = amount
    for payment in Payment.objects.filter(
            account=account, state="cleared", unused_amount__gt=0).order_by("received_on", "pk"):
        used = min(left, payment.unused_amount)
        ledger.move(payment, row, used, "credit")
        ledger.recount_payment(payment)
        left -= used
        if not left:
            break
    ledger.recount_invoice(row)
    ledger.recount_account(account)
    ledger.finish(account, "invoice.credit_used", fingerprint, key, request, invoice=row,
                  amount=amount)
    return row


def take_back(account, payment):
    """Take a payment off every invoice it paid, and off the account's credit. Returns those
    invoices."""
    # One row per invoice and kind. One row for both would let a later void
    # strand another payment's money.
    parts = ledger.net_rows(payment)
    invoices = {row.pk: row for row in Invoice.objects.filter(
        pk__in=[part["invoice"] for part in parts])}
    for part in parts:
        ledger.move(payment, invoices[part["invoice"]], -part["net"], part["kind"])
    # Once each, when all of it is off, so `invoice.reopened` names what is owed.
    for invoice in invoices.values():
        ledger.recount_invoice(invoice)
    payment.returned_amount = payment.amount
    ledger.recount_payment(payment)
    ledger.recount_account(account)
    return list(invoices.values())


@transaction.atomic
def return_payment(payment, reason=None, key=None, expected_revision=None, request=None):
    """Take back a payment that bounced, including credit from it spent on
    other invoices. Every invoice it paid opens again. Goodwill taken back has
    its own event, because no money was returned."""
    kind = "credit.taken_back" if payment.method_kind == "goodwill" else "payment.returned"
    account, event, fingerprint = ledger.begin(
        payment.account_id, kind, key, {"payment": payment.pk, "reason": reason})
    if event:
        return event.payment
    reason = inputs.text(reason, "reason")
    row = Payment.objects.get(pk=payment.pk)
    ledger.check(row, expected_revision, "cleared")
    if row.attempt_id:
        raise BillingError("wrong_state", "The payment provider reports when this one is returned")
    invoices = take_back(account, row)
    ledger.finish(account, kind, fingerprint, key, request, reason=reason, payment=row,
                  amount=row.amount)
    schedule.begin_again(account, invoices, is_told=kind != "payment.returned")
    return row
