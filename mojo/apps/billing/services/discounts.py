"""Discounts an account keeps. Drafts take a copy, see drafts.py."""
from django.db import transaction

from mojo.helpers import dates
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import Discount, Subscription
from mojo.apps.billing.models.invoice_line import LINE_KINDS
from mojo.apps.billing.services import inputs, ledger, pricing

TERMS = ("name", "percent_bps", "fixed_amount", "covers", "reason")


def read(account, name=None, percent_bps=None, fixed_amount=None, covers=None, reason=None):
    """An unsaved discount from posted values."""
    if (percent_bps is None) == (fixed_amount is None):
        raise BillingError("invalid_field", "Send percent_bps or fixed_amount, not both")
    covers = [] if covers is None else covers
    kinds = [kind for kind, _ in LINE_KINDS]
    if not isinstance(covers, (list, tuple)) or any(kind not in kinds for kind in covers):
        raise BillingError("invalid_field", f"covers takes only {', '.join(kinds)}")
    if pricing.SHIPPING in covers and set(covers) != {pricing.SHIPPING}:
        raise BillingError("invalid_field", "A shipping discount cannot cover anything else")
    row = Discount(
        account=account, name=inputs.text(name, "name"), reason=inputs.text(reason, "reason"),
        percent_bps=None if percent_bps is None else inputs.amount(percent_bps, "percent_bps"),
        fixed_amount=None if fixed_amount is None else inputs.amount(fixed_amount, "fixed_amount"),
        covers=sorted(set(covers)))
    inputs.clean(row)
    return row


def _is_on(row, day):
    return (row.starts_on or day) <= day <= (row.ends_on or day)


def in_force(account, day, next_invoice=False, lines=()):
    """The discounts a draft made on `day` takes, oldest first. Those for the
    next invoice only come along when `next_invoice` is set. One for a subscription
    comes along when a period of it, in `lines`, starts inside its dates."""
    starts = {None: [day]}
    for line in lines:
        if line.subscription_id:
            starts.setdefault(line.subscription_id, []).append(line.period_start)
    rows = Discount.objects.filter(account=account, is_active=True, used_on=None).order_by("pk")
    if not next_invoice:
        rows = rows.filter(next_invoice_only=False)
    return [row for row in rows
            if any(_is_on(row, start) for start in starts.get(row.subscription_id, ()))]


def stops_on(discount, row):
    """The first day it covers this subscription no more, because that moved between monthly
    and yearly since. None when it goes on. Only a percentage without an end always does, and
    one that got its end after the move does until then."""
    if discount.pk is None or discount.is_standing():
        return None
    since = discount.end_set_at or discount.created
    return min((item.bills_from for item in row.kept_changes()
                if item.is_switch() and item.created > since), default=None)


def percentages(account, day):
    """The percentages in force on `day` that take something off a dearer plan's charge."""
    return [row for row in Discount.objects.filter(
        account=account, is_active=True, percent_bps__isnull=False,
        next_invoice_only=False).order_by("pk") if _is_on(row, day)]


@transaction.atomic
def add_discount(account, starts_on=None, ends_on=None, next_invoice_only=False,
                 subscription=None, key=None, request=None, **terms):
    """Give an account a discount until `ends_on`, until it is ended, or once.

    With a `subscription`, its id, it is a percentage of that subscription only."""
    account, event, fingerprint = ledger.begin(account.pk, "discount.created", key, {
        "account": account.pk, "starts_on": starts_on, "ends_on": ends_on,
        "next_invoice_only": next_invoice_only, "subscription": subscription, **terms})
    if event:
        return Discount.objects.get(pk=event.data["discount"])
    row = read(account, **terms)
    row.starts_on = None if starts_on is None else inputs.day(starts_on, "starts_on")
    row.ends_on = None if ends_on is None else inputs.day(ends_on, "ends_on")
    if row.starts_on and row.ends_on and row.ends_on < row.starts_on:
        raise BillingError("invalid_field", "ends_on is before starts_on")
    row.next_invoice_only = inputs.flag(next_invoice_only, "next_invoice_only")
    if subscription is not None:
        row.subscription = Subscription.objects.filter(
            account=account, pk=inputs.pk(subscription, "subscription")).first()
        if row.subscription is None or row.percent_bps is None or row.covers:
            raise BillingError("invalid_field", "A discount for one of the account's subscriptions "
                                                "takes percent_bps, and no covers")
    row.save()
    ledger.finish(account, "discount.created", fingerprint, key, request, reason=row.reason,
                  discount=row.pk)
    return row


@transaction.atomic
def end_discount(discount, reason=None, ends_on=None, key=None, expected_revision=None,
                 request=None):
    """Stop a discount now, or after `ends_on`. Drafts and invoices keep their copy.

    `ends_on` can only come sooner. A longer discount is a new one, with its own check."""
    account, event, fingerprint = ledger.begin(
        discount.account_id, "discount.ended", key,
        {"discount": discount.pk, "reason": reason, "ends_on": ends_on})
    if event:
        return Discount.objects.get(pk=event.data["discount"])
    reason = inputs.text(reason, "reason")
    row = Discount.objects.get(pk=discount.pk)
    ledger.check(row, expected_revision)
    if not row.is_active:
        raise BillingError("wrong_state", "This discount has ended")
    if ends_on is None:
        row.is_active = False
    else:
        day = inputs.day(ends_on, "ends_on")
        if row.ends_on and day > row.ends_on:
            raise BillingError("invalid_field", "ends_on can only come sooner")
        if row.is_standing():
            row.end_set_at = dates.utcnow()
        row.ends_on = day
        if row.starts_on and row.ends_on < row.starts_on:
            raise BillingError("invalid_field", "ends_on is before starts_on")
    ledger.save(row)
    ledger.finish(account, "discount.ended", fingerprint, key, request, reason=reason,
                  discount=row.pk)
    return row
