"""Starting and ending a subscription, and the invoice lines it makes.

Every call runs under the account lock, see ledger.py. Which day the next period is
billed is worked out by `ledger.recount_subscription`.
"""
from django.db import transaction
from django.db.models import Q

from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import Invoice, InvoiceLine, Plan, Subscription
from mojo.apps.billing.services import (
    bill_lines, changes, drafts, inputs, invoices, ledger, offers, plans, pricing, taxes)

MONTHS = {"month": 1, "year": 12}


def whole_period(terms, day):
    """The first day of the month or year that has `day` in it, and of the next one."""
    base = terms.base.replace(day=1) if terms.plan.calendar_month else terms.base
    return pricing.anchors(base, MONTHS[terms.plan.interval], day)


def groups(account):
    """The subscriptions of an account that did not end, as a row for each plan and price of
    today. `ending` and `changing` are how many of them have such a day."""
    found, today = {}, account.issuer.local_day()
    rows = Subscription.for_list(Subscription.objects.filter(account=account).exclude(state="ended"))
    for row in rows.order_by("plan__name", "plan", "pk"):
        amount = plans.unit_price(row, account.currency, today)
        group = found.setdefault((row.plan_id, amount), {
            "plan": {"slug": row.plan.slug, "name": row.plan.name}, "interval": row.plan.interval,
            "unit_amount": amount, "currency": account.currency, "count": 0, "quantity": 0, "amount": 0,
            "ending": 0, "changing": 0})
        group["count"] += 1
        group["quantity"] += row.quantity
        group["amount"] += row.quantity * (amount or 0)
        group["ending"] += row.ends_on is not None
        group["changing"] += any(not item.ends for item in row._next)
    return list(found.values())


def search(rows, plan=None, text=None):
    """Those of one plan, or with this text in their name, their facts or the name of the plan."""
    if plan:
        rows = rows.filter(plan__slug=plan)
    if text:
        told = [pk for pk, detail in rows.values_list("pk", "detail")
                if text.lower() in bill_lines.facts_of(detail).lower()]
        rows = rows.filter(Q(reference__icontains=text) | Q(plan__name__icontains=text) | Q(pk__in=told))
    return rows


def make_line(row, start, until=None):
    """The line, not saved, for the period whose first day is `start`, on the terms of that
    day. It ends by `until`, when that is given. When a change inside it was counted from a
    price, that one stays."""
    terms = row.terms_on(start)
    plan, (last, following) = terms.plan, whole_period(terms, start)
    end = min(following, row.ends_on or following, terms.until or following, until or following)
    used, full = pricing.days(start, end), pricing.days(last, following)
    change = next((each for each in row.kept_changes() if each.bills_from > start), None)
    if change and start <= change.starts_on < end:
        unit_amount = change.old_unit_amount
    else:
        unit_amount = plans.unit_price(terms, row.account.currency, start)
    return InvoiceLine(
        subscription=row, plan=plan, title=plan.name, kind="subscription",
        period_start=start, period_end=end,
        description=plan.name + (f": {row.reference}" if row.reference else "")
        + (f" ({used} of {full} days)" if used < full else ""),
        quantity=terms.quantity, unit_amount=unit_amount,
        list_amount=pricing.ratio(terms.quantity * unit_amount, used, full),
        tax_category=plan.tax_category, accounting_code=plan.accounting_code, detail=row.detail)


def unbilled(row, day):
    """A line for every period that is not billed and starts on or before `day`."""
    lines, start = [], row.unbilled_from()
    while start <= day and (row.ends_on is None or start < row.ends_on):
        lines.append(make_line(row, start))
        start = lines[-1].period_end
    return lines


def bill(account, rows, day, include_pending=False, request=None, charges=()):
    """One draft with every unbilled period of `rows` that starts by `day`, the
    billing date, and what the `charges` cost, rows of a plan change. None when nothing is
    left to bill. The caller has the lock."""
    periods = [line for row in rows for line in unbilled(row, day)]
    made = [*periods, *filter(None, map(changes.charge_line, charges))]
    invoice = save_draft(account, made, day, include_pending, request=request) if made else None
    changes.billed(charges)
    for line in periods:
        row = line.subscription
        row.period_start, row.period_end = line.period_start, line.period_end
    for row in rows:
        ledger.recount_subscription(row)
    return invoice


def save_draft(account, made, day, include_pending, fingerprint="", key=None, request=None, **data):
    """A new draft for a billing date with the lines `made`. `data` goes on its event."""
    invoice, lines = drafts.build(account, made=made, day=day, include_pending=include_pending,
                                  recurring_on=day, po_number=account.po_number)
    drafts.save_new(invoice, lines)
    ledger.finish(account, "invoice.created", fingerprint, key, request, invoice=invoice,
                  total_amount=invoice.total_amount, recurring_on=day.isoformat(), **data)
    return invoice


def _plan(account, plan):
    if not isinstance(plan, Plan):
        plan = Plan.objects.filter(issuer=account.issuer_id, slug=inputs.text(plan, "plan")).first()
    if plan is None or plan.issuer_id != account.issuer_id or not plan.is_active:
        raise BillingError("not_found", "Plan not found")
    return plan


def subscribe(account, plan, quantity=1, starts_on=None, custom_unit_amount=None, pay_first=False,
              reference="", detail=None, key=None, request=None, today=None):
    """Start a plan for an account. `plan` is a `Plan`, or its slug at the account's issuer.

    It starts today unless `starts_on` says otherwise. With `pay_first` the first
    period is billed now, due today, and it starts when that invoice is paid.

    The tax of that invoice is asked for while nothing is saved. Without an answer nothing
    is, and the same `key` can be sent again. Inside a transaction that only works for a
    business with tax rates of its own."""
    return taxes.answer(lambda answered=None: _subscribe(
        account, plan, quantity, starts_on, custom_unit_amount, pay_first, reference, detail, key,
        request, today, answered))


@transaction.atomic
def _subscribe(account, plan, quantity, starts_on, custom_unit_amount, pay_first, reference, detail,
               key, request, today, answered):
    account, event, fingerprint = ledger.begin(account.pk, "subscription.created", key, {
        "account": account.pk, "plan": getattr(plan, "slug", plan), "quantity": quantity,
        "starts_on": starts_on, "custom_unit_amount": custom_unit_amount, "pay_first": pay_first,
        "reference": reference, "detail": detail})
    if event:
        return Subscription.objects.get(pk=event.data["subscription"])
    today = today or account.issuer.local_day()
    row = Subscription(
        account=account, plan=_plan(account, plan), quantity=inputs.amount(quantity, "quantity"),
        custom_unit_amount=None if custom_unit_amount is None
        else inputs.amount(custom_unit_amount, "custom_unit_amount"),
        starts_on=today if starts_on is None else inputs.day(starts_on, "starts_on"),
        reference=reference, detail=detail)
    inputs.clean(row)
    if inputs.flag(pay_first, "pay_first") and row.starts_on != today:
        raise BillingError("invalid_field", "With pay_first it starts today")
    if row.price_on(row.starts_on) is None:
        raise BillingError("invalid_field", f"This plan has no price in {account.currency} on that day")
    ledger.recount_subscription(row, today)
    ledger.finish(account, "subscription.created", fingerprint, key, request, subscription=row.pk)
    if pay_first:
        invoices.issue(bill(account, [row], today, request=request), due_on=today,
                       request=request, tax=answered)
        row.refresh_from_db()           # when nothing is owed it has started
    elif row.starts_on <= today:
        ledger.start_subscription(row, request)
    return row


@transaction.atomic
def cancel(subscription, reason="", ends_on=None, today=None, key=None, expected_revision=None,
           request=None):
    """End it on `ends_on`, its first day without service. By default that is when the
    paid period ends, or an earlier end that is set. A day already reached ends it now. An
    unpaid sign-up always ends now, and its invoice is voided, unless all of it was
    credited. A change that waits for this subscription is taken back. Call it through
    `attempts.run`."""
    account, event, fingerprint = ledger.begin(
        subscription.account_id, "subscription.end_set", key,
        {"subscription": subscription.pk, "reason": reason, "ends_on": ends_on})
    row = Subscription.objects.select_related("plan").get(pk=subscription.pk)
    if event:
        return row
    ledger.check(row, expected_revision, "pending", "active")
    offers.drop_all([row], request)
    today = today or account.issuer.local_day()
    if row.is_unpaid_signup():
        for invoice in Invoice.objects.filter(lines__subscription=row).exclude(state="void"):
            if invoice.shown_status() != "credited":
                invoices.void(invoice, reason=reason or "The sign-up ended unpaid", request=request)
        row.ends_on = row.starts_on
    elif ends_on is None:
        paid_until = max(row.period_end or today, today)
        row.ends_on = min(row.ends_on or paid_until, paid_until)
    else:
        row.ends_on = inputs.day(ends_on, "ends_on")
    if row.ends_on <= today:
        row.state = "ended"
    ledger.recount_subscription(row)
    ledger.finish(account, "subscription.ended" if row.state == "ended" else "subscription.end_set",
                  fingerprint, key, request, reason=reason, **row.end_data())
    return row


@transaction.atomic
def undo_cancel(subscription, reason="", key=None, expected_revision=None, request=None):
    """Go on without an end. Only until it has ended."""
    account, event, fingerprint = ledger.begin(
        subscription.account_id, "subscription.end_cleared", key,
        {"subscription": subscription.pk, "reason": reason})
    row = Subscription.objects.select_related("plan").get(pk=subscription.pk)
    if event:
        return row
    ledger.check(row, expected_revision, "pending", "active")
    if row.ends_on is None:
        raise BillingError("wrong_state", "This subscription has no end")
    offers.drop_all([row], request)
    row.ends_on = None
    ledger.recount_subscription(row)
    ledger.finish(account, "subscription.end_cleared", fingerprint, key, request, reason=reason,
                  **row.end_data())
    return row
