"""The calculator against every worked example, and against its own promises."""
from testit import helpers as th


def _examples():
    import json
    from pathlib import Path
    path = Path(__file__).resolve().parents[2] / "docs/django_developer/billing/examples.json"
    return json.loads(path.read_text())


def _invoice(lines, discounts, credit=None):
    from mojo.apps.billing.services import pricing
    rows = [{"kind": x["kind"], "amount": x["amount"] if "amount" in x else
             pricing.line_amount(str(x["quantity"]), x["unit_amount"]),
             "subscription": x.get("subscription"), "start": str(x.get("start"))} for x in lines]
    cuts = [{"percent_bps": d.get("bps"), "fixed_amount": d.get("fixed"), "covers": d.get("covers"),
             "subscription": d.get("subscription"), "starts_on": d.get("starts_on"),
             "ends_on": d.get("ends_on")} for d in discounts]
    free_over = next((x["free_over"] for x in lines if "free_over" in x), None)
    priced = pricing.price(rows, cuts, free_over)
    nets = [row["net"] for row in priced]
    taxes = [pricing.ratio(net, x["tax_bps"], 10000) for net, x in zip(nets, lines)]
    out = {"discounts": [row["discount"] for row in priced], "nets": nets, "taxes": taxes,
           "total": sum(nets) + sum(taxes)}
    if credit is not None:
        out["credit_used"] = min(credit, out["total"])
    return {**out, "due": out["total"] - out.get("credit_used", 0)}


def _proration(amount, start, period_start, period_end):
    from mojo.apps.billing.services import pricing
    return {"days": pricing.days(start, period_end), "length": pricing.days(period_start, period_end),
            "amount": pricing.prorate(amount, start, period_start, period_end)}


def _change(old, new, bps, on, period_start, period_end):
    from mojo.apps.billing.services import pricing
    return dict(zip(("list", "discount", "net"),
                    pricing.difference(old, new, bps, on, period_start, period_end)))


def _credit(net, tax, credited_net, credited_tax, ask):
    from mojo.apps.billing.services import pricing
    net, tax = pricing.credit_share(net, tax, credited_net, credited_tax, ask)
    return {"net": net, "tax": tax, "total": net + tax}


def _forced(unused, new, bps, on, period_start, period_end, earlier=()):
    from mojo.apps.billing.services import pricing
    rows = pricing.early_downgrade(unused, new, bps, on, period_start, period_end, earlier)
    return {"credits": [{"net": net, "tax": tax, "total": net + tax} for net, tax in rows],
            "total": sum(net + tax for net, tax in rows)}


def _release(net, period_start, period_end):
    from mojo.apps.billing.services import pricing
    rows = pricing.income_by_month(net, period_start, period_end)
    return {"months": len(rows), "first": rows[:3], "last": rows[-1], "sum": sum(rows)}


RULES = {"invoice": _invoice, "proration": _proration, "change": _change, "credit": _credit,
         "forced": _forced, "release": _release}
DATES = ("start", "on", "period_start", "period_end")


def _dated(value):
    from datetime import date
    if isinstance(value, list):
        return [_dated(row) for row in value]
    if isinstance(value, dict):
        return {key: date.fromisoformat(row) if key in DATES else _dated(row)
                for key, row in value.items()}
    return value


@th.django_unit_test("pricing: every worked example gives the documented result")
def test_examples(opts):
    rows = _examples()
    # Nothing is worked out when a change waits for the next period: no charge
    # now, the new price later. The plan change that does it is tested with it.
    waiting = [row["id"] for row in rows if row["kind"] == "scheduled"]
    assert waiting == [14, 18], f"only these examples have nothing to calculate: {waiting}"
    ran = 0
    for row in rows:
        if row["kind"] == "scheduled":
            continue
        got = RULES[row["kind"]](**_dated(row["in"]))
        assert got == row["out"], f"example {row['id']} ({row['title']}): expected {row['out']}, got {got}"
        ran += 1
    assert ran == 24, f"every other example must run: {ran}"


@th.django_unit_test("pricing: shares always add up and nothing goes below zero")
def test_promises(opts):
    import random
    from mojo.apps.billing.services import pricing
    dice = random.Random(14830)
    kinds = ("item", "subscription", "charge", "shipping")
    for turn in range(3000):
        lines = [{"kind": dice.choice(kinds), "amount": dice.choice((0, 1, 2, 3, 99, 101, 9999, 10 ** 12,
                                                                     dice.randrange(10 ** 6)))}
                 for _ in range(dice.randint(1, 6))]
        cuts = []
        for _ in range(dice.randint(0, 4)):
            size = {"percent_bps": dice.choice((1, 333, 5000, 9999, 10000))} if dice.random() < .5 \
                else {"fixed_amount": dice.choice((1, 7, 1000, 10 ** 12))}
            covers = dice.choice((None, ["item"], ["charge"], ["shipping"], ["item", "subscription", "charge"]))
            cuts.append({**size, "covers": covers})
        free_over = dice.choice((None, 0, 1, 10000))
        priced = pricing.price(lines, cuts, free_over)
        where = f"turn {turn}: {lines} {cuts} free_over={free_over} -> {priced}"
        assert len(priced) == len(lines), where
        for line, row in zip(lines, priced):
            assert line["amount"] == row["net"] + row["discount"] + row["waived"], f"a line must add up: {where}"
            assert min(row["net"], row["discount"], row["waived"], *row["shares"], 0) == 0, f"below zero: {where}"
            assert sum(row["shares"]) == row["discount"], f"shares must add up: {where}"
            for share, cut in zip(row["shares"], cuts):
                assert not share or line["kind"] in (cut["covers"] or pricing.DEFAULT_COVERS), \
                    f"a discount reached a line it does not cover: {where}"
        for i, cut in enumerate(cuts):
            if cut.get("fixed_amount"):
                assert sum(row["shares"][i] for row in priced) <= cut["fixed_amount"], f"too much off: {where}"
    for turn in range(3000):
        amount, weights = dice.randrange(10 ** 6), [dice.randrange(5000) for _ in range(dice.randint(1, 7))]
        shares = pricing.split(amount, weights)
        assert sum(shares) == (amount if sum(weights) else 0), f"split({amount}, {weights}) = {shares}"


@th.django_unit_test("pricing: repeated credits on a line never pass what was charged")
def test_credit_promises(opts):
    import random
    from mojo.apps.billing.services import pricing
    dice = random.Random(14831)
    for turn in range(3000):
        net = dice.choice((0, 1, 3, 9999, dice.randrange(1, 10 ** 6)))
        tax, done, back = dice.randrange(net // 5 + 1), 0, 0
        for _ in range(6):
            ask = dice.randrange(net + 2)
            part, tax_part = pricing.credit_share(net, tax, done, back, ask)
            assert 0 <= part <= min(ask, net - done) and 0 <= tax_part <= tax - back, \
                f"turn {turn}: credit of {ask} on {net}+{tax} after {done}+{back} gave {part}+{tax_part}"
            done, back = done + part, back + tax_part
        part, tax_part = pricing.credit_share(net, tax, done, back, net)
        assert (done + part, back + tax_part) == (net, tax), \
            f"turn {turn}: crediting everything must return all of {net}+{tax}: {done + part}+{back + tax_part}"


@th.django_unit_test("pricing: the shares of each discount are reported in the order given")
def test_shares(opts):
    from mojo.apps.billing.services import pricing
    lines = [{"kind": "item", "amount": 10000}, {"kind": "shipping", "amount": 1500}]
    cuts = [{"fixed_amount": 1000}, {"percent_bps": 1000}, {"percent_bps": 500},
            {"percent_bps": 5000, "covers": ["shipping"]}]
    goods, shipping = pricing.price(lines, cuts)
    # 15% of 10000 first, shared 2:1, then the fixed amount.
    assert goods["shares"] == [1000, 1000, 500, 0] and goods["net"] == 7500, f"goods: {goods}"
    assert shipping["shares"] == [0, 0, 0, 750] and shipping["net"] == 750, f"shipping: {shipping}"
    assert pricing.price([], cuts) == [], "an invoice may have no lines yet"


@th.django_unit_test("pricing: billing dates count from the first one")
def test_anchors(opts):
    from datetime import date
    from mojo.apps.billing.services import pricing
    day = date.fromisoformat
    for base, months, on, last, following in (
            ("2027-01-10", 1, "2027-01-10", "2027-01-10", "2027-02-10"),
            ("2027-01-10", 1, "2027-02-09", "2027-01-10", "2027-02-10"),
            ("2027-01-01", 1, "2027-12-31", "2027-12-01", "2028-01-01"),
            ("2027-01-31", 1, "2027-02-27", "2027-01-31", "2027-02-28"),
            ("2027-01-31", 1, "2027-02-28", "2027-02-28", "2027-03-31"),
            ("2027-01-31", 1, "2028-02-29", "2028-02-29", "2028-03-31"),
            ("2027-01-31", 12, "2028-01-30", "2027-01-31", "2028-01-31"),
            ("2027-01-31", 12, "2028-03-15", "2028-01-31", "2029-01-31"),
            ("2028-02-29", 12, "2029-02-28", "2029-02-28", "2030-02-28"),
            ("2028-02-29", 12, "2031-12-31", "2031-02-28", "2032-02-29")):
        got = pricing.anchors(day(base), months, day(on))
        assert got == (day(last), day(following)), f"every {months} from {base}, on {on}: {got}"


@th.django_unit_test("pricing: a discount for one subscription covers its periods and nothing else")
def test_linked(opts):
    from mojo.apps.billing.services import pricing
    lines = [{"kind": "subscription", "amount": 9900, "subscription": 1, "start": "2027-02-01"},
             {"kind": "subscription", "amount": 7026, "subscription": 2, "start": "2027-01-10"},
             {"kind": "subscription", "amount": 9900, "subscription": 2, "start": "2027-02-01"},
             {"kind": "item", "amount": 500}, {"kind": "shipping", "amount": 100}]

    def taken(starts_on, ends_on):
        cut = {"percent_bps": 5000, "covers": [], "subscription": 2, "starts_on": starts_on, "ends_on": ends_on}
        return [row["discount"] for row in pricing.price(lines, [cut])]
    for starts_on, ends_on, expected in (
            (None, "2027-01-31", [0, 3513, 0, 0, 0]), (None, None, [0, 3513, 4950, 0, 0]),
            ("2027-01-11", None, [0, 0, 4950, 0, 0]), ("2027-01-10", "2027-02-01", [0, 3513, 4950, 0, 0]),
            ("2027-02-02", None, [0, 0, 0, 0, 0])):
        got = taken(starts_on, ends_on)
        assert got == expected, f"from {starts_on} to {ends_on}: expected {expected}, got {got}"
