"""What each email to a customer says, as it is true when it is sent. notices.py sends them.

`write` gives the template, the subject, the bills that get a link, and the context. Amounts
in `rows` are text already. Nobody may read that service will be switched off.
"""
import datetime

from django.utils.dateformat import format as as_text
from objict import objict

from mojo.apps.billing.models import BillingEvent, Invoice, PaymentAttempt, Refund, SubscriptionChange
from mojo.apps.billing.models.payment_attempt import AUTOPAY, STAFF
from mojo.apps.billing.services import (
    autopay, bill_lines, changes, discounts, documents, ledger, methods, money, plan_changes,
    renewals, schedule)
from mojo.apps.billing.services.providers.base import FAILURES

DAY = datetime.timedelta(days=1)
MAX_ROWS = 10
NOT_CHARGED = {"unusual": "is a lot higher than usual", "renewal": "has a yearly renewal"}


def write(event):
    """The email about this event, or None when there is nothing left to say."""
    return WRITERS[event.kind](event, event.account, event.account.issuer.legal_name)


def _date(day):
    return as_text(day, "j F Y")


def _count(number, one, more=None):
    return f"{number} {one if number == 1 else more or one + 's'}"


def _row(text, amount, note="", strong=False):
    return {"text": text, "amount": amount, "note": note, "strong": strong}


# ---- the lines of a bill ----

def _name(title, interval):
    """A yearly plan says so, unless its name does."""
    is_clear = interval != "year" or any(word in title.lower() for word in ("year", "annual"))
    return title if is_clear else f"{title}, yearly"


def _times(quantity, title, interval):
    name = _name(title, interval)
    return name if quantity == "1" else f"{quantity} × {name}"


def _note(row, currency, was):
    """What one costs, and the days when it is not a whole period."""
    unit, is_one, notes = row["unit_amount"], row["quantity"] == "1", []
    if row["is_part"]:
        unit = row["each_amount"]
    if unit is not None and (not is_one or was is not None):
        notes.append(money.short(unit, currency) + ("" if is_one else " each"))
        if was is not None:
            notes.append(f"was {money.short(was, currency)}")
    if row["is_part"]:
        first, last = (datetime.date.fromisoformat(row[name]) for name in ("period_start", "period_end"))
        notes.append(f"{_date(first)} to {_date(last - DAY)}")
    return ", ".join(notes)


def _lines(groups, currency, tax_amount, total_amount, before=()):
    """One row for each kind of line, at most MAX_ROWS, that add up to the total. Without a
    total they are before tax. `before` are the groups of an earlier price."""
    old = {}
    for row in before or ():
        old.setdefault((row["title"], row["interval"]), set()).add(row["unit_amount"])

    def was(row):
        amounts = old.get((row["title"], row["interval"]), ())
        return min(amounts) if len(amounts) == 1 and row["unit_amount"] not in amounts else None
    rows = [_row(_times(row["quantity"], row["title" if row["quantity"] != "1" else "description"],
                        row["interval"]),
                 money.short(row["list_amount"], currency), _note(row, currency, was(row)))
            for row in groups[:MAX_ROWS]]
    rest = groups[MAX_ROWS:]
    if rest:
        rows.append(_row(f"And {_count(len(rest), 'more kind', 'more kinds')} of lines",
                         money.short(sum(row["list_amount"] for row in rest), currency)))
    less = sum(row["list_amount"] - row["net_amount"] for row in groups)
    if less:
        rows.append(_row("Discount", money.short(-less, currency)))
    if total_amount is None:
        return rows
    if tax_amount:
        rows.append(_row("Tax", money.short(tax_amount, currency)))
    return rows + [_row("Total", money.short(total_amount, currency), strong=True)]


def _bill_rows(invoice):
    rows = _lines(bill_lines.groups(bill_lines.of(invoice)), invoice.currency, invoice.tax_amount,
                  invoice.total_amount)
    less = documents.taken_off(invoice)
    names = (("Credit notes", less["credited_amount"]),
             (f"Credit from {invoice.issued_by_profile['name']}", less["goodwill_amount"]),
             ("Already paid", less["paid_amount"]), ("No longer due", less["closed_amount"]))
    return rows, [_row(name, money.short(-amount, invoice.currency)) for name, amount in names if amount]


# ---- a bill and its payments ----

def _invoice(event, account, business):
    invoice = event.invoice
    if invoice.state != "issued":
        return None
    day, why, limit = autopay.will_charge(invoice), "", None
    if not invoice.balance_amount:
        how = "nothing"
    elif invoice.payment_on_its_way():
        how = "on_its_way"
    elif day:
        how = "autopay"
    elif invoice.is_held():
        how = "approval"
        why = BillingEvent.objects.filter(invoice=invoice, kind="autopay.held").latest("pk").data["why"]
        limit = autopay.find(account).max_amount
    else:
        how = "online" if invoice.payable_online(own_page=True) else "instructions"
    rows, paid = _bill_rows(invoice)
    return objict(
        template="invoice", bills=[(invoice, {})],
        subject=f"Your bill from {business} needs your OK" if how == "approval"
        else f"Your bill from {business}: {money.short(invoice.total_amount, invoice.currency)}",
        context={"how": how, "charge_on": day, "due_on": invoice.due_on, "method": methods.name_of(
                    autopay.find_method(account)) if how in ("autopay", "approval") else "",
                 "why": why and NOT_CHARGED.get(why, ""), "max_amount": limit,
                 "total_amount": invoice.total_amount, "balance_amount": invoice.balance_amount,
                 "payment_instructions": invoice.payment_instructions, "rows": rows + paid})


def _receipt(event, account, business):
    payment, paid = event.payment, {}
    if payment.state != "cleared":
        return None
    for row in ledger.net_rows(payment):
        paid[row["invoice"]] = paid.get(row["invoice"], 0) + row["net"]
    invoices = list(Invoice.objects.filter(pk__in=paid).select_related("issuer").order_by("pk"))
    # What was bought is only here when this paid all of it.
    is_all = len(invoices) == 1 and paid[invoices[0].pk] == invoices[0].total_amount == payment.amount
    return objict(
        template="receipt", bills=[(row, {"amount": paid[row.pk]}) for row in invoices],
        subject=f"Receipt from {business}: {money.short(payment.amount, account.currency)}",
        context={"amount": payment.amount, "received_on": payment.received_on,
                 "method": methods.name_of(payment), "credit_amount": payment.unused_amount,
                 "rows": _bill_rows(invoices[0])[0] if is_all else []})


def _refund(event, account, business):
    refund, invoice = Refund.objects.get(uuid=event.data["refund"]), event.invoice
    if refund.status != "succeeded":
        return None                         # it failed after all
    number = invoice.number or invoice.imported_number()
    # The money of an invoice that is void can go back too, but nobody can open that one.
    return objict(
        template="refund", bills=[(invoice, {})] if invoice.state == "issued" else [],
        subject=f"Refund for invoice {number} from {business}",
        context={"amount": refund.amount, "number": number})


def _failed(event, account, business):
    """A charge that did not go through."""
    invoice, data = event.invoice, event.data
    if event.kind == "autopay.failed" and data["failure_code"] != "no_method":
        return None                         # the payment's own event said it
    attempt = PaymentAttempt.objects.filter(uuid=data.get("attempt", "")).select_related(
        "payment_method").first()
    if attempt and attempt.source == STAFF:
        return None                         # staff tried it, not the customer
    if not invoice.balance_amount or invoice.payment_on_its_way():
        return None
    used = attempt if attempt and attempt.paid_with else attempt and attempt.payment_method
    method, is_card = methods.name_of(used), methods.kind_of(used) != "bank"
    by_itself = bool(attempt and attempt.source == AUTOPAY)
    return objict(
        template="payment_failed", bills=[(invoice, {})],
        subject=f"We couldn't charge {method}" if method else f"We couldn't charge your {business} bill",
        context={"reason": _why(event, is_card), "is_card": is_card, "by_itself": by_itself,
                 "needs_customer": event.kind == "payment.action_required",
                 "has_method": attempt is not None, "amount": data["amount"],
                 "balance_amount": invoice.balance_amount, "method": method,
                 "try_on": autopay.will_charge(invoice) if by_itself else None})


def _why(event, is_card):
    if event.kind == "payment.action_required":
        return "Your bank asks you to confirm it."
    code = event.data["failure_code"]
    if code == "declined":
        return f"The bank declined the {'card' if is_card else 'payment'}."
    return "" if code not in FAILURES or code == "other" else f"{FAILURES[code]}."


def _taken_back(event, account, business):
    """A bank took back a payment. By staff it is often to correct a mistake, so that has no
    email of its own. In a dispute the customer asked for it."""
    if "attempt" not in event.data or event.data.get("dispute_kind") == "dispute":
        return None
    # The bill it was for, or one that its money paid later, as credit.
    covered = event.payment.allocations.filter(invoice__balance_amount__gt=0).order_by("pk").first()
    if covered is None or covered.invoice.payment_on_its_way():
        return None
    return _remind(account, business, [covered.invoice], account.issuer.local_day(),
                   {covered.invoice_id: event.payment}, is_by_bank=True)


# ---- reminders ----

def _reminder(event, account, business):
    rows = schedule.bills_of(event)
    if not rows:
        return None
    return _remind(account, business, rows, datetime.date.fromisoformat(event.data["day"]),
                   _returns(event, rows), set(event.data["last"]))


def _returns(event, invoices):
    """{invoice: the payment that was taken back} for each that had no email about it: one
    that staff took back, or a dispute that was lost."""
    earlier = BillingEvent.objects.filter(account=event.account_id, kind=event.kind, pk__lt=event.pk)
    found = {}
    for row in invoices:
        last = earlier.filter(data__invoices__contains=row.pk).order_by("-pk").first()
        back = BillingEvent.objects.filter(
            account=event.account_id, kind="payment.returned", payment__allocations__invoice=row,
            payment__returned_amount__gt=0, pk__gt=last.pk if last else 0).exclude(
            data__has_key="attempt", data__dispute_kind="return").order_by("-pk").first()
        if back:
            found[row.pk] = back.payment
    return found


def _late(invoice, day):
    days = (day - invoice.due_on).days
    if days < 0:
        return f"Due {_date(invoice.due_on)}"
    return f"{_count(days, 'day')} late" if days else "Due today"


def _arrived(invoices):
    """{invoice: what is there of a bank transfer that is not complete}."""
    return dict(PaymentAttempt.objects.filter(
        invoice__in=invoices, status="action_required", received_amount__gt=0).values_list(
        "invoice", "received_amount"))


def _remind(account, business, invoices, day, returned, last=frozenset(), is_by_bank=False):
    """One email for all of them. `last` are those with no other reminder after this one."""
    one = invoices[0] if len(invoices) == 1 else None
    is_late = any(row.due_on < day for row in invoices)
    bills, arrived = [], _arrived(invoices)
    left = {row.pk: row.balance_amount - arrived.get(row.pk, 0) for row in invoices}
    for row in invoices:
        note = _late(row, day)
        if one:
            note = f"Was due {_date(row.due_on)}" if row.pk in returned and row.due_on < day \
                else f"Due {_date(row.due_on)}" if row.due_on >= day else note
        else:
            note = ", ".join(filter(None, (
                note, "payment taken back" if row.pk in returned else "",
                f"{money.short(arrived[row.pk], account.currency)} received" if row.pk in arrived else "",
                "last reminder" if row.pk in last else "")))
        bills.append((row, {"amount": left[row.pk], "note": note + (
            ", waits for your OK" if row.is_held() else "")}))
    values = {"total_amount": sum(left.values()), "due_on": one and one.due_on,
              "is_late": is_late, "is_today": bool(one) and one.due_on == day,
              "credit_amount": account.credit_amount, "method": "", "is_by_bank": is_by_bank,
              "received_amount": arrived.get(one.pk, 0) if one else 0,
              "can_pay": bool(one) and not arrived and one.payable_online(own_page=True),
              "payment_instructions": one.payment_instructions if one and not arrived else ""}
    if one is None:
        about, subject = "several", f"You have {len(invoices)} {business} bills to pay"
    elif one.pk in returned:
        about, values["method"] = "returned", methods.name_of(returned[one.pk])
        subject = f"Your bank returned a payment to {business}" if is_by_bank \
            else f"Your {business} bill is open again"
    elif one.pk in arrived:
        about, subject = "short", f"A part of your payment to {business} is missing"
    elif one.pk in last and is_late:
        about, subject = "last", f"Last reminder: your {business} bill is overdue"
    elif is_late:
        about, subject = "late", f"Your {business} bill is overdue"
    else:
        days = (one.due_on - day).days
        about, subject = "soon", f"Your {business} bill is due " + (
            "today" if not days else "tomorrow" if days == 1 else f"in {days} days")
    return objict(template="reminder", bills=bills, subject=subject, context={"about": about, **values})


# ---- plans ----

def _renewal(event, account, business):
    if not renewals.is_right(event):
        return None
    data, issuer, day = event.data, account.issuer, datetime.date.fromisoformat(event.data["day"])
    net, tax, before = sum(data["amounts"].values()), data["tax_amount"], data["before"]
    total = net if tax is None else data["total_amount"]
    in_time = issuer.local_day() <= renewals.last_day(issuer, day)
    # A bill that staff issue comes on a day that nobody knows yet.
    billed_on = day + DAY * (issuer.auto_issue_days or 0)
    charge_on = autopay.day_for(account, billed_on)
    ends = {row["period_end"] if row["is_part"] else None for row in data["lines"]}
    until = ends.pop() if len(ends) == 1 else None
    old = None
    if before and tax is None:
        old = sum(before["amounts"].values())
    elif before and before["tax_amount"] is not None:
        old = before["total_amount"]
    return objict(
        template="renewal", bills=[],
        subject=f"New price for your yearly {business} plan" if before
        else f"Your yearly {business} plan {'starts' if data['is_first'] else 'renews'} on {_date(day)}",
        context={"renews_on": day, "is_first": data["is_first"],
                 "until": until and datetime.date.fromisoformat(until) - DAY, "amount": total,
                 "plus_tax": tax is None, "is_new_price": bool(before), "before_amount": old,
                 "method": methods.name_of(autopay.method_for(account, total, charge_on))
                 if in_time and charge_on else "",
                 "billed_on": None if issuer.auto_issue_days is None else billed_on,
                 "charge_on": None if issuer.auto_issue_days is None else charge_on,
                 "customer_url": issuer.customer_url if issuer.customer_can_cancel else "",
                 "rows": _lines(data["lines"], account.currency, tax, None if tax is None else total,
                               before and before["lines"])})


def _change(event, account, business):
    """A change that waits for its day. What starts at once is on a bill."""
    change = SubscriptionChange.objects.filter(pk=event.data["change"]).first()
    items = [item for item in change.items.select_related("plan", "old_plan", "subscription")
             if item.state == "waiting"] if change else []
    if not items:
        return None
    groups = changes.groups(items)
    days = sorted({datetime.date.fromisoformat(row["starts_on"]) for row in groups})
    is_end = all(row["ends"] for row in groups)
    before, after = plan_changes.totals(account, items)
    today = account.issuer.local_day()
    less = "Before discounts" if (
        discounts.in_force(account, today) or discounts.percentages(account, today)) else ""
    totals = []
    for interval in ("month", "year"):
        if before[interval] or after[interval]:
            tax = "Plus tax" if account.issuer.tax_provider and after[interval] else ""
            totals.append(_row(f"Each {interval} now", money.short(before[interval], account.currency), less))
            totals.append(_row(f"From {_date(days[-1])}", money.short(after[interval], account.currency),
                               ", ".join(filter(None, (less, tax))).capitalize(), True))
    said = [_moves(row, account.currency) for row in groups[:MAX_ROWS]]
    if len(groups) > MAX_ROWS:
        said.append(f"And {_count(len(groups) - MAX_ROWS, 'more change', 'more changes')}.")
    return objict(
        template="plan_change", bills=[],
        subject=f"Your {business} service ends on {_date(days[0] - DAY)}" if is_end
        else f"Your {business} plan changes on {_date(days[0])}",
        context={"changes": said, "is_end": is_end, "is_all": len(items) == change.items.count(),
                 "ends_on": days[0] - DAY, "is_one": len(items) == 1, "can_undo": change.by_customer,
                 "customer_url": account.issuer.customer_url, "rows": totals})


def _moves(row, currency):
    """One sentence for all subscriptions with the same change."""
    count, old, new = _count(row["count"], "subscription"), row["from"], row["to"]
    day = datetime.date.fromisoformat(row["starts_on"])
    if row["ends"]:
        return f"Service for {count} ends on {_date(day - DAY)}."
    names = [_name(each["name"], each["interval"]) for each in (old, new)]
    if old["quantity"] != new["quantity"]:
        names = [f"{each['quantity']} × {name}" for each, name in zip((old, new), names)]
    if names[0] == names[1]:
        return (f"The price of {count} to {names[0]} changes from {money.short(old['unit_amount'], currency)} "
                f"to {money.short(new['unit_amount'], currency)} on {_date(day)}.")
    return f"{count} {'moves' if row['count'] == 1 else 'move'} from {names[0]} to {names[1]} on {_date(day)}."


WRITERS = {
    "invoice.issued": _invoice, "invoice.send_requested": _invoice, "payment.cleared": _receipt,
    "refund.succeeded": _refund, "payment.failed": _failed, "payment.action_required": _failed,
    "autopay.failed": _failed, "payment.returned": _taken_back, "account.reminder_due": _reminder,
    "subscription.renewal_notice": _renewal, "subscription.change_scheduled": _change}
