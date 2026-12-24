"""The lines of a bill as people read them: the same thing many times is one row, and
`listed` has each one of them.

One line for each subscription stays stored. The rows are worked out when a bill is read, so
they always add up to it.
"""
import datetime
import re
from collections import Counter
from decimal import Decimal

from django.utils.dateformat import format as as_text

from mojo.serializers.formats.csv import CsvFormatter
from mojo.apps.billing.services import money, pricing, taxes

DAY = datetime.timedelta(days=1)
SUMS = ("list_amount", "discount_amount", "waived_amount", "net_amount", "tax_amount")
PART = re.compile(r" \(\d+ of \d+ days\)$")
DIGITS = re.compile(r"(\d+)")
PRICES = {"unit_amount": "Price", "list_amount": "Amount", "discount_amount": "Discount",
          "net_amount": "Before tax", "tax_amount": "Tax"}
COLUMNS = [("name", "Name"), ("title", "Plan"), ("facts", "Details"), ("quantity", "Quantity"),
           ("first_day", "First day"), ("last_day", "Last day"), *PRICES.items(), ("currency", "Currency")]


def of(invoice):
    return invoice.lines.select_related("plan", "change_item", "subscription__plan").order_by("position")


# ---- the rows of a bill ----

def groups(lines):
    """A row for all lines with the same name, price, days and tax. Anything that is not for a
    subscription is a row of its own."""
    return [_shown(row, number) for number, row in enumerate(_collect(lines), 1)]


def _collect(lines):
    found = {}
    for line in lines:
        plan = taxes.plan_of(line)
        tax = (line.tax_name, line.tax_percent) if taxes.is_taxed(line) else ("", "")
        key = (_title(line), line.unit_amount, line.period_start, line.period_end, tax,
               line.zero_tax_reason, line.change_item_id is None) if _is_plan(line) else (line.position,)
        row = found.setdefault(key, {
            "kind": line.kind, "title": _title(line), "quantity": Decimal(0), "unit_amount": line.unit_amount,
            "interval": plan.interval if line.subscription_id else "",
            "period_start": line.period_start and line.period_start.isoformat(),
            "period_end": line.period_end and line.period_end.isoformat(),
            "tax_name": tax[0], "tax_percent": str(tax[1]), "zero_tax_reason": line.shown_reason(),
            **{name: 0 for name in SUMS}, "is_part": False, "lines": []})
        row["quantity"] += line.quantity
        row["is_part"] |= _is_part(line)
        row["lines"].append(line)
        for name in SUMS:
            row[name] += getattr(line, name)
    for row in found.values():
        row["count"] = len({_subscription(line) for line in row["lines"]})
    return list(found.values())


def _shown(row, number):
    lines = row.pop("lines")
    each, name, detail = {_each(line) for line in lines}, row["title"], {}
    if len(lines) == 1:
        name, detail = lines[0].description, lines[0].detail
    elif row["is_part"] and row["interval"]:
        name = f"{name}, part {row['interval']}"
    return {**row, "row": number, "quantity": f"{row['quantity'].normalize():f}", "description": name,
            "detail": detail, "each_amount": each.pop() if len(each) == 1 else None}


def _is_plan(line):
    return line.subscription_id is not None or line.change_item_id is not None


def _title(line):
    plan = taxes.plan_of(line)
    return line.title or (plan.name if plan else line.description)


def _is_part(line):
    """Whether it is less than a whole period."""
    return bool(line.period_start) and line.list_amount != pricing.line_amount(
        line.quantity, line.unit_amount)


def _each(line):
    """What one costs in this period, or None when that is no whole amount."""
    amount = line.list_amount / Decimal(line.quantity) if line.quantity else 0
    return int(amount) if amount == int(amount) else None


# ---- each of them ----

def about(lines):
    """What a page needs to offer the list, or None for a bill that shows each one already.
    A subscription with a part month and the next one has two `lines`."""
    rows = _collect(lines)
    if all(row["count"] == 1 for row in rows):
        return None
    lines = [line for row in rows for line in row["lines"] if _is_plan(line)]
    return {"count": len({_subscription(line) for line in lines}), "lines": len(lines),
            "period": days(min(line.period_start for line in lines), max(line.period_end for line in lines)),
            "titles": sorted({_title(line) for line in lines})}


def _subscription(line):
    return line.subscription_id or (line.change_item.subscription_id if line.change_item_id else None)


def days(start, end):
    """`end` is the first day after it."""
    return f"{as_text(start, 'j F Y')} to {as_text(end - DAY, 'j F Y')}"


def listed(invoice, row=None, title=None, search=None, for_staff=False):
    """An entry for each subscription on a bill, by name: all, or those of one `row`, with one
    `title`, or with `search` in what is shown."""
    found, groups = [], _collect(of(invoice))
    whole = Counter(_subscription(line) for group in groups for line in group["lines"] if not _is_part(line))
    for number, group in enumerate(groups, 1):
        if row in (None, number) and title in (None, group["title"]):
            found += [_entry(line, number, invoice.currency, _is_part(line) or whole[_subscription(line)] > 1,
                             for_staff) for line in group["lines"] if _is_plan(line)]
    if search:
        found = [each for each in found if search.lower() in f"{each['name']}, {each['note']}".lower()]
    return sorted(found, key=lambda each: (_natural(each["name"]), each["period_start"]))


def _natural(text):
    """So that 2 comes before 10."""
    return [(int(part), "") if part.isdecimal() else (0, part.lower()) for part in DIGITS.split(text)]


def _entry(line, number, currency, with_days, for_staff):
    """`name` is what the subscription was called when it was billed, and `note` the rest
    that tells it from others."""
    title, facts = _title(line), facts_of(line.detail)
    name = PART.sub("", line.description).removeprefix(title).removeprefix(": ") or title
    note = (title if name != title else "", facts,
            days(line.period_start, line.period_end) if with_days else "")
    return {"row": number, "name": name, "title": title, "facts": facts, "note": ", ".join(filter(None, note)),
            "detail": line.detail, "quantity": f"{line.quantity.normalize():f}", "unit_amount": line.unit_amount,
            **{name: getattr(line, name) for name in SUMS},
            "period_start": line.period_start.isoformat(), "period_end": line.period_end.isoformat(),
            "currency": currency, "amount_text": money.short(line.net_amount, currency),
            **({"line": line.pk, "subscription": _subscription(line)} if for_staff else {})}


def facts_of(detail):
    """The project's own facts in words: `{"serial_number": "9001"}` is "serial number 9001"."""
    return ", ".join(f"{name.replace('_', ' ')} {value}" for name, value in detail.items()
                     if isinstance(value, (str, int)) and not isinstance(value, bool) and value != "")


def as_csv(invoice, rows):
    """Entries of `listed` as a file to download."""
    response = CsvFormatter().serialize_data([{
        **row, **{name: money.cell(row[name]) for name in ("name", "title", "facts")},
        **{name: money.plain(row[name], row["currency"]) for name in PRICES},
        "first_day": row["period_start"],
        "last_day": (datetime.date.fromisoformat(row["period_end"]) - DAY).isoformat()}
        for row in rows], fields=COLUMNS, filename=f"{invoice.number or invoice.pk}.csv")
    response.content = "\ufeff".encode() + response.content    # or Excel shows names with accents wrong
    return response
