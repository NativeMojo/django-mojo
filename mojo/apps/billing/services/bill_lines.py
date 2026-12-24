"""The lines of a bill as people read them: the same thing many times is one row.

One line for each subscription stays stored. The rows are worked out when a bill is read, so
they always add up to it.
"""
from decimal import Decimal

from mojo.apps.billing.services import pricing, taxes

SUMS = ("list_amount", "discount_amount", "net_amount", "tax_amount")


def groups(lines):
    """A row for all lines with the same name, price, days and tax. Anything that is not for a
    subscription is a row of its own."""
    found = {}
    for line in lines:
        is_period = line.subscription_id is not None
        title = line.title or (line.plan.name if line.plan_id else line.description)
        is_taxed = taxes.is_taxed(line)
        tax = (line.tax_name, line.tax_percent) if is_taxed else ("", "")
        key = (is_period, title, line.unit_amount, line.period_start, line.period_end, *tax) \
            if is_period or line.change_item_id else (line.position,)
        row = found.setdefault(key, {
            "kind": line.kind, "title": title, "count": 0, "quantity": Decimal(0),
            "unit_amount": line.unit_amount, "interval": line.plan.interval if is_period else "",
            "period_start": line.period_start and line.period_start.isoformat(),
            "period_end": line.period_end and line.period_end.isoformat(),
            "tax_name": tax[0], "tax_percent": str(tax[1]), **{name: 0 for name in SUMS},
            "description": line.description, "each": set(), "is_part": False})
        row["count"] += 1
        row["quantity"] += line.quantity
        row["each"].add(_each(line))
        row["is_part"] |= bool(line.period_start) and line.list_amount != pricing.line_amount(
            line.quantity, line.unit_amount)
        for name in SUMS:
            row[name] += getattr(line, name)
    return [_shown(row, number) for number, row in enumerate(found.values(), 1)]


def _each(line):
    """What one costs in this period, or None when that is no whole amount."""
    amount = line.list_amount / Decimal(line.quantity) if line.quantity else 0
    return int(amount) if amount == int(amount) else None


def _shown(row, number):
    each = row.pop("each")
    return {**row, "group": number, "quantity": f"{row['quantity'].normalize():f}",
            "description": row["description"] if row["count"] == 1 else row["title"],
            "each_amount": each.pop() if len(each) == 1 else None}
