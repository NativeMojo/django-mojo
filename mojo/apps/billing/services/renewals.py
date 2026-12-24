"""The notice before a yearly plan renews.

The billing run finds what renews and records one event for each day and account. The event
has the price before tax of each subscription, and `Subscription.renewal_notice` is the last
one. When the bill is issued, autopay asks `check` whether the customer knew of it in time.
"""
import datetime

from django.db import transaction
from django.db.models import Exists, F, Min, OuterRef, Q
from objict import objict

from mojo.apps.incident import report_event_suppressed
from mojo.helpers import dates
from mojo.apps.billing.models import BillingEvent, Notice, Subscription, SubscriptionChangeItem
from mojo.apps.billing.services import (
    bill_lines, changes, drafts, invoices, ledger, plans, subscriptions)

DAY = datetime.timedelta(days=1)
TAX_WAITS = DAY * 3             # how long a notice waits for an answer of the tax service
GIVE_UP = DAY * 3               # how long an event is tried, see asyncjobs.py
KIND = "subscription.renewal_notice"


def last_day(issuer, day):
    """The last day on which a notice of a renewal on `day` counts: half of the time before."""
    return day - DAY * ((issuer.renewal_notice_days + 1) // 2)


def due(issuer, today):
    """Subscriptions that may renew for a year soon. Their terms on that day decide."""
    if not issuer.renewal_notice_days:
        return Subscription.objects.none()
    to_yearly = SubscriptionChangeItem.objects.filter(
        subscription=OuterRef("pk"), state="waiting", plan__interval="year")
    return Subscription.objects.filter(
        Q(plan__interval="year") | Exists(to_yearly), account__issuer=issuer, bills_on__gt=today,
        bills_on__lte=today + DAY * issuer.renewal_notice_days).exclude(ends_on__lte=F("bills_on"))


def _is_renewal(row, start, day):
    """Whether the customer has to hear of the year that begins on `start` and is billed on
    `day`. Not when they chose it themselves after the day of the notice: a plan that has just
    begun is no renewal."""
    if row.terms_on(start).plan.interval != "year":
        return False
    issuer, chosen = row.account.issuer, row.created if start == row.starts_on else None
    mine = [item for item in row.kept_changes() if item.bills_from == start and item.change.by_customer]
    if mine:
        chosen = mine[-1].change.created
        if _price(row, row.terms_on(start), start) > _price(row, mine[-1], start, known=chosen):
            return True                     # it went up after they chose it
    return chosen is None or issuer.local_day(chosen) < day - DAY * issuer.renewal_notice_days


def _price(row, terms, start, known=None):
    return terms.quantity * (plans.unit_price(terms, row.account.currency, start, known) or 0)


def _is_first(row):
    """Whether the year that is billed next is the first one of a yearly plan."""
    start = row.unbilled_from()
    return start == row.starts_on or row.terms_on(start - DAY).plan.interval != "year"


def _told(row, day):
    """The price that the last notice named for this day, or None. One that nobody got in all
    the time that it is tried does not count."""
    event = row.renewal_notice
    if not event or event.data["day"] != day.isoformat():
        return None
    if event.sent_at is None and event.created < dates.utcnow() - GIVE_UP and not (
            Notice.objects.filter(event=event).exists()):
        return None
    return event.data["amounts"].get(str(row.pk))


# ---- in the billing run ----

def announce(account, today):
    """Record a notice for each day on which yearly plans of this account renew. Not inside a
    transaction, because it asks for the tax."""
    from mojo.apps.billing.services import notices      # here, because its emails need this
    if not notices.reaches(account, KIND):
        return                          # a later run does it, once somebody can tell them
    rows = list(due(account.issuer, today).filter(account=account).select_related(
        "plan", "account__issuer", "renewal_notice").prefetch_related("plan__prices").order_by("pk"))
    changes.load(rows)
    days = {}
    for row in rows:
        if _is_renewal(row, row.unbilled_from(), row.bills_on):
            days.setdefault(row.bills_on, []).append(row)
    for day in sorted(days):
        _announce(account, day, days[day], today)


def _announce(account, day, rows, today):
    """Tell the customer when one of them has no notice yet, or costs more than they know
    while there is time."""
    issuer = account.issuer
    lines = [line for row in rows for line in subscriptions.unbilled(row, day)]
    bill, lines = drafts.build(account, made=lines, day=day)
    amounts, told = {row.pk: 0 for row in rows}, {row.pk: _told(row, day) for row in rows}
    for line in lines:
        amounts[line.subscription_id] += line.net_amount
    is_new = None in told.values()
    is_dearer = not is_new and any(amounts[pk] > told[pk] for pk in told)
    if not is_new and not (is_dearer and today <= last_day(issuer, day)):
        return
    invoices.add_tax(bill, lines, day)
    if bill.tax_status == "waiting" and today < day - DAY * issuer.renewal_notice_days + TAX_WAITS:
        return
    if bill.tax_problem:
        report_event_suppressed(
            "A renewal notice went out without its tax. Correct what the tax needs before the bill",
            key=f"account-{account.pk}", category="billing:tax_held", level=6, group=None, window=86400,
            issuer=issuer.pk, account=account.pk)
    before = max((row.renewal_notice for row in rows), key=lambda event: event.pk) if is_dearer else None
    if before and len(before.data["amounts"]) != len(rows):
        before = None                   # it named others too, so its total says nothing about these
    _record(account, rows, {
        "day": day.isoformat(), "amounts": amounts, "lines": bill_lines.groups(lines),
        "is_first": all(_is_first(row) for row in rows),
        "total_amount": bill.total_amount, "tax_amount": None if bill.tax_problem else bill.tax_amount,
        "before": before and {
            name: before.data[name] for name in ("total_amount", "tax_amount", "amounts", "lines")}})


@transaction.atomic
def _record(account, rows, data):
    """Unless one of them changed since it was read. Then a later run looks again."""
    ledger.lock_account(account.pk)
    stored = Subscription.objects.filter(pk__in=[row.pk for row in rows])
    if dict(stored.values_list("pk", "revision")) != {row.pk: row.revision for row in rows}:
        return
    ledger.finish(account, KIND, "", None, None, **data)
    stored.update(renewal_notice=BillingEvent.objects.filter(account=account, kind=KIND).latest("pk"))


# ---- when the email is sent, and when the bill is issued ----

def is_right(event):
    """Whether everything that a notice names still renews that day. If not, the next run
    makes a new one."""
    rows = Subscription.objects.filter(renewal_notice=event)
    renewing = rows.filter(bills_on=event.data["day"]).exclude(ends_on__lte=F("bills_on"))
    if renewing.count() == len(event.data["amounts"]):
        return True
    if not Notice.objects.filter(event=event).exists():
        rows.update(renewal_notice=None)
    return False


def _went_out(event):
    """When the customer was told, or None. With an email of billing that is when it was sent,
    and else when the project's own handler was done."""
    mails = Notice.objects.filter(event=event)
    return mails.aggregate(at=Min("sent_at"))["at"] if mails.exists() else event.sent_at


def check(account, invoice):
    """What autopay needs to know of a bill: whether it `waits`, because it has a yearly
    renewal that the customer did not hear of in time, or that costs more than they were told.
    And the subscriptions in `told`, which they did hear of."""
    issuer, day, found = account.issuer, invoice.recurring_on, objict(waits=False, told=set())
    if not issuer.renewal_notice_days or day is None:
        return found
    lines = list(invoice.lines.filter(
        subscription__isnull=False, change_item=None, plan__interval="year").select_related(
        "subscription__account__issuer", "subscription__renewal_notice").order_by("position"))
    rows = {line.subscription_id: line.subscription for line in lines}
    changes.load(list(rows.values()))
    lines = [line for line in lines if _is_renewal(rows[line.subscription_id], line.period_start, day)]
    costs = {}
    for line, net in zip(lines, drafts.alone(invoice, lines)):
        costs[line.subscription_id] = costs.get(line.subscription_id, 0) + net
    went_out = {}
    for pk, cost in costs.items():
        event, told = rows[pk].renewal_notice, _told(rows[pk], day)
        if told is not None and event.pk not in went_out:
            at = _went_out(event)
            went_out[event.pk] = bool(at) and issuer.local_day(at) <= last_day(issuer, day)
        if told is None or cost > told or not went_out[event.pk]:
            found.waits = True
        else:
            found.told.add(pk)
    return found
