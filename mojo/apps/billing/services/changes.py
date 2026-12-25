"""The rows of a change to subscriptions: putting them in force, and what they charge.

plan_changes.py decides what a request does and saves its rows. This module starts them,
at once or in the billing run, and takes back what has not started. Every call runs under
the account lock, and the caller has it.
"""
import json

from mojo.apps.billing.models import (
    Invoice, InvoiceLine, SubscriptionChange, SubscriptionChangeItem)
from mojo.apps.billing.models.subscription import TERMS
from mojo.apps.billing.models.subscription_change_item import KEPT
from mojo.apps.billing.services import ledger, pricing


def load(rows):
    """Read the changes of many subscriptions at once, before their terms are asked, and
    again after a write."""
    found = {row.pk: [] for row in rows}
    for item in SubscriptionChangeItem.objects.filter(
            subscription__in=list(found), state__in=KEPT, bills_from__isnull=False).select_related(
            "plan", "old_plan", "change").prefetch_related(
            "plan__prices", "old_plan__prices").order_by("pk"):
        found[item.subscription_id].append(item)
    for row in rows:
        row._kept = found[row.pk]
        for item in row._kept:
            item.subscription = row


# ---- in force ----

def apply(account, change, items, today, request=None):
    """Put the rows of a change in force: at once when their day has come, and else on that
    day. One without a `starts_on` starts today. What waited for these subscriptions is
    taken back."""
    freed = take_out([item.subscription for item in items], request)
    for item in items:
        item.starts_on = item.starts_on or today
        item.state = "started" if item.starts_on <= today else "waiting"
    if items[0].pk:             # an offer that was paid
        SubscriptionChangeItem.objects.bulk_update(items, ["state", "starts_on"])
    else:
        SubscriptionChangeItem.objects.bulk_create(items)
    _put(account, items, request, freed)
    recount(change, request)


def start_due(account, today, but):
    """Start the rows whose day has come, `but` those of these subscriptions."""
    items = list(_with_all(SubscriptionChangeItem.objects.filter(
        subscription__account=account, state="waiting", starts_on__lte=today).exclude(
        subscription__in=but)))
    for item in items:
        item.state = "started"
    SubscriptionChangeItem.objects.bulk_update(items, ["state"])
    _put(account, items)
    for change in {item.change_id: item.change for item in items}.values():
        recount(change)


def start_paid(invoice):
    """The bill of an offer is paid, so all of the offer starts. From now on it is a bill like
    any other."""
    Invoice.objects.filter(pk=invoice.pk).update(pay_by=None)
    invoice.pay_by = None
    change = SubscriptionChange.objects.select_related("account__issuer").get(invoice=invoice)
    apply(change.account, change, list(_with_all(change.items.all())),
          change.account.issuer.local_day())


def _with_all(items):
    return items.select_related("change__account", "plan", "old_plan", "subscription__plan",
                                "subscription__account__issuer").order_by("pk")


def _put(account, items, request=None, freed=()):
    """Bring the subscriptions in line with rows that were just saved. `freed` are those
    whose end was taken back for it."""
    load([item.subscription for item in items])
    for item in items:
        row, is_started = item.subscription, item.state == "started"
        if item.ends:
            row.ends_on = item.starts_on
            row.state = "ended" if is_started else row.state
        elif is_started:
            for name in TERMS:
                setattr(row, name, getattr(item, name))
        ledger.recount_subscription(row)
        if item.ends or row.pk in freed:
            _tell_end(account, row, request, item.change.reason)
        if is_started and item.is_new():
            ledger.finish(account, "subscription.changed", "", None, request, subscription=row.pk,
                          change=item.change_id, starts_on=item.starts_on.isoformat(),
                          **{"from": {"plan": item.old_plan.slug, "quantity": item.old_quantity},
                             "to": {"plan": item.plan.slug, "quantity": item.quantity}})


def _tell_end(account, row, request, reason=""):
    kind = ("subscription.ended" if row.state == "ended" else
            "subscription.end_set" if row.ends_on else "subscription.end_cleared")
    ledger.finish(account, kind, "", None, request, reason=reason, **row.end_data())


def take_out(rows, request=None):
    """Take these subscriptions out of the changes that wait for a day. An end that such a
    change set is again what it was before. The caller saves them. Returns the ids of those
    whose end was taken back."""
    found = {row.pk: row for row in rows}
    items = list(SubscriptionChangeItem.objects.filter(
        subscription__in=list(found), state="waiting").select_related("change__account"))
    _cancel(items)
    freed = {item.subscription_id: item.old_ends_on for item in items if item.ends}
    for pk, day in freed.items():
        found[pk].ends_on = day
    for change in {item.change_id: item.change for item in items}.values():
        recount(change, request)
    load(rows)
    return set(freed)


def undo(account, change, request=None):
    """Take back what still waits for its day. What has started stays."""
    items = list(_with_all(change.items.filter(state="waiting")))
    _cancel(items)
    load([item.subscription for item in items])
    for item in items:
        if item.ends:
            item.subscription.ends_on = item.old_ends_on
        ledger.recount_subscription(item.subscription)
        if item.ends:
            _tell_end(account, item.subscription, request)
    recount(change, request, tell=False)


def close_offer(invoice, request=None, tell=True):
    """The bill of an offer is voided or credited, so the offer is over. The caller saves
    the invoice."""
    if invoice.pay_by is None:
        return
    invoice.pay_by = None
    change = SubscriptionChange.objects.select_related("account").get(invoice=invoice)
    _cancel(list(change.items.all()))
    recount(change, request, tell)


def _cancel(items):
    for item in items:
        item.state = "canceled"
    SubscriptionChangeItem.objects.bulk_update(items, ["state"])


def recount(change, request=None, tell=True):
    """Its state follows from its rows. With `tell`, one that ends before any of it started
    has an event."""
    states = set(SubscriptionChangeItem.objects.filter(change=change).values_list("state", flat=True))
    change.state = next((state for state in ("unpaid", "waiting") if state in states),
                        "done" if "started" in states else "canceled")
    ledger.save(change)
    if tell and change.state == "canceled":
        ledger.finish(change.account, "subscription.change_ended", "", None, request,
                      change=change.pk)


# ---- what the days until the next period cost ----

def given_back(item):
    """What a lower plan took off a charge that was not billed yet."""
    return sum(credit["net"] for later in item.subscription.kept_changes()
               for credit in later.credits if credit.get("item") == item.pk)


def charge_line(item):
    """The line, not saved, for the difference that a dearer plan costs until the next
    period. Its amounts are the ones kept on the row. None when nothing is left of it."""
    left, row, plan = item.net_amount - given_back(item), item.subscription, item.plan
    if not left:
        return None
    discount = pricing.ratio(item.discount_amount, left, item.net_amount)
    shares = pricing.split(discount, [share["amount"] for share in item.discounts])
    used = pricing.days(item.charge_start, item.charge_end)
    whole = item.charge_days
    quantity, unit_amount = _change_of(item)
    title, text = _title(item)
    return InvoiceLine(
        change_item=item, plan=plan, kind="subscription", title=title,
        period_start=item.charge_start, period_end=item.charge_end,
        description=text + (f": {row.reference}" if row.reference else "")
        + f" ({used} of {whole} days)",
        quantity=quantity, unit_amount=unit_amount, list_amount=left + discount,
        discount_amount=discount, net_amount=left,
        discounts=[{**share, "amount": amount} for share, amount in zip(item.discounts, shares)],
        tax_category=plan.tax_category, accounting_code=plan.accounting_code, detail=row.detail)


def _change_of(item):
    """The quantity and price of a charge. When both changed it is one line of the difference."""
    more, dearer = item.quantity - item.old_quantity, item.unit_amount - item.old_unit_amount
    if not more:
        return item.quantity, dearer
    if not dearer:
        return more, item.unit_amount
    return 1, item.quantity * item.unit_amount - item.old_quantity * item.old_unit_amount


def _title(item):
    """What a charge is called next to a quantity, and on its own."""
    name, more = item.plan.name, item.quantity - item.old_quantity
    if item.plan_id != item.old_plan_id:
        title = f"Change from {item.old_plan.name} to {name}"
    elif more > 0 and item.unit_amount == item.old_unit_amount:
        return f"Extra seat of {name}", f"{more} more {'seat' if more == 1 else 'seats'} of {name}"
    else:
        title = f"New price for {name}"
    return title, title


def billed(items):
    """These charges are on a bill now, or nothing was left of them."""
    for item in items:
        item.bills_on = None
    SubscriptionChangeItem.objects.bulk_update(items, ["bills_on"])


# ---- as people see them ----

def terms(plan, quantity, unit_amount):
    return {"plan": plan.slug, "name": plan.name, "interval": plan.interval, "quantity": quantity,
            "unit_amount": unit_amount}


def _shown(item):
    return {
        "state": item.state, "ends": item.ends,
        "starts_on": item.starts_on and item.starts_on.isoformat(),
        "from": terms(item.old_plan, item.old_quantity, item.old_unit_amount),
        "to": None if item.ends else terms(item.plan, item.quantity, item.unit_amount)}


def shown(item):
    """What will change for one subscription, and which request asked for it."""
    change = item.change
    return {"change": change.uuid, "by_customer": change.by_customer, **_shown(item),
            "expires_at": change.expires_at(), "pay_invoice": change.pay_invoice()}


def groups(items):
    """The same change of many subscriptions as one row with a `count`."""
    found = {}
    for item in items:
        row = _shown(item)
        found.setdefault(json.dumps(row), {"count": 0, **row})["count"] += 1
    return list(found.values())
