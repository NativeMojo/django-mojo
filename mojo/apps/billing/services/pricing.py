"""The one price calculator. Pure: no database, no clock, no settings.

Amounts are whole numbers in the currency's smallest unit. The rules and the
worked examples are in docs/django_developer/billing/pricing.md.
"""
from calendar import monthrange
from datetime import date
from decimal import Decimal

SHIPPING = "shipping"
DEFAULT_COVERS = ("item", "subscription")
ALL_BPS = 10000


def ratio(amount, part, whole):
    """amount * part / whole, halves rounded up. Every value is zero or more."""
    return (amount * part * 2 + whole) // (whole * 2)


def split(amount, weights):
    """Share `amount` by weight. Odd cents go to the largest remainder, then the
    earliest. The shares always add up to `amount`, unless nothing has weight."""
    total = sum(weights)
    if not amount or not total:
        return [0] * len(weights)
    shares = [amount * weight // total for weight in weights]
    order = sorted(range(len(weights)), key=lambda i: (-(amount * weights[i] % total), i))
    for i in order[:amount - sum(shares)]:
        shares[i] += 1
    return shares


def line_amount(quantity, unit_amount):
    """`quantity` is a Decimal or text with up to four decimal places."""
    return ratio(unit_amount, int(Decimal(quantity) * 10000), 10000)


def _covers(discount, line):
    """One for a subscription covers its lines, by the first day of their period. `skips`
    are subscriptions that it covers no more, each from a day on."""
    skipped = (discount.get("skips") or {}).get(str(line.get("subscription")))
    if skipped and skipped <= line["start"]:
        return False
    if discount.get("subscription") is None:
        return line["kind"] in (discount.get("covers") or DEFAULT_COVERS)
    start = line.get("start")
    return (line.get("subscription") == discount["subscription"]
            and (discount["starts_on"] or start) <= start <= (discount["ends_on"] or start))


def _discount(amounts, lines, discounts):
    """What each discount takes off each line: a list per discount, in order.

    Percent discounts work together on the full amount. Fixed ones follow, each
    on what is left.
    """
    taken = [[0] * len(amounts) for _ in discounts]
    percent = [i for i, row in enumerate(discounts) if row.get("percent_bps")]
    for line, amount in enumerate(amounts):
        bps = [discounts[i]["percent_bps"] if _covers(discounts[i], lines[line]) else 0
               for i in percent]
        combined = ratio(amount, min(sum(bps), ALL_BPS), ALL_BPS)
        for i, share in zip(percent, split(combined, bps)):
            taken[i][line] = share
    for i, row in enumerate(discounts):
        if row.get("fixed_amount"):
            left = [amount - sum(shares[line] for shares in taken) if _covers(row, lines[line]) else 0
                    for line, amount in enumerate(amounts)]
            taken[i] = split(min(row["fixed_amount"], sum(left)), left)
    return taken


def price(lines, discounts=(), free_over=None):
    """Price a whole invoice before tax.

    `lines` are dicts with `kind` and `amount`, and for a subscription with
    `subscription` and `start`. `discounts` are dicts with `percent_bps` or
    `fixed_amount`, and `covers`, or for one subscription `subscription`,
    `starts_on` and `ends_on`. `skips` is a day by subscription. Every day is
    ISO text. A discount that covers shipping covers nothing else. `free_over`
    is the item total, after discounts, from which shipping is free.

    Returns one dict per line: `waived`, `shares` (one amount per discount),
    `discount` and `net`.
    """
    kinds = [line["kind"] for line in lines]
    amounts = [line["amount"] for line in lines]
    for_shipping = [_covers(row, {"kind": SHIPPING}) for row in discounts]
    goods = [row if not ship else {} for row, ship in zip(discounts, for_shipping)]
    taken = _discount(amounts, lines, goods)
    items = sum(amount - sum(shares[i] for shares in taken)
                for i, amount in enumerate(amounts) if kinds[i] == "item")
    free = free_over is not None and items >= free_over
    waived = [amount if free and kind == SHIPPING else 0 for amount, kind in zip(amounts, kinds)]
    charged = [amount - gone for amount, gone in zip(amounts, waived)]
    shipping = _discount(charged, lines, [row if ship else {} for row, ship
                                          in zip(discounts, for_shipping)])
    priced = []
    for i, amount in enumerate(charged):
        shares = [a[i] + b[i] for a, b in zip(taken, shipping)]
        priced.append({"waived": waived[i], "shares": shares, "discount": sum(shares),
                       "net": amount - sum(shares)})
    return priced


def days(start, end):
    """Days from `start` up to but not including `end`."""
    return (end - start).days


def _add_months(day, months):
    """The last day of a shorter month when `day` has no such date there."""
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


def anchors(base, months, day):
    """The last billing date on or before `day`, and the next. They are `months`
    apart, counted from `base`, so the 31st comes back after a shorter month."""
    steps = ((day.year - base.year) * 12 + day.month - base.month) // months
    if _add_months(base, steps * months) > day:
        steps -= 1
    return _add_months(base, steps * months), _add_months(base, (steps + 1) * months)


def prorate(amount, start, period_start, period_end):
    """The part of a period's price from `start` to the end of the period."""
    return ratio(amount, days(start, period_end), days(period_start, period_end))


def difference(old, new, percent_bps, on, period_start, period_end, until=None):
    """An upgrade: (list, discount, net) for the price difference over the days left. They
    are the days up to `until`, when only a part of the period was billed."""
    amount = ratio(new - old, days(on, until or period_end), days(period_start, period_end))
    discount = ratio(amount, percent_bps, ALL_BPS)
    return amount, discount, amount - discount


def credit_share(net, tax, credited_net, credited_tax, ask):
    """(net, tax) to credit on one line: never more than is left on it."""
    amount = max(0, min(ask, net - credited_net))
    if not amount:
        return 0, 0
    back = ratio(tax, credited_net + amount, net) - credited_tax
    return amount, max(0, min(back, tax - credited_tax))


def early_downgrade(unused, new, percent_bps, on, period_start, period_end, earlier=(), until=None):
    """Credits for a downgrade that staff apply before the period ends, or before `until`
    when only that part of it was billed.

    `unused` are the lines that cover the days left, newest first: dicts with
    `net`, `tax`, `start` and what was `credited_net` and `credited_tax` so far.
    `lowered_net` is the part of it that no downgrade gave back, so it lowers what was paid.
    `earlier` are credits already given for those days: `net` and `start`.
    Returns a (net, tax) pair per line.
    """
    until = until or period_end

    def rest(row):
        return prorate(row["net"] - row.get("lowered_net", 0), on, row["start"], until)
    owed = sum(rest(row) for row in unused) - sum(rest(row) for row in earlier)
    ask = max(0, owed - ratio(new - ratio(new, percent_bps, ALL_BPS), days(on, until),
                              days(period_start, period_end)))
    credits = []
    for row in unused:
        found = credit_share(row["net"], row["tax"], row.get("credited_net", 0),
                             row.get("credited_tax", 0), ask)
        ask -= found[0]
        credits.append(found)
    return credits


def income_by_month(net, period_start, period_end):
    """Share a period's income over its months by days. The last takes the rest."""
    earned, cursor = [], period_start
    while cursor < period_end:
        cursor = min(date(cursor.year + cursor.month // 12, cursor.month % 12 + 1, 1), period_end)
        earned.append(ratio(net, days(period_start, cursor), days(period_start, period_end))
                      - sum(earned))
    return earned
