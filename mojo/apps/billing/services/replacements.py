"""An updated bill in place of one that was issued, and often paid already.

An issued bill never changes. `start` makes a draft of a new one with the same lines,
prices and discounts. It is changed and checked like any draft. When it is issued the first
bill is credited in full and what was paid on it moves over, in that same transaction. So
only the difference is owed, and if a part is refused the first bill stands as it was.
"""
import uuid

from django.db import transaction
from objict import objict

from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import Invoice, InvoiceLine, Payment
from mojo.apps.billing.services import credits, drafts, inputs, ledger, payments, pricing

COPIED = ("ship_to", "shipping", "discounts", "reference", "po_number", "customer_note",
          "internal_notes", "payment_instructions", "back_url", "back_label")
LINE = ("position", "kind", "description", "quantity", "unit_amount", "tax_category",
        "accounting_code", "detail")


def _check(first):
    """Refuse a bill whose lines or money are not simply its own any more."""
    ledger.check(first, None, "issued")
    if first.credited_amount or not first.total_amount:
        raise BillingError("wrong_state", "This invoice has a credit note, or nothing to credit. "
                           "Make a new invoice instead")
    if first.lines.filter(kind="subscription").exists():
        raise BillingError("not_supported", "An invoice for a subscription cannot be replaced")
    if first.is_disputed or Payment.objects.filter(
            pk__in=[part["payment"] for part in ledger.net_rows(first)],
            shortfall_amount__gt=0).exists():
        raise BillingError("dispute_open", "Money of this invoice was sent back, or is disputed. "
                           "Settle that first")


@transaction.atomic
def start(invoice, ship_to=None, shipping=None, key=None, expected_revision=None, request=None):
    """A draft that replaces an issued invoice when it is issued. Nothing moves until then.

    It goes to the same place and ships the same way for the same price, unless `ship_to`
    or `shipping` says otherwise. Both are as for `create_invoice`."""
    account, event, fingerprint = ledger.begin(invoice.account_id, "invoice.created", key, {
        "replaces": invoice.pk, "ship_to": ship_to, "shipping": shipping})
    if event:
        return event.invoice
    first = Invoice.objects.get(pk=invoice.pk)
    ledger.check(first, expected_revision)
    _check(first)
    draft = Invoice(account=account, issuer=account.issuer, mode=account.mode,
                    currency=account.currency, replaces=first,
                    **{name: getattr(first, name) for name in COPIED})
    if first.supplied_on != first.issued_on:        # it was given, and not just the day of issue
        draft.supplied_on = first.supplied_on
    if ship_to is not None:
        draft.ship_to = ship_to
    if shipping is not None:
        drafts.choose_shipping(account, draft, draft.ship_to,
                               **inputs.only(shipping, "option", "weight", "amount"))
    lines = [InvoiceLine(**{name: getattr(line, name) for name in LINE})
             for line in first.lines.exclude(kind=pricing.SHIPPING)]
    drafts.save_new(draft, drafts.price(draft, lines))
    ledger.finish(account, "invoice.created", fingerprint, key, request, invoice=draft,
                  total_amount=draft.total_amount, replaces=first.pk)
    return draft


def outcome(draft):
    """What issuing this draft would do, or None when its tax is not known yet.

    `due_amount` is left to pay on it and `credit_amount` left over. `waive_amount` is what
    `waive` would take off: only what it costs more than the first one, never what was still
    owed on that."""
    if draft.tax_status not in ("", "ready"):
        return None
    paid = draft.replaces.applied_amount()
    due = max(0, draft.total_amount - paid)
    return objict(
        paid_amount=paid, due_amount=due, credit_amount=max(0, paid - draft.total_amount),
        waive_amount=min(due, max(0, draft.total_amount - draft.replaces.total_amount)))


def settle(invoice, reason=None, waive=False, request=None):
    """Put a new invoice in the place of the one it replaces. The caller has the lock, and
    issued it a moment ago in the same transaction."""
    reason, first = inputs.text(reason, "reason"), Invoice.objects.get(pk=invoice.replaces_id)
    _check(first)
    invoice.replaces = first
    found, paid = outcome(invoice), {}
    for part in ledger.net_rows(first):
        paid[part["payment"]] = paid.get(part["payment"], 0) + part["net"]
    note = credits.credit(first, reason, request=request,
                          customer_note=f"Replaced by invoice {invoice.number}")
    # The same payments, so each keeps its hold and can still go back to its card. What is
    # left over is what `ledger.release` takes first: goodwill, then the newest payment.
    left = found.paid_amount - found.credit_amount
    for payment in sorted(Payment.objects.filter(pk__in=paid), key=lambda row: (
            row.method_kind == "goodwill", row.received_on, row.pk)):
        used = min(left, paid[payment.pk])
        if used:
            ledger.move(payment, invoice, used, "credit")
            ledger.recount_payment(payment)
            left -= used
    ledger.recount_invoice(invoice)
    account = ledger.lock_account(invoice.account_id)
    ledger.recount_account(account)
    waived = found.waive_amount if waive else 0
    if waived:
        payments.record_payment(
            account, waived, "goodwill", invoice.issued_on, str(uuid.uuid4()),
            [{"invoice": invoice.pk, "amount": waived}], reason=reason, request=request)
        invoice.refresh_from_db()
    ledger.record(
        request, issuer_id=first.issuer_id, account_id=first.account_id, invoice=first,
        kind="invoice.replaced", reason=reason, data={
            "replaced_by": invoice.pk, "credit_note": note.pk, "waived_amount": waived,
            "paid_amount": found.paid_amount, "due_amount": found.due_amount - waived,
            "credit_amount": found.credit_amount})
    invoice._waived = waived
    return invoice


def approval_amount(invoice):
    """What decides whether a second person has to issue an invoice: what was added to it by
    hand. For one that replaces another that is only what was added since, or how much lower
    its total is when that is more. What `waive` took off counts too."""
    if not invoice.replaces_id:
        return drafts.manual_amount(invoice)
    first = Invoice.objects.get(pk=invoice.replaces_id)
    added = sum(max(0, now - then) for now, then in zip(
        drafts.by_hand(invoice), drafts.by_hand(first)))
    return max(first.total_amount - invoice.total_amount, added) + getattr(invoice, "_waived", 0)


def lower_amount(invoice):
    """The part of `approval_amount` that lets the customer pay less: all but the charges that
    were added by hand."""
    off = drafts.by_hand(invoice)[0]
    if not invoice.replaces_id:
        return off
    first = Invoice.objects.get(pk=invoice.replaces_id)
    return max(0, first.total_amount - invoice.total_amount, off - drafts.by_hand(first)[0]) + \
        getattr(invoice, "_waived", 0)
