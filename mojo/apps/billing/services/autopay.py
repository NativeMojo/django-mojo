"""Charging an account's default payment method, when the customer agreed to it.

The billing run charges, see recurring.py. It decides and saves the try under the account
lock, so a customer who said no before that is not charged. A try with no known result
blocks the next one. After a failure a later run tries again, or gives up.
"""
import datetime

from django.db import transaction
from django.db.models import Exists, OuterRef, Subquery
from objict import objict

from mojo.helpers import dates
from mojo.helpers.crypto.hash import hash_to_hex
from mojo.models.rest import _resolve_stamp_actor
from mojo.apps.billing.errors import BillingError, PaymentInProgress
from mojo.apps.billing.models import (
    AutopayConsent, BillingAccount, BillingEvent, Invoice, InvoiceLine, PaymentAllocation,
    PaymentAttempt, SubscriptionChangeItem)
from mojo.apps.billing.models.payment_attempt import AUTOPAY, OPEN
from mojo.apps.billing.services import attempts, inputs, ledger, payments, providers
from mojo.apps.billing.services.attempts import OFFERS
from mojo.apps.billing.services.providers.base import ProviderRefused

TEXT = (
    "I allow {business} to charge my default payment method for each recurring invoice on its "
    "due date. If a payment fails, it may be tried again within about a week. A charge above my "
    "limit, or much larger than usual, waits for my approval. I can turn this off at any time.")
DAY = datetime.timedelta(days=1)
EXPIRES = datetime.timedelta(hours=24)      # how long a lost answer blocks the next try
# Days to wait after each failure. After any other code, or the last one, it gives up.
WAITS = {("card", "declined"): (3, 2, 2), ("card", "insufficient_funds"): (3, 2, 2),
         ("bank", "insufficient_funds"): (3,)}


# ---- the customer's permission ----

def text(account):
    """The words a customer agrees to, and their version."""
    words = TEXT.format(business=account.issuer.legal_name)
    return words, hash_to_hex(words)[:12]


def find(account):
    return AutopayConsent.objects.filter(account=account, revoked_at=None).first()


def find_method(account):
    """The default method, when the provider that takes payments now has it."""
    method, provider = account.default_payment_method, providers.find_active(account)
    if method and provider and method.status == "active" and method.provider_id == provider.pk:
        return method
    return None


@transaction.atomic
def turn_on(account, version, max_amount=None, key=None, request=None, today=None):
    """Agree to the words of `version`. Invoices due from today on are charged. A new
    limit for a consent that is on keeps its first day."""
    account, event, fingerprint = ledger.begin(
        account.pk, "autopay.turned_on", key, {"version": version, "max_amount": max_amount})
    if event:
        return AutopayConsent.objects.get(pk=event.data["consent"])
    words, current = text(account)
    if version != current:
        raise BillingError("record_changed", "This text changed. Read it and agree again.")
    if find_method(account) is None:
        raise BillingError("wrong_state", "Save a payment method first")
    old = find(account)
    if old:
        _end(old)
    consent = AutopayConsent(
        account=account, text=words,
        # A key can be linked to a person, who did not read this.
        user=None if getattr(request, "api_key", None) else _resolve_stamp_actor(request),
        max_amount=None if max_amount is None else inputs.amount(max_amount, "max_amount"),
        starts_on=old.starts_on if old else today or account.issuer.local_day(),
        ip=request.ip if request else None)
    inputs.clean(consent)
    consent.save()
    ledger.save(account)
    ledger.finish(account, "autopay.turned_on", fingerprint, key, request,
                  consent=consent.pk, max_amount=consent.max_amount)
    for invoice in _covered("", "held").filter(account=account).order_by("pk"):
        review(account, invoice)
    return consent


def _end(consent):
    consent.revoked_at = dates.utcnow()
    consent.save()


@transaction.atomic
def turn_off(account, reason="", key=None, expected_revision=None, request=None):
    """End it. Also an approval that was given is over."""
    account, event, fingerprint = ledger.begin(
        account.pk, "autopay.turned_off", key, {"reason": reason})
    if event:
        return
    ledger.check(account, expected_revision)
    consent = find(account)
    if consent is None:
        return
    _end(consent)
    for invoice in Invoice.objects.filter(account=account, autopay_state__in=("held", "approved")):
        invoice.autopay_state = ""
        ledger.save(invoice)
    ledger.save(account)
    ledger.finish(account, "autopay.turned_off", fingerprint, key, request, reason=reason,
                  consent=consent.pk, max_amount=consent.max_amount)


# ---- a bill that is too large waits ----

def _covered(*states):
    """Unpaid bills that a consent covers. The first bill of a sign-up is not one: the
    customer pays it to start. One that is disputed at the bank waits for the result."""
    consent = AutopayConsent.objects.filter(
        account=OuterRef("account"), revoked_at=None, starts_on__lte=OuterRef("due_on"))
    signup = InvoiceLine.objects.filter(invoice=OuterRef("pk"), subscription__state="pending")
    return Invoice.objects.filter(
        Exists(consent), ~Exists(signup), state="issued", recurring_on__isnull=False,
        balance_amount__gt=0, is_disputed=False, autopay_state__in=states)


def review(account, invoice):
    """Hold a bill that needs the customer's approval. The caller has the lock."""
    from mojo.apps.billing.services import renewals     # here, because it needs invoices
    if not _covered("", "held").filter(pk=invoice.pk).exists():
        return
    limit, renewal = find(account).max_amount, renewals.check(account, invoice)
    if limit is not None and invoice.balance_amount > limit:
        why = "limit"
    elif renewal.waits:
        why = "renewal"
    else:
        why = "unusual" if _is_unusual(account, invoice, renewal.told) else ""
    was, invoice.autopay_state = invoice.autopay_state, "held" if why else ""
    if invoice.autopay_state != was:
        ledger.save(invoice)
        if why:
            ledger.finish(account, "autopay.held", "", None, None, invoice=invoice,
                          amount=invoice.balance_amount, why=why)


def _is_unusual(account, invoice, told=()):
    """Whether it is over twice the largest of the bills before it: the last one of each
    subscription on it, or of each other one of the account when all of these are new.

    All of it is before tax. Those count at full price, without part periods and discounts.
    A new subscription is left out when it costs no more than the largest one the account
    already pays for. So is what a dearer plan costs more, when the customer chose it, and a
    yearly renewal that they were `told` of. A bill that still waits for approval says nothing
    about what is usual."""
    billed = InvoiceLine.objects.filter(
        invoice__account=account, invoice__state="issued", subscription__isnull=False
    ).exclude(invoice=invoice).exclude(invoice__autopay_state="held", invoice__balance_amount__gt=0)
    before = billed.filter(
        subscription=OuterRef("subscription"), period_start__lt=OuterRef("period_start")
    ).order_by("-period_start").values("invoice")[:1]
    lines = list(invoice.lines.filter(subscription__isnull=False).annotate(before=Subquery(before)))
    earlier = {line.before for line in lines if line.before}
    if not earlier:
        earlier = set(billed.exclude(subscription__in=[line.subscription_id for line in lines])
                      .order_by("subscription", "-period_start").distinct("subscription")
                      .values_list("invoice", flat=True))
    if not earlier:
        return False
    usual, largest = 0, 0
    for row in Invoice.objects.filter(pk__in=earlier).prefetch_related("lines"):
        full = [_full_price(line) for line in row.lines.all() if line.subscription_id]
        usual = max(usual, row.total_amount - row.tax_amount, sum(full))
        largest = max(largest, *full)
    largest = max([largest] + [_full_price(line) for line in lines if line.before])
    total = invoice.total_amount - invoice.tax_amount - sum(
        line.net_amount for line in lines if line.subscription_id in told
        or not line.before and _full_price(line) <= largest)
    return total - _agreed(invoice, lines) > 2 * usual


def _agreed(invoice, lines):
    """What a bill costs more by changes that the customer asked for: the charge until the
    next period, and the difference in price in the first period after it."""
    charges = invoice.lines.filter(change_item__change__by_customer=True)
    first = {line.subscription_id: line.period_start for line in lines}
    items = SubscriptionChangeItem.objects.filter(
        subscription__in=list(first), state="started", change__by_customer=True)
    return sum(line.net_amount for line in charges) + sum(
        max(0, item.quantity * item.unit_amount - item.old_quantity * item.old_unit_amount)
        for item in items if item.bills_from and item.bills_from == first[item.subscription_id])


def _full_price(line):
    return line.quantity * line.unit_amount


@transaction.atomic
def approve(invoice, key=None, expected_revision=None, request=None):
    """Let one bill that waits be charged."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "autopay.approved", key, {"invoice": invoice.pk})
    if event:
        return event.invoice
    row = Invoice.objects.get(pk=invoice.pk)
    ledger.check(row, expected_revision, "issued")
    if not row.is_held():
        raise BillingError("wrong_state", "This invoice does not wait for approval")
    held = BillingEvent.objects.filter(invoice=row, kind="autopay.held").latest("pk")
    row.autopay_state = "approved"
    ledger.save(row)
    ledger.finish(account, "autopay.approved", fingerprint, key, request, invoice=row,
                  amount=row.balance_amount, why=held.data["why"])
    return row


# ---- when ----

def _history(invoices):
    """What happened on each invoice: whether a payment is open, whether one was taken
    back, and autopay's own tries, oldest first."""
    found = {row.pk: objict(is_open=False, returned=False, tries=[]) for row in invoices}
    failed = {data["attempt"]: created for data, created in BillingEvent.objects.filter(
        invoice__in=found, kind="payment.failed").values_list("data", "created")}
    for attempt in PaymentAttempt.objects.filter(invoice__in=found).select_related(
            "payment_method", "account__issuer").order_by("pk"):
        if attempt.is_open():
            found[attempt.invoice_id].is_open = True
        elif attempt.source == AUTOPAY and (attempt.status != "canceled" or attempt.failure_code):
            found[attempt.invoice_id].tries.append(objict(
                code=attempt.failure_code, kind=attempt.payment_method.kind,
                day=attempt.account.issuer.local_day(failed.get(attempt.uuid))))
    for pk in PaymentAllocation.objects.filter(
            invoice__in=found, payment__returned_amount__gt=0).values_list("invoice", flat=True):
        found[pk].returned = True
    return found


def _next_day(invoice, tries):
    """The due date, or the day of the next try. None when there is no other."""
    if not tries:
        return invoice.due_on
    waits = WAITS.get((tries[-1].kind, tries[-1].code), ())
    if len(tries) > len(waits):
        return None
    return tries[-1].day + datetime.timedelta(days=waits[len(tries) - 1])


def _is_closed(account):
    """The person or the group that pays is gone."""
    if account.user_id:
        return not account.user.is_active
    return not account.group.is_effectively_active()


def _after_hold(account, day):
    """The first day from `day` on when nothing holds a charge back, or None."""
    if not account.is_on_hold(day):
        return day
    return account.hold_until and account.hold_until + DAY


def charge_dates(invoices):
    """The day each invoice will be charged, by its id. None for one that will not be."""
    rows = list(_covered("", "approved").filter(pk__in=[row.pk for row in invoices]).select_related(
        "issuer", "account__user", "account__group", "account__default_payment_method"))
    found, history, can = {row.pk: None for row in invoices}, _history(rows), {}
    for row in rows:
        if row.account_id not in can:
            can[row.account_id] = None if _is_closed(row.account) else find_method(row.account)
        past, method = history[row.pk], can[row.account_id]
        if method and _may_pay(method, row) and not past.is_open and not past.returned:
            day = _next_day(row, past.tries)
            # A day that is over is today.
            found[row.pk] = day and _after_hold(row.account, max(day, row.issuer.local_day()))
    return found


def _may_pay(method, invoice):
    """Whether the business takes this much in this way."""
    return OFFERS.get(method.kind) in attempts.allowed(
        invoice, invoice.balance_amount, method.provider)


def will_charge(invoice):
    return charge_dates([invoice])[invoice.pk]


def day_for(account, issued_on):
    """The day that a bill to come will be charged on: when it is due, or after a hold. None
    when a hold has no end."""
    return _after_hold(account, issued_on + DAY * account.days_to_pay())


def method_for(account, amount, day):
    """The method that a bill to come will be charged to on this day, as far as anybody can tell
    now. Or None."""
    consent, method = find(account), find_method(account)
    if consent is None or method is None or _is_closed(account) or account.is_on_hold(day):
        return None
    if consent.max_amount is not None and amount > consent.max_amount:
        return None
    return method if _may_pay(method, Invoice(account=account, issuer=account.issuer,
                                              currency=account.currency, balance_amount=amount)) else None


# ---- charging, one invoice at a time ----

def due(today):
    """Invoices to look at today. An account on hold is in the way, and an open payment, except
    for a try that still has to be closed."""
    busy = PaymentAttempt.objects.filter(invoice=OuterRef("pk"), status__in=OPEN).exclude(
        source=AUTOPAY, status="action_required")
    return _covered("", "approved").filter(~Exists(busy), due_on__lte=today).exclude(
        BillingAccount.held(today, "account__"))


def charge(invoice, today):
    """Take the next step for one invoice of `due`: charge it, wait, or give up."""
    for attempt in PaymentAttempt.objects.filter(
            invoice=invoice, source=AUTOPAY, status="action_required"):
        _close(attempt)
    attempt = _next_try(invoice, today)
    if attempt is None:
        return
    try:
        attempt = attempts.start(attempt)
    except ProviderRefused:
        return                      # the failure is saved
    if attempt.status == "action_required":
        _close(attempt)


def _close(attempt):
    """The bank wants the customer, and nobody is there."""
    try:
        attempts.close_open(attempt)
    except PaymentInProgress:
        pass


@transaction.atomic
def _next_try(invoice, today):
    """Save the try to make now, or None."""
    account = ledger.lock_account(invoice.account_id)
    row = due(today).filter(pk=invoice.pk).first()
    if row is None or _is_closed(account):
        return None
    past = _history([row])[row.pk]
    if past.is_open:
        return None
    day = _next_day(row, past.tries)
    if past.returned or day is None:
        return _give_up(account, row, "returned" if past.returned else past.tries[-1].code, past)
    if day > today:
        return None
    if account.credit_amount:
        row = payments.use_credit(row)
        if not row.balance_amount:
            return None
    method = find_method(account)
    if method is None or not _may_pay(method, row):
        return _give_up(account, row, "no_method", past)
    providers.connect(method.provider).check("charge_saved_method")
    return attempts.create(account, row, method.provider, row.balance_amount, method,
                           source=AUTOPAY, expires=EXPIRES)


def _give_up(account, invoice, code, past):
    invoice.autopay_state = "failed"
    ledger.save(invoice)
    if code != "action_required":           # payment.action_required said it already
        ledger.finish(account, "autopay.failed", "", None, None, invoice=invoice,
                      failure_code=code, amount=invoice.balance_amount, tries=len(past.tries))
