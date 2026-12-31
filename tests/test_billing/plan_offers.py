"""A customer's dearer plan is an offer: it starts when its bill is paid.

These use real days, because an offer has hours to be paid in. It is about noon at the
business, because nobody can pay an offer in the last 30 minutes of its last day."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt


def _noon():
    """A time zone where it is between 12:00 and 13:00 now. The sign in these names is reversed: Etc/GMT-9 is UTC+9."""
    from mojo.helpers import dates
    return f"Etc/GMT{dates.utcnow().hour - 12:+d}"


def _world(opts, name, **issuer):
    w = bt.World(opts, name, **{
        "timezone": _noon(), "auto_issue_days": 0, "terms_days": 10, "customer_can_change": True,
        "customer_can_cancel": True, **issuer})
    return w, w.provider()


def _plan(w, name, price, **fields):
    return w.plan(price, name=name, slug=f"{w.name}{name.lower()}", customer_can_choose=True, **fields)


def _started(w, plan, account=None, **fields):
    """An account with a subscription that began 10 days ago and is paid up."""
    account = account or w.account(mode="test")
    today = account.issuer.local_day()
    row = w.subscribe(account, plan, (today - datetime.timedelta(days=10)).isoformat(), **fields)
    w.run(account, today.isoformat())
    bill = _bills(account)[-1]
    w.pay(account, bill.balance_amount, bill)
    return bt.fresh(account), bt.fresh(row)


def _ask(account, *rows, **fields):
    """As a customer does it."""
    from mojo.apps.billing.services import attempts, plan_changes
    key = fields.pop("key", bt.new_key())
    return attempts.run(lambda: plan_changes.start(account, list(rows), by_customer=True, key=key, **fields))


def _preview(account, *rows, **fields):
    from mojo.apps.billing.services import plan_changes
    return plan_changes.preview(account, list(rows), by_customer=True, **fields)


def _part(row, more):
    """The share of a price difference for the days that are left, today included."""
    from mojo.apps.billing.services import pricing
    row = bt.fresh(row)
    return pricing.prorate(more, row.account.issuer.local_day(), row.period_start, row.period_end)


def _bills(account):
    from mojo.apps.billing.models import Invoice
    return list(Invoice.objects.filter(account=account).order_by("pk"))


def _plan_of(row):
    row = bt.fresh(row)
    return row.plan.name, row.quantity


def _pay(w, sandbox, bill):
    from mojo.apps.billing.services import attempts
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "succeeded")
    return attempts.sync(attempt)


def _late(bill):
    from mojo.helpers import dates
    type(bill).objects.filter(pk=bill.pk).update(pay_by=dates.utcnow() - datetime.timedelta(minutes=1))


@th.django_unit_test("offer: nothing changes until its bill is paid, then all of it starts")
def test_paid(opts):
    from mojo.apps.billing.models import BillingEvent
    w, sandbox = _world(opts, "po-paid")
    basic, pro = _plan(w, "Basic", 9900), _plan(w, "Pro", 14900)
    account, row = _started(w, basic, reference="K-1")
    _, large = _started(w, pro, account, reference="K-2")
    asked = ({"subscription": row.uuid, "plan": pro.slug}, {"subscription": large.uuid, "plan": basic.slug})
    shown = _preview(account, *asked)
    change = _ask(account, *asked, version=shown["version"])
    bill, due = change.invoice, _part(row, 5000)
    assert (change.state, _plan_of(row), _plan_of(large)) == ("unpaid", ("Basic", 1), ("Pro", 1)), "nothing yet"
    assert (bill.state, bill.total_amount, bill.lines.count(), bill.due_on >= account.issuer.local_day()) == \
        ("issued", due, 1, True), f"one bill for what is dearer: {bill.total_amount} {due}"
    assert (shown["bills"][0]["total_amount"], shown["card_only"], shown["expires_at"] is not None) == (due, True, True), \
        f"as the preview said: {shown}"
    assert bt.fresh(row).to_dict("customer")["changes"][0]["pay_invoice"] == bill.uuid, "and it says what to pay"
    assert _pay(w, sandbox, bill).status == "succeeded", "paid"
    change = bt.fresh(change)
    assert (_plan_of(row), _plan_of(large), change.state) == (("Pro", 1), ("Pro", 1), "waiting"), \
        f"the dearer one starts and the cheaper one waits: {change.counts()}"
    told = BillingEvent.objects.filter(account=account, kind="subscription.changed")
    assert [event.data["subscription"] for event in told] == [row.pk], "a project hears it once, when it starts"
    paid = bt.fresh(bill)
    assert (paid.shown_status(), paid.pay_by) == ("paid", None), "it is a bill like any other now"
    end = bt.fresh(row).period_end
    w.run(account, end.isoformat())
    amounts = sorted(line.net_amount for line in _bills(account)[-1].lines.all())
    assert amounts == [9900, 14900] and _plan_of(large) == ("Basic", 1), f"no difference is billed again: {amounts}"
    bt.assert_books(account)


@th.django_unit_test("offer: only one card payment of all of it is taken")
def test_how_it_is_paid(opts):
    from mojo.apps.billing.services import attempts, payments
    w, sandbox = _world(opts, "po-how", bank_transfer_min_amount=0)
    account, row = _started(w, _plan(w, "Basic", 9900))
    w.pay(account, 50000)
    bill = _ask(account, {"subscription": row.uuid, "plan": _plan(w, "Pro", 14900).slug}).invoice
    account = bt.fresh(account)
    for why, call in (
            ("a part", lambda: w.start(bill, amount=bill.total_amount - 1)),
            ("a bank debit", lambda: w.start(bill, pay_with="bank_debit")),
            ("a transfer", lambda: w.start(bill, transfer=True)),
            ("a check", lambda: w.pay(account, bill.total_amount, bill)),
            ("the account's credit", lambda: payments.use_credit(bill, 10, key=bt.new_key()))):
        assert bt.refusal(call) is not None, f"{why} must be refused"
    assert attempts.allowed(bill, bill.total_amount) == ["card"], "a card"
    assert (bt.fresh(bill).balance_amount, bt.fresh(account).credit_amount) == (bill.total_amount, 50000), "nothing was used"
    bank = w.save_method(sandbox, account, "bank")
    assert bt.refusal(w.start, bill, method=bank.uuid) is not None, "nor a saved bank account"
    card = w.save_method(sandbox, account)
    paid = w.start(bill, method=card.uuid)
    assert paid.status == "succeeded" and _plan_of(row)[0] == "Pro", f"a saved card does it: {paid.status}"
    bt.assert_books(account)


@th.django_unit_test("offer: undone, replaced, too late, voided or credited, it is over and its bill with it")
def test_over(opts):
    from mojo.apps.billing.services import attempts, credits, invoices, plan_changes, subscriptions
    w, _ = _world(opts, "po-over")
    basic, pro, top = _plan(w, "Basic", 9900), _plan(w, "Pro", 14900), _plan(w, "Top", 19900)

    def run(account, change):
        _late(change.invoice)
        w.run(account, account.issuer.local_day().isoformat())
    ways = {
        "undone": lambda account, change: plan_changes.undo(change, key=bt.new_key()),
        "replaced": lambda account, change: _ask(
            account, {"subscription": change.items.get().subscription.uuid, "plan": top.slug}),
        "too late": run,
        "voided": lambda account, change: invoices.void(change.invoice, "x", key=bt.new_key()),
        "credited": lambda account, change: credits.credit(change.invoice, "x", key=bt.new_key()),
        "ended by staff": lambda account, change: subscriptions.cancel(
            change.items.get().subscription, key=bt.new_key())}
    for why, end in ways.items():
        account, row = _started(w, basic)
        change = _ask(account, {"subscription": row.uuid, "plan": pro.slug})
        open_payment = w.start(change.invoice)
        if why == "credited":
            part = [{"line": change.invoice.lines.get().pk, "amount": 1}]
            assert bt.refusal(lambda: attempts.run(lambda: credits.credit(
                change.invoice, "x", part, key=bt.new_key()))) == "wrong_state", "a part of an offer makes no sense"
        attempts.run(lambda: end(account, bt.fresh(change)))
        change, bill = bt.fresh(change), bt.fresh(change.invoice)
        assert (change.state, _plan_of(row)[0], bill.pay_by) == ("canceled", "Basic", None), f"{why}: {change.state}"
        assert bill.balance_amount == 0 and bill.state == ("issued" if why == "credited" else "void"), f"{why}: {bill.state}"
        assert bt.fresh(open_payment).status == "canceled", f"{why}: the open payment is closed first"
        assert bt.refusal(w.start, bill) is not None, f"{why}: nobody can pay it any more"
        bt.assert_books(account)


@th.django_unit_test("offer: money that comes too late is the account's credit, and nothing changes")
def test_late(opts):
    from mojo.apps.billing.services import attempts
    w, sandbox = _world(opts, "po-late")
    basic, pro = _plan(w, "Basic", 9900), _plan(w, "Pro", 14900)
    account, row = _started(w, basic)
    change = _ask(account, {"subscription": row.uuid, "plan": pro.slug})
    attempt = w.start(change.invoice)
    _late(change.invoice)
    assert bt.refusal(w.start, bt.fresh(change.invoice)) is not None, "no payment starts after it"
    sandbox.complete(attempt.provider_ref, "succeeded")
    assert attempts.sync(attempt).status == "succeeded", "but one that was open went through"
    bill = bt.fresh(change.invoice)
    assert (bt.fresh(change).state, _plan_of(row)[0]) == ("canceled", "Basic"), "the offer is over"
    assert (bill.credited_amount, bt.fresh(account).credit_amount) == (bill.total_amount, bill.total_amount), \
        f"all of it is theirs: {bill.credited_amount} {bt.fresh(account).credit_amount}"
    w.run(account, account.issuer.local_day().isoformat())
    bt.assert_books(account)


@th.django_unit_test("offer: a payment starts at least 30 minutes before the end, or not at all")
def test_last_half_hour(opts):
    from mojo.apps.billing.services import attempts
    from mojo.helpers import dates
    w, _ = _world(opts, "po-last")
    account, row = _started(w, _plan(w, "Basic", 9900))
    change = _ask(account, {"subscription": row.uuid, "plan": _plan(w, "Pro", 14900).slug})
    for minutes, ways in ((32, ["card"]), (29, [])):
        type(change.invoice).objects.filter(pk=change.invoice.pk).update(
            pay_by=dates.utcnow() + datetime.timedelta(minutes=minutes))
        bill = bt.fresh(change.invoice)
        assert attempts.allowed(bill, bill.total_amount) == ways, f"{minutes} minutes before"
    assert bt.refusal(w.start, bill) is not None and bt.fresh(change).state == "unpaid", "too late, and not over yet"


@th.django_unit_test("offer: a change that waits stays until the offer is paid")
def test_replaces_when_paid(opts):
    from mojo.apps.billing.services import plan_changes
    w, sandbox = _world(opts, "po-keep")
    basic, pro, small = _plan(w, "Basic", 9900), _plan(w, "Pro", 14900), _plan(w, "Small", 4900)
    account, row = _started(w, basic)
    ends = _ask(account, {"subscription": row.uuid, "ends": True})
    end = bt.fresh(row).ends_on
    asked = {"subscription": row.uuid, "plan": pro.slug}
    shown = _preview(account, asked)
    assert end == bt.fresh(row).period_end and shown["replaces"][0]["ends"] is True, f"the preview says so: {shown['replaces']}"
    offer = _ask(account, asked)
    assert (bt.fresh(row).ends_on, bt.fresh(ends).state) == (end, "waiting"), "the end holds"
    plan_changes.undo(offer, key=bt.new_key())
    assert bt.fresh(row).ends_on == end, "also when nobody pays"
    _pay(w, sandbox, _ask(account, asked).invoice)
    row = bt.fresh(row)
    assert (row.ends_on, row.plan.name, bt.fresh(ends).state) == (None, "Pro", "canceled"), "and goes when it is paid"
    down = _ask(account, {"subscription": row.uuid, "plan": small.slug})
    assert down.state == "waiting" and down.invoice is None, "a cheaper one needs no bill"
    bt.assert_books(account)


@th.django_unit_test("offer: when no card can pay it, it starts with the next period")
def test_no_card(opts):
    from mojo.apps.billing.models import IssuerProfile
    w, _ = _world(opts, "po-nocard", card_max_amount=1000)
    basic, pro = _plan(w, "Basic", 9900), _plan(w, "Pro", 14900)
    account, row = _started(w, basic)
    asked, before = {"subscription": row.uuid, "plan": pro.slug}, len(_bills(account))
    shown = _preview(account, asked)
    assert not shown["card_only"] and [bill["total_amount"] for bill in shown["bills"]] == [14900], f"{shown['bills']}"
    assert shown["groups"][0]["starts_on"] == bt.fresh(row).period_end.isoformat(), f"{shown['groups']}"
    change = _ask(account, asked, version=shown["version"])
    assert (change.state, change.invoice, len(_bills(account))) == ("waiting", None, before), "and leaves no bill"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(upgrade_when="now")
    account = bt.fresh(account)
    change = _ask(account, asked)
    assert (change.state, _plan_of(row)[0]) == ("done", "Pro"), "a business can let it start without a payment"
    end = bt.fresh(row).period_end
    due = change.items.get().net_amount
    w.run(account, end.isoformat())
    assert _bills(account)[-1].total_amount == 14900 + due, "then it is on the next bill"
    bt.assert_books(account)


@th.django_unit_test("offer: a preview saves nothing and leaves an open payment alone")
def test_preview(opts):
    from mojo.apps.billing.models import BillingEvent, SubscriptionChange
    w, _ = _world(opts, "po-look")
    basic, pro, top = _plan(w, "Basic", 9900), _plan(w, "Pro", 14900), _plan(w, "Top", 19900)
    account, row = _started(w, basic)
    offer = _ask(account, {"subscription": row.uuid, "plan": pro.slug})
    paying = w.start(offer.invoice)

    def stored():
        return (bt.fresh(row).revision, bt.fresh(account).revision, bt.fresh(offer).revision, bt.fresh(offer.invoice).revision,
                bt.fresh(paying).status, SubscriptionChange.objects.filter(account=account).count(),
                BillingEvent.objects.filter(account=account).count(), len(_bills(account)))
    before = stored()
    shown = _preview(account, {"subscription": row.uuid, "plan": top.slug})
    assert stored() == before, f"{before} became {stored()}"
    assert shown["replaces"][0]["to"]["name"] == "Pro" and shown["bills"][0]["total_amount"] == _part(row, 10000), f"{shown}"
    assert [bill["total_amount"] for bill in shown["bills"][1:]] == [19900], f"then the usual bill: {shown['bills']}"
    refused = _preview(account, {"subscription": row.uuid, "plan": "nope"})
    assert refused["refused"] == [{"subscription": row.uuid, "reference": "", "reason": "Plan not found"}] and \
        not refused["bills"], f"{refused}"
    private = w.plan(29900, slug=f"{w.name}private")
    assert _preview(account, {"subscription": row.uuid, "plan": private.slug})["refused"], "only plans for customers"
    own = {"subscription": row.uuid, "custom_unit_amount": 1}
    assert bt.refusal(_ask, account, own) == "invalid_field", "no price of their own"


@th.django_unit_test("offer: its tax is worked out before anybody agrees, and in an outage nothing is saved")
def test_tax(opts):
    from mojo.apps.billing.models import SubscriptionChange
    w = bt.World(opts, "po-tax", tax="fake", timezone=_noon(), auto_issue_days=0, customer_can_change=True)
    basic, pro = _plan(w, "Basic", 10000), _plan(w, "Pro", 20000)
    account, row = _started(w, basic, w.account(mode="test", billing_address={"country": "XB"}))
    asked = {"subscription": row.uuid, "plan": pro.slug}
    shown, net = _preview(account, asked), _part(row, 10000)
    first = shown["bills"][0]
    assert (first["total_amount"] - first["tax_amount"], first["plus_tax"]) == (net, False) and first["tax_amount"], f"{first}"
    assert shown["bills"][1]["plus_tax"] and shown["bills"][1]["tax_amount"] is None, f"no service is asked for later: {shown}"
    before = len(_bills(account))
    w.tax.fail_next("calculate", "timeout_before")
    assert _preview(account, asked)["bills"][0]["plus_tax"] is True, "the preview still works in an outage"
    w.tax.fail_next("calculate", "timeout_before")
    assert bt.refusal(_ask, account, asked) in ("tax_unavailable", "tax_problem"), "but it cannot be agreed to"
    left = len(_bills(account)), SubscriptionChange.objects.filter(account=account).count()
    assert left == (before, 0), f"nothing is left: {left}"
    change = _ask(account, asked, version=shown["version"])
    assert change.invoice.total_amount == first["total_amount"], "then as shown"
    bt.assert_books(account)


@th.django_unit_test("offer: automatic payment leaves it alone, and does not stop at the new price")
def test_autopay(opts):
    from mojo.apps.billing.services import autopay
    w, sandbox = _world(opts, "po-auto")
    basic, top = _plan(w, "Basic", 1000), _plan(w, "Top", 50000)
    account, row = _started(w, basic)
    w.save_method(sandbox, account)
    w.agree(account)
    offer = _ask(account, {"subscription": row.uuid, "plan": top.slug})
    assert not autopay.due(offer.invoice.due_on).filter(pk=offer.invoice.pk).exists(), "it is not charged by itself"
    _pay(w, sandbox, offer.invoice)
    end = bt.fresh(row).period_end
    w.run(account, end.isoformat())
    bill = _bills(account)[-1]
    assert bill.total_amount == 50000 and not bill.is_held(), f"they agreed to that price: {bill.autopay_state!r}"
    autopay.turn_on(account, autopay.text(account)[1], max_amount=60000, today=account.issuer.local_day())
    shown = _preview(bt.fresh(account), {"subscription": row.uuid, "quantity": 2}, today=end)
    assert shown["over_limit"] is True, f"over their own limit it would wait: {shown}"


@th.django_unit_test("offer: paid and undone at the same moment, one of them wins")
def test_race(opts):
    from mojo.apps.billing.services import attempts, plan_changes
    w, sandbox = _world(opts, "po-race")
    basic, pro = _plan(w, "Basic", 9900), _plan(w, "Pro", 14900)
    account, row = _started(w, basic)
    change = _ask(account, {"subscription": row.uuid, "plan": pro.slug})
    attempt = w.start(change.invoice)
    sandbox.complete(attempt.provider_ref, "succeeded")
    bt.at_once(2, lambda i: attempts.sync(attempt).status if i else attempts.run(
        lambda: plan_changes.undo(change, key=bt.new_key())).state)
    assert (bt.fresh(change).state, _plan_of(row)[0]) == ("done", "Pro"), \
        f"what was paid for starts: {bt.fresh(change).state} {_plan_of(row)}"
    bt.assert_books(account)


@th.django_unit_test("offer: days that are not billed yet stay on the old plan, and the difference is paid now")
def test_not_billed(opts):
    w, sandbox = _world(opts, "po-unbilled")
    basic, pro = (_plan(w, name, price, calendar_month=True) for name, price in (("Basic", 9900), ("Pro", 14900)))
    account = w.account(mode="test")
    today = account.issuer.local_day()
    row = w.subscribe(account, basic, (today - datetime.timedelta(days=10)).isoformat())
    offer = _ask(account, {"subscription": row.uuid, "plan": pro.slug})
    assert offer.state == "unpaid" and offer.invoice.total_amount > 0, "it is an offer like any other"
    _pay(w, sandbox, offer.invoice)
    assert _plan_of(row)[0] == "Pro", "and starts when it is paid"
    following = offer.items.get().charge_end
    w.run(account, following.isoformat())
    lines = [line for bill in _bills(account) if bill.pk != offer.invoice_id for line in bill.lines.all()]
    found = sorted((line.period_start, line.title) for line in lines)
    assert {title for start, title in found if start < following} == {"Basic"} and found[-1] == (following, "Pro"), \
        f"the difference is not billed a second time: {found}"
    bt.assert_books(account)


@th.django_unit_test("offer: while its payment has no result, what comes next for its subscriptions waits")
def test_no_answer(opts):
    from mojo.apps.billing.models import InvoiceLine
    w, sandbox = _world(opts, "po-silent")
    basic, pro, small = _plan(w, "Basic", 9900), _plan(w, "Pro", 14900), _plan(w, "Small", 4900)
    # Each subscription: what waits before the offer, what the offer says, and what comes of it when
    # it was paid and when it was not. The last one is not in the offer.
    cases = {
        "dearer": (None, {"plan": pro}, ("active", 14900), ("active", 9900)),
        "ends no more": ({"ends": True}, {"plan": pro}, ("active", 14900), ("ended", None)),
        "cheaper no more": ({"plan": small}, {"plan": pro}, ("active", 14900), ("active", 4900)),
        "cheaper": (None, {"plan": small}, ("active", 4900), ("active", 9900)),
        "ends": (None, {"ends": True}, ("ended", None), ("active", 9900)),
        "starts that day": (None, {"plan": pro}, ("active", 14900), ("active", 9900)),
        "another": (None, None, ("active", 9900), ("active", 9900))}

    def ask(account, rows, which):
        return _ask(account, *({"subscription": rows[name].uuid, **{
            key: getattr(value, "slug", value) for key, value in case[which].items()}}
            for name, case in cases.items() if case[which]))

    def now(rows, end):
        found = {}
        for name, row in rows.items():
            lines = list(InvoiceLine.objects.filter(subscription=row, period_start=end).values_list("net_amount", flat=True))
            assert len(lines) < 2, f"{name} is billed twice: {lines}"
            found[name] = (bt.fresh(row).state, *(lines or [None]))
        return found
    for result in ("paid", "not paid", "held"):
        account, rows = w.account(mode="test"), {}
        for name in cases:
            if name != "starts that day":
                _, rows[name] = _started(w, basic, account)
        end = rows["dearer"].period_end
        rows["starts that day"] = w.subscribe(account, basic, end.isoformat(), today=account.issuer.local_day())
        ask(account, rows, 0)
        offer = ask(account, rows, 1)
        attempt = w.start(offer.invoice)
        if result != "not paid":
            sandbox.complete(attempt.provider_ref, "succeeded")
        if result == "held":        # not what the provider has, so a person looks at it
            sandbox.change(attempt.provider_ref, amount=1)
            w.run(account, end.isoformat())
            found, right = now(rows, end), {name: case[3] for name, case in cases.items()}
            assert (bt.fresh(attempt).status, found) == ("held", right), f"nothing waits for that person: {found}"
            continue
        sandbox.fail_next("get_payment", "timeout_before")
        assert bt.refusal(w.run, account, end.isoformat()) == "provider_unavailable", "nobody can tell yet"
        found = now(rows, end)
        assert bt.fresh(offer).state == "unpaid" and found.pop("another") == ("active", 9900), \
            f"one that is not in the offer is billed as ever: {found}"
        assert set(found.values()) == {("active", None)}, f"the others go on, and are billed later: {found}"
        w.run(account, end.isoformat())
        found, right = now(rows, end), {name: case[2 if result == "paid" else 3] for name, case in cases.items()}
        assert found == right, f"{result}: then each has what was agreed: {found}"
        bills = len(_bills(account))
        w.run(account, end.isoformat())
        assert len(_bills(account)) == bills, "once"
        bt.assert_books(account)


@th.django_unit_test("offer: it counts from the billed price, and unbilled days keep the price it counted from")
def test_price_changed(opts):
    from mojo.apps.billing.services import plans
    (w, sandbox), prices = _world(opts, "po-price"), (("Basic", 9900), ("Pro", 14900))
    for then in (12900, 7900):
        basic, pro = (w.plan(price, name=name, customer_can_choose=True) for name, price in prices)
        account, row = _started(w, basic)
        plans.add_price(basic, "USD", then, row.starts_on.isoformat())
        asked = {"subscription": row.uuid, "plan": pro.slug}
        shown, bill = _preview(account, asked), _ask(account, asked).invoice
        assert (shown["bills"][0]["total_amount"], bill.total_amount) == (_part(row, 5000),) * 2, \
            f"9900 was billed, and not {then}: {shown['bills'][0]} {bill.total_amount}"
        _pay(w, sandbox, bill)
        assert _plan_of(row)[0] == "Pro", "paid"
        bt.assert_books(account)

        basic, pro = (w.plan(price, name=name, customer_can_choose=True, calendar_month=True) for name, price in prices)
        account = w.account(mode="test")
        row = w.subscribe(account, basic, account.issuer.local_day().replace(day=1).isoformat())
        offer = _ask(account, {"subscription": row.uuid, "plan": pro.slug})
        _pay(w, sandbox, offer.invoice)
        plans.add_price(basic, "USD", then, "2020-01-01")
        w.run(account, offer.items.get().charge_end.isoformat())
        found = {line.unit_amount for bill in _bills(account) for line in bill.lines.all() if line.title == "Basic"}
        assert found == {9900}, f"the days before the next period, not at {then}: {found}"
        bt.assert_books(account)
