"""Money sent back from an online payment."""
from django.db import transaction

from mojo.apps.incident import report_event_suppressed
from mojo.apps.billing.models import Refund
from mojo.apps.billing.services import inputs, ledger


def apply(account, payment, found):
    """Make our refunds what the provider's list for this payment says. The caller has the
    account lock.

    One without our reference was made at the provider. It takes unused money and leaves
    every invoice paid, or autopay could charge for the same again."""
    is_changed = False
    for values in found:
        row = payment.refunds.filter(uuid=values.reference).first() if values.reference \
            else payment.refunds.filter(provider_ref=values.ref).first()
        if row is None:
            if values.status == "failed":
                continue                # it came and went before we ever read it
            row = Refund(account=account, payment=payment, amount=values.amount,
                         currency=payment.currency, source="provider")
            row.save()
            note(account, row, "refund.started")
            _incident("billing:refund_outside", row, "A refund was made at the payment provider")
        now = (values.ref, values.status, values.failure_code)
        if (row.provider_ref, row.status, row.failure_code) == now:
            continue
        was = row.status
        row.provider_ref, row.status, row.failure_code = now
        inputs.clean(row)
        ledger.save(row)
        is_changed = True
        if row.status != was and row.status in ("succeeded", "failed"):
            note(account, row, f"refund.{row.status}")
        if row.status == "failed" != was:
            _incident("billing:refund_failed", row, "A refund failed. The money is credit again")
    if is_changed:
        ledger.recount_payment(payment)
        ledger.recount_account(account)


def note(account, row, kind, fingerprint="", key=None, request=None):
    ledger.finish(account, kind, fingerprint, key, request, reason=row.reason,
                  invoice=row.payment.attempt.invoice, payment=row.payment, amount=row.amount,
                  refund=row.uuid, source=row.source)


def _incident(category, row, details):
    transaction.on_commit(lambda: report_event_suppressed(
        details, key=row.pk, category=category, level=6, group=None, refund=row.pk,
        account=row.account_id, payment=row.payment_id, amount=row.amount))
