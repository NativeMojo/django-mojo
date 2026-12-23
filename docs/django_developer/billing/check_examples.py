"""Recompute every worked billing example and check that pricing.md shows it.

Standalone: standard library only, no Django, no network.
  python3 docs/django_developer/billing/check_examples.py          check
  python3 docs/django_developer/billing/check_examples.py --write  refresh pricing.md

The expected figures in examples.json are written by hand. This script never
writes them, so a wrong rule and a wrong figure cannot agree by accident.
"""
import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
START, END = "<!-- examples:start -->", "<!-- examples:end -->"
DEFAULT_COVERS = ("item", "subscription")


def ratio(amount, part, whole):
    """amount * part / whole, halves rounded up. All values are non-negative."""
    return (amount * part * 2 + whole) // (whole * 2)


def split(amount, weights):
    """Share amount by weight. Odd cents go to the largest remainder, then the earliest."""
    total = sum(weights)
    if not amount or not total:
        return [0] * len(weights)
    shares = [amount * w // total for w in weights]
    order = sorted(range(len(weights)), key=lambda i: (-(amount * weights[i] % total), i))
    for i in order[:amount - sum(shares)]:
        shares[i] += 1
    return shares


def covered(line, d):
    """A discount for one subscription goes by the first day of the period."""
    if "subscription" in d:
        return line.get("subscription") == d["subscription"] and (
            d.get("starts_on", "") <= line["start"] <= d.get("ends_on", "9999"))
    return line["kind"] in d.get("covers", DEFAULT_COVERS)


def discount_lines(amounts, lines, discounts):
    """Percent discounts together, then each fixed discount in turn."""
    taken = [0] * len(amounts)
    covers = [[covered(line, d) for line in lines] for d in discounts]
    for i, amount in enumerate(amounts):
        bps = sum(d["bps"] for d, c in zip(discounts, covers) if "bps" in d and c[i])
        taken[i] = ratio(amount, min(bps, 10000), 10000)
    for d, c in zip(discounts, covers):
        if "fixed" in d:
            left = [a - t if on else 0 for a, t, on in zip(amounts, taken, c)]
            for i, share in enumerate(split(min(d["fixed"], sum(left)), left)):
                taken[i] += share
    return taken


def line_amount(line):
    if "amount" in line:
        return line["amount"]
    return ratio(line["unit_amount"], int(Decimal(line["quantity"]) * 10000), 10000)


def invoice(lines, discounts, credit=None):
    for d in discounts:
        assert "shipping" not in d.get("covers", ()) or d["covers"] == ["shipping"], "mixed shipping discount"
    amounts = [line_amount(line) for line in lines]
    for_shipping = [d.get("covers") == ["shipping"] for d in discounts]
    taken = discount_lines(amounts, lines, [d for d, s in zip(discounts, for_shipping) if not s])
    goods = sum(a - t for a, t, x in zip(amounts, taken, lines) if x["kind"] == "item")
    charged = [0 if "free_over" in x and goods >= x["free_over"] else a for a, x in zip(amounts, lines)]
    shipping = discount_lines(charged, lines, [d for d, s in zip(discounts, for_shipping) if s])
    taken = [t + s for t, s in zip(taken, shipping)]
    nets = [c - t for c, t in zip(charged, taken)]
    # Stands in for the tax provider. Real tax figures come from the provider.
    taxes = [ratio(n, x["tax_bps"], 10000) for n, x in zip(nets, lines)]
    total = sum(nets) + sum(taxes)
    out = {"discounts": taken, "nets": nets, "taxes": taxes, "total": total}
    if credit is not None:
        out["credit_used"] = min(credit, total)
    out["due"] = total - out.get("credit_used", 0)
    return out


def days(start, end):
    return (date.fromisoformat(end) - date.fromisoformat(start)).days


def proration(amount, start, period_start, period_end):
    used, length = days(start, period_end), days(period_start, period_end)
    return {"days": used, "length": length, "amount": ratio(amount, used, length)}


def change(old, new, bps, on, period_start, period_end):
    value = proration(new - old, on, period_start, period_end)["amount"]
    off = ratio(value, bps, 10000)
    return {"list": value, "discount": off, "net": value - off}


def scheduled(old, new, on, period_start, period_end):
    return {"now": 0, "effective": period_end, "next": new}


def credit(net, tax, credited_net, credited_tax, ask):
    amount = max(0, min(ask, net - credited_net))
    tax_part = 0
    if amount:
        tax_part = ratio(tax, credited_net + amount, net) - credited_tax
        tax_part = max(0, min(tax_part, tax - credited_tax))
    return {"net": amount, "tax": tax_part, "total": amount + tax_part}


def forced(unused, new, bps, on, period_start, period_end, earlier=()):
    """unused: lines covering the days left, newest first. earlier: forced credits for those days."""
    def rest(net, start):
        return ratio(net, days(on, period_end), days(start, period_end))

    owed = sum(rest(x["net"], x["start"]) for x in unused) - sum(rest(x["net"], x["start"]) for x in earlier)
    ask = max(0, owed - rest(new - ratio(new, bps, 10000), period_start))
    credits = []
    for x in unused:
        row = credit(x["net"], x["tax"], x.get("credited_net", 0), x.get("credited_tax", 0), ask)
        ask -= row["net"]
        credits.append(row)
    return {"credits": credits, "total": sum(c["total"] for c in credits)}


def release(net, period_start, period_end):
    start, end = date.fromisoformat(period_start), date.fromisoformat(period_end)
    rows, cursor = [], start
    while cursor < end:
        cursor = min(date(cursor.year + cursor.month // 12, cursor.month % 12 + 1, 1), end)
        rows.append(ratio(net, (cursor - start).days, (end - start).days) - sum(rows))
    return {"months": len(rows), "first": rows[:3], "last": rows[-1], "sum": sum(rows)}


RULES = {f.__name__: f for f in (invoice, proration, change, scheduled, forced, credit, release)}


def show(value):
    if isinstance(value, dict):
        return ", ".join(f"{k} {show(v)}" for k, v in value.items())
    if isinstance(value, list):
        return "[" + "; ".join(show(v) for v in value) + "]"
    return str(value)


def table(rows):
    text = ["| # | Case | Input | Result | Why |", "|---|---|---|---|---|"]
    for r in rows:
        text.append(f"| {r['id']} | {r['title']} | {show(r['in'])} | **{show(r['out'])}** | {r['note']} |")
    return "\n".join(text)


def main():
    rows = json.loads((HERE / "examples.json").read_text())
    bad = 0
    for r in rows:
        got = RULES[r["kind"]](**r["in"])
        if got != r["out"]:
            bad += 1
            print(f"FAIL {r['id']} {r['title']}\n  expected {r['out']}\n  got      {got}")
    page = HERE / "pricing.md"
    text = page.read_text()
    head, rest = text.split(START)
    tail = rest.split(END)[1]
    fresh = f"{head}{START}\n{table(rows)}\n{END}{tail}"
    if "--write" in sys.argv:
        page.write_text(fresh)
    elif fresh != text:
        bad += 1
        print("FAIL pricing.md does not match examples.json; run with --write")
    print(f"{len(rows)} examples, {bad} failures")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
