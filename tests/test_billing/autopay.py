"""Autopay: what the customer agrees to, what waits for them, and when a try is made again.

Invoices are issued on the real day. Here they are due years later, so that a run
charges none until a test sets the due date it needs."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt

day = datetime.date.fromisoformat


def _world(opts, name, **issuer):
    w = bt.World(opts, name, **{"auto_issue_days": 0, "terms_days": 5000, **issuer})
    return w, w.provider()


def _events(account, *kinds):
    """The events of these kinds, or all of them, oldest first."""
    from mojo.apps.billing.models import BillingEvent
    rows = BillingEvent.objects.filter(account=account).order_by("pk")
    return list(rows.filter(kind__in=kinds) if kinds else rows)


def _went(w, account, *days):
    """The kinds of the events the run writes on these days."""
    before = len(_events(account))
    w.run(account, *days)
    return [event.kind for event in _events(account)[before:]]


def _bills(account):
    from mojo.apps.billing.models import Invoice
    return list(Invoice.objects.filter(account=account).order_by("pk"))


def _due(invoice, due_on):
    type(invoice).objects.filter(pk=invoice.pk).update(due_on=due_on)
    return bt.fresh(invoice)


def _tries(invoice):
    from mojo.apps.billing.models import PaymentAttempt
    return list(PaymentAttempt.objects.filter(invoice=invoice).order_by("pk"))


def _customer(w, sandbox, plan=None, due_on="2037-03-01", kind="card", agree=True, **method):
    """An account with a saved method, consent, and one subscription's invoice."""
    account = w.account(mode="test")
    w.save_method(sandbox, account, kind, **method)
    if agree:
        w.agree(account)
    w.subscribe(account, plan or w.plan(), "2037-02-19")
    w.run(account, "2037-02-19")
    return bt.fresh(account), _due(_bills(account)[0], due_on)


def _waits_for(invoice):
    """The day it is charged, as the customer reads it."""
    from mojo.apps.billing.services import autopay
    found = autopay.will_charge(bt.fresh(invoice))
    return found and found.isoformat()


def _gets_a_job(account, on):
    """Whether the hourly run has something to do for the account on that day."""
    from mojo.apps.billing.services import recurring
    return account.pk in recurring.due_accounts(datetime.datetime.fromisoformat(f"{on}T12:00+00:00"))


@th.django_unit_test("autopay consent: the words, their version, and what is kept")
def test_consent(opts):
    from mojo.helpers.crypto.hash import hash_to_hex
    from mojo.apps.billing.models import AutopayConsent
    from mojo.apps.billing.services import autopay, providers
    w, sandbox = _world(opts, "auto-text", legal_name="Laundry Works LLC")
    account = w.account(mode="test")
    words, version = autopay.text(account)
    assert words == (
        "I allow Laundry Works LLC to charge my default payment method for each recurring invoice on its due "
        "date. If a payment fails, it may be tried again within about a week. A charge above my limit, or much "
        "larger than usual, waits for my approval. I can turn this off at any time."), f"word for word: {words}"
    assert version == hash_to_hex(words)[:12] and len(version) == 12, f"the version is of these words: {version}"
    assert bt.refusal(autopay.turn_on, account, version) == "wrong_state", "nothing to charge yet"
    w.save_method(sandbox, account)
    assert bt.refusal(autopay.turn_on, account, "0" * 12) == "record_changed", "other words than these"
    for bad in (0, -5, "100", True):
        assert bt.refusal(autopay.turn_on, account, version, bad) == "invalid_field", f"a limit of {bad!r}"
    assert not AutopayConsent.objects.filter(account=account).exists(), "a refusal leaves nothing"

    key, revision = bt.new_key(), bt.fresh(account).revision
    first = autopay.turn_on(account, version, 5000, key=key)
    assert (first.text, first.max_amount, first.starts_on, first.user, first.ip, first.revoked_at) == \
        (words, 5000, account.issuer.local_day(), None, None, None), f"kept as shown: {first.__dict__}"
    assert bt.fresh(account).revision == revision + 1, "the account changed"
    assert autopay.turn_on(account, version, 5000, key=key).pk == first.pk, "a repeat is the same one"
    AutopayConsent.objects.filter(pk=first.pk).update(starts_on="2026-01-05")
    second = autopay.turn_on(account, version)
    assert (second.starts_on, second.max_amount) == (day("2026-01-05"), None), "a new limit keeps the first day"
    assert bt.fresh(first).revoked_at and autopay.find(account).pk == second.pk, "one is in force"
    autopay.turn_off(account)
    autopay.turn_off(account)
    assert autopay.find(account) is None, "it can always be turned off"
    assert autopay.turn_on(account, version, 5000, key=key).pk == first.pk and autopay.find(account) is None, \
        "a late repeat does not turn it on again"
    off = bt.new_key()
    third = autopay.turn_on(account, version)
    autopay.turn_off(account, key=off)
    fourth = autopay.turn_on(account, version)
    autopay.turn_off(account, key=off)
    assert (third.starts_on, autopay.find(account)) == (account.issuer.local_day(), fourth), \
        "after a no it starts today, and a late repeat of the no is old"
    assert [(event.kind[8:], event.data) for event in _events(account, "autopay.turned_on", "autopay.turned_off")] == [
        ("turned_on", {"consent": first.pk, "max_amount": 5000}), ("turned_on", {"consent": second.pk, "max_amount": None}),
        ("turned_off", {"consent": second.pk, "max_amount": None}), ("turned_on", {"consent": third.pk, "max_amount": None}),
        ("turned_off", {"consent": third.pk, "max_amount": None}), ("turned_on", {"consent": fourth.pk, "max_amount": None}),
    ], "each change once"
    got = bt.at_once(3, lambda n: autopay.turn_on(account, version, 100 + n).pk)
    assert len(set(got)) == 3 and AutopayConsent.objects.filter(account=account, revoked_at=None).count() == 1, \
        f"three at once: the last is in force: {got}"
    providers.BillingProvider.objects.filter(pk=sandbox.row.pk).update(is_active=False)
    assert bt.refusal(autopay.turn_on, account, version) == "wrong_state", "nobody can charge this method now"


@th.django_unit_test("autopay: a bill over the limit or much larger than usual waits")
def test_too_large(opts):
    from mojo.apps.billing.services import autopay, discounts, pending, subscriptions
    w, sandbox = _world(opts, "auto-large")
    monthly = w.plan(calendar_month=True)
    rising, yearly = w.plan(9900, (10900, "2037-03-01"), calendar_month=True), w.plan(120000, interval="year")

    def add(amount):
        return lambda account: pending.add_pending(account, "Repair", amount, reason="x")

    def more(quantity=1, plan=monthly, start="2037-02-10", **fields):
        return lambda account: w.subscribe(account, plan, start, quantity=quantity, **fields)

    def signup(account):
        w.subscribe(account, monthly, "2037-02-20", pay_first=True)
        bill = _bills(account)[0]
        assert bill.total_amount == 3182, f"9 of 28 days: {bill.total_amount}"
        w.pay(account, 3182, bill)

    def free(account):
        discounts.add_discount(account, name="Free", percent_bps=10000, ends_on="2037-02-28", reason="x")
        w.subscribe(account, monthly, "2037-02-01")

    def usual(plan=monthly, **fields):
        return lambda account: w.subscribe(account, plan, "2037-02-01", **fields)
    for why, before, after, limit, total, waits in (
            ("the same again", usual(), None, None, 9900, ""),
            ("twice as much", usual(), add(9900), None, 19800, ""),
            ("a cent over twice as much", usual(), add(9901), None, 19801, "unusual"),
            ("a second kiosk", usual(), more(), None, 26518, ""),
            ("a quantity of 100 for 1", usual(), more(100), None, 1671686, "unusual"),
            ("a first full month", signup, None, None, 9900, ""),
            ("after a free month", free, None, None, 9900, ""),
            ("a first bill of any size", None, more(500, start="2037-03-01"), None, 4950000, ""),
            ("a first bill over the limit", None, more(500, start="2037-03-01"), 4949999, 4950000, "limit"),
            ("at the limit", usual(), None, 9900, 9900, ""),
            ("over the limit", usual(), None, 9899, 9900, "limit"),
            ("a new kiosk over the limit", usual(), more(), 26517, 26518, "limit"),
            ("over both", usual(), add(90000), 5000, 99900, "limit"),
            ("a new price for all (case 6)", usual(rising), more(plan=rising, start="2037-02-20"), None, 24982, ""),
            ("a new one at an agreed price (case 6)", usual(rising),
             more(plan=rising, start="2037-02-20", custom_unit_amount=8900), None, 22661, ""),
            ("a large one-time charge (case 10)", usual(custom_unit_amount=10000), add(115000), None, 125000, "unusual"),
            ("a new one after a one-time charge", lambda account: (usual()(account), add(90000)(account)), more(9),
             None, 159461, "")):
        account = w.account(mode="test")
        w.save_method(sandbox, account)
        w.agree(account, max_amount=limit)
        if before:
            before(account)
            w.run(account, "2037-02-20")
        if after:
            after(account)
        w.run(account, "2037-03-01")
        bill = _bills(account)[-1]
        assert (bill.total_amount, bill.autopay_state) == (total, "held" if waits else ""), \
            f"{why}: expected {total} {waits or 'charged'}, got {bill.total_amount} {bill.autopay_state!r}"
        held = [event.data for event in _events(account, "autopay.held") if event.invoice_id == bill.pk]
        assert held == ([{"amount": total, "why": waits}] if waits else []), f"{why}: told once: {held}"
        assert bt.fresh(bill).is_held() is bool(waits), f"{why}: and the customer is asked"

    for why, settle, then in (("approved", lambda bill: autopay.approve(bill), ""),
                              ("paid by hand", lambda bill: w.pay(bill.account, 120000, bill), ""),
                              ("still waiting", lambda bill: None, "held")):
        account = w.account(mode="test")
        w.save_method(sandbox, account)
        w.agree(account)
        kiosk = w.subscribe(account, monthly, "2037-02-01")
        w.run(account, "2037-02-01")
        subscriptions.cancel(kiosk, today=day("2037-02-02"))
        w.subscribe(account, yearly, "2037-02-15")
        w.run(account, "2037-02-15")
        first = _bills(account)[1]
        assert (first.total_amount, first.autopay_state) == (120000, "held"), f"{why}: a first yearly bill waits"
        settle(first)
        w.run(account, "2038-02-15")
        second = _bills(account)[2]
        assert (second.total_amount, second.autopay_state) == (120000, then), \
            f"{why}: the next one is as usual only when the customer accepted the first: {second.autopay_state!r}"

    account = w.account(mode="test")
    w.save_method(sandbox, account)
    w.agree(account)
    usual()(account)
    w.run(account, "2037-02-01")
    more(100)(account)
    w.run(account, "2037-04-01")
    april, march = _bills(account)[:0:-1]
    assert [(bill.total_amount, bill.autopay_state) for bill in (march, april)] == [(1671686, "held"), (999900, "held")], \
        "a wrong quantity that nobody accepted never becomes usual"
    autopay.turn_off(account)
    bt.fresh(march).save()          # stored last, so the database would give it last
    w.agree(account)
    assert [bt.fresh(bill).autopay_state for bill in (march, april)] == ["held", "held"], \
        "nor when autopay is turned on again: the oldest bill is looked at first"


@th.django_unit_test("autopay, case 10: a bill that waits is charged on its due date once it is approved")
def test_approve(opts):
    from mojo.apps.billing.services import autopay, pending
    w, sandbox = _world(opts, "auto-wait")

    def held():
        account = w.account(mode="test")
        w.save_method(sandbox, account)
        w.agree(account)
        w.subscribe(account, w.plan(calendar_month=True), "2037-02-01", custom_unit_amount=10000)
        w.run(account, "2037-02-01")
        w.pay(account, 10000, _bills(account)[0])
        pending.add_pending(account, "Repair", 115000, reason="x")
        w.run(account, "2037-03-01")
        return account, _due(_bills(account)[1], "2037-03-11")
    account, bill = held()
    assert (_waits_for(bill), bill.is_held()) == (None, True), "it waits"
    assert _went(w, account, "2037-03-11", "2037-03-12") == [] and bt.fresh(bill).balance_amount == 125000, \
        "without approval nothing is charged"
    assert not _gets_a_job(account, "2037-03-12"), "and the run has nothing to do"
    account, bill = held()
    key = bt.new_key()
    got = bt.at_once(3, lambda n: autopay.approve(bill, key=key, expected_revision=bill.revision).autopay_state)
    assert got == ["approved"] * 3, f"approved, and a repeat is the same: {got}"
    assert bt.refusal(autopay.approve, bill) == "wrong_state", "it waits no more"
    assert [event.data for event in _events(account, "autopay.approved")] == [{"amount": 125000, "why": "unusual"}], \
        "told once, with the reason it waited"
    assert _waits_for(bill) == "2037-03-11", "the customer sees when"
    assert _went(w, account, "2037-03-10") == [], "not before the due date"
    assert (_gets_a_job(account, "2037-03-10"), _gets_a_job(account, "2037-03-11")) == (False, True), "then a job"
    assert _went(w, account, "2037-03-11", "2037-03-11") == ["payment.started", "invoice.paid", "payment.cleared"], \
        "then it is charged once"
    assert [row.amount for row in _tries(bill)] == [125000], "all of it"
    bt.assert_books(account)

    account, bill = held()
    autopay.approve(bill)
    autopay.turn_off(account)
    assert bt.fresh(bill).autopay_state == "" and _went(w, account, "2037-03-11") == [], "a no ends the approval"
    w.agree(account)
    assert bt.fresh(bill).autopay_state == "held", "turned on again, it waits again"
    w.agree(account, max_amount=125000)
    assert bt.fresh(bill).autopay_state == "held", "a higher limit does not make it usual"
    w.pay(account, 125000, bill)
    assert (bt.fresh(bill).is_held(), bt.refusal(autopay.approve, bill)) == (False, "wrong_state"), \
        "paid by hand, there is nothing to approve"
    bt.assert_books(account)


@th.django_unit_test("autopay, case 8: a card is tried again after 3, 2 and 2 days, then it gives up")
def test_card_again(opts):
    w, sandbox = _world(opts, "auto-card")
    account, bill = _customer(w, sandbox)
    assert _waits_for(bill) == "2037-03-01", "charged on the due date"
    assert _went(w, account, "2037-02-28") == [], "not a day before"
    for on, code, then in (("2037-03-01", "insufficient_funds", "2037-03-04"), ("2037-03-04", "declined", "2037-03-06"),
                           ("2037-03-06", "insufficient_funds", "2037-03-08"), ("2037-03-08", "declined", None)):
        sandbox.fail_next("charge_saved_method", code)
        assert _went(w, account, on) == ["payment.started", "payment.failed"], f"{on}: one try"
        assert _waits_for(bill) == then, f"{on}: the next is on {then}, got {_waits_for(bill)}"
        if then:
            early = (day(then) - datetime.timedelta(days=1)).isoformat()
            assert _went(w, account, on, early) == [], f"{on}: none before {then}"
    assert _went(w, account, "2037-03-08", "2037-03-09", "2037-04-09")[0] == "autopay.failed", "it says that it gave up"
    failed = _events(account, "autopay.failed")
    assert [(event.invoice_id, event.data) for event in failed] == [
        (bill.pk, {"failure_code": "declined", "amount": 9900, "tries": 4})], f"once: {[e.data for e in failed]}"
    assert len(_tries(bill)) == 4 and bt.fresh(bill).autopay_state == "failed", "and stops there"
    assert {row.source for row in _tries(bill)} == {"autopay"}, "each try says who made it"

    following = _bills(account)[1]
    assert following.autopay_state == "" and _waits_for(following), "the next invoice is charged as usual"
    _due(following, "2037-04-10")
    assert _went(w, account, "2037-04-10") == ["payment.started", "invoice.paid", "payment.cleared"], "on its own day"
    bt.assert_books(account)

    account, bill = _customer(w, sandbox)
    sandbox.fail_next("charge_saved_method", "expired_card")
    assert _went(w, account, "2037-03-01") == ["payment.started", "payment.failed"], "an expired card"
    assert _waits_for(bill) is None, "is not tried again"
    assert _went(w, account, "2037-03-01", "2037-03-10") == ["autopay.failed"] and len(_tries(bill)) == 1, "one try"

    account, bill = _customer(w, sandbox, due_on="2037-02-28")
    sandbox.fail_next("charge_saved_method", "declined")
    assert _went(w, account, "2037-03-03") == ["payment.started", "payment.failed"], "case 4: charged late after an outage"
    assert _waits_for(bill) == "2037-03-06", "case 4: the next try counts from the day it failed"

    account, bill = _customer(w, sandbox)
    sandbox.fail_next("charge_saved_method", "declined")
    w.run(account, "2037-03-01")
    from mojo.apps.billing.services import methods
    methods.set_default(w.save_method(sandbox, account))
    assert _went(w, account, "2037-03-04") == ["payment.started", "invoice.paid", "payment.cleared"], \
        "the next try is on the card that is the default then"


@th.django_unit_test("autopay: a bank debit is tried once more, and nothing else happens while it is on its way")
def test_bank(opts):
    from mojo.apps.billing.services import attempts
    w, sandbox = _world(opts, "auto-bank")

    def settle(bill, **values):
        sandbox.change(_tries(bill)[-1].provider_ref, **values)
        attempts.sync(_tries(bill)[-1])
    account, bill = _customer(w, sandbox, kind="bank")
    assert _went(w, account, "2037-03-01", "2037-03-02", "2037-03-05") == ["payment.started", "payment.pending"], \
        "on its way, one debit is enough"
    assert (_waits_for(bill), bt.fresh(bill).pending_amount) == (None, 9900), "nothing else is charged"
    from mojo.apps.billing.models import BillingEvent
    settle(bill, status="failed", failure_code="insufficient_funds")
    BillingEvent.objects.filter(invoice=bill, kind="payment.failed").update(created="2037-03-06T12:00Z")
    assert _waits_for(bill) == "2037-03-09", "3 days after it failed"
    assert _went(w, account, "2037-03-08", "2037-03-09") == ["payment.started", "payment.pending"], "once more"
    settle(bill, status="failed", failure_code="insufficient_funds")
    assert _waits_for(bill) is None, "and no more"
    assert _went(w, account, "2037-03-09", "2037-03-18") == ["autopay.failed"], "it gives up"
    assert _events(account, "autopay.failed")[0].data == {
        "failure_code": "insufficient_funds", "amount": 9900, "tries": 2}, "after two tries"
    bt.assert_books(account)
    account, bill = _customer(w, sandbox, kind="bank")
    w.run(account, "2037-03-01")
    settle(bill, status="failed", failure_code="declined")
    assert _went(w, account, "2037-03-09") == ["autopay.failed"] and len(_tries(bill)) == 1, "a closed bank account is final"


@th.django_unit_test("autopay, case 9: when the bank wants the customer, the try is closed and the customer pays")
def test_customer_needed(opts):
    from mojo.apps.billing.services import attempts, autopay
    w, sandbox = _world(opts, "auto-ask")
    account, bill = _customer(w, sandbox, confirm=True)
    assert _went(w, account, "2037-03-01") == ["payment.started", "payment.action_required"], "told once"
    tried = _tries(bill)[0]
    assert (tried.status, tried.failure_code, bt.fresh(bill).balance_amount) == ("canceled", "action_required", 9900), \
        f"closed, nothing taken: {tried.status} {tried.failure_code}"
    assert sandbox.payment(tried.provider_ref).status == "canceled", "also at the provider"
    assert _events(account, "payment.action_required")[0].data == {"attempt": tried.uuid, "amount": 9900}, "with the try"
    assert _waits_for(bill) is None, "it will not be charged"
    assert _went(w, account, "2037-03-01", "2037-03-08") == [] and len(_tries(bill)) == 1, "no more tries, no second event"
    assert bt.fresh(bill).autopay_state == "failed", "it gave up"
    paid = w.start(bill, method=str(tried.payment_method.uuid))
    assert paid.status == "action_required" and paid._redirect_url and paid.failure_code == "", \
        f"by hand the same card opens the bank's page: {paid.status} {paid._redirect_url}"
    sandbox.complete(paid.provider_ref, "succeeded")
    assert attempts.sync(paid).status == "succeeded" and bt.fresh(bill).shown_status() == "paid", "and is paid"
    bt.assert_books(account)

    for who in ("the next run", "the customer"):        # the process died before it closed the try
        account, bill = _customer(w, sandbox, confirm=True)
        attempts.start(autopay._next_try(bill, day("2037-03-01")))
        assert _tries(bill)[0].status == "action_required" and _waits_for(bill) is None, "left open"
        if who == "the next run":
            sandbox.fail_next("cancel_payment", "other")
            assert _went(w, account, "2037-03-01") == [] and _tries(bill)[0].is_open() and len(_tries(bill)) == 1, \
                "while the provider does not close it, it makes no other"
            assert _went(w, account, "2037-03-01", "2037-03-01") == [] and bt.fresh(bill).autopay_state == "failed", \
                "it closes the try and gives up"
        else:
            sandbox.complete(w.start(bill).provider_ref, "succeeded")
            attempts.sync(_tries(bill)[1])
        assert [row.status for row in _tries(bill)] == ["canceled"] + ["succeeded"] * (who == "the customer"), \
            f"{who}: the try is closed"
        bt.assert_books(account)


@th.django_unit_test("autopay: after a lost answer nothing is charged again for a day")
def test_lost_answer(opts):
    from mojo.helpers import dates
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import attempts, autopay
    w, sandbox = _world(opts, "auto-lost")

    def lose(how):
        account, bill = _customer(w, sandbox)
        sandbox.fail_next("charge_saved_method", how)
        try:
            w.run(account, "2037-03-01")
        except Exception as err:
            assert type(err).__name__ == "ProviderUnavailable", f"the run says why: {err!r}"
        else:
            raise AssertionError(f"{how}: a run that lost an answer must fail")
        return account, bill

    account, bill = lose("timeout_before")
    row = _tries(bill)[0]
    wait = row.expires_at - row.created
    assert row.status == "unknown" and abs(wait - datetime.timedelta(hours=24)) < datetime.timedelta(minutes=1), \
        f"it may be paid until tomorrow: {row.status} {wait}"
    before = sandbox.calls().count("charge_saved_method")
    w.run(account, "2037-03-01", "2037-03-01")
    attempts.sweep(PaymentAttempt.objects.filter(pk=row.pk))
    assert _waits_for(bill) is None and bt.refusal(w.start, bill) == "payment_in_progress", "nobody pays it again"
    assert (sandbox.calls().count("charge_saved_method"), len(_tries(bill))) == (before, 1), "no other call"
    PaymentAttempt.objects.filter(pk=row.pk).update(expires_at=dates.utcnow())
    attempts.sweep(PaymentAttempt.objects.filter(pk=row.pk))
    assert bt.fresh(row).status == "canceled" and _waits_for(bill) == "2037-03-01", "the provider never had it"
    assert _went(w, account, "2037-03-02") == ["payment.started", "invoice.paid", "payment.cleared"], "a new try"
    bt.assert_books(account)

    account, bill = lose("timeout_after")
    attempts.sweep(PaymentAttempt.objects.filter(invoice=bill))
    assert _went(w, account, "2037-03-01", "2037-03-02") == [], "the money was taken, so nothing is left to do"
    assert [row.status for row in _tries(bill)] == ["succeeded"] and bt.fresh(bill).shown_status() == "paid", "once"
    bt.assert_books(account)

    account, bill = _customer(w, sandbox)
    assert autopay._next_try(bill, day("2037-03-01")).status == "created", "the process died before the call"
    before = sandbox.calls().count("charge_saved_method")
    assert _went(w, account, "2037-03-01", "2037-03-05") == [], "nobody starts it again"
    assert sandbox.calls().count("charge_saved_method") == before, "nor calls the provider"


@th.django_unit_test("autopay: credit first, and it gives up on a returned payment or without a method")
def test_credit_and_giving_up(opts):
    from mojo.apps.billing.services import attempts, methods, payments
    w, sandbox = _world(opts, "auto-credit")
    account, bill = _customer(w, sandbox)
    w.pay(account, 4000)
    assert _went(w, account, "2037-03-01") == [
        "invoice.credit_used", "payment.started", "invoice.paid", "payment.cleared"], "the credit, then the card"
    paid = _tries(bill)[0]
    assert (paid.amount, bt.fresh(account).credit_amount) == (5900, 0), f"only the rest: {paid.amount}"
    sandbox.complete(paid.provider_ref, "returned")
    attempts.sync(paid)
    assert (bt.fresh(bill).balance_amount, _waits_for(bill)) == (5900, None), "the money went back, and is not taken again"
    assert len(_events(account, "autopay.turned_off")) == 1, "a debit they took back at their bank ends it"
    assert _went(w, account, "2037-03-02", "2037-03-08") == [] and len(_tries(bill)) == 1, "so nothing is charged"
    bt.assert_books(account)

    account, bill = _customer(w, sandbox)
    payments.return_payment(w.pay(account, 9900, bill), "Bounced")
    assert _waits_for(bill) is None, "a check they sent bounced, so the card is not charged for it"
    assert _went(w, account, "2037-03-01") == ["autopay.failed"] and _tries(bill) == [], "a person looks at it"
    assert _events(account, "autopay.failed")[0].data == {"failure_code": "returned", "amount": 9900, "tries": 0}, "why"

    account, bill = _customer(w, sandbox)
    w.pay(account, 20000)
    assert _went(w, account, "2037-03-01", "2037-03-01") == ["invoice.paid", "invoice.credit_used"] \
        and _tries(bill) == [], "credit that is enough leaves nothing to charge"

    account, bill = _customer(w, sandbox)
    methods.remove(account.default_payment_method)
    assert _waits_for(bill) is None, "nothing to charge"
    assert _went(w, account, "2037-02-28", "2037-03-01", "2037-03-08") == ["autopay.failed"], "it says so on the due date"
    assert _events(account, "autopay.failed")[0].data == {"failure_code": "no_method", "amount": 9900, "tries": 0}, "why"
    w.save_method(sandbox, account)
    assert _went(w, account, "2037-03-09") == [] and _tries(bill) == [], "and does not start again"


@th.django_unit_test("autopay: what is sent back is not charged again")
def test_sent_back(opts):
    from mojo.apps.billing.services import attempts, credits, refunds
    w, sandbox = _world(opts, "auto-back")
    account, bill = _customer(w, sandbox)
    _went(w, account, "2037-03-01")
    paid = _tries(bill)[0]
    sandbox.complete(paid.provider_ref, "refunded", 5000)
    payment = attempts.sync(paid).payment
    assert (payment.shortfall_amount, _waits_for(bill)) == (5000, None), "50.00 was sent back at the provider"
    assert _went(w, account, "2037-03-02", "2037-03-08") == [] and len(_tries(bill)) == 1, "the bill stays paid"
    credits.credit(bill, "Late", lines=[{"line": bill.lines.get().pk, "amount": 7000}])
    refunds.send(refunds.create(payment, "Late", bt.new_key()))
    assert bt.fresh(payment).refunded_amount == 7000, "the other 20.00 were sent back from here"
    assert _went(w, account, "2037-03-09") == [] and len(_tries(bill)) == 1, "nor is that"
    assert len(_events(account, "autopay.turned_off", "autopay.failed")) == 0, "autopay goes on as before"
    bt.assert_books(account)


@th.django_unit_test("autopay: who and what is never charged")
def test_never(opts):
    from mojo.apps.account.models import Group, User
    from mojo.apps.billing.services import autopay, invoices
    w, sandbox = _world(opts, "auto-never")
    plan = w.plan()

    def ready(account):
        w.save_method(sandbox, account)
        w.agree(account)
        w.subscribe(account, plan, "2037-02-19")
        w.run(account, "2037-02-19")
        return account, _due(_bills(account)[0], "2037-03-01")

    def never(why, account, bill, *kinds):
        assert _waits_for(bill) is None, f"{why}: no charge is announced"
        assert _went(w, account, "2037-03-01", "2037-03-02") == list(kinds), f"{why}: nothing happens"
        assert _tries(bill) == [] and bt.fresh(bill).balance_amount == bill.balance_amount, f"{why}: never charged"

    person, parent, group = w.user(), w.group(), w.group()
    child = w.group(parent)
    for why, payer, close in (
            ("a closed person", {"user": person}, lambda: User.objects.filter(pk=person.pk).update(is_active=False)),
            ("a closed group", {"group": group}, lambda: Group.objects.filter(pk=group.pk).update(is_active=False)),
            ("a closed parent", {"group": child}, lambda: Group.objects.filter(pk=parent.pk).update(is_active=False))):
        account, bill = ready(w.account(mode="test", **payer))
        assert _waits_for(bill) == "2037-03-01", f"{why}: before that it would be charged"
        close()
        never(why, account, bill)

    account, bill = _customer(w, sandbox, agree=False)
    never("no consent", account, bill)
    w.agree(account, "2037-03-02")
    never("due before the consent", account, bill)
    account, bill = ready(w.account(mode="test"))
    autopay.turn_off(account)
    never("turned off", account, bill)
    account, _ = ready(w.account(mode="test"))
    w.pay(account, 9900, _bills(account)[0])
    never("an invoice typed by hand", account, _due(w.issued(account, 500), "2037-03-01"))
    account = w.account(mode="test")
    w.save_method(sandbox, account)
    w.agree(account)
    w.subscribe(account, plan, "2037-03-01", pay_first=True)
    never("a sign-up", account, _bills(account)[0])
    account, bill = ready(w.account(mode="test"))
    invoices.void(bill, "x")
    never("a void invoice", account, bt.fresh(bill))


@th.django_unit_test("autopay: what changed while the run waited for the lock counts")
def test_waited(opts):
    from mojo.apps.billing.models import PaymentMethod
    from mojo.apps.billing.services import autopay, invoices, methods
    w, sandbox = _world(opts, "auto-waited")
    for why, change, state in (
            ("autopay is off", lambda account, bill: autopay.turn_off(account), ""),
            ("it is paid", lambda account, bill: w.pay(account, 9900, bill), ""),
            ("it is void", lambda account, bill: invoices.void(bill, "x"), ""),
            ("the limit is lower", lambda account, bill: w.agree(account, max_amount=50), "held"),
            ("the method is gone", lambda account, bill: methods.remove(PaymentMethod.objects.get(account=account)),
             "failed"),
            ("the customer pays", lambda account, bill: w.start(bill), ""),
            ("another run was first", lambda account, bill: autopay.charge(bill, day("2037-03-01")), "")):
        account, bill = _customer(w, sandbox)
        assert autopay.due(day("2037-03-01")).filter(pk=bill.pk).exists(), "the run found it"
        change(account, bill)
        before = sandbox.calls().count("charge_saved_method")
        autopay.charge(bill, day("2037-03-01"))
        assert sandbox.calls().count("charge_saved_method") == before, f"{why}: it is not charged"
        assert bt.fresh(bill).autopay_state == state, f"{why}: {bt.fresh(bill).autopay_state!r}"
        bt.assert_books(account)


@th.django_unit_test("autopay: at the same moment, one payment is made")
def test_at_once(opts):
    from mojo.apps.billing.models import Payment
    from mojo.apps.billing.services import autopay, recurring
    w, sandbox = _world(opts, "auto-race")
    today = day("2037-03-01")
    for why, calls in (
            ("three runs", lambda account, bill: [lambda: recurring.run_account(account.pk, today)] * 3),
            ("a run, and the customer with a saved card", lambda account, bill: [
                lambda: recurring.run_account(account.pk, today),
                lambda: w.start(bill, method=str(account.default_payment_method.uuid))]),
            ("a run, and the customer on the provider's page", lambda account, bill: [
                lambda: recurring.run_account(account.pk, today), lambda: w.start(bill)]),
            ("a run, and a no", lambda account, bill: [
                lambda: recurring.run_account(account.pk, today), lambda: autopay.turn_off(account)])):
        for _ in range(3):
            account, bill = _customer(w, sandbox)
            each = calls(account, bill)
            got = bt.at_once(len(each), lambda n: each[n]() and None)
            assert set(got) <= {None, "payment_in_progress", "wrong_state"}, f"{why}: {got}"
            paid = [row.amount for row in Payment.objects.filter(account=account)]
            took = [row for row in sandbox.all("payments")
                    if row.status == "succeeded" and row.reference in {row.uuid for row in _tries(bill)}]
            assert paid in ([], [9900]) and len(took) == len(paid), f"{why}: at most one payment: {paid} {took}"
            assert paid or why not in ("three runs", "a run, and the customer with a saved card"), f"{why}: it is paid"
            bt.assert_books(account)
