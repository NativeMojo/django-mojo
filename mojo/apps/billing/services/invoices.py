import datetime
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import OuterRef, Subquery, Sum
from objict import objict

from mojo.db.pinning import use_primary
from mojo.helpers import dates
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import Invoice, InvoiceLine, Payment, PaymentAllocation
from mojo.apps.billing.services import inputs, ledger


def _line(position, values):
    # quantity goes in as text, because JSON gives a float: 1.15 x 10 is 12, not 11.
    values = inputs.only(values, "description", "quantity", "unit_amount", "detail")
    line = InvoiceLine(
        position=position, description=values.get("description", ""),
        quantity=str(values.get("quantity")), detail=values.get("detail", {}),
        unit_amount=inputs.amount(values.get("unit_amount"), "unit_amount"))
    inputs.clean(line)
    line.net_amount = int((line.quantity * line.unit_amount).quantize(Decimal(1), ROUND_HALF_UP))
    return line


@transaction.atomic
def create_invoice(account, lines, reference="", po_number=None, due_on=None, customer_note="",
                   internal_notes="", payment_instructions="", key=None, request=None):
    """Create a draft with its lines. It has no number and owes nothing yet."""
    account, event, fingerprint = ledger.begin(account.pk, "invoice.created", key, {
        "account": account.pk, "lines": lines, "reference": reference, "po_number": po_number,
        "due_on": due_on, "customer_note": customer_note, "internal_notes": internal_notes,
        "payment_instructions": payment_instructions})
    if event:
        return event.invoice
    if not isinstance(lines, (list, tuple)) or not lines:
        raise BillingError("invalid_field", "lines must be a list with at least one line")
    lines = [_line(position, values) for position, values in enumerate(lines, 1)]
    total = sum(line.net_amount for line in lines)
    invoice = Invoice(
        account=account, issuer_id=account.issuer_id, mode=account.mode, currency=account.currency,
        reference=reference, po_number=account.po_number if po_number is None else po_number,
        due_on=None if due_on is None else inputs.day(due_on, "due_on"),
        customer_note=customer_note, internal_notes=internal_notes,
        payment_instructions=payment_instructions, subtotal_amount=total, total_amount=total)
    inputs.clean(invoice)
    invoice.save()
    for line in lines:
        line.invoice = invoice
    InvoiceLine.objects.bulk_create(lines)
    ledger.finish(account, "invoice.created", fingerprint, key, request, invoice=invoice,
                  total_amount=total)
    return invoice


@transaction.atomic
def issue(invoice, due_on=None, key=None, expected_revision=None, request=None):
    """Turn a draft into a bill: freeze both parties, date it and number it."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "invoice.issued", key, {"invoice": invoice.pk, "due_on": due_on})
    if event:
        return event.invoice
    row = Invoice.objects.select_related("issuer").get(pk=invoice.pk)
    ledger.check(row, expected_revision, "draft")
    issuer = row.issuer
    row.bill_to = {"name": account.name, "address": account.billing_address, "email": account.email}
    row.issued_by_profile = {"name": issuer.legal_name, "address": issuer.address,
                             "email": issuer.email, "timezone": issuer.timezone}
    row.payment_instructions = row.payment_instructions or issuer.payment_instructions
    row.issued_on = dates.get_local_time(issuer.timezone).date()
    if due_on is not None:
        row.due_on = inputs.day(due_on, "due_on")
    elif row.due_on is None:
        terms = issuer.terms_days if account.terms_days is None else account.terms_days
        row.due_on = row.issued_on + datetime.timedelta(days=terms)
    if row.due_on < row.issued_on:
        raise BillingError("invalid_field", "due_on is before the issue date")
    row.state = "issued"
    row.number = ledger.next_number(issuer, row.mode, "invoice")
    ledger.recount_invoice(row)
    ledger.finish(account, "invoice.issued", fingerprint, key, request, invoice=row,
                  total_amount=row.total_amount)
    return row


@transaction.atomic
def void(invoice, reason=None, key=None, expected_revision=None, request=None):
    """Cancel an invoice. It keeps its number, and credit used on it goes back."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "invoice.voided", key, {"invoice": invoice.pk, "reason": reason})
    if event:
        return event.invoice
    reason = inputs.text(reason, "reason")
    row = Invoice.objects.get(pk=invoice.pk)
    ledger.check(row, expected_revision, "draft", "issued")
    used = ledger.net_rows(row)
    if any(part["kind"] == "payment" for part in used):
        raise BillingError("wrong_state", "Return the payment on this invoice first")
    for part in used:
        payment = Payment.objects.get(pk=part["payment"])
        ledger.move(payment, row, -part["net"], "credit")
        ledger.recount_payment(payment)
    row.state = "void"
    ledger.recount_invoice(row)
    if used:
        ledger.recount_account(account)
    ledger.finish(account, "invoice.voided", fingerprint, key, request, reason=reason, invoice=row)
    return row


@transaction.atomic
def write_off(invoice, reason=None, key=None, expected_revision=None, request=None):
    """Stop expecting the rest of the balance. The invoice never counts as paid."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "invoice.written_off", key, {"invoice": invoice.pk, "reason": reason})
    if event:
        return event.invoice
    reason = inputs.text(reason, "reason")
    row = Invoice.objects.get(pk=invoice.pk)
    ledger.check(row, expected_revision, "issued")
    amount = row.balance_amount
    if not amount:
        raise BillingError("wrong_state", "This invoice has no balance")
    row.written_off_amount += amount
    ledger.recount_invoice(row)
    ledger.finish(account, "invoice.written_off", fingerprint, key, request, reason=reason,
                  invoice=row, amount=amount)
    return row


@use_primary()
def status(invoice):
    """Whether an invoice is paid and its money has cleared.

    Safe inside a transaction: no lock, no write, no commit. It must stay one
    query. With two, a payment returned between them would be reported as cleared.
    """
    held = (PaymentAllocation.objects
            .filter(invoice=OuterRef("pk"), payment__hold_until__gt=dates.utcnow())
            .values("payment", "payment__hold_until")
            .annotate(net=Sum("amount")).filter(net__gt=0)
            .order_by("-payment__hold_until").values("payment__hold_until")[:1])
    row = Invoice.objects.annotate(held_until=Subquery(held)).get(pk=invoice.pk)
    paid = row.shown_status() == "paid"
    return objict(state=row.state, status=row.shown_status(), mode=row.mode,
                  currency=row.currency, total_amount=row.total_amount,
                  balance_amount=row.balance_amount, is_paid=paid,
                  funds_cleared=paid and not row.held_until,
                  hold_until=row.held_until)
