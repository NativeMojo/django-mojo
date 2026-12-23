"""Money sent back to the customer: how much, by whom, and never twice."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing.tax import NORTH

SEND = bt.JOBS + "send_refund"
MAY = "refund_payments"


def _world(opts, name, **issuer):
    w = bt.World(opts, name, **{"bank_transfer_min_amount": 0, "bank_hold_days": 0, **issuer})
    return w, w.provider(), w.account(mode="test")


def _paid(w, sandbox, bill, how="card", **fields):
    """An invoice paid online by card, or with a debit or a transfer from a bank. Its payment."""
    from mojo.apps.billing.models import Payment
    from mojo.apps.billing.services import attempts
    attempt = w.start(bill, **fields)
    if how == "transfer":
        sandbox.complete(attempt.provider_ref, "transfer")
        attempt = attempts.sync(attempt)
        sandbox.fund(attempt.customer.provider_ref, attempt.amount)
    else:
        sandbox.complete(attempt.provider_ref, "succeeded", method_kind=how)
    attempts.sync(attempt)
    return Payment.objects.select_related("attempt").get(attempt=attempt)


def _credit(bill, amount):
    from mojo.apps.billing.services import credits
    return credits.credit(bt.fresh(bill), "Sent back", lines=[{"line": bill.lines.get().pk, "amount": amount}])


def _left(w, sandbox, account, amount, how="card", total=10000):
    """A payment with this much left of it, because a part of its invoice was credited."""
    bill = w.issued(account, total)
    payment = _paid(w, sandbox, bill, how)
    _credit(bill, amount)
    return bill, bt.fresh(payment)


def _refund(payment, **fields):
    from mojo.apps.billing.services import refunds
    return refunds.create(payment, **{"reason": "Late", "key": bt.new_key(), **fields})


def _job(refund):
    """Run the job that sends it. Returns the refund as it is then."""
    assert th.run_pending_jobs(func=SEND, payload={"refund": refund.pk}) == 1, "one job sends it"
    bt.assert_books(refund.account)
    return bt.fresh(refund)


def _look(refund):
    """What a webhook does: read the payment again, twice, because nothing may move twice."""
    from mojo.apps.billing.services import attempts
    for _ in range(2):
        assert not attempts.sync(refund.payment.attempt)._problem, "nobody has to look at the webhook"
    bt.assert_books(refund.account)
    return bt.fresh(refund).status


def _sweep(account):
    from mojo.apps.billing.services import refunds
    refunds.sweep(refunds.due().filter(account=account))
    bt.assert_books(account)


def _age(row, **ago):
    from mojo.helpers import dates
    type(row).objects.filter(pk=row.pk).update(created=dates.utcnow() - datetime.timedelta(**ago))


def _kinds(account, since=0):
    from mojo.apps.billing.models import BillingEvent
    return list(BillingEvent.objects.filter(account=account).order_by("pk").values_list("kind", flat=True))[since:]


def _incidents(category, refund):
    from mojo.apps.incident.models import Event
    return Event.objects.filter(category=f"billing:{category}", metadata__refund=refund.pk).count()


def _sent(sandbox, payment):
    """What the provider sent back of a payment: our uuid and the amount."""
    return [(row.reference, row.amount) for row in sandbox.payment(payment.provider_ref).refunds]


def _credit_of(account):
    return bt.fresh(account).credit_amount


@th.django_unit_test("refund, case 5: 40.00 sent back, which fails two days later")
def test_fails_later(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import invoices, notices
    from mojo.apps.billing.services.accounting import documents
    w, sandbox, account = _world(opts, "ref-late")
    bill = w.issued(account, 10000)
    payment = _paid(w, sandbox, bill)
    assert bt.refusal(_refund, payment) == "over_limit", "a paid bill has to be credited first"
    _credit(bill, 4000)
    assert _credit_of(account) == 4000, "the credit note gives credit"
    before = len(_kinds(account))
    refund = _refund(payment)
    assert (refund.amount, refund.status, refund.source, refund.reason) == (4000, "created", "staff", "Late"), \
        f"all that is left: {refund.amount} {refund.status}"
    assert _credit_of(account) == 0 and _sent(sandbox, payment) == [], "it is off the credit before anyone is asked"
    assert invoices.status(bill).funds_cleared is True, "case 13g: what is left of the bill is still paid for"
    refund = _job(refund)
    assert (refund.status, _sent(sandbox, payment)) == ("succeeded", [(refund.uuid, 4000)]), "sent, with our uuid"
    assert _kinds(account, before) == ["refund.started", "refund.succeeded"], f"{_kinds(account, before)}"
    event = BillingEvent.objects.get(account=account, kind="refund.succeeded")
    assert (event.payment_id, event.invoice_id, event.data["amount"], event.data["source"]) == (
        payment.pk, bill.pk, 4000, "staff"), f"which payment and bill: {event.data}"
    assert notices._about(event)[1]["amount"] == 4000, "the customer is told"
    assert _look(refund) == "succeeded" and len(_kinds(account)) == before + 2, "a webhook changes nothing"
    assert invoices.status(bill).funds_cleared is True, "and goods may leave all the time"

    sandbox.settle_refund(refund.provider_ref, "failed")
    assert _look(refund) == "failed" and _credit_of(account) == 4000, "the money is back, so it is credit again"
    assert _kinds(account, before + 2) == ["refund.failed"], f"{_kinds(account, before)}"
    assert _incidents("refund_failed", refund) == 1 and notices._about(event) is None, "staff are told, not the customer"
    posted = [(row.kind, row.total_amount, row.reason) for row in documents.read(
        BillingEvent.objects.filter(account=account, kind__in=("refund.started", "refund.failed")).order_by("pk"))]
    assert posted == [("refund", 4000, "Late"), ("refund_failed", -4000, "Late")], f"accounting: {posted}"
    again = _job(_refund(payment))
    assert (again.status, _credit_of(account)) == ("succeeded", 0), "and staff can send it again"


def _taxed(opts, name):
    """A bill of 100.00 and 8.25% tax, paid online by card."""
    w, sandbox, _ = _world(opts, name, tax="fixed")
    account = w.account(mode="test", billing_address=NORTH)
    bill = w.issued(account, 10000)
    assert (bill.tax_amount, bill.total_amount) == (825, 10825), f"{bill.tax_amount} of {bill.total_amount}"
    payment = _paid(w, sandbox, bill)
    assert sandbox.payment(payment.provider_ref).amount == 10825, "the customer pays the total, with the tax"
    return sandbox, account, bill, payment


@th.django_unit_test("refund, with tax: a part is credited with its tax, and goes back to the card")
def test_with_tax(opts):
    from mojo.apps.billing.services import invoices
    from mojo.apps.billing.services.accounting import documents
    sandbox, account, bill, payment = _taxed(opts, "ref-tax")
    note = _credit(bill, 4000)
    assert (note.tax_amount, note.total_amount) == (330, 4330), f"its tax on top: {note.tax_amount}, {note.total_amount}"
    refund = _job(_refund(payment))
    assert (refund.status, _sent(sandbox, payment)) == ("succeeded", [(refund.uuid, 4330)]), "all of it is sent back"
    assert _look(refund) == "succeeded" and _credit_of(account) == 0, "and none of it is left as credit"
    bill, payment = bt.fresh(bill), bt.fresh(payment)
    assert (bill.shown_status(), bill.tax_amount, bill.credited_amount, bill.balance_amount) == (
        "paid", 825, 4330, 0), f"the bill stays as it was issued: {bill.shown_status()} {bill.balance_amount}"
    assert (payment.refunded_amount, payment.shortfall_amount) == (4330, 0), "the note says what it was for"
    assert invoices.status(bill).funds_cleared is True, "what is left of the bill is paid for"
    posted = [(row.kind, row.total_amount, [(line.kind, line.amount) for line in row.lines])
              for row in documents.read(documents.events(account.issuer, account.mode).filter(account=account))]
    assert posted == [
        ("invoice", 10825, [("item", 10000), ("tax", 825)]), ("payment", -10825, [("applied", -10825)]),
        ("credit_note", -4330, [("item", -4000), ("tax", -330)]), ("refund", 4330, [("refunded", 4330)])], \
        f"only the bill and the note have tax in accounting: {posted}"


@th.django_unit_test("refund, with tax: one made at the provider is settled by a credit note before tax")
def test_at_the_provider_with_tax(opts):
    from mojo.apps.billing.services import attempts, invoices
    sandbox, account, bill, payment = _taxed(opts, "ref-taxout")
    sandbox.complete(payment.provider_ref, "refunded", amount=4009)
    attempts.sync(payment.attempt)
    assert (bt.fresh(payment).shortfall_amount, invoices.status(bill).funds_cleared) == (4009, False), \
        "goods wait until somebody says what it was for"
    bt.assert_books(account)
    assert _credit(bill, 3703).total_amount == 4008 and invoices.status(bill).funds_cleared is False, "a cent too little"
    assert _credit(bill, 1).total_amount == 2, "no amount gives 40.09, so one more cent is credited"
    assert (bt.fresh(payment).shortfall_amount, _credit_of(account)) == (0, 1), "the rest is credit"
    assert invoices.status(bill).funds_cleared is True, "and the goods may leave"
    bt.assert_books(account)


@th.django_unit_test("refund, case 8: after a lost answer it looks before it sends again")
def test_sent_again_looks_first(opts):
    from mojo.apps.billing.services import refunds
    w, sandbox, account = _world(opts, "ref-lost")
    for how, calls in (("timeout_after", 1), ("timeout_before", 2)):
        _, payment = _left(w, sandbox, account, 3000)
        refund, before = _refund(payment, amount=3000), sandbox.calls().count("refund")
        sandbox.fail_next("refund", how)
        assert _job(refund).status == "created" and _credit_of(account) == 0, f"{how}: nobody knows, so it stays off"
        assert not refunds.due().filter(pk=refund.pk).exists(), "a moment later it is still being sent"
        _age(refund, minutes=6)
        _sweep(account)
        refund = bt.fresh(refund)
        assert (refund.status, _sent(sandbox, payment)) == ("succeeded", [(refund.uuid, 3000)]), \
            f"{how}: sent once: {_sent(sandbox, payment)}"
        assert sandbox.calls().count("refund") == before + calls, f"{how}: and asked for {calls} times"
        assert not refunds.due().filter(pk=refund.pk).exists(), "then it is done"
    refund, before = _refund(_left(w, sandbox, account, 10)[1]), sandbox.calls().count("refund")
    sandbox.fail_next("get_payment", "timeout_before")
    assert _job(refund).status == "created" and sandbox.calls().count("refund") == before, \
        "it is not sent when the payment cannot be read"
    assert bt.fresh(refund.payment.attempt).status == "succeeded", "and the payment stays as it is"


@th.django_unit_test("refund, case 10: to get a bank transfer back, the customer has to say where to")
def test_transfer(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import credits, refunds
    from mojo.helpers import dates
    w, sandbox, account = _world(opts, "ref-wire")
    for ending in ("succeeded", "failed"):
        bill = w.issued(account, 100000)
        payment = _paid(w, sandbox, bill, "transfer")
        credits.credit(bill, "Cancelled")
        refund, before = _job(_refund(payment)), len(_kinds(account))
        assert (refund.status, _credit_of(account)) == ("action_required", 0), f"gone from our side: {refund.status}"
        assert [(row["amount"], row["status"]) for row in bt.fresh(bill).sent_back()] == [(100000, "action_required")], \
            "and the customer reads that it waits for them"
        mine = PaymentAttempt.objects.filter(pk=payment.attempt_id)
        assert not refunds.due().filter(pk=refund.pk).exists(), "it was read just now"
        sandbox.settle_refund(refund.provider_ref, ending)
        mine.update(checked_at=dates.utcnow() - datetime.timedelta(hours=7))
        _sweep(account)
        assert bt.fresh(refund).status == ending, f"without a webhook it is read every 6 hours: {ending}"
        assert _kinds(account, before) == [f"refund.{ending}"], f"{_kinds(account, before)}"
        assert _credit_of(account) == (0 if ending == "succeeded" else 100000), f"{ending}: the credit"


@th.django_unit_test("refund: never more than is left of an online payment")
def test_limit(opts):
    from mojo.apps.billing.models import Refund
    from mojo.apps.billing.services import attempts, payments
    w, sandbox, account = _world(opts, "ref-limit")
    _, payment = _left(w, sandbox, account, 4000)
    w.pay(account, 5000)
    for why, amount in (("more than is left", 4001), ("nothing", 0), ("less than nothing", -5)):
        assert bt.refusal(_refund, payment, amount=amount) == "over_limit", f"{why}, though the account has 90.00 credit"
    assert bt.refusal(_refund, payment, amount="10") == "invalid_field", "an amount is a number"
    assert bt.refusal(_refund, payment, reason=" ") == "invalid_field", "staff say why"
    assert bt.refusal(_refund, payment, expected_revision=payment.revision + 1) == "record_changed", "an old copy"
    key = bt.new_key()
    first = _refund(payment, amount=1500, key=key)
    assert _refund(payment, amount=1500, key=key).pk == first.pk, "the same request is the same refund"
    assert bt.refusal(_refund, payment, amount=1501, key=key) == "idempotency_conflict", "and no other one"
    assert Refund.objects.filter(account=account).count() == 1 and _credit_of(account) == 7500, "it counts once"
    rest = _refund(payment)
    assert (rest.amount, bt.refusal(_refund, payment)) == (2500, "over_limit"), "then what is left, and no more"
    assert [_job(row).status for row in (first, rest)] == ["succeeded", "succeeded"], "both are sent"
    for wrong in (w.pay(account, 50), w.pay(account, 50, method_kind="goodwill", reason="x")):
        assert bt.refusal(_refund, wrong) == "wrong_state", f"{wrong.method_kind} did not come from the provider"

    account = w.account(mode="test")
    bill = w.issued(account, 5000)
    payment = _paid(w, sandbox, bill)
    sandbox.complete(payment.provider_ref, "refunded", 2000)
    attempts.sync(payment.attempt)
    assert bt.refusal(_refund, payment) == "over_limit", "made at the provider, and the bill is still paid"
    _credit(bill, 2000)
    assert bt.refusal(_refund, payment) == "over_limit", "its credit note does not send the money a second time"
    _credit(bill, 1000)
    other = w.issued(account, 700)
    payments.use_credit(other)
    assert _refund(payment).amount == 300, "what paid another bill meanwhile stays"
    bt.assert_books(account)


@th.django_unit_test("refund: not while the bank could still take the money, or has taken it")
def test_before_hold_and_during_dispute(opts):
    from mojo.apps.billing.errors import BillingError
    from mojo.apps.billing.models import Payment
    from mojo.apps.billing.services import attempts
    from mojo.helpers import dates
    w, sandbox, account = _world(opts, "ref-hold", bank_hold_days=5, timezone="Pacific/Auckland")
    _, payment = _left(w, sandbox, account, 4000, "bank")
    try:
        _refund(payment)
    except BillingError as err:
        day = w.issuer.local_day(payment.hold_until).isoformat()
        assert (err.error_code, day in err.reason) == ("wrong_state", True), f"until {day}: {err.reason}"
    else:
        raise AssertionError("a bank debit can still come back")
    Payment.objects.filter(pk=payment.pk).update(hold_until=dates.utcnow())
    assert _refund(payment, amount=100).amount == 100, "after that it can go back"

    _, payment = _left(w, sandbox, account, 4000)
    question = sandbox.dispute(payment.provider_ref, 1000, is_question=True)
    attempts.sync(payment.attempt)
    assert _job(_refund(payment, amount=500)).status == "succeeded", "a question of the bank takes nothing"
    sandbox.settle_dispute(question, "open")
    attempts.sync(payment.attempt)
    assert bt.fresh(payment).unused_amount == 2500, "it took 10.00 of what was left"
    assert bt.refusal(_refund, payment, amount=1) == "dispute_open", "the bank may take the rest too"
    sandbox.settle_dispute(question, "lost")
    attempts.sync(payment.attempt)
    assert _job(_refund(payment)).amount == 2500, "when it is over, what is left can go back"


def _taken_back(sandbox, payment, amount):
    """The bank takes a transfer of this customer back, and nobody can tell which payment it was."""
    from mojo.apps.billing.models import Dispute
    from mojo.apps.billing.services import funds
    customer = payment.attempt.customer
    sandbox.take_back(customer.provider_ref, amount)
    funds.sync(customer)
    return Dispute.objects.get(account=payment.account_id, payment=None)


@th.django_unit_test("refund: not while a returned bank transfer may have been this payment")
def test_not_while_a_return_has_no_payment(opts):
    from mojo.apps.billing.services import disputes
    w, sandbox, account = _world(opts, "ref-which")
    _, card = _left(w, sandbox, account, 500)
    _, payment = _left(w, sandbox, account, 10000, "transfer")
    other = _paid(w, sandbox, w.issued(account, 10000), "transfer")
    row = _taken_back(sandbox, payment, 10000)
    assert bt.refusal(_refund, payment) == "wrong_state", "its money may be gone, and would be lost twice"
    assert bt.fresh(payment).refunded_amount == 0 and _sent(sandbox, payment) == [], "nothing is on its way"
    assert _job(_refund(card)).status == "succeeded", "a card payment cannot be meant"
    disputes.set_payment(row, other.pk)
    refund = _job(_refund(payment))
    assert (refund.amount, _sent(sandbox, payment)) == (10000, [(refund.uuid, 10000)]), "it was the other one"


@th.django_unit_test("refund: the bank takes back a transfer that was refunded, and all of it counts")
def test_refunded_and_taken_back(opts):
    from mojo.apps.billing.models import BillingEvent, Dispute
    from mojo.apps.billing.services import disputes
    from mojo.apps.billing.services.accounting import documents
    w, sandbox, _ = _world(opts, "ref-again")
    for refunded in (10000, 4000):
        account = w.account(mode="test")
        bill, payment = _left(w, sandbox, account, refunded, "transfer")
        _job(_refund(payment))
        disputes.set_payment(_taken_back(sandbox, payment, 10000), payment.pk)
        payment = bt.fresh(payment)
        assert (payment.returned_amount, payment.refunded_amount, payment.shortfall_amount) == (10000, refunded, refunded), \
            f"what went out twice is the loss: {payment.returned_amount} {payment.shortfall_amount}"
        assert bt.fresh(bill).balance_amount == 10000 - refunded, "and what was not credited is owed again"
        assert not Dispute.objects.filter(account=account, payment=None).exists(), "nothing is left to settle"
        (document,) = documents.read(BillingEvent.objects.filter(account=account, kind="payment.returned"))
        assert document.total_amount == 10000, f"accounting hears of all of it: {document}"
        bt.assert_books(account)


@th.django_unit_test("refund: two at once take the money once")
def test_two_at_once(opts):
    from mojo.apps.billing.models import Refund
    from mojo.apps.billing.services import refunds
    w, sandbox, account = _world(opts, "ref-race")
    _, payment = _left(w, sandbox, account, 4000)
    got = bt.at_once(3, lambda i: _refund(payment, amount=3000).pk)
    assert got.count("over_limit") == 2, f"only one fits: {got}"
    refund = Refund.objects.get(account=account)
    assert bt.at_once(3, lambda i: refunds.send(refund).status) == ["succeeded"] * 3, "the job and the sweep together"
    assert _sent(sandbox, payment) == [(refund.uuid, 3000)], f"sent once: {_sent(sandbox, payment)}"
    assert _kinds(account).count("refund.succeeded") == 1 and _credit_of(account) == 1000, "and told once"
    bt.assert_books(account)


@th.django_unit_test("refund: one the provider refuses is credit again")
def test_refused(opts):
    w, sandbox, account = _world(opts, "ref-no")
    _, payment = _left(w, sandbox, account, 4000)
    refund, before = _refund(payment), len(_kinds(account))
    sandbox.fail_next("refund", "method_unusable")
    refund = _job(refund)
    assert (refund.status, refund.failure_code, _credit_of(account)) == ("failed", "method_unusable", 4000), \
        f"{refund.status} {refund.failure_code}"
    assert _kinds(account, before) == ["refund.failed"] and _incidents("refund_failed", refund) == 1, "staff are told"
    calls = sandbox.calls().count("refund")
    _age(refund, minutes=6)
    _sweep(account)
    assert sandbox.calls().count("refund") == calls and _look(refund) == "failed", "and it is not sent again"


@th.django_unit_test("refund: one that cannot be sent for a day is told, and still sent")
def test_stuck_refund(opts):
    w, sandbox, account = _world(opts, "ref-stuck")
    first, second = (_refund(_left(w, sandbox, account, 1000)[1]) for _ in range(2))
    for ago, told in (({"minutes": 6}, 0), ({"hours": 25}, 1), ({"hours": 26}, 1)):
        for refund in (first, second):
            _age(refund, **ago)
        sandbox.fail_next("get_payment", "timeout_before")
        before = len(sandbox.calls())
        _sweep(account)
        assert sandbox.calls()[before:] == ["get_payment"], "a provider that does not answer is asked once in a run"
        assert [_incidents("refund_stuck", row) for row in (first, second)] == [told, told], f"after {ago}: once a day"
        assert bt.fresh(first).status == "created" and _credit_of(account) == 0, "the money stays off"
    _sweep(account)
    assert [bt.fresh(row).status for row in (first, second)] == ["succeeded", "succeeded"], "then both are sent"


@th.django_unit_test("refund: each action of a payment has its own permission")
def test_permissions(opts):
    from mojo.apps.billing.models import Refund
    w, sandbox, _ = _world(opts, "ref-who")
    group = w.group()
    account = w.account(group, mode="test")
    _, payment = _left(w, sandbox, account, 4000)
    check = w.pay(account, 100)
    path = f"payment/{payment.pk}"

    def ask(caller, **fields):
        return caller.post(path, {"refund": bt.action(payment, **{"amount": 100, "reason": "Late", **fields})})
    for who, caller, expected in (
            ("record_payments", w.staff("record_payments"), (403,)), ("manage_billing", w.staff("manage_billing"), (403,)),
            ("another group's member", w.signed_in(w.member(w.group(), MAY)), (403, 404)),
            ("another group's key", w.key(w.group(), MAY), (403, 404)),
            ("the customer", w.signed_in(w.member(group, "view_account_billing", "pay_account_billing")), (403,)),
            ("an old login", w.staff(MAY, age=1000), (440,))):
        got = ask(caller)
        assert got.status_code in expected, f"{who}: {got.status_code} {got.json}"
    assert not Refund.objects.filter(account=account).exists() and _credit_of(account) == 4100, "nothing moved"
    for who, caller in (("staff", w.staff(MAY)), ("a member of the group", w.signed_in(w.member(group, MAY))),
                        ("a key of the group", w.key(group, MAY))):
        got = ask(caller)
        assert got.status_code == 200, f"{who}: {got.status_code} {got.json}"
        data = got.json["data"]
        assert (data["id"], data["refunded_amount"], data["refunds"][0]["status"]) == (
            payment.pk, bt.fresh(payment).refunded_amount, "created"), f"{who} gets the payment: {data}"
        for what, where, body in (("return", f"payment/{check.pk}", {"return_payment": bt.action(check, reason="x")}),
                                  ("record", "payment", bt.payment_body(account, 5))):
            assert caller.post(where, body).status_code == 403, f"{who} must not {what} a payment"
        assert caller.get("refund", account=account.pk).status_code == 200, f"{who} reads refunds"
    assert Refund.objects.filter(account=account).count() == 3 and bt.fresh(check).state == "cleared", "three refunds"
    cashier = w.staff("record_payments")
    got = cashier.post(f"payment/{check.pk}", {"return_payment": bt.action(check, reason="x")})
    assert got.status_code == 200 and got.json["data"]["state"] == "returned", f"as before: {got.json}"
    got = w.staff(MAY).post(path, {"refund": bt.action(payment, reason="x", credit_note=1)})
    assert bt.answer(got) == (400, "invalid_field"), "an unknown field is not ignored"
    bt.assert_books(account)


@th.django_unit_test("refund: at the limit it waits for a second person")
def test_second_approval(opts):
    from mojo.apps.billing.models import ApprovalRequest, BillingEvent, Refund
    w, sandbox, _ = _world(opts, "ref-two", second_approval_amount=1000)
    group = w.group()
    account = w.account(group, mode="test")
    _, payment = _left(w, sandbox, account, 6000)
    asker, boss = w.signed_in(w.member(group, MAY, "approve_money")), w.key(group, "approve_money")
    path = f"payment/{payment.pk}"

    def ask(**fields):
        body = {"refund": bt.action(payment, reason="Late", **fields)}
        got = asker.post(path, body)
        assert got.status_code == 200, f"{got.json}"
        found = got.json["data"].get("approval")
        return body, found and ApprovalRequest.objects.get(pk=found["id"])

    def approve(caller, row):
        return caller.post(f"approval/{row.pk}", {"approve": bt.action(row)})
    assert ask(amount=600)[1] is None, "6.00 needs nobody else"
    body, row = ask(amount=400)
    assert (row.kind, row.amount, row.payment_id) == ("refund", 400, payment.pk), "with 4.00 more it is 10.00 in a day"
    assert Refund.objects.filter(account=account).count() == 1 and _credit_of(account) == 5400, "nothing is reserved yet"
    reader = w.signed_in(w.member(group, MAY))
    assert reader.get(f"approval/{row.pk}").json["data"]["status"] == "waiting", "who may refund can follow it"
    assert approve(reader, row).status_code == 403, "but not approve it"
    assert bt.answer(approve(asker, row)) == (403, "own_request"), "nor can whoever asked"
    done = approve(boss, row).json["data"]
    refund = Refund.objects.get(pk=done["result_id"])
    assert (done["status"], refund.amount, _credit_of(account)) == ("approved", 400, 5000), f"now it is made: {done}"
    assert BillingEvent.objects.get(kind="refund.started", data__refund=refund.uuid).data["approval"] == row.pk, "its event names it"
    assert approve(boss, row).status_code == 200 and Refund.objects.filter(account=account).count() == 2, "once"
    assert asker.post(path, body).json["data"]["id"] == payment.pk, "asked again, the same request answers with the payment"
    assert _job(refund).status == "succeeded", "and it is sent"

    _, row = ask()
    assert row.amount == 5000, "without an amount, all that is left"
    _refund(payment, amount=1)
    done = approve(boss, row).json["data"]
    assert (done["status"], _credit_of(account)) == ("failed", 4999), f"another amount is not what was approved: {done}"
    bt.assert_books(account)
