"""Paying an invoice online: one try, and what each answer does to the money."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt


def _world(opts, name, **issuer):
    w = bt.World(opts, name, **issuer)
    return w, w.provider(), w.account(mode="test")


def _kinds(account):
    from mojo.apps.billing.models import BillingEvent
    return list(BillingEvent.objects.filter(account=account).order_by("pk").values_list("kind", flat=True))


def _money(invoice):
    row = bt.fresh(invoice)
    return row.shown_status(), row.balance_amount, row.pending_amount


def _paid_with(row):
    return row.paid_with, row.brand, row.last4


def _payable(sandbox):
    """Payments that could still take the customer's money."""
    return [row.ref for row in sandbox.all("payments") if row.status == "action_required"]


@th.django_unit_test("online payment: paid once, however often it is read")
def test_paid(opts):
    from mojo.apps.billing.models import Payment
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "att-paid")
    bill = w.issued(account)
    attempt = w.start(bill)
    assert (attempt.status, attempt.amount, attempt.currency) == ("action_required", 100, "USD"), \
        f"it waits for the customer: {attempt.status} {attempt.amount}"
    assert attempt._redirect_url.startswith("https://"), "with a page to send them to"
    assert _money(bill) == ("open", 100, 0), "opening a page is not money"
    sandbox.complete(attempt.provider_ref, "declined")
    assert attempts.sync(attempt).status == "action_required", "a declined card may be tried again"
    sandbox.complete(attempt.provider_ref, "succeeded")
    before = len(_kinds(account))
    for _ in range(3):
        attempt = attempts.sync(attempt)
        assert attempt.status == "succeeded" and not attempt._problem, f"paid: {attempt.status} {attempt._problem}"
    payment = Payment.objects.get(attempt=attempt)
    assert (payment.method_kind, payment.amount, payment.state) == ("card", 100, "cleared"), f"{payment.method_kind}"
    assert payment.provider_ref == sandbox.payment(attempt.provider_ref).payment_ref, "named as a refund needs it"
    for row in (payment, bt.fresh(attempt)):
        assert _paid_with(row) == ("card", "visa", "4242"), f"which card, though none was saved: {_paid_with(row)}"
    assert _money(bill) == ("paid", 0, 0), "and the invoice is paid"
    assert _kinds(account)[before:] == ["invoice.paid", "payment.cleared"], f"told once: {_kinds(account)}"
    assert bt.refusal(w.start, bill) == "wrong_state", "nothing is left to pay"
    bt.assert_books(account)


@th.django_unit_test("online payment: part of the balance, the limits and the checks")
def test_refused(opts):
    from mojo.apps.billing.models import PaymentAttempt
    w, sandbox, account = _world(opts, "att-no")
    bill = w.issued(account)
    live = w.issued(w.account())
    for why, call, expected in (
            ("too much", lambda: w.start(bill, amount=101), "over_limit"),
            ("nothing", lambda: w.start(bill, amount=0), "over_limit"),
            ("a draft", lambda: w.start(w.draft(account)), "wrong_state"),
            ("an old copy", lambda: w.start(bill, expected_revision=99), "record_changed"),
            ("a live invoice", lambda: w.start(live), "not_supported")):
        assert bt.refusal(call) == expected, f"{why} must be refused as {expected}"
    assert not PaymentAttempt.objects.filter(account=account).exists(), "a refused start leaves nothing"
    assert not sandbox.all("payments"), "and never reaches the provider"
    part = w.start(bill, amount=30)
    sandbox.complete(part.provider_ref, "succeeded")
    from mojo.apps.billing.services import attempts
    attempts.sync(part)
    assert _money(bill) == ("part_paid", 70, 0), "a part leaves the rest"
    bt.assert_books(account)


@th.django_unit_test("online payment: a provider that does not say what it was paid with")
def test_paid_with_unknown(opts):
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "att-unknown")
    bill = w.issued(account)
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "declined")
    assert _paid_with(attempts.sync(attempt)) == ("card", "visa", "4242"), "or the next step proves nothing"
    sandbox.complete(attempt.provider_ref, "succeeded", method_kind="other")
    payment = attempts.sync(attempt).payment
    assert _money(bill) == ("paid", 0, 0), "it is paid all the same"
    assert (payment.method_kind, *_paid_with(payment)) == ("other", "", "", ""), f"and says nothing: {_paid_with(payment)}"
    assert _paid_with(w.pay(account, 100)) == ("", "", ""), "nor does one that staff recorded"
    bt.assert_books(account)


@th.django_unit_test("online payment: money on its way is not paid, and can still fail")
def test_submitted(opts):
    from mojo.apps.billing.services import attempts, invoices
    w, sandbox, account = _world(opts, "att-bank")
    account_shown = ("bank_debit", "Test Bank", "6789")
    for outcome, money, kind in (("succeeded", ("paid", 0, 0), "payment.cleared"),
                                 ("failed", ("open", 100, 0), "payment.failed")):
        bill = w.issued(account)
        attempt = w.start(bill)
        sandbox.complete(attempt.provider_ref, "submitted", method_kind="bank")
        for _ in range(2):
            attempts.sync(attempt)
        assert _money(bill) == ("processing", 100, 100), "on its way, and still owed"
        assert _paid_with(bt.fresh(attempt)) == account_shown, "from which bank account, before there is a payment"
        status = invoices.status(bill)
        assert (status.pending_amount, status.is_paid, status.funds_cleared) == (100, False, False), \
            "a project must not deliver on money that is only on its way"
        assert _kinds(account).count("payment.pending") == (1 if outcome == "succeeded" else 2), "told once"
        sandbox.complete(attempt.provider_ref, outcome)
        sandbox.change(attempt.provider_ref, paid_with="", brand="", last4="")
        attempt = attempts.sync(attempt)
        assert _money(bill) == money and _kinds(account)[-1] == kind, f"{outcome}: {_money(bill)} {_kinds(account)[-1]}"
        assert attempt.failure_code == ("declined" if outcome == "failed" else ""), "with a reason"
        assert _paid_with(bt.fresh(attempt)) == account_shown, f"{outcome}: it still says which bank account"
        if outcome == "succeeded":
            assert _paid_with(attempt.payment) == account_shown, f"and so does the payment: {attempt.payment}"
        bt.assert_books(account)
    assert w.start(bill).status == "action_required", "after a failure they can try again"


@th.django_unit_test("online payment: no answer from the provider, before and after it took effect")
def test_timeouts(opts):
    from mojo.apps.billing.models import PaymentAttempt
    w, sandbox, account = _world(opts, "att-time")
    for call in ("create_customer", "start_payment"):
        for how in ("timeout_before", "timeout_after"):
            bill, key = w.issued(account), bt.new_key()
            if call == "create_customer":
                account = w.account(mode="test")
                bill = w.issued(account)
            sandbox.fail_next(call, how)
            assert bt.refusal(w.start, bill, key=key) == "provider_unavailable", f"{call} {how}: say so"
            attempt = PaymentAttempt.objects.get(invoice=bill)
            assert attempt.status == "unknown", f"{call} {how}: nobody knows: {attempt.status}"
            again = w.start(bill, key=key)
            assert (again.pk, again.status) == (attempt.pk, "action_required"), f"{call} {how}: the same try"
            mine = [row for row in sandbox.all("payments") if row.reference == attempt.uuid]
            assert len(mine) == 1 and again._redirect_url, f"{call} {how}: one payment, got {len(mine)}"


@th.django_unit_test("online payment: a refusal closes the try, and its request ID stays closed")
def test_provider_refuses(opts):
    from mojo.apps.billing.models import PaymentAttempt
    w, sandbox, account = _world(opts, "att-refuse")
    bill, key = w.issued(account), bt.new_key()
    sandbox.fail_next("start_payment", "expired_card")
    assert bt.refusal(w.start, bill, key=key) == "payment_refused", "the customer is told"
    attempt = PaymentAttempt.objects.get(invoice=bill)
    assert (attempt.status, attempt.failure_code) == ("failed", "expired_card"), f"{attempt.failure_code}"
    calls = len(sandbox.calls())
    assert w.start(bill, key=key).status == "failed", "the same request ID is the same try"
    assert len(sandbox.calls()) == calls, "and the provider is not called again"
    assert w.start(bill).status == "action_required", "a new request ID is a new try"
    bt.assert_books(account)


@th.django_unit_test("online payment: a repeated request ID never charges twice")
def test_repeat(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import attempts, payments
    w, sandbox, account = _world(opts, "att-repeat")
    bill, key = w.issued(account), bt.new_key()
    first = w.start(bill, key=key)
    again = w.start(bill, key=key)
    assert (again.pk, again._redirect_url) == (first.pk, first._redirect_url), "while open: the same page"
    assert bt.refusal(w.start, bill, key=key, amount=5) == "idempotency_conflict", "for something else: refused"
    second = w.start(bill)
    assert bt.fresh(first).status == "canceled" and second.pk != first.pk, "a new try closes the old one"
    assert _payable(sandbox) == [second.provider_ref], "and only the new page can take money"
    assert w.start(bill, key=key).status == "canceled", "a closed try stays closed"
    attempts.run(lambda: payments.record_payment(
        account, 100, "check", "2026-12-01", bt.new_key(), [{"invoice": bill.pk}]))
    assert w.start(bill, key=key).status == "canceled", "also once the invoice was paid another way"
    assert len(sandbox.all("payments")) == 2, "two tries, two payments at the provider"
    bill, key = w.issued(account), bt.new_key()
    sandbox.fail_next("start_payment", "timeout_before")
    assert bt.refusal(w.start, bill, key=key) == "provider_unavailable", "it never got there"
    PaymentAttempt.objects.filter(invoice=bill).update(expires_at="2026-01-01T00:00:00Z")
    assert w.start(bill, key=key).status == "unknown", "an expired try is only told, not started"
    assert len(sandbox.all("payments")) == 2, "so nothing new at the provider"
    bt.assert_books(account)


@th.django_unit_test("online payment: the provider's form on the project's own page")
def test_form(opts):
    from mojo.apps.billing.models import BillingEvent, PaymentAttempt
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "att-form")
    bill, key = w.issued(account), bt.new_key()
    first = w.start(bill, key=key, embedded=True)
    assert first._redirect_url is None and first._form == {
        "provider": "fake", "public_key": sandbox.row.public_key,
        "client_secret": sandbox.payment(first.provider_ref).form_secret}, f"all that a page needs: {first._form}"
    again = w.start(bill, key=key, embedded=True)
    assert (again.pk, again._form) == (first.pk, first._form), "closed and opened again, it is the same form"
    assert sandbox.calls().count("start_payment") == 1, f"asked for once: {sandbox.calls()}"
    assert bt.refusal(w.start, bill, key=key) == "idempotency_conflict", "a page is another request than a form"
    second = w.start(bill, embedded=True)
    assert bt.fresh(first).status == "canceled" and second._form["client_secret"] != first._form["client_secret"], \
        "a new try closes the form"
    assert w.start(bill, key=key, embedded=True)._form is None, "and a closed try has none"
    page = w.start(bill)
    assert bt.fresh(second).status == "canceled" and page._form is None and page._redirect_url, "a page has no form"
    assert _payable(sandbox) == [page.provider_ref], "and only the newest can take money"
    for how in ("timeout_before", "timeout_after"):
        bill, key = w.issued(account), bt.new_key()
        sandbox.fail_next("start_payment", how)
        assert bt.refusal(w.start, bill, key=key, embedded=True) == "provider_unavailable", f"{how}: say so"
        assert w.start(bill, key=key, embedded=True)._form, f"{how}: the same request gets the form"
    last = PaymentAttempt.objects.get(invoice=bill)
    secret = sandbox.payment(last.provider_ref).form_secret
    sandbox.complete(last.provider_ref, "succeeded")
    last = attempts.sync(last)
    assert (last.status, last._form, _money(bill)) == ("succeeded", None, ("paid", 0, 0)), f"then paid: {last._form}"
    stored = [str(row) for rows in (PaymentAttempt, BillingEvent) for row in rows.objects.filter(account=account).values()]
    assert secret and not [row for row in stored if secret in row], "the form's secret is stored nowhere"
    bt.assert_books(account)


@th.django_unit_test("online payment: no form without a public key, and none for a saved method")
def test_no_form(opts):
    from mojo.apps.billing.models import BillingProvider, PaymentAttempt
    w, sandbox, account = _world(opts, "att-noform")
    bill, key = w.issued(account), bt.new_key()
    page = w.start(bill)
    BillingProvider.objects.filter(pk=sandbox.row.pk).update(public_key="")
    assert bt.refusal(w.start, bill, key=key, embedded=True) == "not_supported", "nothing to show it with"
    assert PaymentAttempt.objects.filter(invoice=bill).count() == 1, "it leaves no try behind"
    assert bt.fresh(page).status == "action_required", "and closes none"
    assert w.start(bill, key=key)._redirect_url, "the same request without a form gets the provider's page"
    card, bill = w.save_method(sandbox, account), w.issued(account)
    paid = w.start(bill, method=card.uuid, embedded=True)
    assert (paid.status, paid._form, paid._redirect_url) == ("succeeded", None, None), "a saved card is charged at once"
    asks, bill = w.save_method(sandbox, account, confirm=True), w.issued(account)
    waits = w.start(bill, method=asks.uuid, embedded=True)
    assert waits._form is None and waits._redirect_url, "and the page of its bank is a page"
    bt.assert_books(account)


@th.django_unit_test("online payment: two starts at once leave one page that can take money")
def test_at_once(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.models.payment_attempt import OPEN
    w, sandbox, account = _world(opts, "att-race")
    for same in (True, False):
        bill = w.issued(account)
        keys = [bt.new_key()] * 3 if same else [bt.new_key() for _ in range(3)]
        got = bt.at_once(3, lambda n: w.start(bill, key=keys[n]).status)
        assert set(got) <= {"action_required", "canceled", "payment_in_progress"}, f"unexpected: {got}"
        rows = PaymentAttempt.objects.filter(invoice=bill)
        still = [row.provider_ref for row in rows if row.status in OPEN]
        assert len(still) == 1 or not same and not still, f"at most one is open: {[r.status for r in rows]}"
        mine = [row.ref for row in sandbox.all("payments")
                if row.status == "action_required" and row.reference in {r.uuid for r in rows}]
        assert mine == still, f"the provider can take money only for that one: {mine} {still}"
        assert not same or rows.count() == 1, "one request ID is one try"
    bt.assert_books(account)


@th.django_unit_test("online payment: ten webhooks for one payment at once are all read to the end")
def test_burst(opts):
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "att-burst")
    paid = w.start(w.issued(account))
    sandbox.complete(paid.provider_ref, "succeeded")
    got = bt.at_once(10, lambda _: attempts.sync(paid).status)
    assert got == ["succeeded"] * 10, f"none gives up because the others were quicker: {got}"
    bt.assert_books(account)


@th.django_unit_test("online payment: an answer that comes late cannot undo a newer one")
def test_late_answer(opts):
    from mojo.apps.billing.services import attempts, methods, providers
    w, sandbox, account = _world(opts, "att-late")
    for how in (None, "timeout_after", "declined"):
        bill = w.issued(account)
        old, is_new = attempts._open(bill, bt.PAGE, None, None, bt.new_key(), None, None)
        assert is_new, "saved before anyone is called"
        # The first call took effect, the customer paid, and a webhook told us.
        state = providers.connect(sandbox.row).call(
            "start_payment", reference=old.uuid, amount=100, currency="USD", description="x",
            customer_ref=methods.customer(account, sandbox.row).provider_ref, return_url=bt.PAGE,
            expires_at=old.expires_at, methods=["card"])
        sandbox.complete(state.ref, "succeeded")
        assert attempts.sync(old).status == "succeeded", "the webhook settles it"
        if how:
            sandbox.fail_next("start_payment", how)
        assert attempts.start(old, bt.PAGE).status == "succeeded", f"our own answer ({how}) comes after"
        assert _money(bill) == ("paid", 0, 0), "and changes nothing"
    bt.assert_books(account)


@th.django_unit_test("online payment: other money calls close an open page first")
def test_money_calls(opts):
    from mojo.apps.billing.services import attempts, credits, invoices, payments
    w, sandbox, account = _world(opts, "att-calls")
    w.pay(account, 1000)
    calls = {
        "void": lambda bill: invoices.void(bill, "x"),
        "credit": lambda bill: credits.credit(bill, "x"),
        "use_credit": lambda bill: payments.use_credit(bill, 40),
        "record_payment": lambda bill: payments.record_payment(
            account, 40, "check", "2026-12-01", bt.new_key(), [{"invoice": bill.pk}])}
    for name, call in calls.items():
        bill = w.issued(account)
        attempt = w.start(bill)
        assert bt.refusal(call, bill) == "payment_in_progress", f"{name} alone never calls the provider"
        attempts.run(lambda: call(bill))
        assert bt.fresh(attempt).status == "canceled", f"{name} closes the page"
        assert attempt.provider_ref not in _payable(sandbox), f"{name}: also at the provider"
        waiting = w.issued(account)
        attempt = w.start(waiting)
        sandbox.complete(attempt.provider_ref, "submitted")
        assert bt.refusal(attempts.run, lambda: call(waiting)) == "payment_in_progress", \
            f"{name} must wait for money that is on its way"
        assert _money(waiting) == ("processing", 100, 100), f"{name} changed nothing"
    paid = w.issued(account)
    attempt = w.start(paid)
    sandbox.complete(attempt.provider_ref, "succeeded")
    assert bt.refusal(attempts.run, lambda: calls["void"](paid)) == "wrong_state", \
        "they paid while staff voided it: the payment counts"
    assert _money(paid) == ("paid", 0, 0), "and is recorded"
    bt.assert_books(account)


@th.django_unit_test("online payment: staff calls over REST close it too, an approval waits")
def test_money_calls_over_rest(opts):
    from mojo.apps.billing.models import ApprovalRequest, IssuerProfile
    w, sandbox, account = _world(opts, "att-rest")
    boss = w.staff()
    bill = w.issued(account)
    attempt = w.start(bill)
    got = boss.post(f"invoice/{bill.pk}", {"void": bt.action(bill, reason="x")})
    assert got.status_code == 200 and got.json["data"]["state"] == "void", f"void: {got.json}"
    assert bt.fresh(attempt).status == "canceled", "and the page is closed"
    bill = w.issued(account)
    attempt = w.start(bill)
    got = boss.post("payment", bt.payment_body(account, 100, invoices=[{"invoice": bill.pk}]))
    assert got.status_code == 200 and bt.fresh(attempt).status == "canceled", f"a check arrives: {got.json}"
    bill = w.issued(account)
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(second_approval_amount=50)
    asked = boss.post(f"invoice/{bill.pk}", {"credit": bt.action(bill, reason="x")})
    ask = ApprovalRequest.objects.get(pk=asked.json["data"]["approval"]["id"])
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "submitted")
    decider = w.staff("approve_money")
    got = decider.post(f"approval/{ask.pk}", {"approve": bt.action(ask)})
    assert bt.answer(got) == (409, "payment_in_progress"), f"money is on its way: {got.json}"
    assert bt.fresh(ask).state == "waiting", "so the request still waits, it did not fail"
    sandbox.complete(attempt.provider_ref, "failed")
    got = decider.post(f"approval/{ask.pk}", {"approve": bt.action(ask)})
    assert got.status_code == 200 and bt.fresh(ask).state == "approved", f"then it goes through: {got.json}"
    bt.assert_books(account)


@th.django_unit_test("online payment: late money is never lost, it becomes credit")
def test_late_money(opts):
    from mojo.apps.incident.models import Event
    from mojo.apps.billing.services import attempts, invoices
    w, sandbox, account = _world(opts, "att-money")
    bill = w.issued(account)
    attempt = w.start(bill)
    attempts.run(lambda: invoices.void(bill, "x"))
    sandbox.change(attempt.provider_ref, status="action_required")
    assert attempts.sync(attempt).status == "canceled", "a page that is open again is canceled again"
    assert not _payable(sandbox), "at the provider"
    sandbox.change(attempt.provider_ref, status="action_required")
    sandbox.complete(attempt.provider_ref, "succeeded")
    for _ in range(2):
        attempts.sync(attempt)
    assert bt.fresh(attempt).status == "succeeded", "the money did arrive"
    assert (bt.fresh(bill).state, bt.fresh(account).credit_amount) == ("void", 100), "it is the account's credit"
    found = Event.objects.filter(category="billing:payment_left_over", metadata__attempt=attempt.pk)
    assert found.count() == 1 and found.get().group_id is None, "one incident, not for the customer's group"
    bt.assert_books(account)


@th.django_unit_test("online payment: what the bank takes back is owed again, a part or all of it")
def test_returned(opts):
    from mojo.apps.billing.models import BillingEvent, Payment
    from mojo.apps.billing.services import attempts, payments
    w, sandbox, account = _world(opts, "att-return")
    bill = w.issued(account)
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempts.sync(attempt)
    payment = Payment.objects.get(attempt=attempt)
    assert bt.refusal(payments.return_payment, payment, "x") == "wrong_state", "only the provider can say so"
    for part, events, money, state in (
            (40, ["payment.returned", "invoice.reopened"], ("part_paid", 40, 0), "cleared"),
            (60, ["payment.returned"], ("open", 100, 0), "returned")):
        sandbox.complete(attempt.provider_ref, "returned", part)
        before = len(_kinds(account))
        for _ in range(2):
            attempt = attempts.sync(attempt)
            assert not attempt._problem, f"nobody has to look at it: {attempt._problem}"
        assert _kinds(account)[before:] == events, f"{part}, once: {_kinds(account)[before:]}"
        assert (_money(bill), bt.fresh(payment).state) == (money, state), f"{part} is owed again: {_money(bill)}"
        bt.assert_books(account)
    assert attempt.customer_status() == "returned", "and the customer sees why"
    data = BillingEvent.objects.filter(payment=payment, kind="payment.returned").latest("pk").data
    assert (data["amount"], data["dispute_kind"]) == (60, "return"), f"an event says how much: {data}"


@th.django_unit_test("online payment, case 12: a refund made at the provider leaves the bill paid, and a credit note settles it")
def test_refunded_at_provider(opts):
    from mojo.apps.incident.models import Event
    from mojo.apps.billing.models import BillingEvent, Payment
    from mojo.apps.billing.services import attempts, credits
    w, sandbox, account = _world(opts, "att-back")

    def paid(bill, amount=None):
        attempt = w.start(bill, amount=amount)
        sandbox.complete(attempt.provider_ref, "succeeded")
        attempts.sync(attempt)
        return attempt, Payment.objects.get(attempt=attempt)

    def look(attempt, payment):
        for _ in range(2):
            assert not attempts.sync(attempt)._problem, "nobody has to look at the webhook"
        payment = bt.fresh(payment)
        bt.assert_books(account)
        return payment.state, payment.refunded_amount, payment.shortfall_amount, bt.fresh(account).credit_amount
    bill = w.issued(account, 5000)
    attempt, payment = paid(bill)
    before = len(_kinds(account))
    sandbox.complete(attempt.provider_ref, "refunded", 2000)
    assert look(attempt, payment) == ("cleared", 2000, 2000, 0), "20.00 more was sent back than was left over"
    assert _money(bill) == ("paid", 0, 0), "the bill stays paid, or autopay could take it again"
    assert _kinds(account)[before:] == ["refund.started", "refund.succeeded"], f"{_kinds(account)[before:]}"
    started = BillingEvent.objects.get(payment=payment, kind="refund.started")
    assert (started.data["amount"], started.data["source"], started.invoice_id) == (2000, "provider", bill.pk), f"{started.data}"
    refund = payment.refunds.get()
    assert Event.objects.filter(category="billing:refund_outside", metadata__refund=refund.pk).count() == 1, "one incident"
    credits.credit(bill, "Sent back", lines=[{"line": bill.lines.get().pk, "amount": 2000}])
    assert look(attempt, payment) == ("cleared", 2000, 0, 0), "a credit note says what it was for"
    assert _money(bill) == ("paid", 0, 0), "and gives no money"
    sandbox.settle_refund(refund.provider_ref, "failed")
    assert look(attempt, payment) == ("cleared", 0, 0, 2000), "it failed after that, so the money is credit"
    assert Event.objects.filter(category="billing:refund_failed", metadata__refund=refund.pk).count() == 1, "with an incident"

    account = w.account(mode="test")
    bill = w.issued(account, 5000000)
    attempt, payment = paid(bill, 2000000)
    check = w.pay(account, 3000000, bill, received_on="2037-01-01")
    sandbox.complete(attempt.provider_ref, "refunded", 500000)
    assert look(attempt, payment) == ("cleared", 500000, 500000, 0), "5,000.00 of the first payment went back"
    credits.credit(bill, "Sent back", lines=[{"line": bill.lines.get().pk, "amount": 500000}])
    assert look(attempt, payment) == ("cleared", 500000, 0, 0), "so the credit note comes off that one"
    assert bt.fresh(check).unused_amount == 0, "and not off the newer one, which would give the money twice"


@th.django_unit_test("online payment: an answer that is not ours moves no money")
def test_mismatch(opts):
    from mojo.apps.incident.models import Event
    from mojo.apps.billing.models import Payment
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "att-wrong")
    for name, value in (("amount", 99), ("currency", "EUR"), ("mode", "live"), ("reference", "0" * 32),
                        ("account_ref", "facct_other"), ("customer_ref", "fcus_other")):
        bill = w.issued(account)
        attempt = w.start(bill)
        sandbox.complete(attempt.provider_ref, "succeeded")
        sandbox.change(attempt.provider_ref, **{name: value})
        for _ in range(2):
            attempts.sync(attempt)
        assert bt.fresh(attempt).status == "held", f"a wrong {name} must be held"
        assert not Payment.objects.filter(attempt=attempt).exists() and _money(bill) == ("open", 100, 0), \
            f"a wrong {name} moved money"
        assert bt.refusal(w.start, bill) == "payment_in_progress", "no second try while it is open"
        assert Event.objects.filter(category="billing:payment_held", metadata__attempt=attempt.pk).count() == 1, \
            f"a wrong {name}: one incident"
        sandbox.complete(attempt.provider_ref, "refunded")
        attempts.sync(attempt)
        assert bt.fresh(attempt).status == "failed", f"a wrong {name}: closed once the money went back"
        assert w.start(bill).status == "action_required", "then the customer can pay"
    bt.assert_books(account)


@th.django_unit_test("online payment: the day it arrived is the issuer's day")
def test_received_on(opts):
    from mojo.apps.billing.models import Payment
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "att-day", timezone="Pacific/Auckland")
    attempt = w.start(w.issued(account))
    sandbox.complete(attempt.provider_ref, "succeeded")
    sandbox.change(attempt.provider_ref, cleared_at="2026-07-01T20:00:00+00:00")
    attempts.sync(attempt)
    assert Payment.objects.get(attempt=attempt).received_on == datetime.date(2026, 7, 2), "already the 2nd there"


@th.django_unit_test("online payment: a saved card or bank account, and only their own")
def test_saved_method(opts):
    from mojo.apps.billing.models import PaymentMethod
    from mojo.apps.billing.services import attempts, methods
    w, sandbox, account = _world(opts, "att-saved")
    other, elsewhere = w.account(mode="test"), w.new_issuer()
    till = w.provider(elsewhere)
    foreign = w.account(account.group, issuer=elsewhere, mode="test")
    saved = {}
    for name, box, payer in (("card", sandbox, account), ("bank", sandbox, account), ("card2", sandbox, other),
                             ("card3", till, foreign)):
        customer = methods.customer(payer, box.row)
        ref = box.add_method(customer.provider_ref, name.rstrip("23"))
        methods.sync(customer)
        saved[name] = PaymentMethod.objects.get(provider_ref=ref)
    paid = w.start(w.issued(account), method=saved["card"].uuid)
    assert (paid.status, paid._redirect_url) == ("succeeded", None), "a saved card is charged at once"
    assert _paid_with(paid.payment) == ("card", "visa", "4242"), f"which card: {_paid_with(paid.payment)}"
    bill = w.issued(account)
    debit = w.start(bill, method=saved["bank"].uuid)
    assert debit.status == "submitted" and _money(bill) == ("processing", 100, 100), "a bank debit takes days"
    sandbox.complete(debit.provider_ref, "succeeded")
    assert attempts.sync(debit).status == "succeeded" and debit.payment.method_kind == "bank", "then it is paid"
    bill, key = w.issued(account), bt.new_key()
    sandbox.fail_next("charge_saved_method", "timeout_after")
    assert bt.refusal(w.start, bill, method=saved["card"].uuid, key=key) == "provider_unavailable", "no answer"
    assert w.start(bill, method=saved["card"].uuid, key=key).status == "succeeded", "charged, once"
    assert len([p for p in sandbox.all("payments") if p.status == "succeeded"]) == 3, "three payments in all"
    methods.remove(saved["card"])
    calls = sandbox.calls().count("charge_saved_method")
    for name in ("card", "card2", "card3"):
        assert bt.refusal(w.start, w.issued(account), method=saved[name].uuid) == "not_found", \
            f"{name} is not theirs to use"
    assert sandbox.calls().count("charge_saved_method") == calls, "and it never reaches the provider"
    bt.assert_books(account)


@th.django_unit_test("online payment: the sweep reads what a webhook missed, and skips a provider that is down")
def test_sweep(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import attempts
    from mojo.helpers import dates
    w, sandbox, account = _world(opts, "att-sweep")
    mine = PaymentAttempt.objects.filter(account=account)
    now = dates.utcnow()
    ago = lambda **time: now - datetime.timedelta(**time)

    def make(status, **times):
        attempt = w.start(w.issued(account))
        if status != "action_required":
            sandbox.complete(attempt.provider_ref, "submitted" if status == "submitted" else "succeeded")
        if status == "submitted":
            attempts.sync(attempt)
        mine.filter(pk=attempt.pk).update(status=status, **{"checked_at": None, **times})
        return attempt.pk
    due = {
        "expired": make("action_required", expires_at=ago(minutes=1)),
        "unknown": make("unknown", created=ago(minutes=6)),
        "never answered": make("created", created=ago(minutes=6)),
        "on its way": make("submitted", checked_at=ago(hours=7))}
    not_due = {
        "still open": make("action_required"), "just started": make("created"),
        "expired, just read": make("action_required", expires_at=ago(minutes=1), checked_at=ago(minutes=1)),
        "on its way, read today": make("submitted", checked_at=ago(hours=1))}
    found = set(attempts.due(now).filter(account=account).values_list("pk", flat=True))
    assert found == set(due.values()), f"due: {found}, expected {due}, not {not_due}"
    sandbox.fail_next("get_payment", "timeout_before")
    reads = sandbox.calls().count("get_payment")
    attempts.sweep(attempts.due(now).filter(account=account))
    assert sandbox.calls().count("get_payment") == reads + 1, "a provider that is down is asked once"
    waiting = attempts.due(now).filter(account=account)
    assert waiting.count() == len(due) - 1, "the one that was tried goes to the back"
    attempts.sweep(waiting)
    mine.filter(checked_at__gte=now, status__in=("action_required", "unknown", "created")).update(checked_at=None)
    attempts.sweep(attempts.due(now).filter(account=account))
    after = {name: PaymentAttempt.objects.get(pk=pk).status for name, pk in due.items()}
    assert after == {"expired": "canceled", "unknown": "succeeded", "never answered": "succeeded",
                     "on its way": "submitted"}, f"each is what the provider says: {after}"
    bill = w.issued(account)
    sandbox.fail_next("start_payment", "timeout_before")
    assert bt.refusal(w.start, bill) == "provider_unavailable", "it never got there"
    lost = mine.filter(invoice=bill)
    lost.update(expires_at=ago(minutes=1), created=ago(minutes=40))
    attempts.sweep(attempts.due(now).filter(invoice=bill))
    assert lost.get().status == "canceled", "once it has expired, nothing there means nothing happened"
    bt.assert_books(account)


@th.django_unit_test("online payment: repeating the request ID of a held try never charges again")
def test_repeat_of_held(opts):
    from mojo.apps.billing.models import PaymentAttempt
    w, sandbox, account = _world(opts, "att-held")
    for name, value in (("amount", 99), ("customer_ref", "fcus_other")):
        bill, key = w.issued(account), bt.new_key()
        sandbox.fail_next("start_payment", "timeout_after")
        assert bt.refusal(w.start, bill, key=key) == "provider_unavailable", "no answer"
        ref = sandbox.find("payments", reference=PaymentAttempt.objects.get(invoice=bill).uuid).ref
        sandbox.complete(ref, "succeeded")
        sandbox.change(ref, **{name: value})
        starts = sandbox.calls().count("start_payment")
        sandbox.fail_next("start_payment", "declined")
        for _ in range(2):
            assert bt.refusal(w.start, bill, key=key) is None, f"a wrong {name}: the repeat is only told"
            assert PaymentAttempt.objects.get(invoice=bill).status == "held", \
                f"a wrong {name}: the provider has the money, so it must stay held"
        assert sandbox.calls().count("start_payment") == starts, f"a wrong {name}: nothing is started again"
        assert bt.refusal(w.start, bill) == "payment_in_progress", f"a wrong {name}: and no second charge"
        sandbox.failure("start_payment")
    bt.assert_books(account)


@th.django_unit_test("online payment: a repeat may only come back to the issuer's own pages")
def test_repeat_address(opts):
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "att-url")
    bill, key = w.issued(account), bt.new_key()
    sandbox.fail_next("start_payment", "timeout_before")
    assert bt.refusal(w.start, bill, key=key) == "provider_unavailable", "it never got there"
    calls = len(sandbox.calls())
    assert bt.refusal(attempts.start_payment, bill, "https://evil.example.com/x", key=key) == "invalid_field", \
        "another address must be refused on a repeat too"
    assert len(sandbox.calls()) == calls, "before the provider is called"
    assert w.start(bill, key=key).status == "action_required", "with the right one it goes on"


@th.django_unit_test("online payment: an answer that contradicts what was recorded moves no money")
def test_contradictions(opts):
    from mojo.apps.billing.models import Payment
    from mojo.apps.billing.services import attempts, invoices
    w, sandbox, account = _world(opts, "att-odd")

    def started(*outcomes):
        bill = w.issued(account)
        attempt = w.start(bill)
        for outcome in outcomes:
            sandbox.complete(attempt.provider_ref, outcome)
        return bill, attempts.sync(attempt) if outcomes else attempt
    bill, attempt = started("succeeded")
    for status in ("action_required", "failed", "canceled"):
        sandbox.change(attempt.provider_ref, status=status)
        assert attempts.sync(attempt)._problem == "went_back", f"paid, and now {status}: a person must look"
        assert _money(bill) == ("paid", 0, 0), f"paid, and now {status}: nothing moves"
    bill, attempt = started()
    attempts.run(lambda: invoices.void(bill, "x"))
    sandbox.change(attempt.provider_ref, status="submitted")
    attempt = attempts.sync(attempt)
    assert (attempt.status, attempt._problem) == ("canceled", "closed"), "money on its way for a closed try"
    bill, attempt = started("succeeded", "refunded")
    assert (attempt.status, attempt.failure_code) == ("failed", "canceled"), "paid and refunded before we read it"
    assert not Payment.objects.filter(attempt=attempt).exists(), "so there is no payment to record"
    bill, attempt = started("failed")
    sandbox.change(attempt.provider_ref, status="action_required")
    sandbox.complete(attempt.provider_ref, "succeeded")
    assert attempts.sync(attempt).status == "succeeded" and _money(bill) == ("paid", 0, 0), \
        "money that did arrive after a failure is recorded"
    bt.assert_books(account)


@th.django_unit_test("online payment: money on its way that is canceled is told as failed")
def test_canceled_on_its_way(opts):
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "att-stop")
    bill = w.issued(account)
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "submitted")
    attempts.sync(attempt)
    sandbox.change(attempt.provider_ref, status="canceled")
    attempt = attempts.sync(attempt)
    assert (attempt.status, attempt.failure_code) == ("failed", "canceled"), f"{attempt.status}"
    assert _kinds(account)[-2:] == ["payment.pending", "payment.failed"], \
        f"a project that heard it was on its way must hear that it is not: {_kinds(account)}"
    assert _money(bill) == ("open", 100, 0), "and it is owed again"
    bt.assert_books(account)


@th.django_unit_test("online payment: one the provider lost is held, and closed after two weeks")
def test_lost(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import attempts
    from mojo.helpers import dates
    w, sandbox, account = _world(opts, "att-lost")
    bill = w.issued(account)
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "submitted")
    attempts.sync(attempt)
    sandbox.redis.hdel(f"{sandbox.key}:payments", attempt.provider_ref)
    row = PaymentAttempt.objects.filter(pk=attempt.pk)
    day = datetime.timedelta(days=1)
    for age in (0, 1, 13):
        row.update(created=dates.utcnow() - age * day, expires_at=dates.utcnow() - day)
        assert attempts.sync(attempt).status == "held", f"after {age} days the bank may still take it"
        assert bt.refusal(w.start, bill) == "payment_in_progress", f"after {age} days: no second payment"
    row.update(created=dates.utcnow() - 15 * day)
    attempt = attempts.sync(attempt)
    assert (attempt.status, attempt.failure_code) == ("failed", "other"), f"then it is over: {attempt.status}"
    assert w.start(bill).status == "action_required", "and the customer can pay"
    bt.assert_books(account)


@th.django_unit_test("online payment: other money calls wait for a try nobody can tell about")
def test_money_calls_unsure(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import attempts, invoices
    w, sandbox, account = _world(opts, "att-unsure")

    def lost(how, status):
        bill = w.issued(account)
        sandbox.fail_next("start_payment", how)
        assert bt.refusal(w.start, bill) == "provider_unavailable", "no answer"
        PaymentAttempt.objects.filter(invoice=bill).update(status=status)
        return bill
    for status in ("created", "unknown"):
        bill = lost("timeout_before", status)
        assert bt.refusal(attempts.run, lambda: invoices.void(bill, "x")) == "payment_in_progress", \
            f"{status}, nothing there yet: our call may still arrive"
        bill = lost("timeout_after", status)
        attempts.run(lambda: invoices.void(bill, "x"))
        assert PaymentAttempt.objects.get(invoice=bill).status == "canceled", f"{status}: found there, and closed"
    bill = w.issued(account)
    attempt = w.start(bill)
    sandbox.change(attempt.provider_ref, amount=99)
    attempts.sync(attempt)
    assert bt.refusal(attempts.run, lambda: invoices.void(bill, "x")) == "payment_in_progress", "held: a person first"
    assert not _payable(sandbox) or _payable(sandbox) == [attempt.provider_ref], "no other page is left open"
    bt.assert_books(account)


@th.django_unit_test("online payment: one bad answer, or a provider that is down, stops no other")
def test_sweep_goes_on(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import attempts
    from mojo.helpers import dates
    w, sandbox, account = _world(opts, "att-go-on")
    elsewhere = w.new_issuer()
    till, other = w.provider(elsewhere), w.account(issuer=elsewhere, mode="test")
    hour = datetime.timedelta(hours=1)
    due = attempts.due().filter(account__in=[account, other])

    def paid(box, payer, age):
        attempt = w.start(w.issued(payer))
        box.complete(attempt.provider_ref, "succeeded")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(
            expires_at=dates.utcnow() - hour, checked_at=dates.utcnow() - age * hour)
        return attempt
    bad, good = paid(sandbox, account, 9), paid(sandbox, account, 8)
    sandbox.change(bad.provider_ref, cleared_at="soon")
    attempts.sweep(due)
    assert bt.fresh(good).status == "succeeded", "an answer that cannot be read must not stop the next"
    assert bt.fresh(bad).status == "action_required", "the bad one waits"
    PaymentAttempt.objects.filter(pk=bad.pk).update(checked_at=dates.utcnow() - 9 * hour)
    theirs = paid(till, other, 1)
    sandbox.fail_next("get_payment", "timeout_before")
    attempts.sweep(due, limit=1)
    assert bt.fresh(theirs).status == "succeeded", "a provider that is down must not use up the turns of another"


@th.django_unit_test("online payment: a page that polls gets what is stored when nothing can be read")
def test_refresh(opts):
    from mojo.apps.billing.models import BillingProvider, PaymentAttempt
    from mojo.apps.billing.services import attempts, methods
    w, sandbox, account = _world(opts, "att-poll")
    attempt = w.start(w.issued(account))
    methods.customer(account, sandbox.row)
    BillingProvider.objects.filter(pk=sandbox.row.pk).update(mode="live")       # so it cannot be reached
    PaymentAttempt.objects.filter(pk=attempt.pk).update(checked_at=None)
    assert bt.refusal(attempts.sync, attempt) == "not_supported", "it really cannot be read"
    assert bt.refusal(attempts.refresh, attempt) is None, "the page must still answer"
    assert bt.fresh(attempt).status == "action_required", "with what is stored"
    assert bt.refusal(methods.refresh, account, sandbox.row) is None, "and so must the list of saved methods"
