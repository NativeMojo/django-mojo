"""Going back, in the same period, to a plan that the customer moved to earlier in it: it costs what they
were charged for it then, and not the price of today.

The amounts that are right are worked out here from days and prices, and never with the code under test."""
from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing import plan_offers as po
from tests.test_billing.plan_changes import _april, _bills, _calendar, _change, _world, day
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
                              ("2037-04-08", "2037-04-17")):
            why, middle = f"{then} from {since}, undone {undone}", _calendar(w, 12900, name="Middle")
            account, row = _april(w, basic)
            up = _change(account, "2037-04-05", _to(row, middle)).items.get()
            assert up.net_amount == 2600, f"26 of 30 days of 30.00: {up.net_amount}"
            plans.add_price(middle, "USD", then, since)
            wrong = _change(account, "2037-04-11", _to(row, pro)).items.get()
            shown, back = _both(account, undone, _to(row, middle), **NOW)
            assert shown["groups"][0]["to"]["unit_amount"] == 12900, f"{why}: {shown['groups']}"
            given = {"2037-04-11": 1333, "2037-04-17": 933}[undone]         # the second table in pricing.md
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
    for then in (190000, 150000):           # 113.92 too much and 103.06 too little at the price of that day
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


@th.django_unit_test("back to a plan: a lower one that staff gave early counts like an upgrade, and so does a lower one by mistake")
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
            shown, _ = _both(account, "2037-04-11", _to(row, middle))
            assert shown["groups"][0]["to"]["unit_amount"] == 12900, f"{then}, {lower.name}: {shown['groups']}"
            _change(account, "2037-04-16", _to(row, pro))
            _both(account, "2037-04-16", _to(row, middle), **NOW)
            w.run(account, "2037-05-01")
            right = _right([("2037-04-01", 9900), ("2037-04-05", 12900)])
            assert _is(_cost(account, "2037-05-01"), right, 4), \
                f"{then}, {lower.name} by mistake: {_cost(account, '2037-05-01')} {right}"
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
        return shown["groups"][0]["to"]["unit_amount"], change
    basic, pro = po._plan(w, "Basic", 9900), po._plan(w, "Pro", 14900)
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
