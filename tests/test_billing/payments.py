"""Money in, credit, returns and retries."""
from testit import helpers as th
from tests.test_billing import _helpers as bt


@th.django_unit_test("payment: three invoices, the rest is credit, credit pays a fourth, a return reopens all")
def test_one_payment_many_invoices(opts):
    from mojo.apps.billing.services import invoices, payments
    w = bt.World(opts, "pay-many")
    account = w.account()
    bills = [w.issued(account, 100) for _ in range(3)]
    payment = w.pay(account, 500, bills[0], (bills[1], 40), bills[2])
    assert [bt.fresh(b).balance_amount for b in bills] == [0, 60, 0], "each invoice takes its part"
    assert (payment.unused_amount, bt.fresh(account).credit_amount) == (260, 260), \
        "what is left over is the account's credit"
    fourth = w.issued(account, 200)
    payments.use_credit(fourth)
    assert invoices.status(fourth).is_paid and bt.fresh(account).credit_amount == 60, \
        "credit pays another invoice"
    bt.assert_books(account)
    payments.return_payment(payment, "Bounced")
    assert [bt.fresh(b).balance_amount for b in bills + [fourth]] == [100, 100, 100, 200], \
        "a returned payment reopens every invoice it paid, also through credit"
    assert bt.fresh(account).credit_amount == 0, "its credit is gone too"
    assert bt.refusal(payments.return_payment, payment, "again") == "wrong_state", \
        "a payment is returned once"
    bt.assert_books(account)


@th.django_unit_test("payment: money that does not fit is refused and nothing is saved")
def test_refused_amounts(opts):
    from mojo.apps.billing.models import BillingEvent, Payment
    w = bt.World(opts, "pay-bad")
    account, other = w.account(), w.account()
    bill, paid, draft, foreign = w.issued(account), w.issued(account), w.draft(account), w.issued(other)
    w.pay(account, 100, paid)
    events, rows = BillingEvent.objects.filter(account=account).count(), Payment.objects.filter(account=account).count()
    for why, code, amount, targets in (
            ("more than the invoice owes", "over_limit", 500, [(bill, 101)]),
            ("more than the payment has", "over_limit", 50, [(bill, 60)]),
            ("zero", "over_limit", 50, [(bill, 0)]),
            ("negative", "over_limit", 50, [(bill, -5)]),
            ("already paid", "over_limit", 50, [paid]),
            ("the same invoice twice for too much", "over_limit", 500, [(bill, 60), (bill, 60)]),
            ("nothing left for the second", "over_limit", 100, [bill, bill]),
            ("a draft", "wrong_state", 50, [draft]),
            ("another account's invoice", "not_found", 50, [foreign]),
            ("a payment of nothing", "invalid_field", 0, []),
            ("a negative payment", "invalid_field", -5, []),
            ("a part of a cent", "invalid_field", 10.5, []),
            ("a boolean", "invalid_field", True, []),
            ("a payment over the limit", "invalid_field", 10 ** 12 + 1, [])):
        got = bt.refusal(w.pay, account, amount, *targets)
        assert got == code, f"{why}: expected {code}, got {got}"
    assert Payment.objects.filter(account=account).count() == rows, "a refused payment left a row"
    assert BillingEvent.objects.filter(account=account).count() == events, "a refused payment left an event"
    bt.assert_books(account)


@th.django_unit_test("credit: limits, oldest payment first, back on void")
def test_credit(opts):
    from mojo.apps.billing.services import invoices, payments
    w = bt.World(opts, "credit")
    account = w.account()
    newer = w.pay(account, 50, received_on="2026-11-20")
    older = w.pay(account, 50, received_on="2026-11-01")
    bill = w.issued(account, 200)
    for bad in (0, -1, 101, 201):
        assert bt.refusal(payments.use_credit, bill, bad) == "over_limit", f"{bad} of credit must be refused"
    payments.use_credit(bill, 60)
    assert (bt.fresh(older).unused_amount, bt.fresh(newer).unused_amount) == (0, 40), \
        "the oldest payment is used first"
    invoices.void(bill, "Mistake")
    assert bt.fresh(account).credit_amount == 100, "voiding gives the credit back"
    assert (bt.fresh(older).unused_amount, bt.fresh(newer).unused_amount) == (50, 50), \
        "each payment gets its own money back"
    assert bt.refusal(payments.use_credit, w.draft(account), 10) == "wrong_state", "a draft cannot be paid"
    bt.assert_books(account)


@th.django_unit_test("return: payment money and credit from one payment are taken back separately")
def test_return_keeps_kinds_apart(opts):
    from mojo.apps.billing.services import invoices, payments
    w = bt.World(opts, "kinds")
    account = w.account()
    bill = w.issued(account, 100)
    first = w.pay(account, 100, (bill, 60))
    payments.use_credit(bill, 40)
    payments.return_payment(first, "Bounced")
    bt.assert_books(account)
    second = w.pay(account, 30, bill)
    assert bt.refusal(invoices.void, bill, "x") == "wrong_state", \
        "the second payment's money is still on the invoice, so a void would strand it"
    payments.return_payment(second, "Bounced")
    invoices.void(bill, "Now empty")
    bt.assert_books(account)


@th.django_unit_test("lines: halves round up, exactly")
def test_line_amounts(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "lines")
    account = w.account()

    def total(*lines):
        return invoices.create_invoice(account, [{"quantity": q, "unit_amount": u} for q, u in lines]).total_amount
    assert total((1.15, 10)) == 12, "1.15 x 10 is 11.5, which rounds to 12 and never to 11"
    assert total(("0.5", 1)) == 1 and total((0.1, 4)) == 0, "a half goes up and less goes down"
    assert total((1.15, 10), (3, 1000)) == 3012, "the total is the sum of the rounded lines"
    for bad in ([], None, {}, "x", [5], [{"quantity": 1}], [{"unit_amount": 5}],
                [{"quantity": 0, "unit_amount": 5}], [{"quantity": -1, "unit_amount": 5}],
                [{"quantity": 1, "unit_amount": 5.5}], [{"quantity": True, "unit_amount": 5}],
                [{"quantity": "NaN", "unit_amount": 5}], [{"quantity": 0.00001, "unit_amount": 5}],
                [{"quantity": 1, "unit_amount": -5}], [{"quantity": 1, "unit_amount": 5, "discount": 1}],
                [{"quantity": 2, "unit_amount": 10 ** 12}],
                [{"quantity": 1, "unit_amount": 10 ** 12}] * 2,
                [{"quantity": 1, "unit_amount": 5, "detail": []}],
                [{"quantity": 1, "unit_amount": 5, "detail": {"a": "x" * 5000}}],
                [{"quantity": 1, "unit_amount": 5, "detail": {"a": float("nan")}}]):
        assert bt.refusal(invoices.create_invoice, account, bad) == "invalid_field", f"lines {bad!r} must be refused"


@th.django_unit_test("currency: two accounts for one customer never mix, and yen has no cents")
def test_currencies(opts):
    from mojo.apps.billing.services import invoices, payments
    w = bt.World(opts, "money")
    group = w.group()
    usd, eur = w.account(group), w.account(group, currency="EUR")
    assert usd.pk != eur.pk, "each currency has its own account"
    dollars, euros = w.issued(usd, 100), w.issued(eur, 200)
    assert (dollars.currency, euros.currency) == ("USD", "EUR"), "an invoice takes its account's currency"
    assert bt.refusal(w.pay, eur, 100, dollars) == "not_found", "euros cannot pay a dollar invoice"
    assert w.pay(eur, 500, euros).currency == "EUR", "a payment takes its account's currency"
    assert (bt.fresh(usd).credit_amount, bt.fresh(eur).credit_amount) == (0, 300), "credit stays apart"
    assert bt.refusal(payments.use_credit, dollars) == "over_limit", "euro credit cannot pay dollars"
    yen = w.account(group, issuer=w.new_issuer(currency="JPY", timezone="Asia/Tokyo"))
    assert yen.currency == "JPY", "the issuer's currency is the default"
    bill = invoices.issue(invoices.create_invoice(yen, [
        {"quantity": 1.5, "unit_amount": 333}, {"quantity": 3, "unit_amount": 1000}]))
    assert bill.total_amount == 3500, "499.5 yen rounds to a whole yen"
    w.pay(yen, 3500, bill)
    assert invoices.status(bill).is_paid and invoices.status(bill).currency == "JPY", "3500 yen pays it"
    for account in (usd, eur, yen):
        bt.assert_books(account)


@th.django_unit_test("retry: one request ID makes one payment")
def test_retry(opts):
    from mojo.apps.billing.models import BillingEvent, Payment
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "retry")
    account = w.account()
    bill, key = w.issued(account), bt.new_key()
    made = bt.at_once(4, lambda n: w.pay(account, 100, bill, key=key).pk)
    assert len(set(made)) == 1, f"the same request four times at once made {made}"
    assert Payment.objects.filter(account=account).count() == 1, "one payment is stored"
    assert BillingEvent.objects.filter(account=account, kind="payment.cleared").count() == 1, "with one event"
    assert w.pay(account, 100, bill, key=key, expected_revision=1).pk == made[0], \
        "a retry with the old revision gets the first result"
    assert bt.refusal(w.pay, account, 99, bill, key=key) == "idempotency_conflict", \
        "the same request ID with another amount is refused"
    hold = "2099-01-01T00:00:00Z"
    one, two, key = w.issued(account), w.issued(account), bt.new_key()
    w.pay(account, 50, (one, 5), key=key, hold_until=hold)
    for why, targets, fields in (("other invoices", [(two, 5)], {"hold_until": hold}), ("no hold", [(one, 5)], {})):
        assert bt.refusal(w.pay, account, 50, *targets, key=key, **fields) == "idempotency_conflict", \
            f"the same request ID with {why} is refused"
    key = bt.new_key()
    invoices.write_off(one, "x", key=key)
    for why, call, row in (("another invoice", invoices.write_off, two), ("another action", invoices.void, one)):
        assert bt.refusal(call, row, "x", key=key) == "idempotency_conflict", \
            f"the same request ID for {why} is refused"
    assert bt.fresh(two).balance_amount == 100, "and nothing happens to the other invoice"
    late, key = w.issued(account), bt.new_key()
    assert bt.refusal(w.pay, account, 100, (late, 500), key=key) == "over_limit", "too much is refused"
    assert w.pay(account, 100, late, key=key).amount == 100, "a refused request ID can be used again"
    assert bt.refusal(w.pay, account, 5, key="not-a-uuid") == "invalid_field", "a request ID is a UUID"
    assert bt.refusal(w.pay, account, 5, key="") == "idempotency_key_required", "a payment needs one"
    bt.assert_books(account)


@th.django_unit_test("two payments at once for one invoice: only one can pay it")
def test_paid_once(opts):
    w = bt.World(opts, "once")
    account = w.account()
    bill = w.issued(account)
    got = bt.at_once(4, lambda n: w.pay(account, 100, bill).amount)
    assert sorted(map(str, got)) == ["100"] + ["over_limit"] * 3, f"got {got}"
    bt.assert_books(account)


@th.django_unit_test("revisions: the account's rises with its credit, not with its invoices")
def test_account_revision(opts):
    w = bt.World(opts, "rev")
    account = w.account()
    bill = w.issued(account)
    assert bt.fresh(account).revision == 1, "creating invoices must not refuse the bookkeeper's payment"
    assert bt.refusal(w.pay, account, 100, bill, expected_revision=2) == "record_changed", \
        "a payment checks the account's revision"
    w.pay(account, 100, bill, expected_revision=1)
    assert bt.fresh(account).revision == 2, "a payment raises it"
    assert bt.refusal(w.pay, account, 5, expected_revision=1) == "record_changed", \
        "a second tab with the old revision is refused"
