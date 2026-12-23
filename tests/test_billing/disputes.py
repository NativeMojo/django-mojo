"""What happens to the money when a customer's bank takes a payment back, and when it loses."""
from testit import helpers as th
from tests.test_billing import _helpers as bt


def _world(opts, name, **issuer):
    w = bt.World(opts, name, **issuer)
    return w, w.provider(), w.account(mode="test")


def _kinds(account, since=0):
    from mojo.apps.billing.models import BillingEvent
    return list(BillingEvent.objects.filter(account=account).order_by("pk").values_list("kind", flat=True))[since:]


def _paid(w, sandbox, bill, kind="card"):
    from mojo.apps.billing.services import attempts
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "succeeded", method_kind=kind)
    return attempts.sync(attempt)


def _read(attempt):
    """Read it again, twice, because nothing may move twice. Returns how the payment is now."""
    from mojo.apps.billing.models import Payment
    from mojo.apps.billing.services import attempts
    for _ in range(2):
        assert not attempts.sync(attempt)._problem, "nobody has to look at the webhook"
    bt.assert_books(attempt.account)
    payment = Payment.objects.get(attempt=attempt)
    return payment.state, payment.returned_amount, payment.shortfall_amount


def _owes(bill):
    row = bt.fresh(bill)
    return row.shown_status(), row.balance_amount


@th.django_unit_test("returned debit, case 4: 220.00 comes back on day 3")
def test_returned_debit(opts):
    from mojo.apps.billing.models import BillingEvent, Dispute
    from mojo.apps.billing.services import autopay, notices
    w, sandbox, account = _world(opts, "dis-debit")
    w.save_method(sandbox, account, "bank")
    w.agree(account)
    bill = w.issued(account, 22000)
    attempt, before = _paid(w, sandbox, bill, "bank"), len(_kinds(account))
    sandbox.complete(attempt.provider_ref, "returned")
    assert _read(attempt) == ("returned", 22000, 0) and _owes(bill) == ("open", 22000), "it is owed again"
    assert _kinds(account, before) == ["payment.returned", "invoice.reopened", "autopay.turned_off"], \
        f"{_kinds(account, before)}"
    row = Dispute.objects.get(account=account)
    assert (row.kind, row.status, row.amount, row.taken_amount) == ("return", "lost", 22000, 22000), f"{row.status}"
    assert autopay.find(account) is None and bt.fresh(bill).is_disputed is False, "no debit is tried again"
    said = notices._about(BillingEvent.objects.get(account=account, kind="payment.returned"))
    assert said[1]["reason"] == "Your bank took the payment back", f"the customer is told: {said}"


@th.django_unit_test("dispute, case 7: won, lost, and what became of the bill meanwhile")
def test_dispute(opts):
    from mojo.apps.incident.models import Event
    from mojo.apps.billing.models import BillingEvent, Dispute
    from mojo.apps.billing.services import invoices, notices
    from mojo.apps.billing.services.accounting import documents
    w, sandbox, _ = _world(opts, "dis-card")

    def opened():
        account = w.account(mode="test")
        bill = w.issued(account, 5000)
        attempt, before = _paid(w, sandbox, bill), len(_kinds(account))
        ref = sandbox.dispute(attempt.provider_ref)
        assert _read(attempt) == ("returned", 5000, 0) and _owes(bill) == ("open", 5000), "gone from the day it opens"
        assert bt.fresh(bill).is_disputed is True, "and it says why"
        assert _kinds(account, before) == ["dispute.opened", "payment.returned", "invoice.reopened"], \
            f"{_kinds(account, before)}"
        return account, bill, attempt, ref, before + 3
    account, bill, attempt, ref, before = opened()
    row = Dispute.objects.get(account=account)
    assert Event.objects.filter(category="billing:dispute_opened", metadata__dispute=row.pk).count() == 1, "one incident"
    event = BillingEvent.objects.get(account=account, kind="dispute.opened")
    assert (event.data["status"], event.invoice_id, event.data["due_at"][:4]) == ("open", bill.pk, str(row.due_at.year)), \
        f"with the day to answer: {event.data}"
    assert notices._about(BillingEvent.objects.get(account=account, kind="payment.returned")) is None, \
        "no email: the customer asked their bank for it"
    sandbox.settle_dispute(ref, "won")
    assert _read(attempt) == ("cleared", 0, 0) and _owes(bill) == ("paid", 0), "won: paid again"
    assert _kinds(account, before) == ["payment.return_reversed", "invoice.paid", "dispute.closed"], \
        f"{_kinds(account, before)}"
    row = bt.fresh(row)
    assert (row.status, row.taken_amount, bt.fresh(bill).is_disputed) == ("won", 0, False) and row.closed_at, "over"
    first = next(documents.read(BillingEvent.objects.filter(account=account, kind="payment.cleared")))
    assert (first.total_amount, [line.amount for line in first.lines]) == (-5000, [-5000]), \
        f"accounting still has one payment of 50.00: {first.lines}"

    account, bill, attempt, ref, _ = opened()
    w.pay(account, 5000, bill)
    sandbox.settle_dispute(ref, "won")
    assert _read(attempt) == ("cleared", 0, 0) and _owes(bill) == ("paid", 0), "paid again meanwhile"
    assert bt.fresh(account).credit_amount == 5000, "so it is credit"

    account, bill, attempt, ref, _ = opened()
    invoices.write_off(bill, "They will not pay")
    sandbox.settle_dispute(ref, "won")
    assert _read(attempt) == ("cleared", 0, 0) and _owes(bill) == ("paid", 0), "written off meanwhile"
    assert (bt.fresh(bill).written_off_amount, bt.fresh(account).credit_amount) == (0, 0), "it is paid after all"

    account, bill, attempt, ref, before = opened()
    sandbox.settle_dispute(ref, "lost")
    assert _read(attempt) == ("returned", 5000, 0) and _owes(bill) == ("open", 5000), "lost: nothing more moves"
    assert _kinds(account, before) == ["dispute.closed"] and bt.fresh(bill).is_disputed is False, "and it is over"

    account = w.account(mode="test")
    bill = w.issued(account, 5000)
    attempt = _paid(w, sandbox, bill)
    sandbox.complete(attempt.provider_ref, "refunded", 2000)
    ref = sandbox.dispute(attempt.provider_ref, 3000)
    assert _read(attempt) == ("returned", 3000, 2000) and _owes(bill) == ("part_paid", 3000), "after a refund, the rest"
    sandbox.settle_dispute(ref, "won")
    assert _read(attempt) == ("cleared", 0, 2000) and _owes(bill) == ("paid", 0), \
        "won: the bill first, and what staff sent back is still short"


@th.django_unit_test("dispute: a bank's question moves nothing until it takes the money")
def test_question_moves_nothing(opts):
    from mojo.apps.billing.models import Dispute
    w, sandbox, account = _world(opts, "dis-ask")
    bill = w.issued(account, 5000)
    attempt, before = _paid(w, sandbox, bill), len(_kinds(account))
    ref = sandbox.dispute(attempt.provider_ref, is_question=True)
    assert _read(attempt) == ("cleared", 0, 0) and _owes(bill) == ("paid", 0), "only a question"
    assert _kinds(account, before) == ["dispute.opened"] and bt.fresh(bill).is_disputed is True, "which staff answer"
    sandbox.settle_dispute(ref, "open")
    assert _read(attempt) == ("returned", 5000, 0) and _owes(bill) == ("open", 5000), "then it took the money"
    assert _kinds(account, before + 1) == ["payment.returned", "invoice.reopened"], f"{_kinds(account, before)}"
    assert Dispute.objects.filter(account=account).count() == 1, "it is the same one"


@th.django_unit_test("dispute: two on one payment, and money from it that was used as credit")
def test_two_disputes_on_one_payment(opts):
    from mojo.apps.billing.services import credits, payments
    w, sandbox, account = _world(opts, "dis-two")
    old, new = w.issued(account, 5000), w.issued(account, 1500)
    attempt = _paid(w, sandbox, old)
    credits.credit(old, "Late", lines=[{"line": old.lines.get().pk, "amount": 2000}])
    payments.use_credit(new)
    one = sandbox.dispute(attempt.provider_ref, 1000)
    assert _read(attempt) == ("cleared", 1000, 0), "the 5.00 it had left goes first"
    assert (_owes(new), _owes(old), bt.fresh(account).credit_amount) == (("part_paid", 500), ("paid", 0), 0), \
        "then what it paid last"
    two = sandbox.dispute(attempt.provider_ref, 4000)
    assert _read(attempt) == ("returned", 5000, 0), "and all of it"
    assert (_owes(new), _owes(old)) == (("open", 1500), ("open", 3000)), "both are owed"
    sandbox.settle_dispute(one, "won")
    assert _read(attempt) == ("cleared", 4000, 0), "each gives back its own"
    assert (_owes(new), _owes(old), bt.fresh(account).credit_amount) == (("part_paid", 1000), ("open", 3000), 500), \
        "5.00 on the bill it had come from, and 5.00 credit as before"
    assert bt.fresh(new).is_disputed and bt.fresh(old).is_disputed, "the other one is still open"
    sandbox.settle_dispute(two, "won")
    assert _read(attempt) == ("cleared", 0, 0) and not bt.fresh(old).is_disputed, "and now nothing is"
    assert (_owes(new), _owes(old), bt.fresh(account).credit_amount) == (("paid", 0), ("paid", 0), 500), "as it was"


@th.django_unit_test("dispute: autopay waits for the result, and a lost one ends it")
def test_autopay_pauses_then_stops(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import autopay
    for result in ("won", "lost"):
        w, sandbox, account = _world(opts, "dis-auto", auto_issue_days=0, terms_days=5000)
        w.save_method(sandbox, account)
        w.agree(account)
        w.subscribe(account, w.plan(), "2037-02-19")
        w.run(account, "2037-02-19")
        Invoice.objects.filter(account=account).update(due_on="2037-03-01")
        bill = Invoice.objects.get(account=account)
        attempt = _paid(w, sandbox, bill)
        ref = sandbox.dispute(attempt.provider_ref, 900)
        _read(attempt)
        before = len(_kinds(account))
        w.run(account, "2037-03-01", "2037-03-08")
        assert _kinds(account, before) == [] and bt.fresh(bill).balance_amount == 900, "nothing is charged or given up"
        assert autopay.find(account) is not None, "it only waits"
        sandbox.settle_dispute(ref, result)
        _read(attempt)
        assert (autopay.find(account) is None) == (result == "lost"), f"{result}: autopay"
        w.run(account, "2037-03-09")
        assert bt.fresh(bill).balance_amount == (900 if result == "lost" else 0), f"{result}: the bill"
        assert sandbox.calls().count("charge_saved_method") == 0, "the card is not charged for it again"
