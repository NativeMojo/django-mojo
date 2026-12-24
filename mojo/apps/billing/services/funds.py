"""Money a customer sent by bank transfer: what no payment took, and what the bank took back.

It is at the provider, which puts it on the next transfer this customer chooses. So it is
never credit here, or it would count twice. A person decides what happens with it.
"""
import datetime

from django.db import transaction

from mojo.apps.incident import report_event_suppressed
from mojo.helpers import dates
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import (
    Dispute, Invoice, Payment, PaymentAttempt, ProviderCustomer)
from mojo.apps.billing.models.payment_attempt import STAFF
from mojo.apps.billing.services import attempts, disputes, ledger, providers
from mojo.apps.billing.services.providers.base import ProviderUnavailable

TRIES = 3
KEPT = datetime.timedelta(days=3)       # how long money moved to the business is news


def _read(row):
    return providers.connect(row.provider).call(
        "get_funds", row.provider_ref, row.account.currency)


def sync(customer):
    """Read the payments that wait for this customer, then the money itself. Safe to repeat.

    A payment first, because money taken back can only be matched with one we know."""
    for attempt in PaymentAttempt.objects.filter(customer=customer, status="action_required"):
        attempts.sync(attempt)
    for _ in range(TRIES):
        row = ProviderCustomer.objects.select_related("provider", "account").get(pk=customer.pk)
        if _apply(row, _read(row)):
            return
    raise ProviderUnavailable()


@transaction.atomic
def _apply(row, found):
    """False when this customer was read again since, so this answer may be old."""
    account = ledger.lock_account(row.account_id)
    stored = ProviderCustomer.objects.select_related("provider").get(pk=row.pk)
    if stored.revision != row.revision:
        return False
    was, stored.unplaced_amount = stored.unplaced_amount, found.unused_amount
    ledger.save(stored)
    if stored.unplaced_amount > was:
        _incident("billing:payment_unplaced", f"{stored.pk}-{stored.revision}", stored,
                  "A bank transfer arrived that no payment took", stored.unplaced_amount)
    for each in found.kept:
        if each.created > dates.utcnow() - KEPT:
            _incident("billing:payment_unplaced", each.ref, stored,
                      "The payment provider moved a bank transfer to the business, and no payment "
                      "took it", each.amount)
    known = set(Dispute.objects.filter(
        provider=stored.provider, account=account).values_list("provider_ref", flat=True))
    for each in found.reversals:
        if each.ref not in known:
            _take_back(account, stored, each)
    return True


def _take_back(account, customer, each):
    """Save a transfer that the bank took back, and take it off the payment it had paid."""
    row = Dispute.objects.create(
        provider=customer.provider, account=account, provider_ref=each.ref, kind="return",
        amount=each.amount, taken_amount=each.amount, currency=account.currency, status="lost",
        opened_at=each.created, closed_at=each.created)
    payment = each.payment_ref and Payment.objects.select_related("attempt__invoice").filter(
        account=account, attempt__provider=customer.provider, provider_ref=each.payment_ref).first()
    if payment and disputes.left_of(payment) > 0:
        row = disputes.assign(account, row, payment)
    if row:
        _incident("billing:return_unmatched", each.ref, customer,
                  "A bank took a transfer back. Say which payment it had paid", row.amount)


def _incident(category, key, customer, details, amount):
    # Each is found once, but the job that found it may run again.
    transaction.on_commit(lambda: report_event_suppressed(
        details, key=key, category=category, level=6, group=None, window=4 * 86400,
        account=customer.account_id, provider=customer.provider_id, amount=amount))


def use_transfer(invoice, key=None, expected_revision=None, request=None):
    """Pay an invoice with a bank transfer that arrived, short or not, and that no payment
    took. A transfer that waits for this invoice is closed first, but only when there is money
    to use. The same `key` returns the same attempt, and never takes the money twice."""
    def save(customer=None, money=0):
        return _save(invoice, key, expected_revision, request, customer, money)
    attempt, is_new = save()
    if attempt is None:
        found = _find_money(invoice)
        # Without any this only says so when the invoice was paid meanwhile.
        attempt, is_new = attempts.run(lambda: save(*found))
    if attempt is None:
        raise BillingError("wrong_state", "No bank transfer has arrived that could pay this invoice")
    attempt = attempts.go_on(attempt, is_new)
    try:
        sync(attempt.customer)
    except ProviderUnavailable:
        pass                        # the money is on the invoice. A later read has the rest
    return attempt


@transaction.atomic
def _save(invoice, key, expected_revision, request, customer, money):
    """The attempt, and whether it is new. None when it is only known that there may be one."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "payment.started", key, {"invoice": invoice.pk, "source": STAFF})
    if event:
        return PaymentAttempt.objects.get(uuid=event.data["attempt"]), False
    row = Invoice.objects.get(pk=invoice.pk)
    ledger.check(row, expected_revision, "issued")
    ledger.check_no_offer(row)
    if not row.balance_amount:
        raise BillingError("wrong_state", "This invoice has no balance")
    if Dispute.objects.filter(account=account, payment=None).exists():
        raise BillingError("wrong_state", "A bank took a transfer back. Say first which payment it had paid")
    if customer is None:
        return None, True
    return attempts.create(
        account, row, customer.provider, min(money, row.balance_amount), source=STAFF,
        customer=customer, fingerprint=fingerprint, key=key, request=request), True


def _find_money(invoice):
    """Whose money can pay it, and how much there is. That is whoever chose the last transfer for it,
    or else any other customer of the account with money that no payment took. None and 0
    when there is no money."""
    last = PaymentAttempt.objects.filter(invoice=invoice).exclude(instructions_url="").order_by("pk").last()
    rows = [last.customer] if last is not None else []
    rows += ProviderCustomer.objects.filter(
        account=invoice.account_id, unplaced_amount__gt=0).exclude(
        pk__in=[row.pk for row in rows]).order_by("pk")
    for row in rows:                # refused now, not after a transfer was closed for it
        providers.connect(row.provider).check("charge_funds")
    if last is not None and last.is_open():
        last = attempts.sync(last)
    if last is not None and last.waits_for_transfer() and (
            last.received_amount or any(_read(row).unused_amount for row in rows)):
        last = attempts.close_open(last)
    if last is None or not last.is_open():
        for row in rows:
            money = _read(row).unused_amount
            if money:
                return row, money
            sync(row)               # another transfer of this customer took it
    return None, 0
