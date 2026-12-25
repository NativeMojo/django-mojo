"""The billing run: everything a new day brings for an account's subscriptions.

Once an hour each account with something to do gets a job of its own, see asyncjobs.py.
What is due is read again under the account lock, so a second run finds nothing left.
"""
import datetime

import pytz
from django.db import transaction
from django.db.models import Exists, F, Min, OuterRef, Q
from django.db.models.functions import TruncDate

from mojo.helpers import dates, logit
from mojo.apps.billing.errors import BillingError, PaymentInProgress, TaxNeeded
from mojo.apps.billing.models import (
    BillingAccount, BillingEvent, Invoice, InvoiceLine, IssuerProfile, PaymentAttempt, Subscription,
    SubscriptionChange, SubscriptionChangeItem)
from mojo.apps.billing.models.payment_attempt import OPEN
from mojo.apps.billing.services import (
    attempts, autopay, changes, drafts, invoices, ledger, live, offers, renewals, schedule,
    subscriptions, taxes)

SIGNUP_OPEN = datetime.timedelta(days=3)
DAY = datetime.timedelta(days=1)


# ---- what is due, for any account ----

def _starting(today):
    return Subscription.objects.filter(
        state="pending", period_start=None, starts_on__lte=today).exclude(ends_on__lte=F("starts_on"))


def _ending(today):
    return Subscription.objects.filter(ends_on__lte=today).exclude(state="ended")


def _billable(today):
    return Subscription.objects.filter(bills_on__lte=today)


def _changing(today):
    """Plan changes with a row to start, or with a charge that goes on a bill today."""
    items = SubscriptionChangeItem.objects.filter(
        Q(state="waiting", starts_on__lte=today) | Q(bills_on__lte=today))
    return SubscriptionChange.objects.filter(pk__in=items.values("change"))


def _over(issuer, today):
    """Offers that nobody paid in time."""
    return SubscriptionChange.objects.filter(state="unpaid", invoice__pay_by__lte=max(
        dates.utcnow(), issuer.end_of_day(today - DAY)))


def _unsettled(account_id, issuer, today):
    """The ids of subscriptions in an offer that is over while its payment has no result yet.
    That decides what comes next for them, so it waits. A payment that is held does not make
    them wait, because a person has to look at it first."""
    paying = PaymentAttempt.objects.filter(
        invoice=OuterRef("invoice"), status__in=OPEN).exclude(status="held")
    return list(SubscriptionChangeItem.objects.filter(change__in=_over(issuer, today).filter(
        Exists(paying), account=account_id)).values_list("subscription", flat=True))


def _issuable(issuer, today):
    """Drafts of the run that are old enough. One that anybody touched, or that was
    billed again, waits for a person."""
    if issuer.auto_issue_days is None:
        return Invoice.objects.none()
    touched = BillingEvent.objects.filter(
        ~Q(kind="invoice.created") | Q(data__has_key="rebill_of"), invoice=OuterRef("pk"))
    made_on = TruncDate("created", tzinfo=pytz.timezone(issuer.timezone))
    return Invoice.objects.annotate(made_on=made_on).filter(
        ~Exists(touched), issuer=issuer, state="draft", recurring_on__isnull=False,
        made_on__lte=today - datetime.timedelta(days=issuer.auto_issue_days))


def _unpaid(issuer, today):
    """Sign-ups to close: nothing came in for 3 days, or their invoice was voided. One waits
    while the customer still pays, and a bank transfer has weeks."""
    owed = F("invoice__balance_amount") + F("invoice__written_off_amount")
    paying = PaymentAttempt.objects.filter(
        invoice=OuterRef("invoice"), status__in=OPEN,
        expires_at__gt=issuer.end_of_day(today - datetime.timedelta(days=1)))
    kept = InvoiceLine.objects.filter(
        Q(invoice__state="draft") | Q(invoice__issued_on__gt=today - SIGNUP_OPEN)
        | Q(invoice__pending_amount__gt=0) | ~Q(invoice__total_amount=owed) | Exists(paying),
        subscription=OuterRef("pk"), is_void=False)
    return Subscription.objects.filter(
        ~Exists(kept), state="pending", period_start__lte=today - SIGNUP_OPEN)


def _told(issuer, today, now):
    """What customers hear of in the morning. A renewal is looked at once a day, because a
    price can change after its notice."""
    hour = issuer.local_time(now).hour
    if hour >= schedule.MORNING:
        yield schedule.due(issuer, today)
    if hour == schedule.MORNING:
        yield renewals.due(issuer, today)


def due_accounts(now=None):
    """The ids of the accounts with something to do, each on its issuer's own day."""
    found = set()
    for issuer in IssuerProfile.objects.filter(is_active=True):
        today = issuer.local_day(now)
        for rows in (_starting(today), _ending(today), _billable(today), _changing(today),
                     _over(issuer, today), _issuable(issuer, today), autopay.due(today),
                     _unpaid(issuer, today), *_told(issuer, today, now)):
            found.update(rows.filter(account__issuer=issuer).values_list("account", flat=True))
    return sorted(found)


# ---- the run of one account ----

def run_account(account_id, today=None):
    """End offers that nobody paid, start and end subscriptions and their changes, bill,
    issue, charge, close unpaid sign-ups, and remind.

    Each invoice has its own transaction. One that fails stops no other, and the
    first failure is raised at the end. Between billing and issuing, outside any
    transaction, the tax of each draft is worked out."""
    account = BillingAccount.objects.select_related("issuer").get(pk=account_id)
    if account.mode == "live":
        live.require()
    issuer, failed = account.issuer, []
    is_morning = bool(today) or schedule.is_morning(issuer)
    today = today or issuer.local_day()

    def step(call, *args, **values):
        try:
            return call(*args, **values)
        except Exception as err:
            logit.exception(f"billing: the run of account {account_id} failed")
            failed.append(err)
    for change in _over(issuer, today).filter(account=account_id):
        step(_end_offer, change)
    but = _unsettled(account_id, issuer, today)
    _start_and_end(account_id, today, but)
    made = [step(_bill, account_id, day, but) for day in _dates(account_id, today)]
    drafted = list(_issuable(issuer, today).filter(account=account_id).order_by("recurring_on", "pk"))
    for invoice in {row.pk: row for row in [*made, *drafted] if row}.values():
        if issuer.tax_provider or invoice.tax_status:
            step(taxes.prepare, invoice, quick=True)
    for invoice in drafted:
        step(_issue, issuer, invoice, today)
    for invoice in autopay.due(today).filter(account=account_id).order_by("due_on", "pk"):
        step(autopay.charge, invoice, today)
    for row in _unpaid(issuer, today).filter(account=account_id):
        step(_close, row, today)
    if is_morning:
        step(schedule.remind, account_id, today)
        step(renewals.announce, account, today)
    if failed:
        raise failed[0]


@transaction.atomic
def _start_and_end(account_id, today, but):
    account = ledger.lock_account(account_id)
    changes.start_due(account, today, but)
    for row in _starting(today).filter(account=account).select_related("plan", "account"):
        ledger.start_subscription(row)
    for row in _ending(today).filter(account=account).exclude(pk__in=but).select_related("plan"):
        row.state = "ended"
        ledger.recount_subscription(row)
        ledger.finish(account, "subscription.ended", "", None, None, **row.end_data())


def _dates(account_id, today):
    """Each billing date that has come, oldest first. Billing one may bring the next."""
    day = next_day(account_id)
    while day and day <= today:
        yield day
        day = next_day(account_id, day)


def next_day(account, after=datetime.date.min):
    """The first day after `after` on which something of an account is billed, or None."""
    days = [Subscription.objects.filter(account=account, bills_on__gt=after),
            SubscriptionChangeItem.objects.filter(subscription__account=account, bills_on__gt=after)]
    return min(filter(None, (rows.aggregate(day=Min("bills_on"))["day"] for rows in days)), default=None)


def _billed_on(account, day):
    """The subscriptions whose next period is billed on this day, and the charges of plan
    changes that are."""
    rows = list(Subscription.objects.filter(account=account, bills_on=day).select_related(
        "plan", "account__issuer").prefetch_related("plan__prices").order_by("pk"))
    charges = list(SubscriptionChangeItem.objects.filter(
        subscription__account=account, bills_on=day).select_related(
        "plan", "old_plan", "subscription").order_by("pk"))
    changes.load([*rows, *(item.subscription for item in charges)])
    return rows, charges


@transaction.atomic
def _bill(account_id, day, but):
    account = ledger.lock_account(account_id)
    rows, charges = _billed_on(account, day)
    rows = [row for row in rows if row.pk not in but]
    if rows or charges:
        return subscriptions.bill(account, rows, day, include_pending=True, charges=charges)


def _end_offer(change):
    try:
        attempts.run(lambda: offers.end_unpaid(change))
    except PaymentInProgress:
        pass            # somebody paid at the last moment. What the bank says decides


def _issue(issuer, invoice, today):
    """One whose tax nobody knows yet stays a draft for a later run. That is no failure."""
    try:
        with transaction.atomic():
            ledger.lock_account(invoice.account_id)
            if _issuable(issuer, today).filter(pk=invoice.pk).exists():
                invoices.issue(invoice)
    except TaxNeeded:
        pass


def _close(row, today):
    try:
        attempts.run(lambda: subscriptions.cancel(row, today=today, expected_revision=row.revision))
    except BillingError:
        pass            # paid at the last moment, or nobody can tell yet


# ---- one bill ----

@transaction.atomic
def rebill(invoice, key=None, expected_revision=None, request=None):
    """Bill the periods of a void invoice again, on a new draft that a person issues.

    It has the same billing date, and each period the price in force on its first day, or the
    one that a change inside it was counted from. What that change cost comes again as it was.
    What the void put back comes along. Lines typed by hand do not."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "invoice.created", key, {"rebill_of": invoice.pk})
    if event:
        return event.invoice
    row = Invoice.objects.get(pk=invoice.pk)
    ledger.check(row, expected_revision, "void")
    lines = row.lines.exclude(subscription=None, change_item=None).select_related(
        "subscription__plan", "subscription__account", "change_item__subscription",
        "change_item__plan", "change_item__old_plan").order_by("position")
    made = [line for line in map(_again, lines) if line]
    if not made:
        raise BillingError("wrong_state", "This invoice has no period left to bill")
    day = row.recurring_on or account.issuer.local_day()
    return subscriptions.save_draft(account, made, day, True, fingerprint, key, request,
                                    rebill_of=row.pk)


def _again(line):
    """A void line's period as a new line, or None when it ended before that.

    An end set since then cuts it. Days cut from the last period billed count as not
    billed again, for when that end is taken back."""
    if line.change_item_id:
        return _charged_again(line.change_item)
    row = line.subscription
    if row.lines.filter(is_void=False, period_start__lt=line.period_end,
                        period_end__gt=line.period_start).exists():
        raise BillingError("wrong_state", "A period of this invoice is billed already")
    if row.ends_on and row.ends_on <= line.period_start:
        return None
    until = min(line.period_end, row.period_end)
    made = subscriptions.make_line(row, line.period_start, until)
    if made.period_start == row.period_start and made.period_end < until:
        row.period_end = made.period_end
        ledger.recount_subscription(row)
    return made


def _charged_again(item):
    """An offer that was not paid is over, so there is nothing to charge."""
    if item.state != "started":
        return None
    if item.lines.filter(is_void=False).exists():
        raise BillingError("wrong_state", "A change on this invoice is billed already")
    return changes.charge_line(item)


def estimate(account, day, include_pending=True):
    """The bill of a day as `(invoice, lines)`, not saved. None when nothing is left to bill."""
    rows, charges = _billed_on(account, day)
    made = [line for row in rows for line in subscriptions.unbilled(row, day)]
    made += filter(None, map(changes.charge_line, charges))
    return drafts.build(account, made=made, day=day, include_pending=include_pending) if made else None


def upcoming(account):
    """`(date, estimated total)` of the next invoice, or None. It saves nothing."""
    day = next_day(account)
    found = day and estimate(account, day)
    return (day, found[0].total_amount) if found else None
