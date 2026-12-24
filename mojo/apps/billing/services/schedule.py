"""Reminders for unpaid bills: which bills, and on which days.

`Invoice.remind_from` is the day that the days of the business are counted from, and
`remind_on` the next one of them. The billing run moves `remind_on` on and records one event
for the account, see recurring.py. notices.py says what the email says, when it is sent.
"""
import datetime

from django.db import transaction
from django.db.models import F, Q

from mojo.helpers import dates
from mojo.apps.billing.models import BillingAccount, BillingEvent, Invoice, PaymentAttempt
from mojo.apps.billing.models.payment_attempt import STAFF
from mojo.apps.billing.services import ledger

DAY = datetime.timedelta(days=1)
MORNING = 8             # the hour, where the business is, before which nobody gets a reminder
KIND = "account.reminder_due"


def _next(start, days, after):
    """The first of the `days`, counted from `start`, that comes after a day. Or None."""
    return next((day for day in (start + DAY * count for count in days) if day > after), None)


def unpaid():
    """Bills to remind of. An imported one has no `remind_from`, and an offer is only open
    for a day."""
    return Invoice.objects.filter(
        state="issued", balance_amount__gt=0, pay_by=None, remind_from__isnull=False)


# ---- the days of one bill ----

def begin(invoice):
    """Start the count of a bill that is being issued. The bill itself is news enough on its
    first day. The caller saves it."""
    invoice.remind_from = invoice.due_on
    invoice.remind_on = _next(invoice.due_on, invoice.issuer.reminder_days, invoice.issued_on)


def begin_again(account, invoices, is_told=True):
    """A payment of these bills was taken back. The days are counted from today, or from the
    due date when that is later. When no email says so today, the first reminder does, the next
    morning."""
    today, days = account.issuer.local_day(), account.issuer.reminder_days
    for row in invoices:
        if row.remind_from and row.balance_amount:
            row.remind_from = max(today, row.due_on)
            row.remind_on = _next(row.remind_from, days, today) if is_told or not days else today + DAY
            Invoice.objects.filter(pk=row.pk).update(
                remind_from=row.remind_from, remind_on=row.remind_on)


def count_anew(issuer):
    """The business chose other days. They count from tomorrow on, for its unpaid bills too."""
    today, rows = issuer.local_day(), unpaid().filter(issuer=issuer)
    for start in set(rows.values_list("remind_from", flat=True)):
        rows.filter(remind_from=start).update(remind_on=_next(start, issuer.reminder_days, today))


def over():
    """Late bills that had their last reminder. Somebody has to talk to the customer."""
    return unpaid().filter(
        remind_on=None, due_on__lt=dates.utcnow().date(), balance_amount__gt=F("pending_amount")
    ).exclude(issuer__reminder_days=[])


# ---- in the billing run ----

def is_morning(issuer, now=None):
    return issuer.local_time(now).hour >= MORNING


def due(issuer, today):
    """Bills whose day has come. The last day is never passed over, so a bill that is
    disputed or on hold then does not come up again before that ends."""
    if not issuer.reminder_days:
        return Invoice.objects.none()
    is_last = Q(remind_on__gte=F("remind_from") + DAY * issuer.reminder_days[-1])
    waits = Q(is_disputed=True) | BillingAccount.held(today, "account__")
    return unpaid().filter(issuer=issuer, remind_on__lte=today).exclude(is_last & waits)


def free(account, invoices, today):
    """Those of these bills that the customer can be reminded of now. Not one that autopay will
    still charge, that has a payment on its way or that is disputed, and none while the account
    is on hold. An email about a failed payment is enough for one day."""
    from mojo.apps.billing.services import autopay      # here, because it needs payments
    rows = [row for row in invoices if row.balance_amount and not row.is_disputed]
    if not rows or account.is_on_hold(today):
        return []
    charged, told = autopay.charge_dates(rows), _told(account, rows, today)
    return [row for row in rows if not charged[row.pk] and row.pk not in told
            and not row.payment_on_its_way()]


def _told(account, invoices, today):
    """Those with an email about a failed payment today."""
    found = list(BillingEvent.objects.filter(
        Q(kind__in=("payment.failed", "payment.action_required"))
        | Q(kind="autopay.failed", data__failure_code="no_method"),
        invoice__in=invoices, created__gt=account.issuer.end_of_day(today - DAY)
    ).values_list("invoice", "data"))
    by_staff = set(PaymentAttempt.objects.filter(
        source=STAFF, uuid__in=[data.get("attempt") for _, data in found]).values_list("uuid", flat=True))
    return {pk for pk, data in found if data.get("attempt") not in by_staff}


@transaction.atomic
def remind(account_id, today):
    """Record one event for the bills to remind of today, and move each to its next day. One
    that is not free waits for that day too, unless this one is its last."""
    account = ledger.lock_account(account_id)
    if BillingEvent.objects.filter(account=account, kind=KIND, data__day=today.isoformat()).exists():
        return                          # one a day
    rows = list(due(account.issuer, today).filter(account=account).order_by("due_on", "pk"))
    told = {row.pk for row in free(account, rows, today)}
    moved = []
    for row in rows:
        following = _next(row.remind_from, account.issuer.reminder_days, today)
        if following or row.pk in told:
            row.remind_on = following
            moved.append(row)
    Invoice.objects.bulk_update(moved, ["remind_on"])
    if not told:
        return
    last = [row for row in moved if row.pk in told and row.remind_on is None]
    ledger.finish(account, KIND, "", None, None, day=today.isoformat(), invoices=sorted(told),
                  last=[row.pk for row in last])
    for row in last:
        ledger.finish(account, "invoice.final_notice", "", None, None, invoice=row,
                      balance_amount=row.balance_amount)


# ---- when the email is sent ----

def bills_of(event):
    """The bills that a reminder lists: those whose day it was, and all others that are due.
    None of them when it is not that day any more, or when nothing is left to pay."""
    account, day = event.account, datetime.date.fromisoformat(event.data["day"])
    is_newest = not BillingEvent.objects.filter(account=account, kind=KIND, pk__gt=event.pk).exists()
    if not is_newest or account.issuer.local_day() != day:
        return []
    rows = unpaid().filter(Q(due_on__lte=day) | Q(pk__in=event.data["invoices"]), account=account)
    return free(account, rows.select_related("issuer").order_by("due_on", "pk"), day)
