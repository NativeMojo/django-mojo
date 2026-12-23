"""Money sent back from an online payment.

A refund is off the payment before the provider is asked, so the same money is never sent
twice. When nobody knows whether it was sent, the provider is read before it is asked again.
"""
import datetime

from django.db import transaction
from django.db.models import F, Q
from objict import objict

from mojo.apps import jobs
from mojo.apps.incident import report_event_suppressed
from mojo.helpers import dates, logit
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import Dispute, Payment, PaymentAttempt, Refund
from mojo.apps.billing.services import inputs, ledger, providers
from mojo.apps.billing.services.providers.base import ProviderRefused

RETRY = datetime.timedelta(minutes=5)       # nobody knows yet whether it was sent
WAIT = datetime.timedelta(hours=6)          # to a bank account it takes days
STUCK = datetime.timedelta(days=1)
MAX_DUE = 200


@transaction.atomic
def create(payment, reason=None, key=None, amount=None, expected_revision=None, request=None,
           credit_refund=None):
    """Send back what an online payment has left, or `amount` of it. A job asks the
    provider after the commit. To refund a part of a paid invoice, credit that part first.

    The same `key` returns the same refund, and never sends the money twice.
    `credit_refund` is for services.credit_refunds, which does both in one step."""
    account, event, fingerprint = ledger.begin(
        payment.account_id, "refund.started", key,
        {"payment": payment.pk, "reason": reason, "amount": amount})
    if event:
        return Refund.objects.get(uuid=event.data["refund"])
    reason = inputs.text(reason, "reason")
    row = Payment.objects.select_related("attempt__provider", "attempt__invoice").get(pk=payment.pk)
    ledger.check(row, expected_revision)
    if row.attempt is None:
        raise BillingError("wrong_state", "Only an online payment can be sent back from here")
    providers.connect(row.attempt.provider).check("refund")
    if row.hold_until and row.hold_until > dates.utcnow():
        day = account.issuer.local_day(row.hold_until).isoformat()
        raise BillingError("wrong_state", f"This bank payment can still be taken back until {day}")
    if row.disputes.filter(status="open", taken_amount__gt=0).exists():
        raise BillingError("dispute_open", "The customer's bank has taken money of this payment back")
    if row.method_kind == "bank" and Dispute.objects.filter(account=account, payment=None).exists():
        # It may have been this one, and then its money is gone already.
        raise BillingError("wrong_state", "A bank took a transfer back. Say first which payment it had paid")
    limit = min(row.unused_amount, account.credit_amount)
    amount = limit if amount is None else inputs.amount(amount)
    if not 0 < amount <= limit:
        raise BillingError("over_limit", "More than what is left of this payment")
    refund = Refund(account=account, payment=row, amount=amount, currency=row.currency, reason=reason,
                    credit_refund=credit_refund)
    inputs.clean(refund)
    refund.save()
    ledger.recount_payment(row)
    ledger.recount_account(account)
    note(account, refund, "refund.started", fingerprint, key, request)
    jobs.publish("mojo.apps.billing.asyncjobs.send_refund", {"refund": refund.pk}, max_retries=0,
                 idempotency_key=f"billing-refund-{refund.pk}")
    return refund


def send(refund):
    """Ask the provider for a refund, unless it has it already, and read what became of it.
    Safe to repeat. Without an answer it raises, and the refund stays `created`."""
    from mojo.apps.billing.services import attempts     # it needs this module
    row = Refund.objects.select_related("account", "payment__attempt__provider").get(pk=refund.pk)
    attempt, refused = row.payment.attempt, None
    if row.status == "created":
        provider, ref = providers.connect(attempt.provider), row.payment.provider_ref
        found = provider.call("get_payment", ref).refunds
        if row.uuid not in [one.reference for one in found]:
            try:
                provider.call("refund", row.uuid, ref, row.amount, row.currency, row.account.email)
            except ProviderRefused as err:
                refused = err.failure_code
    attempts.sync(attempt)
    if refused:
        _refused(row, refused)
    return Refund.objects.get(pk=row.pk)


@transaction.atomic
def _refused(refund, failure_code):
    account = ledger.lock_account(refund.account_id)
    row = Refund.objects.select_related("payment__attempt__invoice").get(pk=refund.pk)
    if row.status == "created":
        apply(account, row.payment, [objict(
            ref="", reference=row.uuid, status="failed", failure_code=failure_code)])


def due(now=None):
    """Refunds to send or to read again, for when a job or a webhook never came."""
    now = now or dates.utcnow()
    read_at = F("payment__attempt__checked_at")
    return Refund.objects.filter(
        Q(status="created", created__lte=now - RETRY)
        | Q(status__in=("submitted", "action_required"), payment__attempt__checked_at__lte=now - WAIT)
    ).order_by(read_at.asc(nulls_first=True), "pk")


def sweep(rows, limit=MAX_DUE):
    """Do that for each of `due`. A provider that cannot be asked waits for the next run."""
    down = set()
    for row in rows.select_related("payment__attempt")[:limit]:
        attempt = row.payment.attempt
        if attempt.provider_id in down:
            continue
        PaymentAttempt.objects.filter(pk=attempt.pk).update(checked_at=dates.utcnow())
        try:
            send(row)
        except BillingError:
            down.add(attempt.provider_id)
        except Exception:           # one bad answer must not stop the others
            logit.exception(f"billing: refund {row.pk} could not be sent or read")
    for row in rows.filter(status="created", created__lte=dates.utcnow() - STUCK)[:limit]:
        _incident("billing:refund_stuck", row, "Nobody knows for a day whether a refund was sent",
                  window=86400)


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
    """The invoice is the one that was credited with it, or else the one that was paid."""
    about, invoice = row.credit_refund, row.payment.attempt.invoice
    more = {"credit_refund": about.pk} if about else {}
    ledger.finish(account, kind, fingerprint, key, request, reason=row.reason,
                  invoice=about.invoice if about else invoice, payment=row.payment,
                  amount=row.amount, refund=row.uuid, source=row.source, **more)


def _incident(category, row, details, window=3600):
    transaction.on_commit(lambda: report_event_suppressed(
        details, key=row.pk, category=category, level=6, group=None, window=window,
        refund=row.pk, account=row.account_id, payment=row.payment_id, amount=row.amount))
