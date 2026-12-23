"""Bank transfers: the weeks they take, what arrives short, late or twice, and what a bank
takes back."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt

SHORT = 4997500         # 49,975.00 of 50,000.00, because a bank took its fee
UNPLACED, UNMATCHED = "billing:payment_unplaced", "billing:return_unmatched"


def _world(opts, name, **issuer):
    w = bt.World(opts, name, **{"bank_transfer_min_amount": 0, **issuer})
    return w, w.provider(), w.account(mode="test")


def _choose(w, bill, **fields):
    """The customer presses "Pay by bank transfer"."""
    return w.start(bill, transfer=True, **fields)


def _guest_choose(w, bill):
    from mojo.apps.billing.models.payment_attempt import GUEST
    return _choose(w, bill, source=GUEST)


def _paid(w, sandbox, bill, **fields):
    """An invoice paid by bank transfer, and its payment."""
    from mojo.apps.billing.services import attempts
    attempt = _choose(w, bill, **fields)
    sandbox.fund(attempt.customer.provider_ref, attempt.amount)
    return attempts.sync(attempt).payment


def _news(sandbox, customer):
    """The provider says that something happened to this customer's money."""
    from mojo.apps.billing.models import ProviderEvent
    from mojo.apps.billing.services import webhooks
    webhooks.receive(sandbox.row.uuid, *sandbox.webhook(sandbox.secret, "funds", customer.provider_ref))
    event = ProviderEvent.objects.filter(object_ref=customer.provider_ref).latest("pk")
    webhooks.handle(event)
    assert (event.status, event.error) == ("done", ""), f"it could not be handled: {event.status} {event.error}"
    return bt.fresh(customer).unplaced_amount


def _use(bill, **fields):
    from mojo.apps.billing.services import funds
    return funds.use_transfer(bill, **{"key": bt.new_key(), **fields})


def _kinds(account, since=0):
    from mojo.apps.billing.models import BillingEvent
    return list(BillingEvent.objects.filter(account=account).order_by("pk").values_list("kind", flat=True))[since:]


def _incidents(category, **metadata):
    from mojo.apps.incident.models import Event
    return Event.objects.filter(
        category=category, **{f"metadata__{name}": value for name, value in metadata.items()})


def _owes(bill):
    row = bt.fresh(bill)
    return row.shown_status(), row.balance_amount


@th.django_unit_test("bank transfer: billing asks for it, and the customer is sent nowhere")
def test_started(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "trf-start", bank_transfer_min_amount=5000)
    bill, key = w.issued(account, 5000), bt.new_key()
    assert bt.refusal(w.start, w.issued(account, 4999), transfer=True) == "over_limit", "less than the business takes"
    assert bt.refusal(w.start, bill, transfer=True, amount=4999) == "over_limit", "a part neither"
    assert not sandbox.all("payments") and not PaymentAttempt.objects.filter(account=account).exists(), \
        "nothing is started"
    attempt = attempts.start_payment(bill, key=key, transfer=True)
    assert (attempt._redirect_url, attempt._form) == (None, None), "it needs no page, and no address to come back to"
    asked = attempt.waiting_transfer()
    assert asked["url"].startswith("https://") and asked["missing_amount"] == 5000, f"where to send it: {asked}"
    again = attempts.start_payment(bill, key=key, transfer=True)
    assert (again.pk, again.waiting_transfer()) == (attempt.pk, asked), "the same request gets the same one"
    assert sandbox.calls().count("start_transfer") == 1 and "start_payment" not in sandbox.calls(), \
        f"asked for once: {sandbox.calls()}"
    assert bt.refusal(w.start, bill, key=key) == "idempotency_conflict", "for a page it is another request"
    sandbox.fund(attempt.customer.provider_ref, 5000 + 6000)
    payment = attempts.sync(attempt).payment
    assert payment.method_kind == "bank" and _owes(bill) == ("paid", 0), "all of it arrived"
    for row in (bt.fresh(again), payment):
        assert (row.paid_with, row.brand, row.last4) == ("bank_transfer", "", ""), \
            f"told apart from a bank debit, with no account: {row.paid_with} {row.brand} {row.last4}"
    more = w.issued(account, 6000)
    paid = _choose(w, more)
    assert (paid.status, paid.waiting_transfer(), _owes(more)) == ("succeeded", None, ("paid", 0)), \
        f"what was sent already pays the next one at once: {paid.status}"
    bt.assert_books(account)
    type(w.issuer).objects.filter(pk=w.issuer.pk).update(bank_transfer_min_amount=None)
    assert bt.refusal(w.start, w.issued(account, 5000), transfer=True) == "over_limit", "the business takes none"


@th.django_unit_test("bank transfer, case 1: 50,000.00 that waits 9 days")
def test_waits(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import attempts, invoices
    from mojo.helpers import dates
    w, sandbox, account = _world(opts, "trf-wait", timezone="Pacific/Auckland")
    today, day = w.issuer.local_day(), datetime.timedelta(days=1)
    bill = w.issued(account, 5000000, due_on=(today + 30 * day).isoformat())
    sandbox.fail_next("start_transfer", "timeout_after")
    assert bt.refusal(_choose, w, bill) == "provider_unavailable", "no answer"
    mine = PaymentAttempt.objects.filter(invoice=bill)
    assert (mine.get().customer_status(), mine.get().waiting_transfer()) == ("waiting", None), "nobody knows yet"

    def sweep(minutes):
        """What the sweep does to it that long after its last date or read."""
        ago = dates.utcnow() - datetime.timedelta(minutes=minutes)
        mine.update(checked_at=ago, created=ago, **({} if mine.get().instructions_url else {"expires_at": ago}))
        attempts.sweep(attempts.due().filter(account=account))
        return mine.get()
    attempt = sweep(6)
    assert (attempt.status, attempt.failure_code, attempt._redirect_url) == ("action_required", "", None), \
        f"it is read before it is closed: {attempt.status}"
    transfer = attempt.waiting_transfer()
    assert transfer["url"].startswith("https://") and transfer["missing_amount"] == 5000000, f"{transfer}"
    assert transfer["waits_until"] == (today + 44 * day).isoformat(), f"14 days after the due date: {transfer}"
    assert attempt.customer_status() == "awaiting_transfer", "and the customer reads that"
    reads = sandbox.calls().count("get_payment")
    assert sweep(350).status == "action_required" and sandbox.calls().count("get_payment") == reads, "not all the time"
    assert _owes(bill) == ("open", 5000000), "a promise is not money"
    sandbox.fund(attempt.customer.provider_ref, 5000000)
    before = len(_kinds(account))
    attempt = sweep(370)
    assert attempt.status == "succeeded" and _owes(bill) == ("paid", 0), "every 6 hours it is read, so nobody misses it"
    assert _kinds(account, before) == ["invoice.paid", "payment.cleared"], f"{_kinds(account)}"
    payment = attempt.payment
    assert payment.hold_until - payment.created < 5 * day + day / 24 and payment.hold_until - payment.created > 4.9 * day, \
        f"goods wait 5 days: {payment.hold_until}"
    assert invoices.status(bill).funds_cleared is False, "and a project can ask for that"
    late = w.issued(account, 100)
    type(late).objects.filter(pk=late.pk).update(due_on=today - 3 * day)
    assert _choose(w, late).waiting_transfer()["waits_until"] == (today + 14 * day).isoformat(), \
        "of a late bill, 14 days from today"
    mine = PaymentAttempt.objects.filter(invoice=late)
    mine.update(expires_at=dates.utcnow())
    assert sweep(6).status == "canceled" and _owes(late) == ("overdue", 100), "after that day it is closed"
    bt.assert_books(account)


@th.django_unit_test("bank transfer, case 1: autopay does not start beside it")
def test_autopay_waits(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import autopay
    w, sandbox, account = _world(opts, "trf-auto", auto_issue_days=0, terms_days=5000)
    w.save_method(sandbox, account)
    w.agree(account)
    w.subscribe(account, w.plan(), "2037-02-19")
    w.run(account, "2037-02-19")
    Invoice.objects.filter(account=account).update(due_on="2037-03-01")
    bill = Invoice.objects.get(account=account)
    assert autopay.will_charge(bill).isoformat() == "2037-03-01", "it would be charged"
    _choose(w, bill)
    before = len(_kinds(account))
    assert autopay.will_charge(bill) is None, "not while a transfer is expected"
    w.run(account, "2037-03-01", "2037-03-02")
    assert _kinds(account, before) == [] and bt.fresh(bill).balance_amount == 9900, f"{_kinds(account, before)}"


@th.django_unit_test("bank transfer, case 2: 25.00 short, and each way to settle it")
def test_short(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import attempts, credits
    w, sandbox, _ = _world(opts, "trf-short")

    def short(choose=_choose):
        account = w.account(mode="test")
        bill = w.issued(account, 5000000)
        attempt = choose(w, bill)
        before = len(_kinds(account))
        sandbox.fund(attempt.customer.provider_ref, SHORT)
        for _ in range(2):
            attempt = attempts.sync(attempt)
        assert (attempt.status, attempt.received_amount) == ("action_required", SHORT), "it still waits for the rest"
        assert attempt.waiting_transfer()["missing_amount"] == 2500, "and says what is missing"
        assert _incidents("billing:transfer_short", attempt=attempt.pk).count() == 1, "staff hear of it once"
        assert _kinds(account, before) == [] and _owes(bill) == ("open", 5000000), "nothing is paid yet"
        return account, bill, attempt
    account, bill, attempt = short()
    sandbox.fund(attempt.customer.provider_ref, 2500)
    assert attempts.sync(attempt).payment.amount == 5000000 and _owes(bill) == ("paid", 0), "the customer sent the rest"
    bt.assert_books(account)

    for choose in (_choose, _guest_choose):
        account, bill, attempt = short(choose)
        before = len(_kinds(account))
        used = _use(bill)
        assert bt.fresh(attempt).status == "canceled", "the waiting one is closed first"
        assert (used.status, used.source, used.customer_id) == ("succeeded", "staff", attempt.customer_id), \
            f"the money of whoever sent it: {used.status}"
        assert (used.payment.amount, used.payment.method_kind) == (SHORT, "bank"), "all that arrived"
        assert _owes(bill) == ("part_paid", 2500), "and 25.00 is still owed"
        assert _kinds(account, before) == ["payment.started", "payment.cleared"], f"{_kinds(account, before)}"
        assert bt.fresh(attempt.customer).unplaced_amount == 0, "nothing is left"
        bt.assert_books(account)

    account, bill, attempt = short()
    attempts.run(lambda: credits.credit(
        bill, "Bank fee", lines=[{"line": bill.lines.get().pk, "amount": 2500}]))
    assert bt.fresh(attempt).status == "canceled", "a credit note closes it too"
    assert _use(bill).payment.amount == SHORT and _owes(bill) == ("paid", 0), "then the transfer is enough"
    assert PaymentAttempt.objects.filter(invoice=bill).count() == 2, "two tries in all"
    bt.assert_books(account)


@th.django_unit_test("bank transfer, case 2: what is left over from an earlier one lies on the next")
def test_left_over(opts):
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "trf-over")
    first = _choose(w, w.issued(account, 100))
    sandbox.fund(first.customer.provider_ref, 1100)
    assert attempts.sync(first).payment.amount == 100, "a payment is never more than its bill"
    assert _news(sandbox, first.customer) == 1000, "the 10.00 more waits at the provider"
    bill = w.issued(account, 5000000)
    attempt = _choose(w, bill)
    assert (attempt.received_amount, attempt.waiting_transfer()["missing_amount"]) == (1000, 4999000), \
        "it counts for the next one"
    assert not _incidents("billing:transfer_short", attempt=attempt.pk).exists(), "and nobody sent too little"
    card = w.start(bill)
    sandbox.complete(card.provider_ref, "succeeded")
    attempts.sync(card)
    assert (_owes(bill), bt.fresh(attempt).status) == (("paid", 0), "canceled"), "the customer can still pay by card"
    assert _news(sandbox, first.customer) == 1000 and bt.fresh(account).credit_amount == 0, "and it waits again"
    bt.assert_books(account)


@th.django_unit_test("bank transfer, case 3: picks transfer, pays by card, and the transfer arrives")
def test_paid_twice(opts):
    from mojo.apps.billing.models import Payment, ProviderCustomer
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "trf-twice")
    bill = w.issued(account, 5000000)
    transfer = _choose(w, bill)
    card = w.start(bill)
    assert (bt.fresh(transfer).status, sandbox.payment(transfer.provider_ref).status) == ("canceled", "canceled"), \
        "one open payment at a time"
    sandbox.complete(card.provider_ref, "succeeded")
    attempts.sync(card)
    before, customer = len(_kinds(account)), transfer.customer
    sandbox.fund(customer.provider_ref, 5000000)
    for _ in range(2):
        assert _news(sandbox, customer) == 5000000, "it is seen"
    mine = _incidents(UNPLACED, account=account.pk)
    assert [row.metadata["amount"] for row in mine] == [5000000], "staff hear of it once"
    assert mine.get().group_id is None, "and not the customer's group"
    assert Payment.objects.filter(account=account).count() == 1 and bt.fresh(account).credit_amount == 0, \
        "it is no payment and no credit, or it would count twice"
    assert _kinds(account, before) == [], f"{_kinds(account, before)}"
    boss, quiet = w.staff(), w.account(w.group())
    ProviderCustomer.objects.create(        # someone who paid by link left money too
        account=account, provider=sandbox.row, is_guest=True, provider_ref="guest", unplaced_amount=5)

    def listed(**asked):
        got = boss.get("account", issuer=w.issuer.pk, **asked).json["data"]
        return {row["id"]: row["unplaced_amount"] for row in got}
    assert listed(unplaced=1) == {account.pk: 5000005}, "staff can list whose money waits"
    assert listed() == {account.pk: 5000005, quiet.pk: 0}, "every row says how much"
    ProviderCustomer.objects.filter(provider_ref="guest").delete()
    other = w.issued(account, 3000000)
    assert _use(other).payment.amount == 3000000 and _owes(other) == ("paid", 0), "staff use it for another bill"
    assert bt.fresh(customer).unplaced_amount == 2000000 and mine.count() == 1, "and less is no news"
    sandbox.keep(customer.provider_ref)
    for _ in range(2):
        assert _news(sandbox, customer) == 0, "after a while the provider gives it to the business"
    told = sorted(row.metadata["amount"] for row in mine.all())
    assert told == [2000000, 5000000], f"which is a second incident: {told}"
    sandbox.fund(customer.provider_ref, 700)
    _news(sandbox, customer)
    sandbox.take_back(customer.provider_ref, 700)
    assert _news(sandbox, customer) == 0, "sent back at the provider, it is gone here too"
    bt.assert_books(account)


@th.django_unit_test("use a transfer: pressed too early, it stays open")
def test_use_transfer_too_early(opts):
    w, sandbox, account = _world(opts, "trf-early")
    bill = w.issued(account, 5000000)
    assert bt.refusal(_use, bill) == "wrong_state", "no transfer was ever chosen"
    attempt = _choose(w, bill)
    assert bt.refusal(_use, bill) == "wrong_state", "nothing arrived"
    assert bt.fresh(attempt).status == "action_required", "and the customer's transfer still waits"
    sandbox.fund(attempt.customer.provider_ref, 5000000)
    assert bt.refusal(_use, bill, expected_revision=bt.fresh(bill).revision) == "record_changed", \
        "it arrived in full, so it has paid the bill by itself"
    assert _owes(bill) == ("paid", 0) and bt.refusal(_use, bill) == "wrong_state", "nothing is left to do"
    bt.assert_books(account)


@th.django_unit_test("use a transfer: twice, at once or after a lost answer, it pays once")
def test_use_transfer_twice_pays_once(opts):
    from mojo.apps.billing.models import Payment, PaymentAttempt
    w, sandbox, _ = _world(opts, "trf-once")

    def arrived():
        account = w.account(mode="test")
        bill = w.issued(account, 5000000)
        sandbox.fund(_choose(w, bill).customer.provider_ref, SHORT)
        return account, bill, Payment.objects.filter(account=account)
    account, bill, paid = arrived()
    key, revision = bt.new_key(), bt.fresh(bill).revision
    first = _use(bill, key=key, expected_revision=revision)
    assert _use(bill, key=key, expected_revision=revision).pk == first.pk and paid.count() == 1, "the same request"
    assert bt.refusal(_use, bill) == "wrong_state", "another one finds nothing"
    bt.assert_books(account)

    account, bill, paid = arrived()
    results = bt.at_once(2, lambda _: _use(bill).status)
    assert "succeeded" in results and [row.amount for row in paid] == [SHORT], f"two people at once: {results}"
    bt.assert_books(account)

    account, bill, paid = arrived()
    key = bt.new_key()
    sandbox.fail_next("charge_funds", "timeout_after")
    assert bt.refusal(_use, bill, key=key) == "provider_unavailable", "no answer"
    assert PaymentAttempt.objects.get(invoice=bill, source="staff").status == "unknown", "nobody knows"
    assert _use(bill, key=key).status == "succeeded" and paid.count() == 1, "the same request finds it"
    bt.assert_books(account)

    account, bill, paid = arrived()
    sandbox.fail_next("charge_funds", "insufficient_funds")
    before = len(_kinds(account))
    assert bt.refusal(_use, bill) == "payment_refused" and not paid.exists(), "the money was gone after all"
    assert _kinds(account, before) == ["payment.started", "payment.failed"], f"{_kinds(account, before)}"
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import notices
    assert notices._about(BillingEvent.objects.get(account=account, kind="payment.failed")) is None, \
        "the customer did nothing, so no email says that a payment failed"
    bt.assert_books(account)


@th.django_unit_test("use a transfer: when the provider cannot be used it is refused before anything is closed")
def test_use_transfer_not_possible(opts):
    from mojo.apps.billing.models import BillingProvider, PaymentAttempt
    w, sandbox, account = _world(opts, "trf-off")
    bill = w.issued(account, 5000)
    attempt = _choose(w, bill)
    sandbox.fund(attempt.customer.provider_ref, 3000)
    BillingProvider.objects.filter(pk=sandbox.row.pk).update(mode="live")       # the fake one has no live money
    assert bt.refusal(_use, bill) == "not_supported", "it says so first"
    assert bt.fresh(attempt).status == "action_required", "the customer's transfer still waits"
    assert PaymentAttempt.objects.filter(invoice=bill).count() == 1, "and no new payment is in its way"


@th.django_unit_test("bank transfer: the money pays the other open transfer that waited longer")
def test_money_pays_the_other_open_transfer(opts):
    w, sandbox, account = _world(opts, "trf-other")
    old, new = w.issued(account, 2000), w.issued(account, 5000)
    first, second = _choose(w, old), _choose(w, new)
    sandbox.fund(second.customer.provider_ref, 5000)
    assert _news(sandbox, second.customer) == 0, "every waiting transfer of the customer is read"
    assert (_owes(old), bt.fresh(first).status) == (("paid", 0), "succeeded"), "the older one took it"
    assert (_owes(new), bt.fresh(second).received_amount) == (("open", 5000), 3000), "and the rest is on the newer"

    assert _use(new).payment.amount == 3000 and _owes(new) == ("part_paid", 2000), "staff take what is there"
    one, two = w.issued(account, 9000), w.issued(account, 4000)
    waits, last = _choose(w, two), _choose(w, one)
    sandbox.fund(last.customer.provider_ref, 4000 + 2500)
    _news(sandbox, last.customer)
    assert (_owes(two), bt.fresh(waits).status) == (("paid", 0), "succeeded"), "again the older one first"
    three = w.issued(account, 8000)
    again = _choose(w, three)
    assert bt.refusal(_use, one) == "wrong_state", "closing this one gives its money to the one that still waits"
    assert (_owes(one), bt.fresh(last).status) == (("open", 9000), "canceled"), "so nothing was left for it"
    assert bt.fresh(again).received_amount == 2500, "which is known at once"
    bt.assert_books(account)


@th.django_unit_test("bank transfer, case 11a: the bank takes one back, and one payment fits")
def test_taken_back(opts):
    from mojo.apps.billing.models import Dispute
    from mojo.apps.billing.services import autopay
    w, sandbox, account = _world(opts, "trf-back")
    w.save_method(sandbox, account)
    w.agree(account)
    bill = w.issued(account, 22000)
    payment = _paid(w, sandbox, bill)
    customer, before = payment.attempt.customer, len(_kinds(account))
    sandbox.take_back(customer.provider_ref, 22000)
    for _ in range(2):
        _news(sandbox, customer)
        bt.assert_books(account)
    row = Dispute.objects.get(account=account)
    assert (row.kind, row.status, row.amount, row.taken_amount, row.payment_id) == (
        "return", "lost", 22000, 22000, payment.pk), f"{row.__dict__}"
    assert (bt.fresh(payment).state, _owes(bill)) == ("returned", ("open", 22000)), "it is owed again"
    assert _kinds(account, before) == ["payment.returned", "invoice.reopened"], f"{_kinds(account, before)}"
    assert not _incidents(UNMATCHED, account=account.pk).exists(), "nobody has to look at it"
    assert autopay.find(account) is not None, "a wire that went wrong says nothing about their card"


@th.django_unit_test("bank transfer, case 11b and c: staff say which payment a returned one had paid")
def test_taken_back_unmatched(opts):
    from mojo.apps.billing.models import Dispute
    from mojo.apps.billing.services import disputes, invoices
    w, sandbox, account = _world(opts, "trf-which")
    bills = [w.issued(account, amount) for amount in (5000000, 2000000)]
    first = _choose(w, bills[0])
    _choose(w, bills[1])
    customer = first.customer
    sandbox.fund(customer.provider_ref, 7000000)
    assert _news(sandbox, customer) == 0 and [_owes(bill)[0] for bill in bills] == ["paid", "paid"], "one paid both"
    before = len(_kinds(account))
    sandbox.take_back(customer.provider_ref, 7000000)
    for _ in range(2):
        _news(sandbox, customer)
    row = Dispute.objects.get(account=account)
    assert (row.payment_id, row.amount) == (None, 7000000), "nobody can tell which one"
    assert _incidents(UNMATCHED, account=account.pk).count() == 1, "so a person is asked, once"
    assert _kinds(account, before) == [] and [_owes(bill)[0] for bill in bills] == ["paid", "paid"], "no bill changes"
    listed = w.staff("view_billing").get("dispute", account=account.pk, payment__isnull="true").json["data"]
    assert [each["id"] for each in listed] == [row.pk], f"who looks for work finds it in the list: {listed}"
    other = w.issued(account, 100)
    assert bt.refusal(_use, other) == "wrong_state", "and no other transfer is used until then"
    payments = [bill.allocations.get().payment for bill in bills]
    card = w.start(other)
    sandbox.complete(card.provider_ref, "succeeded")
    from mojo.apps.billing.services import attempts
    attempts.sync(card)

    def ship():
        """May the goods leave, and is it because of a dispute: both transfers' bills, then the card's."""
        found = [invoices.status(bt.fresh(bill)) for bill in (*bills, other)]
        return [(one.funds_cleared, one.is_disputed) for one in found]
    assert ship() == [(False, True), (False, True), (True, False)], f"it may be either transfer, never the card: {ship()}"
    stranger = _paid(w, sandbox, w.issued(w.account(mode="test"), 500))
    for wrong in (card.payment, stranger, w.pay(account, 5, method_kind="bank")):
        assert bt.refusal(disputes.set_payment, row, wrong.pk) == "not_found", "only a transfer of this account"

    staff, key = w.staff("record_payments"), bt.new_key()
    said = {"set_payment": {**bt.action(row, payment=payments[0].pk), "idempotency_key": key}}
    assert w.staff("view_billing").post(f"dispute/{row.pk}", said).status_code == 403, "who may only look"
    assert w.staff("record_payments", age=1000).post(f"dispute/{row.pk}", said).status_code == 440, "an old login"
    for _ in range(2):
        got = staff.post(f"dispute/{row.pk}", said)
        assert got.status_code == 200 and got.json["data"]["payment"]["id"] == payments[0].pk, f"{got.json}"
    rest = Dispute.objects.get(account=account, payment=None)
    assert (bt.fresh(row).taken_amount, rest.amount, rest.provider_ref) == (5000000, 2000000, row.provider_ref), \
        f"it takes what that one has, and the rest waits: {rest.amount}"
    assert bt.refusal(disputes.set_payment, row, payments[1].pk) == "wrong_state", "that part is settled"
    assert bt.refusal(disputes.set_payment, rest, payments[0].pk) == "wrong_state", "nothing is left of the first"
    assert ship() == [(False, False), (False, True), (True, False)], f"the other one still may be meant: {ship()}"
    disputes.set_payment(rest, payments[1].pk)
    assert [_owes(bill) for bill in bills] == [("open", 5000000), ("open", 2000000)], "both are owed again"
    assert ship() == [(False, False), (False, False), (True, False)], f"nothing waits for an answer: {ship()}"
    assert _kinds(account, before).count("payment.returned") == 2, f"{_kinds(account, before)}"
    _news(sandbox, customer)
    assert Dispute.objects.filter(account=account).count() == 2, "and it is not found again"
    bt.assert_books(account)


@th.django_unit_test("bank transfer, case 11d: a waiting transfer with money on it could be meant too")
def test_taken_back_from_a_waiting_one(opts):
    from mojo.apps.billing.models import Dispute
    from mojo.apps.billing.services import disputes
    w, sandbox, account = _world(opts, "trf-either")
    old, new = w.issued(account, 4000000), w.issued(account, 5000000)
    payment = _paid(w, sandbox, old)
    waiting = _choose(w, new)
    sandbox.fund(waiting.customer.provider_ref, 3000000)
    _news(sandbox, waiting.customer)
    sandbox.take_back(waiting.customer.provider_ref, 3000000)
    _news(sandbox, waiting.customer)
    row = Dispute.objects.get(account=account)
    assert row.payment_id is None and _owes(old) == ("paid", 0), "nothing is applied"
    assert bt.refusal(_use, new) == "wrong_state" and bt.fresh(waiting).status == "action_required", \
        "and the money on the new one is not used, because it may be gone"
    disputes.set_payment(row, payment.pk)
    payment = bt.fresh(payment)
    assert (payment.state, payment.returned_amount, _owes(old)) == ("cleared", 3000000, ("part_paid", 3000000)), \
        f"30,000.00 of the older one is owed again: {payment.returned_amount}"
    assert _use(new).payment.amount == 3000000 and _owes(new) == ("part_paid", 2000000), "then the other can be used"
    bt.assert_books(account)


@th.django_unit_test("use a transfer: who may, over REST")
def test_who_may(opts):
    w, sandbox, _ = _world(opts, "trf-who")
    group = w.group()
    account = w.account(group, mode="test")
    bill = w.issued(account, 5000)
    sandbox.fund(_choose(w, bill).customer.provider_ref, 3000)
    for who, caller in (("a viewer", w.staff("view_billing")), ("record_payments", w.staff("record_payments")),
                        ("another group's key", w.key(w.group(), *bt.STAFF)),
                        ("the customer", w.signed_in(w.member(group, "view_account_billing", "pay_account_billing")))):
        got = caller.post(f"invoice/{bill.pk}", {"use_transfer": bt.action(bill)})
        assert got.status_code in (403, 404), f"{who}: {got.status_code} {got.json}"
    assert _owes(bill) == ("open", 5000), "nothing moved"
    got = w.key(group, "manage_billing").post(f"invoice/{bill.pk}", {"use_transfer": bt.action(bill)})
    assert got.status_code == 200 and got.json["data"]["balance_amount"] == 2000, f"a key of the group may: {got.json}"
    bt.assert_books(account)


NUMBER = "000123456789"         # the fake bank's account


@th.django_unit_test("bank details: read from the provider while the transfer is waited for, and kept nowhere")
def test_details(opts):
    from mojo.apps.billing.models import BillingEvent, PaymentAttempt
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "trf-where")
    bill = w.issued(account, 5000)
    assert bt.refusal(attempts.transfer_details, bill) == "wrong_state", "nothing is waited for"
    w.start(bill)
    assert bt.refusal(attempts.transfer_details, bill) == "wrong_state", "nor with a page open"
    attempt = _choose(w, bill)
    where = attempts.transfer_details(bill)
    assert where == {
        "bank_name": "Test Bank", "account_holder": "Test Business", "routing_number": "110000000",
        "account_number": NUMBER, "reference": f"REF{attempt.provider_ref[-9:].upper()}"}, f"all a bank asks for: {where}"
    sandbox.fund(attempt.customer.provider_ref, 2000)
    attempts.sync(attempt)
    assert attempts.transfer_details(bill) == where, "the rest goes to the same place"
    stored = [list(model.objects.filter(account=account).values()) for model in (PaymentAttempt, BillingEvent)]
    assert not any(value in str(stored) for value in (NUMBER, where["reference"])), "billing keeps none of it"
    sandbox.fail_next("get_transfer_details", "timeout_before")
    assert bt.refusal(attempts.transfer_details, bill) == "provider_unavailable", "try again"
    sandbox.fund(attempt.customer.provider_ref, 3000)
    assert attempts.transfer_details(bill) is None, "paid a moment ago: nobody should send more"
    attempts.sync(attempt)
    assert _owes(bill) == ("paid", 0) and bt.refusal(attempts.transfer_details, bill) == "wrong_state", "and it is over"
    bt.assert_books(account)


@th.django_unit_test("bank details: only for who may pay the invoice and for staff, and in no log or list")
def test_details_access(opts):
    from django.db.models import Q
    from mojo.apps.logit.models import Log
    w, sandbox, _ = _world(opts, "trf-see")
    see, pay = "view_account_billing", "pay_account_billing"
    top = w.group()
    group, person = w.group(top), w.user()
    account, own = w.account(group, mode="test"), w.account(user=person, mode="test")
    bill, theirs = w.issued(account, 5000), w.issued(own, 5000)
    for row in (bill, theirs):
        _choose(w, row)
    payer, viewer = w.signed_in(w.member(group, pay)), w.staff("view_billing")
    mine, staff = f"my/transfer/{bill.uuid}", f"transfer/{bill.pk}"
    for who, caller, path in (
            ("who may pay it", payer, mine), ("a key that may", w.key(group, pay), mine),
            ("a person, for their own", w.signed_in(person), f"my/transfer/{theirs.uuid}"),
            ("staff", viewer, staff), ("who records payments", w.staff("record_payments"), staff),
            ("staff of this business", w.signed_in(w.member(top, "manage_billing")), staff),
            ("its own key", w.key(group, "view_billing"), staff)):
        got = caller.get(path)
        assert got.status_code == 200 and got.json["data"]["account_number"] == NUMBER, f"{who}: {got.status_code}"
    for who, caller, path in (
            ("who may only look", w.signed_in(w.member(group, see)), mine),
            ("a parent's member", w.signed_in(w.member(top, see, pay)), mine),
            ("another customer", w.signed_in(w.member(w.group(), see, pay)), mine),
            ("somebody's own invoice", payer, f"my/transfer/{theirs.uuid}"),
            ("staff, on the customer's page", viewer, mine),
            ("a draft", payer, f"my/transfer/{w.draft(account).uuid}"),
            ("the customer, on the staff's", w.signed_in(w.member(group, see, pay)), staff),
            ("staff of another business", w.signed_in(w.member(w.group(), *bt.STAFF)), staff),
            ("who only sends refunds", w.staff("refund_payments"), staff),
            ("nobody", bt.Caller(opts.client, "nope"), staff), ("nobody at all", bt.Caller(opts.client, "nope"), mine)):
        got = caller.get(path)
        assert got.status_code in (401, 403, 404) and NUMBER not in str(got.response), f"{who}: {got.status_code}"
    assert bt.answer(payer.get(f"my/transfer/{w.issued(account).uuid}")) == (409, "wrong_state"), "none is waited for"
    boss = w.staff()
    for path in ("invoice", f"invoice/{bill.pk}", "attempt", "event", "account"):
        for fields in ({}, {"graph": "default"}, {"download_format": "csv"}):
            got = boss.get(path, **fields)
            assert got.status_code == 200 and NUMBER not in str(got.response), f"{path} {fields} shows it"
    found = Log.objects.filter(Q(log__contains=NUMBER) | Q(payload__contains=NUMBER))
    assert not found.exists(), f"it is in the log: {list(found.values_list('path', 'kind'))[:3]}"
    assert Log.objects.filter(path__endswith=mine).exists(), "the call itself is in the log, or this proves nothing"
