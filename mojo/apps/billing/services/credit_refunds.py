"""A credit note and the refund of its money, as one step.

It is done at once, or waits until the project says that the goods are back. The credit
note and the refunds are saved together or not at all. The provider is asked after that,
so a refund can still fail. Its money is the account's credit then, and only the refund is
tried again.
"""
from django.db import transaction
from objict import objict

from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import CreditRefund, Invoice, Payment
from mojo.apps.billing.services import credits, inputs, ledger, refunds


class _Undo(Exception):
    pass


def _undone(call):
    """What a call finds, without anything it did."""
    try:
        with transaction.atomic():
            raise _Undo(call())
    except _Undo as done:
        return done.args[0]


def _new(account, invoice, reason, customer_note=""):
    row = CreditRefund(account=account, invoice=invoice, currency=invoice.currency, reason=reason,
                       customer_note=customer_note)
    inputs.clean(row)
    row.save()
    return row


def _run(row, lines, request=None):
    """Credit the lines, and send back what the credit note frees of each online payment.
    What was sent back before frees nothing. A check and goodwill stay the account's credit."""
    credit = ledger.lock_account(row.account_id).credit_amount
    online = Payment.objects.filter(
        pk__in=[part["payment"] for part in ledger.net_rows(row.invoice)],
        attempt__isnull=False).order_by("-received_on", "-pk")
    unused = dict(online.values_list("pk", "unused_amount"))
    note = credits.credit(row.invoice, row.reason, lines, row.customer_note, request=request)
    sent = []
    for payment in online:
        amount = payment.unused_amount - unused[payment.pk]
        if amount:
            sent.append(refunds.create(
                payment, row.reason, amount=amount, request=request, credit_refund=row))
    if not sent:
        raise BillingError(
            "over_limit", "None of this was paid online, so it cannot be sent back. Credit it only")
    return objict(
        note=note, refunds=sent, credit_amount=note.total_amount,
        refund_amount=sum(refund.amount for refund in sent),
        kept_amount=ledger.lock_account(row.account_id).credit_amount - credit,
        lines=[{"line": line.invoice_line_id, "amount": line.net_amount}
               for line in note.lines.order_by("pk")])


def _credited(row, found, request):
    row.state, row.credit_note = "credited", found.note
    ledger.save(row)
    _record(row, "credited", request, credit_note=found.note.pk)
    return row


def _record(row, verb, request, reason="", **data):
    ledger.record(request, issuer_id=row.invoice.issuer_id, account_id=row.account_id,
                  invoice=row.invoice, kind=f"credit_refund.{verb}", reason=reason or row.reason,
                  data={"credit_refund": row.pk, "credit_amount": row.credit_amount,
                        "refund_amount": row.refund_amount, **data})


def preview(invoice, lines=None):
    """What `start` would do with these lines now. It saves nothing.

    `kept_amount` is what stays the account's credit, because it was not paid online."""
    found = _undone(lambda: _run(
        _new(ledger.lock_account(invoice.account_id), invoice, "Preview"), lines))
    return {"currency": invoice.currency, "lines": found.lines,
            "tax_amount": found.note.tax_amount, "credit_amount": found.credit_amount,
            "refund_amount": found.refund_amount, "kept_amount": found.kept_amount,
            "refunds": [{"payment": row.payment_id, "amount": row.amount,
                         **{name: getattr(row.payment, name)
                            for name in ("paid_with", "brand", "last4")}} for row in found.refunds]}


@transaction.atomic
def start(invoice, reason=None, lines=None, customer_note="", wait=False, key=None,
          expected_revision=None, request=None):
    """Credit some lines, or all that is left, and send their money back. `lines` is as for
    `credits.credit`. With `wait` nothing moves until `go_ahead`, but it is refused now when
    it could not be done now."""
    account, event, fingerprint = ledger.begin(invoice.account_id, "credit_refund.asked", key, {
        "invoice": invoice.pk, "reason": reason, "lines": lines, "customer_note": customer_note,
        "wait": wait})
    if event:
        return CreditRefund.objects.get(pk=event.data["credit_refund"])
    stored = Invoice.objects.get(pk=invoice.pk)
    ledger.check(stored, expected_revision, "issued")
    row = _new(account, stored, inputs.text(reason, "reason"), customer_note)
    wait = inputs.flag(wait, "wait")
    found = _undone(lambda: _run(row, lines)) if wait else _run(row, lines, request)
    row.lines, row.credit_amount, row.refund_amount = (
        found.lines, found.credit_amount, found.refund_amount)
    ledger.finish(account, "credit_refund.asked", fingerprint, key, request, reason=reason,
                  invoice=stored, credit_refund=row.pk, credit_amount=row.credit_amount,
                  refund_amount=row.refund_amount, wait=wait)
    if not wait:
        return _credited(row, found, request)
    ledger.save(row)
    return row


@transaction.atomic
def go_ahead(credit_refund, expected_revision=None, request=None):
    """The goods are back: credit and refund what was asked for. When an amount is not the
    same any more nothing moves, because nobody approved the new one."""
    row = credit_refund.lock_stored()
    if row.state == "credited":
        return row
    ledger.check(row, expected_revision, "waiting")
    found = _run(row, row.lines, request)
    if (found.credit_amount, found.refund_amount) != (row.credit_amount, row.refund_amount):
        raise BillingError("record_changed", "The amounts changed since this was asked for. "
                           "Cancel it, and ask again")
    return _credited(row, found, request)


@transaction.atomic
def retry(credit_refund, expected_revision=None, request=None):
    """Send again what failed, the same amount to the same payment. It credits nothing."""
    row = credit_refund.lock_stored()
    failed = row.failed_refunds()
    if row.state == "credited" and not failed:
        return row
    ledger.check(row, expected_revision, "credited")
    for last in failed:
        if last.payment.refunds.filter(pk__gt=last.pk, credit_refund=None).exclude(
                status="failed").exists():
            raise BillingError("wrong_state", "This payment was refunded in another way since. "
                               "If that was for this, cancel it. Or refund the payment itself")
        refunds.create(last.payment, row.reason, amount=last.amount, request=request,
                       credit_refund=row)
    ledger.save(row)
    return row


@transaction.atomic
def cancel(credit_refund, reason=None, expected_revision=None, request=None):
    """Drop one that waits. One whose refund failed is closed: what was credited stays the
    account's credit, or was paid back in another way, and it is not tried again."""
    row = credit_refund.lock_stored()
    if row.state in ("canceled", "closed"):
        return row
    reason, status = inputs.text(reason, "reason"), row.shown_status()
    ledger.check(row, expected_revision)
    if status not in ("waiting", "refund_failed"):
        raise BillingError("wrong_state", f"This is {status}")
    row.state = "canceled" if status == "waiting" else "closed"
    ledger.save(row)
    _record(row, row.state, request, reason)
    return row
