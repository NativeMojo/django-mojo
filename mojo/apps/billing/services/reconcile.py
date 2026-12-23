"""The daily check of a provider: what no webhook told us, and what it paid out.

It only finds what to read again. Money still moves in `attempts.sync` and `funds.sync`.
"""
import datetime

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Sum

from mojo.apps.account.services import group_hierarchy
from mojo.apps.incident import report_event_suppressed
from mojo.helpers import dates, logit
from mojo.apps.billing.models import (
    BillingProvider, Payment, PaymentAttempt, Payout, PayoutItem, ProviderCustomer)
from mojo.apps.billing.models.payment_attempt import STAFF
from mojo.apps.billing.services import attempts, funds, ledger, providers
from mojo.apps.billing.services.providers.base import ProviderRefused, ProviderUnavailable

OVERLAP = datetime.timedelta(days=3)
FRESH = datetime.timedelta(hours=1)     # a payment's row in the balance can come later
PAYOUTS = datetime.timedelta(days=30)   # one that is on its way, or cannot be read yet
RECENT = datetime.timedelta(days=90)    # how long after a payment its money still moves


def due():
    """Every active provider, and one that was switched off while its money still moves."""
    recent = Payment.objects.filter(
        attempt__provider=OuterRef("pk"), created__gte=dates.utcnow() - RECENT)
    rows = BillingProvider.objects.filter(Q(is_active=True) | Exists(recent)).order_by("pk")
    return [row for row in rows if row.keys_are_set()]


def run(provider):
    """Safe to repeat. Without an answer it raises, and the next run starts from the same point."""
    now, client = dates.utcnow(), providers.connect(provider)
    if not _key_works(provider, client):
        _incident("billing:key_refused", provider, provider,
                  "The payment provider does not accept the key any more", window=43200)
        return
    since = provider.checked_through - OVERLAP if provider.checked_through else provider.created
    rows = client.call("list_transactions", since, now)
    _payments(provider, rows, since, now)
    _each(_customers(provider, rows, now), funds.sync)
    # A payout from before this provider was added holds nothing of ours.
    _payouts(provider, client, max(min(since, now - PAYOUTS), provider.created))
    BillingProvider.objects.filter(pk=provider.pk).update(checked_through=now)


def _key_works(provider, client):
    try:
        found = client.call("check_connection")
    except ProviderRefused:
        return False
    return (found.account_ref, found.mode) == (provider.account_ref, provider.mode)


def _each(rows, work):
    for row in rows:
        try:
            work(row)
        except ProviderUnavailable:
            raise
        except Exception:           # one bad answer must not stop the others
            logit.exception(f"billing: the daily check could not read {row}")


# ---- payments ----

def _payments(provider, rows, since, now):
    """Read what the balance shows and we do not have, then compare each payment with it.
    A refund or a dispute made at the provider names only the payment."""
    paid, went_back = {}, set()
    for row in rows:
        if row.kind == "payment":
            paid.setdefault(row.payment_ref, []).append(row)
        elif row.kind in ("refund", "return"):
            went_back.add(row.payment_ref)
    references = {row.reference for each in paid.values() for row in each if row.reference}
    _each(PaymentAttempt.objects.filter(
        Q(uuid__in=references, payment=None) | Q(payment__provider_ref__in=went_back)
        | Q(payment__disputes__status="open"), provider=provider).distinct(), attempts.sync)
    ours = Payment.objects.filter(
        Q(created__gte=since) | Q(provider_ref__in=paid), attempt__provider=provider,
        created__lte=now - FRESH).select_related("attempt")
    _each([row for row in ours if not _is_whole(row, paid.get(row.provider_ref))],
          lambda row: _compare(provider, row, paid.get(row.provider_ref, ())))


def _is_whole(payment, rows):
    """Whether these rows are this payment. In another currency nobody can tell."""
    return bool(rows) and (rows[0].currency != payment.currency
                           or sum(row.gross for row in rows) == payment.amount)


def _compare(provider, payment, rows):
    """A debit's row can be older than the payment, and is not in the list then. So it is
    enough that the provider names one, and that it fits when we have it."""
    attempt = attempts.sync(payment.attempt)
    named = [row for row in rows if row.ref == attempt._transaction_ref]
    if attempt._problem or not attempt._transaction_ref or named and not _is_whole(payment, named):
        _incident("billing:check_mismatch", payment, provider,
                  "A payment is not what the payment provider has", payment=payment.pk,
                  account=payment.account_id, amount=payment.amount)


def _customers(provider, rows, now):
    """Whoever pays by bank transfer: money can arrive, stay unused or be taken back."""
    transfers = PaymentAttempt.objects.filter(
        ~Q(instructions_url="") | Q(source=STAFF), customer=OuterRef("pk"),
        created__gte=now - RECENT)
    named = {row.customer_ref for row in rows if row.kind == "return" and not row.payment_ref}
    return ProviderCustomer.objects.filter(
        Q(provider_ref__in=named) | Q(unplaced_amount__gt=0) | Exists(transfers), provider=provider)


# ---- payouts ----

def _payouts(provider, client, since):
    for row in client.call("list_payouts", since):
        payout, _ = Payout.objects.get_or_create(
            provider=provider, provider_ref=row.ref, defaults={
                "amount": row.amount, "currency": row.currency, "status": "pending",
                "arrives_on": row.arrives_on})
        items = None
        if row.contents == "ready" and payout.contents != "complete":
            items = client.call("get_payout_items", row.ref)
        _save_payout(provider, payout, row, items)


@transaction.atomic
def _save_payout(provider, payout, row, items):
    payout = group_hierarchy.lock_rows(Payout.objects.filter(pk=payout.pk)).get()
    was, had = payout.status, payout.contents
    payout.status, payout.arrives_on = row.status, row.arrives_on
    if had != "complete":
        payout.contents = _save_items(provider, payout, items) if items is not None else row.contents
    payout.save()
    if payout.contents != had and payout.contents in ("mismatch", "not_listed"):
        _incident("billing:payout_incomplete", payout, provider,
                  "What is in a payout is not known, or does not add up", payout=payout.pk, amount=payout.amount)
    if (was, payout.status) == ("paid", "failed"):
        _incident("billing:check_mismatch", payout, provider,
                  "A payout failed after it was paid", payout=payout.pk, amount=payout.amount)
    is_done = (payout.status, payout.contents) == ("paid", "complete")
    if is_done and (was, had) != ("paid", "complete"):
        ledger.record(None, issuer_id=provider.issuer_id, kind="payout.paid", data={
            "payout": payout.pk, "mode": provider.mode, "amount": payout.amount,
            "currency": payout.currency})


def _save_items(provider, payout, items):
    ours = dict(Payment.objects.filter(
        attempt__provider=provider, provider_ref__in={row.payment_ref for row in items}
    ).values_list("provider_ref", "pk"))
    PayoutItem.objects.bulk_create([PayoutItem(
        payout=payout, provider_ref=row.ref, kind=row.kind, payment_id=ours.get(row.payment_ref),
        gross_amount=row.gross, fee_amount=row.fee, net_amount=row.net)
        for row in items], ignore_conflicts=True)       # some may be here from an earlier day
    found = payout.items.aggregate(total=Sum("net_amount"))["total"] or 0
    return "complete" if found == payout.amount else "mismatch"


def _incident(category, row, provider, details, window=4 * 86400, **ids):
    """Once for each row, although the days that are read overlap."""
    transaction.on_commit(lambda: report_event_suppressed(
        details, key=f"{type(row).__name__}-{row.pk}", category=category, level=6, group=None,
        window=window, provider=provider.pk, **ids))
