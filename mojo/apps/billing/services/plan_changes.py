"""Changing the plan, the number of seats or the price of subscriptions, and ending them.

One request takes any number of an account's subscriptions. Either all of it is right or
nothing happens. This module decides for each of them when it starts and what it costs, by
the rules in docs/django_developer/billing/pricing.md. changes.py then puts it in force.
"""
import datetime
import hashlib
import json

from django.db import transaction
from django.db.models import F, Q, Sum
from objict import objict

from mojo.helpers import dates
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import (
    Discount, InvoiceLine, Plan, Subscription, SubscriptionChange, SubscriptionChangeItem)
from mojo.apps.billing.models.subscription import TERMS
from mojo.apps.billing.services import (
    attempts, autopay, changes, credits, discounts, drafts, inputs, invoices, ledger, offers, plans,
    pricing, providers, recurring, subscriptions, taxes)

MAX_ROWS = 1000
OFFER = datetime.timedelta(hours=24)
DAY = datetime.timedelta(days=1)
FIELDS = ("subscription", "plan", "quantity", "custom_unit_amount", "ends")
CUSTOMER_FIELDS = ("subscription", "plan", "quantity", "ends")
WHEN = (None, "now", "next_period")


class _Refused(Exception):
    """Why one subscription cannot change like this."""


class _NoCard(Exception):
    """No card can pay this offer."""


class _Undo(Exception):
    """Ends a trial."""


def start(account, changes=None, when=None, reason="", version=None, by_customer=False, key=None,
          expected_revision=None, request=None, today=None, replaces=None):
    """Change or end subscriptions of an account. `changes` is a list with for each one its
    `subscription` id and what will be different: `plan` (a slug), `quantity`,
    `custom_unit_amount` (None is the plan's own price), or `ends` as true.

    A dearer plan starts now and anything else with the next period. With `when` as
    `next_period` all of it waits, and as `now` a lower plan starts now too: a credit note
    gives back what is left of the dearer one, which needs a `reason`. `version` is from
    `preview`: when the days or amounts are not the same any more, nothing happens. So it is
    when it would take the place of a waiting row whose id is not in `replaces`.

    With `by_customer` the subscriptions are named by uuid, and it follows what the business
    lets customers do. Unless its `upgrade_when` is `now`, a dearer plan is an offer then: all
    of the request starts when its bill is paid. When no card can pay that bill, it starts
    with the next period. `expected_revision` is for a request with one subscription. Call it
    through `attempts.run`."""
    return taxes.answer(lambda answered=None: _start(
        account, changes, when, reason, version, by_customer, key, expected_revision, request, today,
        replaces, answered))


@transaction.atomic
def _start(account, asked, when, reason, version, by_customer, key, expected_revision, request,
           today, replaces, answered):
    asked = _read(asked, by_customer)
    # A request that only ends something goes through also while live billing is not set up.
    is_end = all(values.get("ends") for values in asked.values())
    account, event, fingerprint = ledger.begin(
        account.pk, "subscription.end_set" if is_end else "subscription.change_scheduled", key, {
            "changes": [{"subscription": ref, **values} for ref, values in asked.items()],
            "when": when, "reason": reason, "by_customer": by_customer})
    if event:
        return SubscriptionChange.objects.get(pk=event.data["change"])
    if expected_revision is not None:
        for row, *_ in _find(account, asked, by_customer):
            ledger.check(row, expected_revision)
    today = today or account.issuer.local_day()
    change, now = _carry_out(account, asked, _rules(account, asked, when, by_customer, today), reason,
                             answered, request)
    if version is not None and version != now:
        raise BillingError("record_changed", "The days or amounts changed. Look at them again")
    if replaces is not None and not set(change.replaces) <= set(replaces):
        raise BillingError("record_changed", "Something else was planned for them since")
    ledger.finish(account, "subscription.change_scheduled", fingerprint, key, request, reason=reason,
                  invoice=change.invoice, change=change.pk, counts=change.counts())
    return change


@transaction.atomic
def undo(change, reason="", key=None, expected_revision=None, request=None):
    """Take back what has not started: an offer that is not paid, or what waits for its day.
    What has started stays. Call it through `attempts.run`."""
    account, event, fingerprint = ledger.begin(
        change.account_id, "subscription.change_ended", key, {"change": change.pk, "reason": reason})
    row = SubscriptionChange.objects.select_related("account__issuer").get(pk=change.pk)
    if event:
        return row
    ledger.check(row, expected_revision, "unpaid", "waiting")
    if row.state == "unpaid":
        offers.end(row, reason or "The change was taken back", request, tell=False)
    else:
        changes.undo(account, row, request)
    row = SubscriptionChange.objects.get(pk=row.pk)
    ledger.finish(account, "subscription.change_ended", fingerprint, key, request, reason=reason,
                  change=row.pk, counts=row.counts())
    return row


# ---- what is asked ----

def _read(rows, by_customer):
    """{id or uuid: what will be different}."""
    rows, found = inputs.rows(rows, "changes"), {}
    if not 0 < len(rows) <= MAX_ROWS:
        raise BillingError("invalid_field", f"changes takes 1 to {MAX_ROWS} subscriptions")
    for values in rows:
        values = inputs.only(values, *(CUSTOMER_FIELDS if by_customer else FIELDS))
        values = {name: value for name, value in values.items() if name in FIELDS}
        ref = values.pop("subscription", None)
        ref = inputs.text(ref, "subscription") if by_customer else inputs.pk(ref, "subscription")
        if ref in found:
            raise BillingError("invalid_field", "Name each subscription once")
        if "ends" in values and not inputs.flag(values["ends"], "ends"):
            values.pop("ends")
        if not values or "ends" in values and len(values) > 1:
            raise BillingError(
                "invalid_field", "Each takes a plan, a quantity or a price, or only ends")
        if "plan" in values:
            inputs.text(values["plan"], "plan")
        if "quantity" in values and inputs.amount(values["quantity"], "quantity") < 1:
            raise BillingError("invalid_field", "quantity must be at least 1")
        if values.get("custom_unit_amount") is not None:
            inputs.amount(values["custom_unit_amount"], "custom_unit_amount")
        found[ref] = values
    return found


def _find(account, asked, by_customer):
    """[(subscription, what is asked, the row that waits for a day, the one in an offer)]."""
    name = "uuid" if by_customer else "pk"
    rows = list(Subscription.objects.filter(account=account, **{f"{name}__in": list(asked)})
                .select_related("plan", "account__issuer").prefetch_related("plan__prices").order_by("pk"))
    if len(rows) != len(asked):
        raise BillingError("not_found", "Subscription not found")
    changes.load(rows)
    open_items = {(item.subscription_id, item.state): item
                  for item in SubscriptionChangeItem.objects.filter(
                      subscription__in=rows, state__in=("unpaid", "waiting")).select_related(
                      "change__invoice", "change__account", "plan", "old_plan")}
    _read_billed(rows)
    for row in rows:
        row._kept = [item for item in row.kept_changes() if item.state == "started"]
    return [(row, asked[getattr(row, name)], open_items.get((row.pk, "waiting")),
             open_items.get((row.pk, "unpaid"))) for row in rows]


# ---- one subscription ----

def _read_billed(rows):
    """Read the line of the last billed period of each, for `_price_now`."""
    lines = {line.subscription_id: line for line in InvoiceLine.objects.filter(
        subscription__in=rows, period_start=F("subscription__period_start"), is_void=False
    ).annotate(credited_net=Sum("credits__net_amount", default=0))}
    for row in rows:
        row._billed = lines.get(row.pk)


def _period(row, today):
    """The period that today is in: `start` and `end`, whether it `is_billed` and its `line`
    when that is on a bill, and the whole month or year it is a part of, `first` up to
    `following`."""
    end = row.unbilled_from()
    if end > today:
        start, is_billed = row.period_start, True
    else:
        is_billed = False
        while end <= today:
            line = subscriptions.make_line(row, end)
            start, end = line.period_start, line.period_end
    first, following = subscriptions.whole_period(row.terms_on(today), today)
    return objict(start=start, end=end, is_billed=is_billed, line=row._billed if is_billed else None,
                  first=first, following=following)


def _price(terms, currency, day):
    found = plans.unit_price(terms, currency, day)
    if found is None:
        raise _Refused(f"{terms.plan.name} has no price in {currency} on {day}")
    return found


def _price_now(row, period, currency):
    """What one costs now: as the last change in this period said, or else what the period was
    billed at."""
    if period is None:
        return _price(row, currency, row.starts_on)
    before = _in_period(row, period)
    return before[-1].unit_amount if before else _billed_price(row, period, currency)


def _billed_price(row, period, currency):
    """What the period was billed at. One that is not on a bill has the price on its first day.
    So has one that was corrected: the plan got a lower price for that day, and a credit note
    gave the rest back."""
    price, line = _price(row.terms_on(period.start), currency, period.start), period.line
    if line is None:
        return price
    more, credited = line.unit_amount - price, line.credited_net - _given_back_of(row, line)
    is_corrected = more > 0 and credited and (
        credited + 1 >= pricing.ratio(line.net_amount, more, line.unit_amount))     # rounded
    return price if is_corrected else line.unit_amount


def _given_back_of(row, line):
    """What lower plans gave back of this line."""
    return sum(credit["net"] for each in row.kept_changes() for credit in each.credits
               if credit.get("line") == line.pk)


def _price_before(change, row, period, currency):
    """What one cost before a change of this period, also when the bill was corrected since. A
    lower plan that gave back a part of the bill did so from the price that it had then."""
    line = period.line
    if line is None or (change.old_plan_id, change.old_unit_amount) != (line.plan_id, line.unit_amount) or any(
            credit.get("line") == line.pk for credit in change.credits):
        return change.old_unit_amount
    return _billed_price(row, period, currency)


def _item(row, values, waiting, offer, rules):
    """The row of a change for one subscription, not saved. None when nothing would change."""
    today, currency = rules.today, row.account.currency
    was_ending = bool(waiting and waiting.ends)
    if row.state == "ended" or row.ends_on and row.ends_on <= today:
        raise _Refused("It has ended")
    if row.is_unpaid_signup():
        raise _Refused("Its first invoice is not paid yet")
    is_set = row.ends_on and not was_ending and not values.get("ends")     # they may end it sooner
    if rules.by_customer and (is_set or waiting and not waiting.change.by_customer):
        raise _Refused("The business planned a change for it. Cancel it on its own"
                       if values.get("ends") else "The business has set what happens next. Ask them")
    planned_end = row.ends_on
    if was_ending:                      # this takes its place
        row.ends_on = waiting.old_ends_on
    period = None if row.state == "pending" else _period(row, today)
    old_unit = _price_now(row, period, currency)
    item = SubscriptionChangeItem(
        subscription=row, old_ends_on=row.ends_on, old_unit_amount=old_unit, unit_amount=old_unit,
        **{name: getattr(row, name) for name in TERMS},
        **{f"old_{name}": getattr(row, name) for name in TERMS})
    item._period = period
    # The next days on which something happens to it. An offer has to be over by then.
    item._until = min((each for each in (row.bills_on, row.starts_on, period and period.end,
                                         waiting and waiting.starts_on)
                       if each and each > today), default=None)
    if values.get("ends"):
        paid_until = max(row.period_end or today, today)
        item.ends = True
        item.starts_on = today if rules.timing == "now" else min(row.ends_on or paid_until, paid_until)
        return None if item.starts_on == planned_end else item
    _set_terms(item, values, rules)
    if not item.is_new():               # it only leaves what waits
        return item if waiting or offer else None
    if period and row.ends_on and row.ends_on <= period.end:
        raise _Refused(f"It ends on {row.ends_on}, before another period starts")
    _set_days(item, period, rules, currency)
    return item


def _set_terms(item, values, rules):
    if "plan" in values and values["plan"] != item.old_plan.slug:
        if values["plan"] not in rules.plans:
            raise _Refused("Plan not found")
        item.plan = rules.plans[values["plan"]]
        item.custom_unit_amount = None          # an agreed price is for the plan it was agreed for
    item.quantity = values.get("quantity", item.quantity)
    if "custom_unit_amount" in values:
        item.custom_unit_amount = values["custom_unit_amount"]


def _new_price(item, period, today, currency):
    """What one costs until the next period. More seats alone cost what the others do. Back on
    a plan that it had in this period and that is still paid, it is what one last cost there,
    also at an agreed price that ended with the change of plan. Anything else has the price of
    today."""
    agreed, is_other_plan = item.custom_unit_amount, item.plan_id != item.old_plan_id
    if not is_other_plan and agreed == item.old_custom_unit_amount:
        return item.old_unit_amount
    for each in reversed(_still_paid(_in_period(item.subscription, period))):
        if each.old_plan_id == item.plan_id and (
                agreed is None and is_other_plan or agreed == each.old_custom_unit_amount):
            return _price_before(each, item.subscription, period, currency)
    return _price(item, currency, today)


def _still_paid(before):
    """Those of these changes before which it had something that is still paid. An upgrade is over
    once it moved to less than that plan last cost: to a lower price for one, or back to a plan
    that it had before. The rest was given back then. The plan that the period was billed for
    always counts."""
    def is_over(at, was):
        had = {each.old_plan_id for each in before[:at]} - {was.old_plan_id}
        for each in before[at:]:
            if each.old_plan_id == was.old_plan_id:
                last = each
            if each.quantity * each.unit_amount < last.old_quantity * last.old_unit_amount and (
                    each.unit_amount < last.old_unit_amount or each.plan_id in had):
                return True
        return False
    return [was for at, was in enumerate(before)
            if was.old_plan_id == before[0].old_plan_id or not is_over(at, was)]


def _set_days(item, period, rules, currency):
    """When it starts, from which day it is billed, and what the days until then cost."""
    row, today = item.subscription, rules.today
    if period and not item.is_switch():
        item.unit_amount = _new_price(item, period, today, currency)
    new, old = item.quantity * item.unit_amount, item.old_quantity * item.old_unit_amount
    is_dearer = bool(period) and not item.is_switch() and new > old
    if rules.timing == "now" and item.is_switch() and period:
        raise _Refused("A move between monthly and yearly starts with the next period")
    if period is None or not (is_dearer and rules.timing == "dearer" or rules.timing == "now"):
        item.starts_on = item.bills_from = period.end if period else row.starts_on
        item.unit_amount = _price(item, currency, item.bills_from)
        return
    if not period.is_billed and not rules.is_offer and not any(
            each.net_amount for each in _in_period(row, period)):
        item.bills_from = today             # the bill of this period has both
        return
    item.bills_from = period.end
    if is_dearer:
        _charge(item, period, rules, new - old)
    item._is_lower = new < old


def _in_period(row, period):
    """The changes that started in this period and are billed as such from the next one."""
    return [each for each in row.kept_changes()
            if each.state == "started" and each.bills_from == period.end]


def _percentages(row, rules):
    return [each for each in rules.percentages if not discounts.stops_on(each, row)]


def _charge(item, period, rules, more):
    today, percentages = rules.today, _percentages(item.subscription, rules)
    amount = pricing.difference(0, more, 0, today, period.first, period.following, period.end)[0]
    found = pricing.price([{"kind": "subscription", "amount": amount,
                            "subscription": item.subscription_id, "start": today.isoformat()}],
                          [_percentage(row) for row in percentages])[0]
    if not found["net"]:
        return
    item.charge_start, item.charge_end = today, period.end
    item.charge_days = pricing.days(period.first, period.following)
    item.list_amount, item.discount_amount, item.net_amount = amount, found["discount"], found["net"]
    item.discounts = [{"key": None, "name": row.name, "amount": share}
                      for row, share in zip(percentages, found["shares"]) if share]
    if not rules.is_offer:
        following = item.subscription.bills_on or period.end
        item.bills_on = following if item.plan.interval == "month" else today


def _percentage(row):
    return {"percent_bps": row.percent_bps, "covers": row.covers, "subscription": row.subscription_id,
            "starts_on": row.starts_on and row.starts_on.isoformat(),
            "ends_on": row.ends_on and row.ends_on.isoformat()}


# ---- a lower plan before the period ends ----

def _give_back(account, items, rules):
    """Work out what each of these rows gives back, and keep it on the row. Returns what
    goes on credit notes, {invoice: {line: net}}, and [(subscription, why not)].
    pricing.early_downgrade has the rule."""
    subs = [item.subscription_id for item in items]
    lines, notes, refused = {}, {}, []
    for line in InvoiceLine.objects.filter(
            Q(subscription__in=subs) | Q(change_item__subscription__in=subs, change_item__state="started"),
            invoice__account=account, period_end__gt=rules.today).select_related(
            "invoice", "change_item").annotate(
            credited_net=Sum("credits__net_amount", default=0),
            credited_tax=Sum("credits__tax_amount", default=0)).order_by("-period_start", "-pk"):
        pk = line.subscription_id or line.change_item.subscription_id
        lines.setdefault(pk, []).append(line)
    for item in items:
        try:
            _give_back_one(item, lines.get(item.subscription_id, []), rules, notes)
        except _Refused as why:
            refused.append((item.subscription, str(why)))
    return notes, refused


def _give_back_one(item, lines, rules, notes):
    row, period = item.subscription, item._period
    before = _in_period(row, period)
    waits = [each for each in reversed(before) if each.bills_on]
    # What was taken off a difference before its bill was made is on no line. It still counts,
    # because what took it off is in `earlier`.
    taken = [(each, changes.given_back(each)) for each in before if not each.bills_on]
    billed = [line for line in lines if not line.is_void and line.invoice.state == "issued"]
    charges = [line for line in billed if line.change_item_id]
    periods = [line for line in billed if not line.change_item_id]
    there = {line.change_item_id for line in charges} | {each.pk for each in waits} | {
        each.pk for each, gone in taken if gone == each.net_amount}
    if not periods or any(each.net_amount and each.pk not in there for each in before):
        raise _Refused(_why_not(lines))
    unused = [{"net": each.net_amount, "tax": 0, "start": each.charge_start, "change": each.pk,
               "credited_net": changes.given_back(each), "item": each.pk} for each in waits]
    for line in [*charges, *periods]:
        unused.append({"net": line.net_amount, "tax": line.tax_amount,
                       "start": line.period_start, "change": line.change_item_id,
                       "credited_net": line.credited_net, "credited_tax": line.credited_tax, "line": line,
                       "lowered_net": line.credited_net - _given_back_of(row, line)})
    unused += [{"net": gone, "tax": 0, "start": each.charge_start, "change": each.pk,
                "credited_net": gone} for each, gone in taken if gone]
    new, undone = item.quantity * item.unit_amount, _undone(item, period, before)
    if undone:          # what it had until then stays as it was paid, with its discounts
        before, new = undone, 0
        unused = [each for each in unused if each["change"] in {change.pk for change in undone}]
    earlier = [{"net": sum(credit["net"] for credit in each.credits), "start": each.starts_on}
               for each in before if each.credits]
    percent = min(pricing.ALL_BPS, sum(
        each.percent_bps for each in _percentages(row, rules)
        if each.subscription_id in (None, row.pk) and (not each.covers or "subscription" in each.covers)))
    shares = pricing.early_downgrade(
        unused, new, percent, rules.today, period.first, period.following, earlier, period.end)
    for source, (net, tax) in zip(unused, shares):
        if net and "item" in source:
            item.credits.append({"item": source["item"], "net": net})
        elif net:
            line = source["line"]
            item.credits.append({"line": line.pk, "net": net})
            notes.setdefault(line.invoice, {})[line.pk] = net
        rules.credit_amount += net + tax


def _undone(item, period, before):
    """The changes of this period that it takes back, when it had the same plan, seats and price
    before them."""
    row = item.subscription
    for was in reversed(_still_paid(before)):
        if (was.old_plan_id, was.old_quantity) == (item.plan_id, item.quantity) and item.unit_amount in (
                was.old_unit_amount, _price_before(was, row, period, row.account.currency)):
            return before[before.index(was):]
    return []


def _why_not(lines):
    """Why the period that a lower plan would give back is not billed, for a person to settle."""
    draft = next((line.invoice for line in lines if line.invoice.state == "draft"), None)
    void = next((line.invoice for line in lines if line.is_void), None)
    if draft:
        return f"This period is on draft invoice {draft.pk}. Issue it first, or use next_period"
    if void:
        return (f"Invoice {void.number or void.pk} of this period was voided. Bill it again first, "
                "or use next_period")
    return "This period has no invoice. Use next_period"


# ---- all of them ----

def _rules(account, asked, when, by_customer, today):
    """What holds for the whole request. `timing` is `dearer` when only a dearer plan starts
    now, or else `now` or `next` for all of it."""
    issuer = account.issuer
    if when not in WHEN or by_customer and when:
        raise BillingError("invalid_field", "when is now or next_period")
    timing = {"now": "now", "next_period": "next"}.get(when) or (
        "next" if issuer.change_timing == "next_period" else "dearer")
    if by_customer:
        for values in asked.values():
            if not (issuer.customer_can_cancel if values.get("ends") else issuer.customer_can_change):
                raise BillingError("not_supported", "Ask the business to do this")
    found = Plan.objects.filter(
        issuer=issuer, is_active=True,
        slug__in={values["plan"] for values in asked.values() if "plan" in values}
    ).prefetch_related("prices")
    if by_customer:
        found = found.filter(customer_can_choose=True)
    return objict(
        today=today, timing=timing, by_customer=by_customer, credit_amount=0,
        is_offer=by_customer and timing == "dearer" and issuer.upgrade_when == "paid",
        plans={plan.slug: plan for plan in found}, percentages=discounts.percentages(account, today))


def _wait(rules):
    """No card can pay this offer, so all of it starts with the next period."""
    rules.timing, rules.is_offer, rules.credit_amount = "next", False, 0


def _work_out(account, asked, rules):
    """The rows to save, what goes on credit notes, what is refused, and the rows that these
    take the place of."""
    items, refused, replaced = [], [], []
    for row, values, waiting, offer in _find(account, asked, rules.by_customer):
        try:
            item = _item(row, values, waiting, offer, rules)
        except _Refused as why:
            refused.append((row, str(why)))
            continue
        if item:
            inputs.clean(item)
            items.append(item)
            replaced += [each for each in (waiting, offer) if each]
    lower = [item for item in items if getattr(item, "_is_lower", False)]
    notes, more = _give_back(account, lower, rules) if lower else ({}, [])
    return items, notes, refused + more, replaced


def _new_change(account, items, rules, reason):
    change = SubscriptionChange(account=account, by_customer=rules.by_customer, reason=reason,
                                credit_amount=rules.credit_amount)
    inputs.clean(change)
    change.save()
    for item in items:
        item.change = change
    return change


def _carry_out(account, asked, rules, reason, answered, request):
    try:
        with transaction.atomic():
            return _save(account, asked, rules, reason, answered, request)
    except _NoCard:
        _wait(rules)
        return _save(account, asked, rules, reason, answered, request)


def _save(account, asked, rules, reason, answered, request):
    """Returns the change, and its version."""
    items, notes, refused, replaced = _work_out(account, asked, rules)
    if refused:
        row, why = refused[0]
        more = f", and {len(refused) - 1} more" if len(refused) > 1 else ""
        raise BillingError("wrong_state", f"Subscription {row.reference or row.pk}{more}: {why}")
    if not items:
        raise BillingError("invalid_field", "This would change nothing")
    offers.end_all([item.subscription for item in items], request)
    change, total = _new_change(account, items, rules, reason), None
    change.replaces = _ids(replaced)
    if _is_offer(items, rules):
        total = _offer(account, change, items, rules, answered, request)
    else:
        for invoice, lines in notes.items():
            credits.credit(invoice, inputs.text(reason, "reason"), lines=[
                {"line": pk, "amount": net} for pk, net in lines.items()], request=request)
        changes.apply(account, change, items, rules.today, request)
    return change, _version(items, total, change.replaces)


def _is_offer(items, rules):
    return rules.is_offer and any(item.net_amount for item in items)


def _bill_of(account, items, rules):
    """The bill of an offer and its lines, not saved."""
    ends = min(item._until for item in items if item._until)
    pay_by = min(dates.utcnow() + OFFER, account.issuer.end_of_day(ends - DAY)).replace(microsecond=0)
    return drafts.build(
        account, made=list(filter(None, map(changes.charge_line, items))), day=rules.today,
        pay_by=pay_by, due_on=max(account.issuer.local_day(pay_by), account.issuer.local_day()),
        po_number=account.po_number)


def _save_unpaid(items):
    for item in items:
        item.state = "unpaid"
    SubscriptionChangeItem.objects.bulk_create(items)


def _offer(account, change, items, rules, answered, request):
    """Save the rows and issue their bill. Nothing changes until it is paid."""
    _save_unpaid(items)
    invoice, lines = _bill_of(account, items, rules)
    drafts.save_new(invoice, lines)
    ledger.finish(account, "invoice.created", "", None, request, invoice=invoice,
                  total_amount=invoice.total_amount)
    invoice = invoices.issue(invoice, request=request, tax=answered)
    if not _can_pay(account, invoice):
        raise _NoCard
    change.invoice = invoice
    changes.recount(change)
    return invoice.total_amount


def _can_pay(account, invoice):
    return providers.can(account, "start_payment") and bool(
        attempts.allowed(invoice, invoice.total_amount))


def _ids(items):
    return sorted(item.pk for item in items)


def _version(items, total, replaces):
    """The same for as long as every day and amount is the same, and what it replaces."""
    return hashlib.sha256(json.dumps([total, replaces] + [
        [item.subscription_id, item.ends, item.plan_id, item.quantity, item.old_unit_amount,
         item.unit_amount, str(item.starts_on), str(item.bills_from), str(item.bills_on),
         item.net_amount, item.credits] for item in items]).encode()).hexdigest()


# ---- before anybody agrees ----

def preview(account, changes=None, when=None, by_customer=False, today=None):
    """What `start` would do now. It saves nothing, and leaves an open payment alone.

    The first of `bills` is what is paid today, when there is something to pay today. Those
    of later days are estimates before tax. What cannot change is in `refused`, all at once,
    and then nothing else is worked out."""
    asked, today = _read(changes, by_customer), today or account.issuer.local_day()
    rules = _rules(account, asked, when, by_customer, today)
    found = _trial(account, asked, rules)
    if found.offer:
        invoice, lines = found.offer
        invoices.add_tax(invoice, lines, account.issuer.local_day())
        if not _can_pay(account, invoice):
            _wait(rules)
            found = _trial(account, asked, rules)
    due = found.offer and found.offer[0]
    plus_tax, bills = bool(account.issuer.tax_provider), []
    if due:
        bills.append({"date": today.isoformat(), "due_on": due.due_on.isoformat(),
                      "tax_amount": None if due.tax_problem else due.tax_amount,
                      "total_amount": due.total_amount, "plus_tax": bool(due.tax_problem)})
    for day, amount in found.estimates:
        bills.append({"date": day.isoformat(),
                      "due_on": (day + datetime.timedelta(days=account.days_to_pay())).isoformat(),
                      "tax_amount": None if plus_tax else 0, "total_amount": amount,
                      "plus_tax": plus_tax})
    consent = autopay.find(account)
    return {
        "currency": account.currency, "bills": bills, "groups": found.groups,
        "before": found.before, "after": found.after, "credit_amount": rules.credit_amount,
        "ended_discounts": found.discounts, "replaces": found.replaced, "refused": found.refused,
        "card_only": bool(due), "expires_at": due and int(due.pay_by.timestamp()),
        "over_limit": bool(consent and consent.max_amount is not None and any(
            amount > consent.max_amount for _, amount in found.estimates)),
        "version": None if found.refused else _version(
            found.items_kept, due and due.total_amount, found.replaces)}


def _trial(account, asked, rules):
    """Do it all but for payments, look at what comes of it, and roll it back."""
    found = objict(offer=None, estimates=[], groups=[], before={}, after={}, discounts=[],
                   replaced=[], replaces=[], refused=[], items_kept=[])
    try:
        with transaction.atomic():
            account = ledger.lock_account(account.pk)
            items, _, refused, replaced = _work_out(account, asked, rules)
            found.refused = [{"subscription": row.uuid if rules.by_customer else row.pk,
                              "reference": row.reference, "reason": why} for row, why in refused]
            if refused or not items:
                raise _Undo
            found.items_kept = items
            for change in {item.change_id: item.change for item in replaced
                           if item.state == "unpaid"}.values():
                changes.close_offer(change.invoice)
                ledger.save(change.invoice)
            found.replaced, found.replaces = changes.groups(replaced), _ids(replaced)
            found.discounts = _ended_discounts(account, items, rules)
            change = _new_change(account, items, rules, "")
            if _is_offer(items, rules):
                _save_unpaid(items)
                found.offer = _bill_of(account, items, rules)
            starts = [item.starts_on for item in items]
            changes.apply(account, change, items, rules.today)
            found.groups = changes.groups(items)
            found.before, found.after = totals(account, items, rules.today)
            found.estimates = list(_estimates(account, items))
            for item, day in zip(items, starts):        # as `start` has it, for the version
                item.starts_on = day if found.offer else item.starts_on
            raise _Undo
    except _Undo:
        return found


def _estimates(account, items):
    """`(day, amount)` of the next bill of each subscription that changes, and of what its
    change costs until then. Only the account's next bill has what waits for that one."""
    days = {item.subscription.bills_on for item in items} | {item.bills_on for item in items}
    following = recurring.next_day(account)
    for day in sorted(filter(None, days)):
        bill = recurring.estimate(account, day, include_pending=day == following)
        if bill:
            yield day, bill[0].total_amount


def totals(account, items, today=None):
    """What the account pays for a month and for a year, before discounts and tax: now, and when
    all of these changes, which are saved, have started. Others that start or end by then count
    too. Each has the price of the period that it is in on that day."""
    before, after = {"month": 0, "year": 0}, {"month": 0, "year": 0}
    today = today or account.issuer.local_day()
    last = max(today, *(each.starts_on for item in items for each in (item, item.subscription)))
    for item in items:
        before[item.old_plan.interval] += item.old_quantity * item.old_unit_amount
    changed = {item.subscription_id for item in items}
    rows = list(Subscription.objects.filter(account=account).exclude(state="ended").select_related(
        "plan", "account").prefetch_related("plan__prices"))
    changes.load(rows)
    _read_billed(rows)
    for row in rows:
        for day, found in ((today, before), (last, after)):
            if row.starts_on > day or row.ends_on and row.ends_on <= day or (
                    found is before and row.pk in changed):
                continue
            period = _period(row, day)
            started = _in_period(row, period)
            terms = started[-1] if started else row.terms_on(period.start)
            found[terms.plan.interval] += terms.quantity * _price_now(row, period, account.currency)
    return before, after


def _ended_discounts(account, items, rules):
    """The discounts that stop for subscriptions that move between monthly and yearly. Their
    names are for staff."""
    moved = {item.subscription_id: item for item in items if item.is_switch()}
    if not moved:
        return []

    def covers(row, item):              # not one that is over, or that an earlier move stopped
        return ((row.ends_on is None or row.ends_on >= item.bills_from)
                and discounts.stops_on(row, item.subscription) is None)
    return [{**({} if rules.by_customer else {"name": row.name}), "percent_bps": row.percent_bps,
             "fixed_amount": row.fixed_amount, "ends_on": row.ends_on and row.ends_on.isoformat()}
            for row in Discount.objects.filter(account=account, is_active=True, used_on=None).order_by("pk")
            if not row.is_standing() and (not row.covers or "subscription" in row.covers)
            and any(covers(row, item) for pk, item in moved.items() if row.subscription_id in (None, pk))]
