"""The payment adapter against a real Stripe sandbox: what the stand-in only claims.

Nobody can press Pay here, so what a page leads to is started through the API, the way the
page does it. Pressing Pay, and the form in Stripe's email about a refund, need a person.
"""
import datetime
import os
import re
import time
import uuid

from testit import TestitSkip
from testit import helpers as th
from tests.test_billing_stripe_sandbox import connect, sandbox_key

RETURN = "https://shop.example.com/billing#invoice"
AGREED = {"customer_acceptance": {"type": "offline"}}
CARD, DEBIT, TRANSFER = "card", "us_bank_account", "customer_balance"


def _now():
    from mojo.helpers import dates
    return dates.utcnow()


def _wait(read, is_done, what, seconds=90):
    """Read until it is done. In a sandbox a debit takes seconds and not days. When Stripe is
    busy it gives no answer, and the next read asks again, as billing does."""
    from mojo.apps.billing.services.providers.base import ProviderUnavailable
    until = time.monotonic() + seconds
    while True:
        try:
            found = read()
        except ProviderUnavailable as err:
            found = err
        else:
            if is_done(found):
                return found
        assert time.monotonic() < until, f"after {seconds} seconds: {what}: {found}"
        time.sleep(2)


def _paid_with(state):
    return state.paid_with, state.brand, state.last4


class Shop:
    """The adapter, and Stripe itself for what a customer or a bank does."""

    def __init__(self):
        from mojo.apps.billing.services.providers.stripe import StripeProvider
        self.api = connect()
        values = {"mode": "test", "api_key": sandbox_key()}
        self.account = StripeProvider(**values).call("check_connection")
        self.provider = StripeProvider(account_ref=self.account.account_ref, **values)

    def call(self, name, *args, **values):
        return self.provider.call(name, *args, **values)

    def refused(self, name, *args, **values):
        """The failure code it is refused with, or None when it works."""
        from mojo.apps.billing.services.providers.base import ProviderRefused
        try:
            self.call(name, *args, **values)
        except ProviderRefused as err:
            return err.failure_code or "refused"

    def customer(self, email="ap@example.com"):
        return self.call("create_customer", uuid.uuid4().hex, email and "Test Customer", email)

    def attach(self, customer, token):
        return self.api.post(f"payment_methods/{token}/attach", customer=customer)["id"]

    def charge(self, customer, token, amount=5000, reference=None, return_url=None):
        """Charge one of Stripe's test cards that this customer saved."""
        return dict(reference=reference or uuid.uuid4().hex, customer_ref=customer, amount=amount, currency="USD",
                    method_ref=self.attach(customer, token), description="INV-TEST", return_url=return_url)

    def paid(self, customer, token="pm_card_visa", amount=5000):
        state = self.call("charge_saved_method", **self.charge(customer, token, amount))
        assert state.status == "succeeded", f"{token} pays: {state}"
        return state

    def intent(self, customer, amount, **values):
        """The PaymentIntent that a page makes when the customer presses Pay."""
        from mojo.apps.billing.services.providers.stripe import REFERENCE
        reference = uuid.uuid4().hex
        return self.api.post(
            "payment_intents", idempotency_key=reference, customer=customer, amount=amount, currency="usd",
            confirm=True, metadata={REFERENCE: reference}, description="INV-TEST", **values)

    def debit(self, customer, token, amount):
        """The customer agrees to debits, and pays with one. Returns it, and the saved account."""
        method = self.attach(customer, token)
        return self.intent(
            customer, amount, allowed_payment_method_types=[DEBIT], payment_method=method, mandate_data=AGREED,
            setup_future_usage="off_session")["id"], method

    def transfer(self, customer, amount, guest=False):
        """Billing asks for a bank transfer. Returns it, and the reference the bank is given."""
        values = dict(reference=uuid.uuid4().hex, customer_ref=customer, amount=amount, currency="USD",
                      description="INV-TEST", guest=guest)
        state = self.call("start_transfer", **values)
        assert state.status == "action_required" and state.instructions_url, f"it says where to send it: {state}"
        assert self.call("start_transfer", **values).ref == state.ref, "asked twice is one transfer"
        found = self.call("find_payment", values["reference"], customer, _now())
        assert found and found.ref == state.ref, f"found by its customer and our reference: {found}"
        intent = self.api.get(f"payment_intents/{state.ref}")
        return state.ref, intent["next_action"]["display_bank_transfer_instructions"]["reference"]

    def fund(self, customer, amount, reference=None):
        self.api.post(f"test_helpers/customers/{customer}/fund_cash_balance", amount=amount, currency="usd",
                      reference=reference)

    def refund(self, paid, amount, email="ap@example.com"):
        values = dict(reference=uuid.uuid4().hex, payment_ref=paid.payment_ref, amount=amount, currency="USD", email=email)
        for _ in range(2):          # a second time is the same refund
            self.call("refund", **values)
        state = self.call("get_payment", paid.ref)
        assert [(row.reference, row.amount) for row in state.refunds] == [(values["reference"], amount)], f"{state}"
        return state

    def read(self, ref, is_done, what, seconds=90):
        return _wait(lambda: self.call("get_payment", ref), is_done, what, seconds)

    def funds(self, customer, is_done, what):
        return _wait(lambda: self.call("get_funds", customer, "USD"), is_done, what)


@th.requires_extra("stripe_sandbox")
@th.django_unit_test("stripe sandbox: a page with every option, found by its customer, and closed")
def test_page(opts):
    from mojo.apps.billing.services.providers.base import METHODS
    shop, now = Shop(), _now()
    for guest in (False, True):
        customer = shop.customer("guest@example.com" if guest else "ap@example.com")
        values = dict(
            reference=uuid.uuid4().hex, customer_ref=customer, amount=5000000, currency="USD", description="INV-TEST",
            return_url=RETURN, expires_at=now + datetime.timedelta(minutes=30), methods=list(METHODS), guest=guest)
        page = shop.call("start_payment", **values)
        assert (page.status, page.reference, page.amount, page.currency) == (
            "action_required", values["reference"], 5000000, "USD"), f"it waits for the customer: {page}"
        assert (page.account_ref, page.mode, page.customer_ref) == (shop.account.account_ref, "test", customer), f"{page}"
        assert page.redirect_url.startswith("https://") and not page.instructions_url, "nothing is chosen yet"
        assert TRANSFER not in shop.api.get(f"checkout/sessions/{page.ref}")["payment_method_types"], \
            "a page never offers a transfer: Stripe's page with the bank details has no way back"
        assert shop.call("start_payment", **values).ref == page.ref, "asked twice is one page"
        found = shop.call("find_payment", values["reference"], customer, now)
        assert found and found.ref == page.ref, f"found by its customer and our reference: {found}"
        assert shop.call("find_payment", uuid.uuid4().hex, customer, now) is None, "and no other reference finds it"
        if guest:
            assert not shop.api.get(f"customers/{customer}")["email"], "a guest's page shows nobody's email"
        shop.call("cancel_payment", page.ref)
        assert shop.call("get_payment", page.ref).status == "canceled", "closed for good"
        assert shop.refused("cancel_payment", page.ref), "there is nothing left to close"
    assert shop.call("start_save_method", customer, RETURN).startswith("https://"), "the page that only saves"


@th.requires_extra("stripe_sandbox")
@th.django_unit_test("stripe sandbox: the form for a project's own page, read again, and closed")
def test_form(opts):
    from mojo.apps.billing.services.providers.base import METHODS, ProviderUnavailable
    shop, now = Shop(), _now()
    customer = shop.customer()
    values = dict(
        reference=uuid.uuid4().hex, customer_ref=customer, amount=5000000, currency="USD", description="INV-TEST",
        return_url="https://shop.example.com/?group=1#/orders/27", expires_at=now + datetime.timedelta(minutes=30),
        methods=list(METHODS))
    form = shop.call("start_payment", embedded=True, **values)
    assert (form.status, form.redirect_url) == ("action_required", None) and form.form_secret, "a form, and no page"
    assert TRANSFER not in shop.api.get(f"checkout/sessions/{form.ref}")["payment_method_types"], "nor does a form"
    for found in (shop.call("start_payment", embedded=True, **values), shop.call("get_payment", form.ref),
                  shop.call("find_payment", values["reference"], customer, now)):
        assert (found.ref, found.form_secret) == (form.ref, form.form_secret), "the same form each time"
    try:
        shop.call("start_payment", **values)
        refused = False
    except ProviderUnavailable:
        refused = True
    assert refused, "the same key cannot open a page as well"
    shop.call("cancel_payment", form.ref)
    state = shop.call("get_payment", form.ref)
    assert (state.status, state.form_secret) == ("canceled", ""), "closed, it has no form any more"


@th.requires_extra("stripe_sandbox")
@th.django_unit_test("stripe sandbox: saved cards and bank accounts, paid, declined, asked for and returned")
def test_card_and_debit(opts):
    shop, now = Shop(), _now()
    customer = shop.customer()
    values = shop.charge(customer, "pm_card_visa")
    paid = shop.call("charge_saved_method", **values)
    assert (paid.status, paid.method_kind, paid.amount) == ("succeeded", "card", 5000) and paid.cleared_at, f"{paid}"
    assert _paid_with(paid) == ("card", "visa", "4242"), f"with which card: {paid}"
    assert shop.call("charge_saved_method", **values).ref == paid.ref, "charged twice is one payment"
    shop.read(paid.ref, lambda state: state.transaction_ref, "a card payment has a row in the balance")

    values = shop.charge(customer, "pm_card_chargeCustomerFail")
    assert shop.refused("charge_saved_method", **values) == "declined", "the bank says no"
    state = shop.call("find_payment", values["reference"], customer, now)
    assert (state.status, state.failure_code) == ("failed", "declined"), f"and it can take no money later: {state}"
    for return_url in (None, RETURN):
        values = shop.charge(customer, "pm_card_authenticationRequired", return_url=return_url)
        state = shop.call("charge_saved_method", **values)
        assert (state.status, bool(state.redirect_url)) == ("action_required", bool(return_url)), \
            f"the bank wants the customer, who has a page only when they are here: {state}"
        shop.call("cancel_payment", state.ref)
        assert shop.call("get_payment", state.ref).status == "canceled", "closed"

    good, method = shop.debit(customer, "pm_usBankAccount_success", 21000)
    poor, _ = shop.debit(customer, "pm_usBankAccount_insufficientFunds", 23000)
    back, _ = shop.debit(customer, "pm_usBankAccount_dispute", 22000)
    later = shop.call("charge_saved_method", reference=uuid.uuid4().hex, customer_ref=customer, method_ref=method,
                      amount=12000, currency="USD", description="INV-TEST", return_url=None)
    assert (later.status, later.method_kind) == ("submitted", "bank"), f"a debit is on its way first: {later}"
    account = _paid_with(later)
    assert (account[0], account[2]) == ("bank_debit", "6789") and account[1], f"from which bank account: {later}"
    for ref in (good, later.ref):
        state = shop.read(ref, lambda state: state.status == "succeeded", "a debit clears")
        assert _paid_with(state) == account, f"the same once it is paid: {state}"
        assert state.cleared_at is None and not state.disputes, f"Stripe's dates of it are not exact: {state}"
    state = shop.read(poor, lambda state: state.status == "failed", "a debit without money fails")
    assert state.failure_code == "insufficient_funds", f"{state}"
    state = shop.read(back, lambda state: state.disputes, "a debit is returned", seconds=180)
    state = shop.read(back, lambda state: state.returned_amount, "its money leaves")
    assert (state.status, state.returned_amount, state.disputes[0].kind, state.disputes[0].status) == (
        "succeeded", 22000, "return", "lost"), f"nobody can answer a return: {state}"
    methods = shop.call("list_methods", customer)
    assert {row.kind for row in methods} == {"card", "bank"} and all(len(row.last4) == 4 for row in methods), f"{methods}"
    assert account[1:] in [(row.brand, row.last4) for row in methods], f"named as the saved one: {account} {methods}"
    shop.call("remove_method", method)
    assert method not in [row.ref for row in shop.call("list_methods", customer)], "removed"


@th.requires_extra("stripe_sandbox")
@th.django_unit_test("stripe sandbox: a bank transfer that waits, is short, completed, canceled, used and taken back")
def test_transfer(opts):
    shop = Shop()
    customer = shop.customer()
    ref, code = shop.transfer(customer, 5000)
    state = shop.call("get_payment", ref)
    assert (state.status, state.method_kind, state.received_amount) == ("action_required", "bank", 0), f"{state}"
    assert state.instructions_url.startswith("https://") and not state.redirect_url, f"where to send it: {state}"
    assert _paid_with(state) == ("bank_transfer", "", ""), f"only that it is a transfer: {state}"
    where = shop.call("get_transfer_details", ref)
    assert all(where.values()) and where.reference == code, f"each of them is there: {[k for k, v in where.items() if not v]}"
    assert re.fullmatch("[0-9]{9}", where.routing_number) and where.account_number.isdigit(), "as a bank in the US wants it"
    shop.fund(customer, 3000)
    state = shop.read(ref, lambda state: state.received_amount == 3000, "a part arrives")
    assert state.status == "action_required", "and the rest is still waited for"
    shop.fund(customer, 2000)
    state = shop.read(ref, lambda state: state.status == "succeeded", "the rest arrives")
    assert state.cleared_at and shop.call("get_funds", customer, "USD").unused_amount == 0, f"nothing is left over: {state}"
    assert _paid_with(state) == ("bank_transfer", "", ""), f"also when it is paid: {state}"

    ref, _ = shop.transfer(customer, 2000)
    shop.fund(customer, 500)
    shop.read(ref, lambda state: state.received_amount == 500, "a part of another one arrives")
    shop.call("cancel_payment", ref)
    assert shop.call("get_payment", ref).status == "canceled", "closed with money on it"
    shop.funds(customer, lambda found: found.unused_amount == 500, "that money is unused again")
    values = dict(customer_ref=customer, currency="USD", description="INV-TEST")
    assert shop.refused("charge_funds", reference=uuid.uuid4().hex, amount=600, **values) == "insufficient_funds", \
        "more than there is"
    shop.funds(customer, lambda found: found.unused_amount == 500, "and nothing of it was taken")
    used = shop.call("charge_funds", reference=uuid.uuid4().hex, amount=500, **values)
    assert (used.status, used.amount) == ("succeeded", 500), f"{used}"
    assert _paid_with(used) == ("bank_transfer", "", ""), f"paid from an earlier transfer: {used}"
    shop.funds(customer, lambda found: found.unused_amount == 0, "all of it is used")

    guest = shop.customer("guest@example.com")
    ref, _ = shop.transfer(guest, 4000, guest=True)
    assert not shop.api.get(f"customers/{guest}")["email"], "a guest's transfer has nobody's email"
    shop.call("cancel_payment", ref)

    other = shop.customer()
    ref, code = shop.transfer(other, 4000)
    shop.fund(other, 4000, code)
    shop.read(ref, lambda state: state.status == "succeeded", "a transfer arrives")
    shop.fund(other, 4000, f"reversal_{code}")
    found = shop.funds(other, lambda found: found.reversals, "the bank takes it back")
    assert [(row.amount, row.payment_ref) for row in found.reversals] == [(4000, ref)], f"only one can be meant: {found}"
    assert shop.call("get_payment", ref).status == "succeeded", "the payment itself never says so"


@th.requires_extra("stripe_sandbox")
@th.django_unit_test("stripe sandbox: refunds that work or fail later, and a dispute that is won")
def test_refund_and_dispute(opts):
    shop = Shop()
    customer = shop.customer()
    shop.paid(customer, "pm_card_bypassPending", 1000000)       # a refund needs money that is available

    paid = shop.paid(customer)
    state = shop.refund(paid, 2000)
    assert (state.status, state.refunds[0].status, state.refunded_amount) == ("succeeded", "succeeded", 2000), f"{state}"
    assert shop.refused("refund", reference=uuid.uuid4().hex, payment_ref=paid.payment_ref, amount=3001,
                        currency="USD", email=""), "more than is left"
    late = shop.paid(customer, "pm_card_refundFail")
    shop.refund(late, 5000)
    state = shop.read(late.ref, lambda state: state.refunds[0].status == "failed", "a refund fails after it worked", 300)
    assert state.refunded_amount == 0, f"so the money is here again: {state}"

    asked = shop.paid(customer, "pm_card_createDispute")
    state = shop.read(asked.ref, lambda state: state.returned_amount, "the bank takes a payment back")
    dispute = state.disputes[0]
    assert (dispute.kind, dispute.status, dispute.taken_amount) == ("dispute", "open", 5000) and dispute.due_at, f"{state}"
    shop.api.post(f"disputes/{dispute.ref}", evidence={"uncategorized_text": "winning_evidence"}, submit=True)
    state = shop.read(asked.ref, lambda state: state.disputes[0].status == "won", "we win")
    shop.read(asked.ref, lambda state: not state.returned_amount, "and the money comes back")


@th.requires_extra("stripe_sandbox")
@th.django_unit_test("stripe sandbox: a refund of a bank transfer waits for the customer's form")
def test_transfer_refund(opts):
    """Stripe emails the form. A sandbox writes only to its owner, so say who may get that email."""
    email = os.environ.get("TESTIT_STRIPE_REFUND_EMAIL")
    if not email:
        raise TestitSkip("set TESTIT_STRIPE_REFUND_EMAIL to the sandbox owner's address: Stripe sends an email to it")
    shop = Shop()
    customer = shop.customer()
    shop.paid(customer, "pm_card_bypassPending", 1000000)
    ref, _ = shop.transfer(customer, 5000)
    shop.fund(customer, 5000)
    moved = shop.read(ref, lambda state: state.status == "succeeded", "a transfer arrives")
    state = shop.refund(moved, 5000, email)
    assert (state.refunds[0].status, state.refunded_amount) == ("action_required", 5000), \
        f"the customer has to say where to send it: {state}"
    shop.api.post(f"test_helpers/refunds/{state.refunds[0].ref}/expire")
    state = shop.read(ref, lambda state: state.refunds[0].status == "failed", "nobody filled in the form")
    assert state.refunded_amount == 0, f"{state}"


@th.requires_extra("stripe_sandbox")
@th.django_unit_test("stripe sandbox: every row of the balance has a kind, and adds up")
def test_transactions(opts):
    from mojo.apps.billing.services.providers.stripe import EARLIER
    shop, now = Shop(), _now()
    customer = shop.customer()
    paid = shop.paid(customer)
    shop.call("refund", reference=uuid.uuid4().hex, payment_ref=paid.payment_ref, amount=2000, currency="USD", email="")
    poor, _ = shop.debit(customer, "pm_usBankAccount_insufficientFunds", 13000)
    shop.read(poor, lambda state: state.status == "failed", "a debit fails")

    def listed():
        rows = shop.call("list_transactions", now - EARLIER, _now() + EARLIER)
        for row in rows:
            assert row.gross - row.fee == row.net, f"gross less its fee is net: {row}"
        return [row for row in rows if row.payment_ref in (paid.payment_ref, poor)]
    rows = _wait(listed, lambda rows: len(rows) == 4, "each has its rows")
    found = sorted((row.kind, row.gross, row.currency) for row in rows)
    assert found == [("payment", -13000, "USD"), ("payment", 5000, "USD"), ("payment", 13000, "USD"),
                     ("refund", -2000, "USD")], f"{found}"
    first = next(row for row in rows if row.gross == 5000)
    assert first.fee > 0 and first.reference == paid.reference and first.customer_ref == customer, \
        f"it names our payment, and costs something: {first}"
    state = shop.read(paid.ref, lambda state: state.transaction_ref, "the payment names its row")
    assert state.transaction_ref == first.ref, "and it is the same row"


@th.requires_extra("stripe_sandbox")
@th.django_unit_test("stripe sandbox: what is in the newest automatic payout adds up to it")
def test_payout_contents(opts):
    shop = Shop()
    payouts = shop.call("list_payouts", _now() - datetime.timedelta(days=60))
    ready = [row for row in payouts if row.contents == "ready"]
    if not ready:
        raise TestitSkip("this sandbox has no automatic payout yet: give it a bank account, and wait a day")
    items = shop.call("get_payout_items", ready[0].ref)
    assert sum(row.net for row in items) == ready[0].amount, f"{len(items)} rows, without the payout's own: {ready[0]}"


@th.requires_extra("stripe_sandbox")
@th.django_unit_test("stripe sandbox: a customer that was deleted there has no money")
def test_deleted_customer(opts):
    shop = Shop()
    customer = shop.customer()
    shop.api.delete(f"customers/{customer}")
    assert shop.call("get_funds", customer, "USD").unused_amount == 0, "and does not stop the daily check"
