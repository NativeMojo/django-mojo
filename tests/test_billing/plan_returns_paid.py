"""Going back, in the same period, to a plan that the customer moved to earlier in it: it costs what they
were charged for it then, and not the price of today.

The amounts that are right are worked out here from days and prices, and never with the code under test."""
from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing import plan_offers as po
from tests.test_billing.plan_changes import _april, _bills, _calendar, _change, _preview, _world, day
from tests.test_billing.plan_returns import NOW, _both, _cost, _to


def _right(steps, end="2037-05-01", first=None):
    """What a period costs with these prices, each from its day on: `[(day, price)]`."""
    days = [day(since) for since, _ in steps] + [day(end)]
    whole = (day(end) - day(first or steps[0][0])).days
    return sum(price * (until - since).days for (_, price), since, until in zip(steps, days, days[1:])) / whole


def _is(found, right, by=2):
    return abs(found - right) <= by


def _first_price(account):
    """The price on the bill of the next period."""
    return _bills(account)[-1].lines.get(subscription__isnull=False).unit_amount


@th.django_unit_test("back to an upgrade that was charged: a mistake after it costs nothing, monthly")
def test_monthly(opts):
    from mojo.apps.billing.services import plans
    w = _world(opts, "pp-month")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
    for then in (13900, 16900, 11900, 8900):
        for since, undone in (("2037-04-05", "2037-04-11"), ("2037-04-08", "2037-04-11"), ("2037-04-11", "2037-04-11"),
                              ("2037-04-08", "2037-04-14")):
            why, middle = f"{then} from {since}, undone {undone}", _calendar(w, 12900, name="Middle")
            account, row = _april(w, basic)
            up = _change(account, "2037-04-05", _to(row, middle)).items.get()
            assert up.net_amount == 2600, f"26 of 30 days of 30.00: {up.net_amount}"
            plans.add_price(middle, "USD", then, since)
            wrong = _change(account, "2037-04-11", _to(row, pro)).items.get()
            shown, back = _both(account, undone, _to(row, middle), **NOW)
            assert shown["groups"][0]["to"]["unit_amount"] == 12900, f"{why}: {shown['groups']}"
            given = {"2037-04-11": 1333, "2037-04-14": 1133}[undone]         # the second table in pricing.md
            assert (wrong.net_amount, back.credit_amount) == (1333, given), f"{why}: {wrong.net_amount} {back.credit_amount}"
            w.run(account, "2037-05-01")
            right = _right([("2037-04-01", 9900), ("2037-04-05", 12900), ("2037-04-11", 14900), (undone, 12900)])
            assert _is(_cost(account, "2037-05-01"), right), f"{why}: {_cost(account, '2037-05-01')} and not {right}"
            assert _first_price(account) == then, f"{why}: the new price counts from the next bill: {_first_price(account)}"
            bt.assert_books(account)


@th.django_unit_test("back to an upgrade that was charged: a mistake after it costs nothing, yearly, billed or not")
def test_yearly(opts):
    from mojo.apps.billing.services import plans
    w = _world(opts, "pp-year")
    small, large = w.plan(149000, name="Small", interval="year"), w.plan(199000, name="Large", interval="year")
    for then in (190000, 150000):
        for undone, billed in (("2037-07-01", ""), ("2037-07-01", "2037-03-01"), ("2037-07-01", "2037-07-01"),
                               ("2037-09-01", "2037-07-01")):
            why = f"{then}, undone {undone}, billed until {billed or 'nothing'}"
            middle, account = w.plan(169000, name="Middle", interval="year"), w.account()
            row = w.subscribe(account, small, "2037-01-15")
            w.run(account, "2037-01-15")
            _change(account, "2037-03-01", _to(row, middle))
            if billed:
                w.run(account, "2037-03-01")
            plans.add_price(middle, "USD", then, "2037-05-01")
            wrong = _change(account, "2037-07-01", _to(row, large)).items.get()
            if billed == "2037-07-01":
                w.run(account, "2037-07-01")
            _, back = _both(account, undone, _to(row, middle), **NOW)
            if undone == "2037-07-01":
                assert back.credit_amount == wrong.net_amount, f"{why}: {back.credit_amount} of {wrong.net_amount}"
            w.run(account, undone, "2038-01-15")
            right = _right([("2037-01-15", 149000), ("2037-03-01", 169000), ("2037-07-01", 199000), (undone, 169000)],
                           "2038-01-15")
            assert _is(_cost(account, "2038-01-15"), right), f"{why}: {_cost(account, '2038-01-15')} and not {right}"
            assert _first_price(account) == then, f"{why}: {_first_price(account)}"
            bt.assert_books(account)


@th.django_unit_test("back to an upgrade that was charged: several in one period, back to each of them, and again")
def test_several(opts):
    from mojo.apps.billing.services import plans
    w = _world(opts, "pp-many")
    most = _calendar(w, 29900, name="Most")
    for more in (1000, -1000):
        for steps in (("Top",), ("Middle",), ("Basic",), ("Top", "Middle"), ("Top", "Most", "Top"), ("Middle", "Most", "Middle"),
                      ("Top", "Middle", "Basic")):
            why, found = f"{more}, back to {', '.join(steps)}", {"Most": most}
            prices = {"Basic": 9900, "Middle": 12900, "Top": 19900, "Most": 29900}
            for name in ("Basic", "Middle", "Top"):
                found[name] = _calendar(w, prices[name], name=name)
            account, row = _april(w, found["Basic"])
            _change(account, "2037-04-03", _to(row, found["Middle"]))
            _change(account, "2037-04-06", _to(row, found["Top"]))
            for name in ("Basic", "Middle", "Top"):
                plans.add_price(found[name], "USD", prices[name] + more, "2037-04-08")
            _change(account, "2037-04-11", _to(row, most))
            for name in steps:
                shown, _ = _both(account, "2037-04-11", _to(row, found[name]), **NOW)
                assert shown["groups"][0]["to"]["unit_amount"] == prices[name], f"{why}: {shown['groups']}"
            w.run(account, "2037-05-01")
            right = _right([("2037-04-01", 9900), ("2037-04-03", 12900), ("2037-04-06", 19900), ("2037-04-11", prices[steps[-1]])])
            assert _is(_cost(account, "2037-05-01"), right, 4), f"{why}: {_cost(account, '2037-05-01')} and not {right}"
            assert _first_price(account) == prices[steps[-1]] + more, f"{why}: {_first_price(account)}"
            bt.assert_books(account)


@th.django_unit_test("back to an upgrade that was charged: an agreed price counts until the next bill, and no longer")
def test_agreed(opts):
    from mojo.apps.billing.services import plans
    w = _world(opts, "pp-agreed")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")

    def april(*steps, first=11000):
        """The price it had after the last step, what April costs more than up to then, and the price of May."""
        middle = _calendar(w, 12900, name="Middle")
        account, row = _april(w, basic)
        _change(account, "2037-04-05", _to(row, middle, custom_unit_amount=first))
        plans.add_price(middle, "USD", 13900, "2037-04-08")
        before = 9900 * 4 + (first or 12900) * 6
        for step in steps:
            plan = {"pro": pro, "middle": middle}.get(step.get("plan"))
            shown, _ = _both(account, "2037-04-11", _to(row, plan, **{k: v for k, v in step.items() if k != "plan"}),
                             when="now", reason="x")
        w.run(account, "2037-05-01")
        bt.assert_books(account)
        rest = (_cost(account, "2037-05-01") * 30 - before) / 20
        return shown["groups"][0]["to"]["unit_amount"], rest, _first_price(account)

    for why, steps, right in (
            ("over with the change of plan", ({"plan": "pro"}, {"plan": "middle"}), (11000, 11000, 13900)),
            ("agreed on again", ({"plan": "pro"}, {"plan": "middle", "custom_unit_amount": 11000}), (11000, 11000, 11000)),
            ("another one", ({"plan": "pro"}, {"plan": "middle", "custom_unit_amount": 11500}), (11500, 11500, 11500)),
            ("changed before the mistake", ({"custom_unit_amount": 10500}, {"plan": "pro"}, {"plan": "middle"}), (10500, 10500, 13900)),
            ("ended on purpose", ({"custom_unit_amount": None},), (13900, 13900, 13900)),
            ("ended before the mistake", ({"custom_unit_amount": None}, {"plan": "pro"}, {"plan": "middle"}), (13900, 13900, 13900))):
        found = april(*steps)
        assert found[::2] == right[::2] and _is(found[1], right[1], 6), f"{why}: {found} and not {right}"
    found = april({"custom_unit_amount": 14500}, {"custom_unit_amount": None}, first=None)
    assert found[::2] == (12900, 13900) and _is(found[1], 12900, 6), f"one that was agreed by mistake: {found}"


@th.django_unit_test("back to a plan: one whose difference was given back is not paid for, so it costs what it does today")
def test_taken_back(opts):
    from mojo.apps.billing.services import plans
    w = _world(opts, "pp-back")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
    for then in (13900, 11900):
        middle = _calendar(w, 12900, name="Middle")
        account, row = _april(w, basic)
        _change(account, "2037-04-05", _to(row, middle))
        _both(account, "2037-04-05", _to(row, basic), **NOW)
        plans.add_price(middle, "USD", then, "2037-04-08")
        shown, _ = _both(account, "2037-04-11", _to(row, middle))
        assert shown["groups"][0]["to"]["unit_amount"] == then, f"{then}: a new upgrade has the price of its day: {shown['groups']}"
        plans.add_price(middle, "USD", 14400, "2037-04-12")
        _change(account, "2037-04-16", _to(row, pro))
        shown, _ = _both(account, "2037-04-16", _to(row, middle), **NOW)
        assert shown["groups"][0]["to"]["unit_amount"] == then, f"{then}: and that one is charged now: {shown['groups']}"
        w.run(account, "2037-05-01")
        right = _right([("2037-04-01", 9900), ("2037-04-11", then)])
        assert _is(_cost(account, "2037-05-01"), right, 4), f"{then}: {_cost(account, '2037-05-01')} and not {right}"
        assert _first_price(account) == 14400, f"{then}: {_first_price(account)}"
        bt.assert_books(account)


@th.django_unit_test("back to a plan: a lower one that staff gave early counts like an upgrade, and up again is a new upgrade")
def test_lower(opts):
    from mojo.apps.billing.services import plans
    w = _world(opts, "pp-low")
    small = _calendar(w, 4900, name="Small")
    for then in (13900, 11900):
        pro, basic, middle = _calendar(w, 14900, name="Pro"), _calendar(w, name="Basic"), _calendar(w, 12900, name="Middle")
        account, row = _april(w, pro)
        _both(account, "2037-04-05", _to(row, middle), **NOW)
        plans.add_price(middle, "USD", then, "2037-04-08")
        _change(account, "2037-04-11", _to(row, pro, quantity=2))
        _both(account, "2037-04-11", _to(row, middle, quantity=1), **NOW)
        w.run(account, "2037-05-01")
        right = _right([("2037-04-01", 14900), ("2037-04-05", 12900)])
        assert _is(_cost(account, "2037-05-01"), right, 4), f"{then}, lowered on purpose: {_cost(account, '2037-05-01')} {right}"
        bt.assert_books(account)

        for lower in (small, basic):
            middle = _calendar(w, 12900, name="Middle")
            account, row = _april(w, basic)
            _change(account, "2037-04-05", _to(row, middle))
            plans.add_price(middle, "USD", then, "2037-04-08")
            _both(account, "2037-04-11", _to(row, lower), **NOW)
            for agreed, unit in (({}, then), ({"custom_unit_amount": 12900}, 12900)):
                shown = _preview(account, "2037-04-11", _to(row, middle, **agreed))
                assert shown["groups"][0]["to"]["unit_amount"] == unit, f"{then}, {lower.name}, {agreed}: {shown['groups']}"
            _both(account, "2037-04-11", _to(row, middle, custom_unit_amount=12900))      # by mistake: nothing changes
            if lower == basic:
                _change(account, "2037-04-16", _to(row, pro))
                _both(account, "2037-04-16", _to(row, middle), **NOW)
            else:           # it stays agreed until it ends, here with the next bill
                _both(account, "2037-04-11", _to(row, custom_unit_amount=None), when="next_period")
            w.run(account, "2037-05-01")
            assert _first_price(account) == then, f"{then}, {lower.name}: the plan's price from May: {_first_price(account)}"
            right = _right([("2037-04-01", 9900), ("2037-04-05", 12900)])
            assert _is(_cost(account, "2037-05-01"), right, 4), \
                f"{then}, {lower.name} by mistake: {_cost(account, '2037-05-01')} {right}"
            bt.assert_books(account)


@th.django_unit_test("back to a plan: what is still paid after several changes, day by day")
def test_day_by_day(opts):
    from mojo.apps.billing.services import plans
    w = _world(opts, "pp-days")

    def april(first, *steps):
        """The price of one after the last step, and what April costs."""
        found = {name: _calendar(w, price, name=name) for name, price in (
            ("Small", 4900), ("Basic", 9900), ("Middle", 12900), ("Pro", 14900), ("Top", 19900))}
        account, row = _april(w, found[first])
        for on, name, *more in steps:
            on = f"2037-04-{on:02}"
            if name == "price":
                plans.add_price(found[more[0]], "USD", more[1], on)
                continue
            asked = dict(more[0]) if more else {}
            shown, _ = _both(account, on, _to(row, found[name], **{"quantity": 1, **asked}), **NOW)
        w.run(account, "2037-05-01")
        bt.assert_books(account)
        return shown["groups"][0]["to"]["unit_amount"], _cost(account, "2037-05-01")

    def is_right(why, found, unit, *spans):
        """`spans` has what a month costs with each plan, and for how many days it had that."""
        assert sum(days for _, days in spans) == 30, f"{why}: the days of April"
        right = sum(price * days for price, days in spans) / 30
        assert found[0] == unit and _is(found[1], right, 5), f"{why}: {found} and not {unit}, {right}"

    for new in (13900, 11900):
        # The difference was given back, so to go there again is a new upgrade.
        is_right("back in two steps", april(
            "Basic", (5, "Middle"), (8, "Small"), (8, "Basic"), (9, "price", "Middle", new), (16, "Middle")),
            new, (9900, 4), (12900, 3), (9900, 8), (new, 15))
        is_right("back with more seats first", april(
            "Basic", (5, "Middle"), (8, "Basic", {"quantity": 2}), (9, "price", "Middle", new), (10, "Basic"), (16, "Middle")),
            new, (9900, 4), (12900, 3), (19800, 2), (9900, 6), (new, 15))
        is_right("lower than all before", april(
            "Basic", (5, "Middle"), (8, "price", "Middle", new), (11, "Small"), (16, "Middle")),
            new, (9900, 4), (12900, 6), (4900, 5), (new, 15))
        is_right("a plan in between", april(
            "Basic", (5, "Top"), (11, "Middle"), (13, "price", "Top", new + 7000), (16, "Top")),
            new + 7000, (9900, 4), (19900, 6), (12900, 5), (new + 7000, 15))
        # Fewer seats, or more seats of a cheaper plan, do not take the upgrade back.
        is_right("fewer seats of a dearer plan", april(
            "Basic", (5, "Middle", {"quantity": 2}), (8, "Pro"), (9, "price", "Middle", new), (16, "Middle", {"quantity": 2})),
            12900, (9900, 4), (25800, 3), (14900, 8), (25800, 15))
        is_right("a wrong upgrade, and then fewer seats", april(
            "Basic", (5, "Middle", {"quantity": 3}), (9, "price", "Middle", new), (11, "Pro", {"quantity": 3}), (11, "Pro"), (16, "Middle")),
            12900, (9900, 4), (38700, 6), (14900, 5), (12900, 15))
        is_right("fewer seats, and then a wrong upgrade", april(
            "Basic", (5, "Middle", {"quantity": 3}), (9, "price", "Middle", new), (10, "Middle"), (11, "Pro"), (16, "Middle", {"quantity": 2})),
            12900, (9900, 4), (38700, 5), (12900, 1), (14900, 5), (25800, 15))
        is_right("fewer seats after a second upgrade", april(
            "Basic", (5, "Middle"), (6, "Basic"), (7, "price", "Middle", 13500), (7, "Middle", {"quantity": 3}), (9, "price", "Middle", new),
            (10, "Middle"), (11, "Pro"), (16, "Middle")),
            13500, (9900, 4), (12900, 1), (9900, 1), (40500, 3), (13500, 1), (14900, 5), (13500, 15))
        is_right("more seats of a cheaper plan", april(
            "Basic", (5, "Middle"), (8, "Basic", {"quantity": 2}), (9, "price", "Middle", new), (11, "Middle")),
            12900, (9900, 4), (12900, 3), (19800, 3), (12900, 20))
        is_right("back and up again on one day", april(
            "Basic", (5, "Middle"), (9, "price", "Middle", new), (11, "Basic"), (11, "Middle")),
            new, (9900, 4), (12900, 6), (new, 20))
        is_right("back and up to another one on one day", april(
            "Basic", (5, "Middle"), (9, "price", "Middle", new), (11, "Basic"), (11, "Pro"), (16, "Middle")),
            new, (9900, 4), (12900, 6), (14900, 5), (new, 15))
        # With seats added since, and with plans where one seat costs less than the flat price of another.
        team = new - 8000
        is_right("back with the seats that were added after the upgrade", april(
            "Basic", (5, "Middle"), (8, "Middle", {"quantity": 2}), (9, "price", "Middle", new), (11, "Basic", {"quantity": 2}),
            (16, "Middle", {"quantity": 2})),
            new, (9900, 4), (12900, 3), (25800, 3), (19800, 5), (2 * new, 15))
        is_right("back from many cheap seats", april(
            "Basic", (5, "Small", {"quantity": 10}), (9, "price", "Small", team), (11, "Basic"), (16, "Small", {"quantity": 10})),
            team, (9900, 4), (49000, 6), (9900, 5), (10 * team, 15))
        is_right("back from seats that were added after the upgrade", april(
            "Basic", (5, "Small", {"quantity": 3}), (6, "Small", {"quantity": 10}), (9, "price", "Small", team), (11, "Basic"),
            (16, "Small", {"quantity": 3})),
            team, (9900, 4), (14700, 1), (49000, 5), (9900, 5), (3 * team, 15))
        is_right("many cheap seats by mistake", april(
            "Basic", (5, "Middle"), (9, "price", "Middle", new), (11, "Small", {"quantity": 10}), (16, "Middle")),
            12900, (9900, 4), (12900, 6), (49000, 5), (12900, 15))
        is_right("many cheap seats by mistake, and first fewer of them", april(
            "Basic", (5, "Middle"), (9, "price", "Middle", new), (11, "Small", {"quantity": 10}), (13, "Small", {"quantity": 8}),
            (16, "Middle")),
            12900, (9900, 4), (12900, 6), (49000, 2), (39200, 3), (12900, 15))
        is_right("back to a dearer plan that it had before", april(
            "Pro", (5, "Basic"), (8, "Top"), (9, "price", "Basic", new - 3000), (11, "Pro"), (16, "Basic")),
            9900, (14900, 4), (9900, 3), (19900, 3), (14900, 5), (9900, 15))
        # An upgrade that is taken back goes to what it had before, also when that was a lower plan.
        is_right("lowered on purpose, then a wrong upgrade", april(
            "Pro", (5, "Middle"), (8, "Pro"), (10, "price", "Middle", new), (16, "Middle")),
            12900, (14900, 4), (12900, 3), (14900, 8), (12900, 15))
        # What the period was billed for counts in any case.
        is_right("the plan of the period", april(
            "Pro", (5, "Basic"), (8, "Pro"), (10, "price", "Pro", new + 2000), (11, "Basic"), (16, "Pro")),
            14900, (14900, 4), (9900, 3), (14900, 3), (9900, 5), (14900, 15))
    is_right("the plan of the period, at a price agreed since", april(
        "Pro", (5, "Middle"), (8, "Pro", {"custom_unit_amount": 14000}), (11, "Middle"), (16, "Pro")),
        14000, (14900, 4), (12900, 3), (14000, 3), (12900, 5), (14000, 15))
    is_right("the plan of the period, at a price agreed on the day of a wrong lower plan", april(
        "Basic", (11, "Basic", {"custom_unit_amount": 8000}), (11, "Small"), (11, "Basic")),
        8000, (9900, 10), (8000, 20))
    is_right("an agreed price that gave the rest back", april(
        "Basic", (5, "Middle"), (8, "price", "Middle", 13900), (11, "Middle", {"custom_unit_amount": 11000}),
        (16, "Middle", {"custom_unit_amount": None})), 13900, (9900, 4), (12900, 6), (11000, 5), (13900, 15))
    is_right("a wrong agreed price that was corrected before", april(
        "Basic", (5, "Top", {"custom_unit_amount": 11000}), (5, "Top", {"custom_unit_amount": 18000}), (11, "Middle"), (16, "Top")),
        19900, (9900, 4), (18000, 6), (12900, 5), (19900, 15))
    # A wrong price is corrected, and the upgrade taken back and done again.
    is_right("a wrong price, some days later", april(
        "Basic", (4, "price", "Middle", 19900), (5, "Middle"), (8, "price", "Middle", 12900), (8, "Basic"), (8, "Middle")),
        12900, (9900, 4), (19900, 3), (12900, 23))
    is_right("a wrong price", april(
        "Basic", (10, "price", "Middle", 19900), (11, "Middle"), (11, "price", "Middle", 12900), (11, "Basic"), (11, "Middle")),
        12900, (9900, 10), (12900, 20))
    is_right("a wrong price for one of many seats", april(
        "Basic", (10, "price", "Small", 5900), (11, "Small", {"quantity": 10}), (11, "price", "Small", 4900), (11, "Basic"),
        (11, "Small", {"quantity": 10})), 4900, (9900, 10), (49000, 20))
    is_right("a wrong agreed price", april(
        "Basic", (11, "Middle", {"custom_unit_amount": 10900}), (11, "Basic"), (11, "Middle")), 12900, (9900, 10), (12900, 20))


@th.django_unit_test("back to a plan: neither the discount of an upgrade that was taken back nor the correction of another plan's bill counts")
def test_not_its_own(opts):
    from mojo.apps.billing.services import credits, discounts, plans
    w = _world(opts, "pp-own")
    basic, middle, pro = _calendar(w, name="Basic"), _calendar(w, 12900, name="Middle"), _calendar(w, 14900, name="Pro")
    account, row = _april(w, basic)
    discounts.add_discount(account, name="Three days", percent_bps=5000, starts_on="2037-04-05", ends_on="2037-04-07", reason="x")
    for on, plan in (("2037-04-05", middle), ("2037-04-08", basic), ("2037-04-11", pro), ("2037-04-16", middle)):
        _both(account, on, _to(row, plan), **NOW)
    w.run(account, "2037-05-01")
    # Half of the 30.00 more for the first 3 days only: 123.83, and not 116.33.
    right = (9900 * 7 + 3 * (9900 + 1500) + 5 * 14900 + 15 * 12900) / 30
    assert _is(_cost(account, "2037-05-01"), right, 4), f"{_cost(account, '2037-05-01')} and not {right}"
    bt.assert_books(account)

    basic, twin = _calendar(w, name="Basic"), _calendar(w, name="Twin")
    account, row = _april(w, basic)
    _both(account, "2037-04-05", _to(row, twin), **NOW)
    plans.add_price(basic, "USD", 8900, "2037-04-01")
    bill = _bills(account)[0]
    credits.credit(bill, "Wrong price", lines=[{"line": bill.lines.get().pk, "amount": 1000}])
    _both(account, "2037-04-11", _to(row, pro), **NOW)
    for plan, unit in ((twin, 9900), (basic, 8900)):
        shown = _preview(account, "2037-04-11", _to(row, plan), when="now")
        assert shown["groups"][0]["to"]["unit_amount"] == unit, f"{plan.name}: {shown['groups']}"


@th.django_unit_test("up, back and up again: what the preview shows is charged, and only prices and days count")
def test_again(opts):
    from mojo.apps.billing.models import CreditNoteLine
    from mojo.apps.billing.services import discounts, plans
    w = _world(opts, "pp-again", tax="fixed")

    def play(interval, steps, percent=0, is_billed=True, has_tax=False):
        """Each step is the day and the plan, or a new price of Middle. Returns what the period costs."""
        first, end, scale = ("2037-04-01", "2037-05-01", 1) if interval == "month" else ("2037-01-15", "2038-01-15", 10)
        names, account = {}, w.account(billing_address={"country": "XB" if has_tax else "XA"})
        for name, price in (("Basic", 9900), ("Middle", 12900)):
            names[name] = w.plan(price * scale, name=name, interval=interval, calendar_month=interval == "month")
        if percent:
            discounts.add_discount(account, name="Off", percent_bps=percent, starts_on="2020-01-01", reason="x")
        row = w.subscribe(account, names["Basic"], first)
        w.run(account, first)
        paid, shown = _bills(account)[0].total_amount, None
        for on, name in steps:
            why = f"{interval}, {steps}, {percent}, {is_billed}: {name} on {on}"
            if name not in names:
                plans.add_price(names["Middle"], "USD", name * scale, on)
                continue
            shown, change = _both(account, on, _to(row, names[name]), **NOW)
            item = change.items.get()
            assert shown["groups"][0]["to"]["unit_amount"] == item.unit_amount, f"{why}: {shown['groups']}"
            if name == "Middle":
                up = item
            elif item.starts_on == up.starts_on:
                gave = sum(line.net_amount for line in CreditNoteLine.objects.filter(invoice_line__change_item=up))
                waited = sum(credit["net"] for credit in item.credits if credit.get("item") == up.pk)
                assert gave + waited == up.net_amount, f"{why}: all that this upgrade cost goes back: {gave} {waited} {up.net_amount}"
                if interval == "year" and is_billed:
                    assert change.credit_amount == bill.total_amount, f"{why}: with its tax: {change.credit_amount} {bill.total_amount}"
            if interval == "year" and is_billed and item.net_amount:
                w.run(account, on)
                bill = _bills(account)[-1]
                assert (shown["bills"][0]["date"], shown["bills"][0]["total_amount"]) == (
                    on, bill.subtotal_amount - bill.discount_amount), f"{why}: {shown['bills']} {bill.total_amount}"
        w.run(account, end)
        bill = _bills(account)[-1]
        if interval == "month" or is_billed:
            assert (shown["bills"][-1]["date"], shown["bills"][-1]["total_amount"]) == (
                end, bill.subtotal_amount - bill.discount_amount), f"{why}: {shown['bills']} {bill.subtotal_amount}"
        bt.assert_books(account)
        return _cost(account, end), paid

    for interval, up, back, again in (("month", "2037-04-05", "2037-04-08", "2037-04-16"),
                                      ("year", "2037-03-01", "2037-05-01", "2037-09-01")):
        first, end, scale = ("2037-04-01", "2037-05-01", 1) if interval == "month" else ("2037-01-15", "2038-01-15", 10)
        for percent, is_billed, has_tax, prices in (
                (0, True, True, (13900, 11900)), (3333, False, False, (13900,)), (1000, True, False, (11900,))):
            keep, options = (10000 - percent) / 10000, {"percent": percent, "is_billed": is_billed, "has_tax": has_tax}
            for new in prices:
                why = f"{interval}, {new}, {options}"
                # The same day: as if only the last step had happened, to the cent.
                never = play(interval, [(up, "Middle"), (up, "Basic")], **options)[0]
                assert never == round(9900 * scale * keep), f"{why}: up and back costs nothing: {never}"
                once = play(interval, [(up, new), (up, "Middle")], **options)[0]
                turns = [(up, "Middle"), (up, "Basic"), (up, new), (up, "Middle"), (up, "Basic"), (up, "Middle")]
                assert play(interval, turns, **options)[0] == once, f"{why}: many times, {once}"
                # On other days: each day costs what it had, and up again has the price of that day.
                found = play(interval, [(up, "Middle"), (back, "Basic"), (back, new), (again, "Middle")], **options)[0]
                right = _right([(first, 9900 * scale), (up, 12900 * scale), (back, 9900 * scale), (again, new * scale)], end) * keep
                assert _is(found, right, 3), f"{why}: {found} and not {right}"


@th.django_unit_test("up, back and up again: a customer who pays each time pays what was shown, and gets all of it back")
def test_again_paid(opts):
    from mojo.apps.billing.services import attempts, plan_changes, plans
    w, sandbox = po._world(opts, "pp-twice")
    basic, middle = po._plan(w, "Basic", 9900), po._plan(w, "Middle", 12900)
    account, row = po._started(w, basic)
    today, end = account.issuer.local_day().isoformat(), row.period_end.isoformat()
    for price in (12900, 13900, 11900):
        plans.add_price(middle, "USD", price, today)
        asked = {"subscription": row.uuid, "plan": middle.slug}
        shown = po._preview(account, asked)
        offer = po._ask(account, asked, version=shown["version"])
        assert shown["bills"][0]["total_amount"] == offer.invoice.total_amount == po._part(row, price - 9900), \
            f"{price}: up at the price of today: {shown['bills']} {offer.invoice.total_amount}"
        po._pay(w, sandbox, offer.invoice)
        assert _cost(account, end) == 9900 + offer.invoice.total_amount, f"{price}: {_cost(account, end)}"
        if price == 11900:
            break
        back = [{"subscription": row.pk, "plan": basic.slug}]
        shown = plan_changes.preview(account, back, when="now")
        change = attempts.run(lambda: plan_changes.start(account, back, version=shown["version"], key=bt.new_key(), **NOW))
        assert shown["credit_amount"] == change.credit_amount == offer.invoice.total_amount, \
            f"{price}: all of it goes back: {shown['credit_amount']} {change.credit_amount} {offer.invoice.total_amount}"
        assert _cost(account, end) == 9900, f"{price}: {_cost(account, end)}"
    w.run(account, end)
    assert _first_price(account) == 11900, f"{_first_price(account)}"
    bt.assert_books(account)


@th.django_unit_test("back to an upgrade that was charged: with seats, discounts and credits it costs what it did without the mistake")
def test_with_the_rest(opts):
    from mojo.apps.billing.services import credits, discounts, plans
    w = _world(opts, "pp-rest")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")

    def april(*steps, seats=1, off=None, goodwill=0):
        middle, account = _calendar(w, 12900, name="Middle"), w.account()
        if off:
            discounts.add_discount(account, name="Off", reason="x", **{"starts_on": "2020-01-01", **off})
        row = w.subscribe(account, basic, "2037-04-01", quantity=seats)
        w.run(account, "2037-04-01")
        if goodwill:
            credits.credit(_bills(account)[0], "Sorry", lines=[{"line": _bills(account)[0].lines.get().pk, "amount": goodwill}])
        _change(account, "2037-04-05", _to(row, middle, quantity=seats + 1), when="now", reason="x")
        plans.add_price(middle, "USD", 13900, "2037-04-08")
        for plan, count in steps:
            _both(account, "2037-04-11", _to(row, {"middle": middle, "pro": pro, "basic": basic}[plan], quantity=count), **NOW)
        w.run(account, "2037-05-01")
        bt.assert_books(account)
        return _cost(account, "2037-05-01"), _first_price(account)
    for why, fields in (("nothing", {}), ("a fixed discount", {"off": {"fixed_amount": 1000}}), ("a percentage", {"off": {"percent_bps": 1000}}),
                        ("a percentage that ended", {"off": {"percent_bps": 1000, "ends_on": "2037-04-08"}}),
                        ("one that is new", {"off": {"percent_bps": 1000, "starts_on": "2037-04-08", "ends_on": "2037-04-20"}}),
                        ("goodwill", {"goodwill": 500}), ("more seats", {"seats": 3})):
        seats = fields.get("seats", 1) + 1
        right = april(**fields)
        for steps in ((("pro", seats), ("middle", seats)), (("pro", seats + 2), ("middle", seats)),
                      (("pro", seats), ("middle", seats), ("pro", seats), ("middle", seats))):
            found = april(*steps, **fields)
            assert found == right, f"{why}, {steps}: {found} and not {right}"
    found, right = april(("pro", 2), ("middle", 3)), april(("middle", 3))
    assert abs(found[0] - right[0]) <= 2, f"with a seat more, each costs what the others do: {found} {right}"


@th.django_unit_test("back to an upgrade: one that a customer paid counts, and an offer that was not paid does not")
def test_offers(opts):
    from mojo.apps.billing.models import IssuerProfile
    from mojo.apps.billing.services import attempts, plan_changes, plans
    w, sandbox = po._world(opts, "pp-offer")

    def staff(account, row, plan):
        asked = [{"subscription": row.pk, "plan": plan.slug}]
        shown = plan_changes.preview(account, asked, when="now")
        change = attempts.run(lambda: plan_changes.start(account, asked, version=shown["version"], key=bt.new_key(), **NOW))
        assert shown["credit_amount"] == change.credit_amount, f"{shown['credit_amount']} {change.credit_amount}"
        following.append(shown["bills"][-1]["total_amount"])
        return shown["groups"][0]["to"]["unit_amount"], change
    basic, pro, following = po._plan(w, "Basic", 9900), po._plan(w, "Pro", 14900), []
    for then in (13900, 11900):
        for what in ("paid", "not started", "waiting", "failed", "too late"):
            why = f"{then}, {what}"
            middle = po._plan(w, f"M{then}{what.replace(' ', '')}", 12900)
            account, row = po._started(w, basic)
            today, end = account.issuer.local_day().isoformat(), row.period_end.isoformat()
            offer = po._ask(account, {"subscription": row.uuid, "plan": middle.slug})
            if what == "paid":
                po._pay(w, sandbox, offer.invoice)
            elif what != "not started":
                attempt = w.start(offer.invoice)
                if what == "failed":
                    sandbox.complete(attempt.provider_ref, "failed")
                    attempts.sync(attempt)
                elif what == "too late":
                    po._late(offer.invoice)
                    w.run(account, today)
            counts = what == "paid"
            assert po._plan_of(row)[0] == (middle if counts else basic).name, f"{why}: {po._plan_of(row)}"
            plans.add_price(middle, "USD", then, today)
            _, wrong = staff(account, row, pro)
            unit, back = staff(account, row, middle)
            assert unit == (12900 if counts else then), f"{why}: {unit}"
            if counts:
                assert back.credit_amount == wrong.items.get().net_amount, f"{why}: {back.credit_amount}"
            right = 9900 + po._part(row, unit - 9900)
            w.run(account, end)
            assert _is(_cost(account, end), right), f"{why}: {_cost(account, end)} and not {right}"
            assert _first_price(account) == then, f"{why}: {_first_price(account)}"
            assert _bills(account)[-1].total_amount == following[-1], f"{why}: as the preview said: {following[-1]}"
            bt.assert_books(account)

    # It started at once, and its payment failed: they owe that price, so it counts.
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(upgrade_when="now")
    small, large = (po._plan(w, name, price, interval="year") for name, price in (("Small", 149000), ("Large", 199000)))
    middle = po._plan(w, "MiddleYear", 169000, interval="year")
    account, row = po._started(w, small)
    today = account.issuer.local_day().isoformat()
    po._ask(account, {"subscription": row.uuid, "plan": middle.slug})
    w.run(account, today)
    bill = _bills(account)[-1]
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "failed")
    attempts.sync(attempt)
    plans.add_price(middle, "USD", 190000, today)
    _, wrong = staff(account, row, large)
    unit, back = staff(account, row, middle)
    assert (unit, back.credit_amount) == (169000, wrong.items.get().net_amount), f"{unit} {back.credit_amount}"
    assert bt.fresh(bill).balance_amount == bill.total_amount, "and that bill is still to pay"
    bt.assert_books(account)
