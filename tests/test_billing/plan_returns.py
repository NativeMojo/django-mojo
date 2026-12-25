"""Going back, in the same period, to the plan that the period was billed for: it costs what was billed."""
from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing import plan_offers as po
from tests.test_billing.plan_changes import (
    _april, _bills, _calendar, _change, _lines, _preview, _world, day)

NOW = {"when": "now", "reason": "By mistake"}


def _to(row, plan=None, **values):
    return {"subscription": row.pk, **({"plan": plan.slug} if plan else {}), **values}


def _both(account, today, *asked, **fields):
    """The preview, and then the change that it showed. They agree on what is given back."""
    shown = _preview(account, today, *asked, **{name: value for name, value in fields.items() if name == "when"})
    change = _change(account, today, *asked, version=shown["version"], **fields)
    assert shown["credit_amount"] == change.credit_amount, f"{shown['credit_amount']} {change.credit_amount}"
    return shown, change


def _cost(account, until, row=None):
    """What the periods before this day cost in the end, before tax: billed, less credit notes.
    The bill of an offer that nobody paid is void."""
    return sum(
        line.net_amount - sum(credit.net_amount for credit in line.credits.all())
        for bill in _bills(account) if bill.state != "void" for line in bill.lines.all()
        if line.period_start < day(until) and row in (None, line.subscription or line.change_item.subscription))


@th.django_unit_test("back in the same period: a change by mistake costs nothing, whatever the plan's price is by then")
def test_monthly(opts):
    from mojo.apps.billing.services import plans
    w = _world(opts, "pr-month")
    pro = _calendar(w, 14900, name="Pro")
    for then, since, is_late in ((12900, "2037-04-01", False), (12900, "2037-04-05", False), (15900, "2037-04-05", False),
                                 (6900, "2037-04-01", False), (6900, "2037-04-05", False), (12900, "2037-04-11", True),
                                 (6900, "2037-04-11", True)):
        why = f"9900 to {then} on {since}, {'after' if is_late else 'before'} the mistake"
        basic = _calendar(w, name="Basic")
        account, row = _april(w, basic)
        for step in range(2):
            if step == is_late:
                plans.add_price(basic, "USD", then, since)
            if not step:
                up = _change(account, "2037-04-11", _to(row, pro)).items.get()
                assert (up.old_unit_amount, up.net_amount) == (9900, 3333), f"{why}: {up.old_unit_amount} {up.net_amount}"
        shown, back = _both(account, "2037-04-11", _to(row, basic), **NOW)
        assert back.credit_amount == 3333 and shown["groups"][0]["to"]["unit_amount"] == 9900, \
            f"{why}: all of the difference goes back: {back.credit_amount} {shown['groups']}"
        assert (shown["before"]["month"], shown["after"]["month"]) == (14900, 9900), f"{why}: {shown['after']}"
        w.run(account, "2037-05-01")
        assert _cost(account, "2037-05-01") == 9900, f"{why}: April costs what it did: {_cost(account, '2037-05-01')}"
        assert _lines(_bills(account)[-1]) == [("Basic", then, 0, then)], \
            f"{why}: and the new price counts from the next bill: {_lines(_bills(account)[-1])}"
        assert shown["bills"][-1]["total_amount"] == then, f"{why}: as the preview said: {shown['bills']}"
        bt.assert_books(account)


@th.django_unit_test("back in the same period: after some days only the difference for those days is paid")
def test_some_days(opts):
    from mojo.apps.billing.services import plans
    w = _world(opts, "pr-days", tax="fixed")
    pro = _calendar(w, 14900, name="Pro")
    for then in (12900, 15900, 6900):           # the table in pricing.md
        for undone, given, left in (("2037-04-11", 3333, 0), ("2037-04-17", 2333, 1000)):
            basic, account = _calendar(w, name="Basic"), w.account(billing_address={"country": "XB"})
            row = w.subscribe(account, basic, "2037-04-01")
            w.run(account, "2037-04-01")
            plans.add_price(basic, "USD", then, "2037-04-05")
            _change(account, "2037-04-11", _to(row, pro))
            _, back = _both(account, undone, _to(row, basic), **NOW)
            w.run(account, "2037-05-01")
            may = _bills(account)[-1]
            assert (back.credit_amount, _cost(account, "2037-05-01")) == (given, 9900 + left), \
                f"{then}, {undone}: 50.00 for the days it had: {back.credit_amount} {_cost(account, '2037-05-01')}"
            assert may.subtotal_amount - may.discount_amount == then + left, f"{then}, {undone}: {_lines(may)}"
            bt.assert_books(account)


@th.django_unit_test("back in the same period: yearly plans, before and after the difference is billed")
def test_yearly(opts):
    from mojo.apps.billing.services import plans, pricing
    w = _world(opts, "pr-year")
    large = w.plan(199000, name="Large", interval="year")
    for then in (169000, 209000, 129000):
        for undone, is_billed in (("2037-07-01", False), ("2037-07-01", True), ("2037-09-01", True)):
            why = f"{then}, undone {undone}, {'billed' if is_billed else 'not billed'}"
            small, account = w.plan(149000, name="Small", interval="year"), w.account()
            row = w.subscribe(account, small, "2037-01-15")
            w.run(account, "2037-01-15")
            plans.add_price(small, "USD", then, "2037-03-01")
            _change(account, "2037-07-01", _to(row, large))
            if is_billed:
                w.run(account, "2037-07-01")
            _, back = _both(account, undone, _to(row, small), **NOW)
            used = pricing.ratio(50000, pricing.days(day("2037-07-01"), day(undone)), 365)
            assert abs(back.credit_amount - (27123 - used)) <= 1, f"{why}: {back.credit_amount}"
            w.run(account, undone, "2038-01-15")
            assert abs(_cost(account, "2038-01-15") - 149000 - used) <= 1, f"{why}: {_cost(account, '2038-01-15')}"
            assert _lines(_bills(account)[-1]) == [("Small", then, 0, then)], f"{why}: {_lines(_bills(account)[-1])}"
            bt.assert_books(account)


@th.django_unit_test("back in the same period: with more or fewer seats, again and again, and many at once")
def test_many(opts):
    from mojo.apps.billing.services import plans
    w = _world(opts, "pr-many")
    pro, top = _calendar(w, 14900, name="Pro"), _calendar(w, 19900, name="Top")
    for then in (12900, 15900, 6900):
        basic, account = _calendar(w, name="Basic"), w.account()
        same, fewer, more, seat, again, other, lowered = rows = [
            w.subscribe(account, plan, "2037-04-01", quantity=count) for plan, count in (
                (basic, 1), (basic, 2), (basic, 1), (basic, 1), (basic, 1), (pro, 1), (basic, 2))]
        w.run(account, "2037-04-01")
        plans.add_price(basic, "USD", then, "2037-04-05")
        _change(account, "2037-04-11", _to(same, pro), _to(fewer, pro), _to(more, top), _to(seat, pro),
                _to(again, pro), _to(lowered, pro, quantity=1), when="now", reason="x")
        for each in (basic, top):
            _both(account, "2037-04-11", _to(again, each), **NOW)
        _change(account, "2037-04-11", _to(seat, quantity=2))
        shown, back = _both(
            account, "2037-04-11", _to(same, basic), _to(fewer, basic, quantity=1), _to(more, basic, quantity=2),
            _to(seat, basic), _to(again, basic), _to(other, basic), **NOW)
        found = {item.subscription_id: item.unit_amount for item in back.items.all()}
        assert [found[row.pk] for row in rows[:-1]] == [9900] * 5 + [then], \
            f"{then}: only what goes back has the billed price: {found}"
        _change(account, "2037-04-11", _to(same, quantity=3))
        w.run(account, "2037-05-01")
        costs = [_cost(account, "2037-05-01", row) for row in rows]
        third = lambda amount: (amount * 20 + 15) // 30
        right = [9900 + third(2 * 9900), 19800 - third(9900), 9900 + third(9900), 9900 + third(9900), 9900,
                 14900 + third(then - 14900), 19800 - third(19800 - 14900)]
        assert all(abs(cost - value) <= 2 for cost, value in zip(costs, right)), f"{then}: {costs} {right}"
        bt.assert_books(account)


@th.django_unit_test("back in the same period: an agreed price that was billed counts until the next bill, and no longer")
def test_agreed(opts):
    from mojo.apps.billing.services import plans
    w = _world(opts, "pr-agreed")
    basic, pro = _calendar(w, name="Basic"), _calendar(w, 14900, name="Pro")
    plans.add_price(basic, "USD", 12900, "2037-04-05")

    def back(asked, up=None, custom=8000):
        account, row = _april(w, basic, custom_unit_amount=custom)
        _change(account, "2037-04-11", _to(row, **(up or {"plan": pro})))
        shown, change = _both(account, "2037-04-11", _to(row, **asked), when="now", reason="x")
        w.run(account, "2037-05-01")
        bt.assert_books(account)
        return shown["groups"][0]["to"]["unit_amount"], _cost(account, "2037-05-01"), _bills(account)[-1].lines.first().net_amount
    assert back({"plan": basic}) == (8000, 8000, 12900), "the agreed price is over with the change of plan"
    assert back({"plan": basic, "custom_unit_amount": 8000}) == (8000, 8000, 8000), "unless staff agree on it again"
    assert back({"plan": basic, "custom_unit_amount": 9000}) == (9000, 8667, 9000), "another one is a new price"
    assert back({"custom_unit_amount": None}, {"custom_unit_amount": 8900}) == (12900, 8000 + 600 + 2667, 12900), \
        "to stop an agreed price is no way back: the plan has the price of today"
    assert back({"custom_unit_amount": None}, {"custom_unit_amount": 14000}, None) == (9900, 9900, 12900), \
        "a price that was agreed by mistake"
    assert back({"plan": basic, "custom_unit_amount": 11000}, custom=None) == (11000, 9900 + 733, 11000), "what staff send counts"


@th.django_unit_test("back in the same period: a mistake costs nothing with discounts and credits either")
def test_discounts(opts):
    from mojo.apps.billing.services import credits, discounts, plans
    w = _world(opts, "pr-off")
    pro = _calendar(w, 14900, name="Pro")
    ways = {
        "fixed": ({"fixed_amount": 1000}, 8900), "percent": ({"percent_bps": 1000}, 8910),
        "over": ({"percent_bps": 1000, "ends_on": "2037-04-08"}, 8910),
        "new": ({"percent_bps": 1000, "starts_on": "2037-04-08", "ends_on": "2037-04-20"}, 9900), "goodwill": (None, 9400)}
    for why, (discount, right) in ways.items():
        basic, account = _calendar(w, name="Basic"), w.account()
        if discount:
            discounts.add_discount(account, name="Off", reason="x", **{"starts_on": "2020-01-01", **discount})
        rows = [w.subscribe(account, basic, "2037-04-01", quantity=count) for count in ((1,) if why == "fixed" else (1, 1))]
        w.run(account, "2037-04-01")
        plans.add_price(basic, "USD", 12900, "2037-04-05")
        if why == "goodwill":
            credits.credit(_bills(account)[0], "Sorry", lines=[
                {"line": line.pk, "amount": 500} for line in _bills(account)[0].lines.all()])
        steps = [_to(rows[0], pro), _to(rows[0], basic)]
        if rows[1:]:                # and a seat too many
            steps = [[each, _to(rows[1], quantity=count)] for each, count in zip(steps, (2, 1))]
        else:
            steps = [[each] for each in steps]
        _change(account, "2037-04-11", *steps[0])
        _both(account, "2037-04-11", *steps[1], **NOW)
        w.run(account, "2037-05-01")
        costs = [_cost(account, "2037-05-01", row) for row in rows]
        assert costs == [right] * len(rows), f"{why}: April costs what it did: {costs} {right}"
        bt.assert_books(account)


@th.django_unit_test("back in the same period: up again after a lower plan by mistake, and a price that was corrected")
def test_other_ways(opts):
    from mojo.apps.billing.services import credits, discounts, plans
    w = _world(opts, "pr-ways")
    basic = _calendar(w, name="Basic")
    for then, since in ((17900, "2037-04-05"), (11900, "2037-04-05"), (11900, "2037-04-01")):
        pro = _calendar(w, 14900, name="Pro")
        account, row = _april(w, pro)
        plans.add_price(pro, "USD", then, since)
        _both(account, "2037-04-11", _to(row, basic), **NOW)
        shown, _ = _both(account, "2037-04-11", _to(row, pro))
        assert shown["groups"][0]["to"]["unit_amount"] == 14900, f"{then}: {shown['groups']}"
        w.run(account, "2037-05-01")
        assert _cost(account, "2037-05-01") == 14900 and _bills(account)[-1].lines.first().net_amount == then, \
            f"{then}: April as it was billed, and May at the new price: {_cost(account, '2037-05-01')}"
        bt.assert_books(account)
    basic, pro = _calendar(w, 9900, name="Basic"), _calendar(w, 14900, name="Pro")
    account, row = _april(w, pro)
    _both(account, "2037-04-11", _to(row, basic), **NOW)
    plans.add_price(pro, "USD", 11900, "2037-04-01")
    credits.credit(_bills(account)[0], "Wrong price", lines=[
        {"line": _bills(account)[0].lines.get().pk, "amount": 3000}])
    _both(account, "2037-04-11", _to(row, pro))
    assert _cost(account, "2037-04-30") == 14900 - 3333 - 3000, "the lower plan and the correction"
    w.run(account, "2037-05-01")
    assert _cost(account, "2037-05-01") == 11900, \
        f"corrected between a lower plan by mistake and up again: {_cost(account, '2037-05-01')}"
    pro, account = _calendar(w, 14900, name="Pro"), w.account()
    middle, small = _calendar(w, 12900, name="Middle"), _calendar(w, 4900, name="Small")
    row = w.subscribe(account, middle, "2037-04-01")
    w.run(account, "2037-04-01")
    _change(account, "2037-04-11", _to(row, pro))
    plans.add_price(middle, "USD", 9900, "2037-04-01")
    credits.credit(_bills(account)[0], "Wrong price", lines=[
        {"line": _bills(account)[0].lines.get().pk, "amount": 3000}])
    _both(account, "2037-04-11", _to(row, small), **NOW)
    _both(account, "2037-04-11", _to(row, middle))
    w.run(account, "2037-05-01")
    assert _cost(account, "2037-05-01") == 9900, \
        f"corrected before a lower plan by mistake and up again: {_cost(account, '2037-05-01')}"
    for is_late, is_last, off in ((False, False, 0), (True, False, 0), (False, True, 0), (True, True, 0),
                                  (False, True, 1000), (True, True, 1000)):
        basic, account = _calendar(w, 12900, name="Basic"), w.account()
        if off:
            discounts.add_discount(account, name="Off", fixed_amount=off, starts_on="2020-01-01", reason="x")
        row = w.subscribe(account, basic, "2037-04-01")
        w.run(account, "2037-04-01")

        def correct():
            plans.add_price(basic, "USD", 9900, "2037-04-01")
            credits.credit(_bills(account)[0], "Wrong price", lines=[
                {"line": _bills(account)[0].lines.get().pk, "amount": 3000}])
        steps = [correct, lambda: _change(account, "2037-04-11", _to(row, pro))]
        for step in reversed(steps) if is_late else steps:
            step()
        _both(account, "2037-04-11", _to(row, basic), **NOW)
        why = f"corrected {'after' if is_late else 'before'} the wrong upgrade"
        if is_last:
            _change(account, "2037-04-16", _to(row, pro))
        w.run(account, "2037-05-01")
        right = 9900 - (1000 if off else 0) + (2500 if is_last else 0)
        assert _cost(account, "2037-05-01") == right, \
            f"{why}{', and up on purpose' if is_last else ''}, {off}: {_cost(account, '2037-05-01')} and not {right}"


@th.django_unit_test("back in the same period: an offer that a customer paid, and one to go up again")
def test_offers(opts):
    from mojo.apps.billing.services import plan_changes, plans
    w, sandbox = po._world(opts, "pr-offer")
    for then in (12900, 15900, 6900):
        basic, pro = po._plan(w, f"Basic{then}", 9900), po._plan(w, f"Pro{then}", 14900)
        account, row = po._started(w, basic)
        today = account.issuer.local_day().isoformat()
        plans.add_price(basic, "USD", then, today)
        plans.add_price(pro, "USD", 17900, today)
        offer = po._ask(account, {"subscription": row.uuid, "plan": pro.slug})
        charged = offer.invoice.total_amount
        assert charged == po._part(row, 8000), f"{then}: from what was billed to the price of today: {charged}"
        po._pay(w, sandbox, offer.invoice)
        shown = po._preview(account, {"subscription": row.uuid, "plan": basic.slug})
        assert (shown["card_only"], shown["groups"][0]["starts_on"], shown["groups"][0]["to"]["unit_amount"]) == (
            False, bt.fresh(row).period_end.isoformat(), then), f"{then}: for them it waits, at the new price: {shown['groups']}"
        lower = [{"subscription": row.pk, "plan": basic.slug}]
        shown = plan_changes.preview(account, lower, when="now")
        back = plan_changes.start(account, lower, version=shown["version"], key=bt.new_key(), **NOW)
        assert back.credit_amount == charged == shown["credit_amount"], f"{then}: {back.credit_amount} {charged}"
        end = bt.fresh(row).period_end.isoformat()
        w.run(account, end)
        assert (_cost(account, end), _bills(account)[-1].lines.first().net_amount) == (9900, then), f"{then}: {_cost(account, end)}"
        bt.assert_books(account)
    account, row = po._started(w, pro)              # billed at the price of 10 days ago
    lower = plan_changes.start(account, [{"subscription": row.pk, "plan": basic.slug}], key=bt.new_key(), **NOW)
    offer = po._ask(account, {"subscription": row.uuid, "plan": pro.slug})
    assert all(abs(amount - po._part(row, 14900 - 6900)) <= 1 for amount in (offer.invoice.total_amount, lower.credit_amount)), \
        f"up again costs what was given back: {offer.invoice.total_amount} {lower.credit_amount}"


@th.django_unit_test("back in the same period: what was changed on purpose before the mistake stays")
def test_on_purpose(opts):
    from mojo.apps.billing.services import credits, discounts, plans
    w = _world(opts, "pr-purpose")
    pro = _calendar(w, 14900, name="Pro")

    def april(first, *steps, custom=None, off=None, goodwill=0):
        basic, account = _calendar(w, name="Basic"), w.account()
        if off:
            discounts.add_discount(account, name="Off", reason="x", **{"starts_on": "2020-01-01", **off})
        row = w.subscribe(account, basic, "2037-04-01", custom_unit_amount=custom)
        w.run(account, "2037-04-01")
        if goodwill:
            credits.credit(_bills(account)[0], "Sorry", lines=[{"line": _bills(account)[0].lines.get().pk, "amount": goodwill}])
        plans.add_price(basic, "USD", 12900, "2037-04-03")
        _change(account, "2037-04-05", _to(row, **first), when="now", reason="x")
        plans.add_price(basic, "USD", 13900, "2037-04-08")
        for step in steps:
            _both(account, "2037-04-11", _to(row, {"basic": basic, "pro": pro}[step]), **NOW)
        w.run(account, "2037-05-01")
        bt.assert_books(account)
        return _cost(account, "2037-05-01"), _bills(account)[-1].lines.first().unit_amount
    ended, agreed, seat = {"custom_unit_amount": None}, {"custom_unit_amount": 7000}, {"quantity": 2}
    for why, first, fields in (
            ("an agreed price that ended, to a higher one", ended, {"custom": 8000}),
            ("an agreed price that ended, to a lower one", ended, {"custom": 14500}),
            ("a seat", seat, {}), ("a seat, with a fixed discount", seat, {"off": {"fixed_amount": 1000}}),
            ("a seat, with a discount that ended", seat, {"off": {"percent_bps": 1000, "ends_on": "2037-04-08"}}),
            ("a seat, after goodwill", seat, {"goodwill": 500})):
        right = april(first, **fields)
        for steps in (("pro", "basic"), ("pro", "basic", "pro", "basic")):
            assert april(first, *steps, **fields) == right, f"{why}: {april(first, *steps, **fields)} and not {right}"
    right, back = april(agreed), april(agreed, "pro", "basic")
    assert (back[0], right[1], back[1]) == (right[0], 7000, 13900), \
        f"a new agreed price counts until the next bill, and then it is over: {right} {back}"
