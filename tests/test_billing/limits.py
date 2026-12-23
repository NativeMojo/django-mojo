"""What a business allows: which way to pay at which amount, and how long goods wait."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing.tax import NORTH

ALL = ["card", "bank_debit", "bank_transfer"]


def _world(opts, name, **issuer):
    w = bt.World(opts, name, **issuer)
    return w, w.provider(), w.account(mode="test")


def _set(w, **fields):
    """The business changes its rules, also for the bills that are out already."""
    type(w.issuer).objects.filter(pk=w.issuer.pk).update(**{
        "card_max_amount": None, "bank_debit_max_amount": None, "bank_transfer_min_amount": None, **fields})


@th.django_unit_test("limits: each way to pay, at its limit and past it")
def test_each_limit(opts):
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "lim-each")
    bill = w.issued(account, 10000)
    for why, rules, expected in (
            ("without rules a transfer is not offered", {}, ALL[:2]),
            ("cards up to this much", {"card_max_amount": 10000}, ALL[:2]),
            ("not more", {"card_max_amount": 9999}, ["bank_debit"]),
            ("0 is never", {"card_max_amount": 0, "bank_debit_max_amount": 0}, []),
            ("debits up to this much", {"bank_debit_max_amount": 10000}, ALL[:2]),
            ("not more", {"bank_debit_max_amount": 9999}, ["card"]),
            ("transfers from this much", {"bank_transfer_min_amount": 10000}, ALL),
            ("not less", {"bank_transfer_min_amount": 10001}, ALL[:2]),
            ("0 is always", {"bank_transfer_min_amount": 0}, ALL),
            ("and nothing else", {"card_max_amount": 0, "bank_debit_max_amount": 0, "bank_transfer_min_amount": 0},
             ALL[2:])):
        _set(w, **rules)
        found = attempts.allowed(bt.fresh(bill), 10000)
        assert found == expected, f"{why}: {rules} gives {found}"
        assert (bt.fresh(bill).ways_to_pay(), bt.fresh(bill).payable_online()) == (expected, bool(expected)), \
            f"{why}: the buttons"
        page = [way for way in expected if way != "bank_transfer"]
        for fields, possible in (({}, page), ({"embedded": True}, page),
                                 ({"transfer": True}, "bank_transfer" in expected)):
            before = len(sandbox.calls())
            if possible:
                methods = sandbox.payment(w.start(bill, **fields).provider_ref).get("methods")
                assert methods == (None if fields.get("transfer") else page), f"{why}: {fields} offers {methods}"
                continue
            assert bt.refusal(w.start, bill, **fields) == "over_limit", f"{why}: {fields}"
            assert bt.refusal(w.start, bill, amount=10, **fields) == "over_limit", f"{why}: a part of it, {fields}"
            assert len(sandbox.calls()) == before, "nothing is started"
    _set(w, bank_transfer_min_amount=0)
    euro = w.issued(w.account(mode="test", currency="EUR"), 10000)
    assert attempts.allowed(euro, 10000) == ["card"], "only what the provider can take in this currency"


@th.django_unit_test("limits: a payment held to a card only, or to a bank debit only")
def test_one_way(opts):
    from mojo.apps.billing.models import PaymentAttempt
    w, sandbox, account = _world(opts, "lim-one")
    bill, key = w.issued(account, 10000), bt.new_key()

    def offered(attempt):
        return sandbox.payment(attempt.provider_ref).methods
    for way in ALL[:2]:
        for fields in ({}, {"embedded": True}, {"amount": 50}):
            assert offered(w.start(bill, pay_with=way, **fields)) == [way], f"only {way}, with {fields}"
    assert offered(w.start(bill)) == ALL[:2], "without the choice it is both, as before"
    sandbox.fail_next("start_payment", "timeout_before")
    assert bt.refusal(w.start, bill, key=key, pay_with="card") == "provider_unavailable", "no answer"
    again = w.start(bill, key=key, pay_with="card")
    assert offered(again) == ["card"], "asked for again, it is still only a card"
    for other in (None, "bank_debit"):
        assert bt.refusal(w.start, bill, key=key, pay_with=other) == "idempotency_conflict", f"{other} is another request"
    assert bt.fresh(again).status == "action_required", "and closes nothing"
    _set(w, card_max_amount=9999)
    tries = PaymentAttempt.objects.filter(account=account).count()
    assert bt.refusal(w.start, bill, pay_with="card") == "over_limit", "more than a card may take, though a debit can"
    assert offered(w.start(bill, pay_with="bank_debit")) == ["bank_debit"], "which it does"
    assert offered(w.start(bill, pay_with="card", amount=9999)) == ["card"], "a part is within the limit"
    card = w.save_method(sandbox, account)
    for wrong in ({"pay_with": "bank_transfer"}, {"pay_with": "cash"}, {"pay_with": ""}, {"pay_with": ["card"]},
                  {"pay_with": "card", "transfer": True}, {"pay_with": "card", "method": card.uuid}):
        assert bt.refusal(w.start, bill, **wrong) == "invalid_field", f"{wrong} means nothing"
    assert PaymentAttempt.objects.filter(account=account).count() == tries + 2, "a refused one leaves nothing"


@th.django_unit_test("limits: they count for the total with its tax")
def test_tax_counts(opts):
    w, _, _ = _world(opts, "lim-tax", tax="fixed", card_max_amount=10824, bank_debit_max_amount=0)
    bill = w.issued(w.account(mode="test", billing_address=NORTH), 10000)
    assert bill.total_amount == 10825 and bt.refusal(w.start, bill) == "over_limit", "a cent more than a card may take"
    assert bt.fresh(bill).payable_online() is False, "and there is no button"
    _set(w, card_max_amount=10825)
    assert w.start(bill).amount == 10825, "now it can be paid, all of it"


@th.django_unit_test("limits: a saved card or bank account over its limit is not charged")
def test_saved_methods(opts):
    w, sandbox, account = _world(opts, "lim-saved")
    card, bank = w.save_method(sandbox, account), w.save_method(sandbox, account, "bank")
    _set(w, card_max_amount=9999, bank_debit_max_amount=20000)
    big, small, huge = (w.issued(account, amount) for amount in (10000, 9999, 20001))
    before = sandbox.calls().count("charge_saved_method")
    for bill, method in ((big, card), (huge, card), (huge, bank)):
        assert bt.refusal(w.start, bill, method=method.uuid) == "over_limit", f"{method.kind}: {bill.total_amount}"
    assert sandbox.calls().count("charge_saved_method") == before, "and it never reaches the provider"
    assert w.start(big, method=bank.uuid).status == "submitted", "the bank account may take it"
    assert w.start(small, method=card.uuid).status == "succeeded", "and the card a smaller one"
    assert w.start(huge, amount=9999, method=card.uuid).status == "succeeded", "or a part"
    bt.assert_books(account)


@th.django_unit_test("limits: autopay with a card that is over its limit gives up, as without a card")
def test_autopay(opts):
    from mojo.apps.billing.models import BillingEvent, Invoice, PaymentAttempt
    from mojo.apps.billing.services import autopay
    w, sandbox, account = _world(opts, "lim-auto", auto_issue_days=0, terms_days=5000)
    w.save_method(sandbox, account)
    w.agree(account)
    w.subscribe(account, w.plan(9900), "2037-02-19")
    w.run(account, "2037-02-19")
    Invoice.objects.filter(account=account).update(due_on="2037-03-01")
    bill = Invoice.objects.get(account=account)
    assert autopay.will_charge(bill).isoformat() == "2037-03-01", "it will be charged"
    _set(w, card_max_amount=9899)
    bill = bt.fresh(bill)
    assert autopay.will_charge(bill) is None, "the customer is not told a day that never comes"
    w.run(account, "2037-03-01", "2037-03-02")
    failed = BillingEvent.objects.filter(account=account, kind="autopay.failed")
    assert [event.data["failure_code"] for event in failed] == ["no_method"], "they are asked to pay once"
    assert not PaymentAttempt.objects.filter(invoice=bill).exists(), "nothing was tried"


@th.django_unit_test("limits: goods wait after a bank payment, for as long as the business says")
def test_hold(opts):
    from mojo.apps.billing.models import Payment
    from mojo.apps.billing.services import attempts, invoices
    from mojo.helpers import dates
    w, sandbox, account = _world(opts, "lim-hold")

    def paid(kind):
        bill = w.issued(account)
        attempt = w.start(bill)
        sandbox.complete(attempt.provider_ref, "succeeded", method_kind=kind)
        now = dates.utcnow()
        payment = attempts.sync(attempt).payment
        wait = payment.hold_until and round((payment.hold_until - now).total_seconds() / 86400, 1)
        return bill, payment, wait
    bill, payment, wait = paid("card")
    assert wait is None and invoices.status(bill).funds_cleared is True, "a card payment needs no wait"
    bill, payment, wait = paid("bank")
    assert wait == 5 and invoices.status(bill).is_paid is True, f"5 days, and the bill is paid: {wait}"
    assert invoices.status(bill).funds_cleared is False, "but the money may still be taken back"
    Payment.objects.filter(pk=payment.pk).update(hold_until=dates.utcnow() - datetime.timedelta(seconds=1))
    assert invoices.status(bill).funds_cleared is True, "after that it is safe"
    for days, cleared in ((60, False), (0, True)):
        _set(w, bank_hold_days=days)
        bill, payment, wait = paid("bank")
        assert (wait, invoices.status(bill).funds_cleared) == (days, cleared), f"{days} days: {wait}"
    bt.assert_books(account)
