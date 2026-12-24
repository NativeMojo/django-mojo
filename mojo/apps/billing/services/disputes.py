"""Money that a customer's bank takes back: card disputes, bank debits and bank transfers.

It counts from the day it leaves, not when a dispute is lost. Each dispute moves only the
change in its own `taken_amount`. The caller has the account lock.
"""
from django.db import transaction
from django.db.models import Max, Sum

from mojo.helpers import dates
from mojo.apps.incident import report_event_suppressed
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import Dispute, Invoice, Payment, PaymentAllocation
from mojo.apps.billing.services import inputs, ledger, schedule

READ = ("amount", "taken_amount", "reason", "status", "due_at", "opened_at")


def apply(account, payment, found):
    """Move what the provider's list of this payment's disputes says. A `return` here is
    a bank debit: funds.py finds the bank transfers."""
    is_over = False
    for values in found:
        row = Dispute.objects.filter(payment=payment, provider_ref=values.ref).first() or Dispute(
            account=account, payment=payment, provider_id=payment.attempt.provider_id,
            provider_ref=values.ref, kind=values.kind, currency=payment.currency)
        is_new, was, taken = row.pk is None, row.status, row.taken_amount
        before = [getattr(row, name) for name in READ]
        for name in READ:
            setattr(row, name, values[name])
        if not is_new and before == [getattr(row, name) for name in READ]:
            continue
        # The provider may not say when it closed. Then it is the day we first saw it.
        row.closed_at = None if row.status == "open" \
            else values.closed_at or row.closed_at or dates.utcnow()
        inputs.clean(row)
        ledger.save(row)
        is_dispute = row.kind == "dispute"
        if is_new and is_dispute:
            _note(account, payment, row, "dispute.opened")
            _incident("billing:dispute_opened", row, "A customer's bank opened a dispute")
        if row.taken_amount > taken:
            take(account, payment, row, row.taken_amount - taken)
        elif row.taken_amount < taken:
            put_back(account, payment, row, taken - row.taken_amount)
        if is_dispute and row.status != "open" and (is_new or was == "open"):
            _note(account, payment, row, "dispute.closed")
        is_lost = row.status == "lost" and (is_new or was != "lost")
        if is_dispute:
            invoices = Invoice.objects.filter(allocations__payment=payment).distinct()
            flag(invoices)
            if is_lost:                 # until now nobody asked for the money
                schedule.begin_again(account, invoices)
        is_over = is_over or is_lost
    if is_over:
        # Here, because autopay needs attempts, and attempts needs this module.
        from mojo.apps.billing.services import autopay
        autopay.turn_off(account, reason="The customer's bank took a payment back")


def take(account, payment, row, amount, fingerprint="", key=None, request=None):
    """Take `amount` off the payment: its unused money first, then what it paid, newest
    first. What it has not got is its shortfall."""
    _note(account, payment, row, "payment.returned", fingerprint, key, request,
          reason="Returned by the bank", amount=amount)
    left, invoices = amount - min(amount, payment.unused_amount), {}
    for part in payment.allocations.values("invoice", "kind").annotate(
            net=Sum("amount"), last=Max("pk")).filter(net__gt=0).order_by("-last"):
        used = min(left, part["net"])
        if used:
            invoice = invoices.setdefault(
                part["invoice"], Invoice.objects.get(pk=part["invoice"]))
            ledger.move(payment, invoice, -used, part["kind"], dispute=row)
            left -= used
    _recount(account, payment, invoices.values())
    if row.kind == "return":
        schedule.begin_again(account, invoices.values())


def put_back(account, payment, row, amount):
    """The bank gave `amount` back. Each invoice gets what this dispute took from it, as far
    as it still owes that. The rest comes off the shortfall, and then it is credit."""
    _note(account, payment, row, "payment.return_reversed", amount=amount)
    left, invoices, owed = amount, {}, {}
    for part in PaymentAllocation.objects.filter(dispute=row).values("invoice", "kind").annotate(
            net=Sum("amount")).filter(net__lt=0).order_by("invoice", "kind"):
        pk = part["invoice"]
        if pk not in invoices:
            invoice = invoices[pk] = Invoice.objects.get(pk=pk)
            owed[pk] = invoice.balance_amount + invoice.written_off_amount
        used = min(left, -part["net"], owed[pk])
        if used:
            ledger.move(payment, invoices[pk], used, part["kind"], dispute=row)
            left -= used
            owed[pk] -= used
    _recount(account, payment, invoices.values())


def _recount(account, payment, invoices):
    # Once each, when everything has moved, so an event names what is owed.
    for invoice in invoices:
        ledger.recount_invoice(invoice)
    ledger.recount_payment(payment)
    ledger.recount_account(account)


def flag(invoices):
    """Mark the invoices that a payment with an open dispute is, or was, on."""
    for invoice in invoices:
        is_disputed = Dispute.objects.filter(
            payment__allocations__invoice=invoice, kind="dispute", status="open").exists()
        if invoice.is_disputed != is_disputed:
            invoice.is_disputed = is_disputed
            ledger.save(invoice)


def left_of(payment):
    """What a bank can still take back. That can be money which was refunded too."""
    return payment.amount - payment.returned_amount


def assign(account, row, payment, **call):
    """A returned bank transfer had paid this payment. Take up to all of the payment. It
    may have paid more than one: the rest becomes a row of its own, which is returned."""
    amount = min(row.amount, left_of(payment))
    rest, row.payment, row.amount = row.amount - amount, payment, amount
    row.taken_amount = amount
    ledger.save(row)
    take(account, payment, row, amount, **call)
    if not rest:
        return None
    return Dispute.objects.create(
        provider=row.provider, account=account, provider_ref=row.provider_ref, kind=row.kind,
        amount=rest, taken_amount=rest, currency=row.currency, status=row.status,
        opened_at=row.opened_at, closed_at=row.closed_at)


@transaction.atomic
def set_payment(dispute, payment, key=None, expected_revision=None, request=None):
    """Say which payment a returned bank transfer had paid. `payment` is its id."""
    account, event, fingerprint = ledger.begin(
        dispute.account_id, "payment.returned", key, {"dispute": dispute.pk, "payment": payment})
    if event:
        return
    row = Dispute.objects.select_related("provider").get(pk=dispute.pk)
    ledger.check(row, expected_revision)
    if row.payment_id:
        raise BillingError("wrong_state", "This return has a payment already")
    paid = Payment.objects.select_related("attempt__invoice").filter(
        pk=inputs.pk(payment, "payment"), account=account, method_kind="bank",
        attempt__provider=row.provider).first()
    if paid is None:
        raise BillingError("not_found", "No bank payment of this account and provider")
    if left_of(paid) <= 0:
        raise BillingError("wrong_state", "The bank has taken all of this payment back already")
    assign(account, row, paid, fingerprint=fingerprint, key=key, request=request)


def _note(account, payment, row, kind, fingerprint="", key=None, request=None, reason="", **data):
    ledger.finish(
        account, kind, fingerprint, key, request, reason=reason, invoice=payment.attempt.invoice,
        payment=payment, **{
            "amount": row.amount, "attempt": payment.attempt.uuid, "dispute": row.uuid,
            "dispute_kind": row.kind, "status": row.status,
            "due_at": row.due_at and row.due_at.isoformat(), **data})


def _incident(category, row, details):
    transaction.on_commit(lambda: report_event_suppressed(
        details, key=row.pk, category=category, level=6, group=None, dispute=row.pk,
        account=row.account_id, payment=row.payment_id, amount=row.amount))
