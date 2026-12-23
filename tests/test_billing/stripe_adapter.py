"""The Stripe adapter, against a stand-in that answers and refuses as Stripe's own sandbox did."""
import datetime
import json
import time
import uuid

from mojo.helpers import dates
from testit import helpers as th
from tests.test_billing import _provider_suite as suite
from tests.test_billing._stripe_payments import CARD, DEBIT, DECLINED, TRANSFER, Account
from tests.test_billing._stripe_stand_in import KEY, new_id

SECRET = "whsec_stand_in"


class Driver:
    shown = {"card": ("visa", "4242"), "bank": ("TEST BANK", "6789")}

    def __init__(self, **values):
        from mojo.apps.billing.services.providers.stripe import StripeProvider
        self.stripe = Account()
        self.provider = StripeProvider(transport=self.stripe.server, **{
            "mode": "test", "api_key": KEY, "webhook_secret": SECRET, "account_ref": self.stripe.account, **values})

    def intent(self, ref):
        row = self.stripe.objects[ref]
        return self.stripe.objects.get(row["payment_intent"], {}) if row["object"] == "checkout.session" else row

    def complete(self, ref, outcome, amount=None):
        page, intent = self.stripe.objects[ref], self.intent(ref)
        if page["status"] == "open":
            kind = DEBIT if outcome == "submitted" else CARD
            self.stripe.pay(page, kind, DECLINED if outcome == "declined" else None)
        elif intent.get("status") == "processing":
            self.stripe.clear_debit(intent, "insufficient_funds" if outcome == "failed" else None)
        elif outcome == "returned":
            self.stripe.dispute(intent, amount, "lost", "debit_not_authorized", due_by=0)
        elif outcome == "refunded":
            self.stripe.refund(intent, intent["amount"] if amount is None else amount)
        else:
            return False

    def add_method(self, customer, kind, confirm=False):
        return self.stripe.add_method(customer, DEBIT if kind == "bank" else CARD, asks=confirm)["id"]

    def guest_page(self, ref):
        return self.stripe.shows(self.stripe.objects[ref]) == (None, [])

    def settle_refund(self, ref, status):
        reason = "expired_or_canceled_card" if status == "failed" else None
        self.stripe.settle_refund(self.stripe.objects[ref], status, reason)

    def dispute(self, ref, amount=None, is_question=False):
        status = "warning_needs_response" if is_question else "needs_response"
        return self.stripe.dispute(self.intent(ref), amount, status)["id"]

    def settle_dispute(self, ref, status):
        row = self.stripe.objects[ref]
        if row["status"].startswith("warning_") and status == "won":
            status = "warning_closed"
        self.stripe.settle_dispute(row, status)

    def fund(self, customer, amount):
        self.stripe.fund(customer, amount)

    def take_back(self, customer, amount):
        self.stripe.take_back(customer, amount)

    def keep(self, customer):
        self.stripe.keep(customer)

    def pay_out(self, contents="ready"):
        return self.stripe.pay_out(*{"ready": ("paid", "completed"), "waiting": ("in_transit", "in_progress"),
                                     "not_listed": ("paid", "not_applicable")}[contents])["id"]

    def webhook(self, object_ref, age=0, object_kind="payment"):
        name, row = {"payment": ("payment_intent.succeeded", {"id": object_ref}),
                     "methods": ("setup_intent.succeeded", {"customer": object_ref}),
                     "funds": ("cash_balance.funds_available", {"customer": object_ref})}[object_kind]
        body = self.stripe.event(name, row)
        return body, {"Stripe-Signature": _signature(body, [SECRET], age)}

    # What the tests below also need.

    def customer(self, **values):
        return self.provider.call("create_customer", **{
            "reference": uuid.uuid4().hex, "name": "Customer", "email": "ap@example.com", **values})

    def start(self, customer=None, amount=1250, **values):
        return self.provider.call("start_payment", **{
            "reference": uuid.uuid4().hex, "customer_ref": customer or self.customer(), "amount": amount,
            "currency": "USD", "description": "INV-1", "return_url": suite.PAGE, "methods": ["card"],
            "expires_at": dates.utcnow() + datetime.timedelta(minutes=30), **values})

    def charge(self, customer, method, **values):
        return self.provider.call("charge_saved_method", **{
            "reference": uuid.uuid4().hex, "customer_ref": customer, "method_ref": method["id"], "amount": 1250,
            "currency": "USD", "description": "INV-1", "return_url": None, **values})

    def paid(self, kind=CARD, **values):
        """A paid page's PaymentIntent."""
        page = self.start(methods=["card", "bank_debit"], **values)
        intent = self.stripe.pay(self.stripe.objects[page.ref], kind)
        if kind == DEBIT:
            self.stripe.clear_debit(intent)
        return intent

    def sent(self, route):
        """What the last call of this route had in it."""
        return [call.params for call in self.stripe.server.calls if call.route == route][-1]


def _signature(body, secrets, age=0, extra=""):
    from mojo.helpers.crypto.sign import generate_signature
    at = str(int(time.time()) - age)
    signed = at.encode() + b"." + body
    return f"t={at}" + "".join(f",v1={generate_signature(signed, secret)}" for secret in secrets) + extra


def _refused(call, *args, **values):
    """The failure code of a definite no, "no answer", or None when it went through."""
    from mojo.apps.billing.services.providers.base import ProviderRefused, ProviderUnavailable
    try:
        call(*args, **values)
    except ProviderRefused as err:
        return err.failure_code
    except ProviderUnavailable:
        return "no answer"
    return None


@th.django_unit_test("stripe adapter: every shared provider check")
def test_suite(opts):
    for check in suite.CHECKS:
        check(Driver())


@th.django_unit_test("stripe adapter: what each payment page is sent, and why")
def test_always_sent_options(opts):
    driver, reference = Driver(), uuid.uuid4().hex
    customer = driver.customer()
    driver.stripe.add_method(customer, CARD)
    ends = dates.utcnow() + datetime.timedelta(minutes=30)
    page = driver.start(customer, reference=reference, methods=["card", "bank_debit"], expires_at=ends)
    ours = {"billing_reference": reference}
    assert driver.sent("POST checkout/sessions") == {
        "mode": "payment", "customer": customer, "success_url": suite.PAGE, "cancel_url": suite.PAGE,
        # The page, the PaymentIntent and its charge all name our payment.
        "client_reference_id": reference, "metadata": ours,
        "payment_intent_data": {"metadata": ours, "description": "INV-1"},
        # One line and no tax: with a tax on it Stripe Tax would count the sale a second time.
        "line_items": [{"quantity": "1", "price_data": {
            "currency": "usd", "unit_amount": "1250", "product_data": {"name": "INV-1"}}}],
        # Longer than our own attempt, or a late repeat would be refused.
        "expires_at": str(int(ends.timestamp()) + 1800),
        "allowed_payment_method_types": [CARD, DEBIT],
        "payment_method_options": {DEBIT: {"verification_method": "instant"}},
        # Stripe would show a customer abroad their own currency, and offer its own wallet.
        "adaptive_pricing": {"enabled": "false"}, "wallet_options": {"link": {"display": "never"}},
        # `unspecified` hides the saved methods. It is the one value that none of them has, and
        # Stripe takes no empty list. The customer pays with those in our own pages.
        "saved_payment_method_options": {"allow_redisplay_filters": ["unspecified"]}}, "exactly this"
    assert driver.stripe.shows(driver.stripe.objects[page.ref]) == ("ap@example.com", []), "so no saved card shows"
    driver.start(customer)
    assert "payment_method_options" not in driver.sent("POST checkout/sessions"), "no options of what is not offered"
    calls = len(driver.stripe.server.calls)
    assert _refused(driver.start, customer, methods=[]) == "other", "with no method Stripe would choose for us"
    assert len(driver.stripe.server.calls) == calls, "so it is not asked"


@th.django_unit_test("stripe adapter: the form inside a project's own page")
def test_form(opts):
    driver, reference = Driver(), uuid.uuid4().hex
    customer, ends = driver.customer(), dates.utcnow() + datetime.timedelta(minutes=30)
    asked = dict(reference=reference, methods=["card", "bank_debit"], expires_at=ends)
    driver.start(customer, **asked)
    page = driver.sent("POST checkout/sessions")
    calls = len(driver.stripe.server.calls)
    assert _refused(driver.start, customer, embedded=True, **asked) == "no answer", "one key is one shape at Stripe"
    assert len(driver.stripe.server.calls) > calls, "Stripe itself says so"
    back = {page.pop(name) for name in ("success_url", "cancel_url")}
    other = {**asked, "reference": uuid.uuid4().hex}
    form = driver.start(customer, embedded=True, **other)
    sent = json.loads(json.dumps(driver.sent("POST checkout/sessions")).replace(other["reference"], reference))
    assert back == {suite.PAGE} and sent == {
        **page, "ui_mode": "embedded_page", "return_url": suite.PAGE, "redirect_on_completion": "if_required"}, \
        f"all that a page is sent, but for the way back: {sent}"
    assert form.form_secret == driver.stripe.objects[form.ref]["client_secret"], "what Stripe's script needs"
    for mode, api_key in (("test", KEY), ("live", "sk_live_stand_in")):
        provider = Driver(mode=mode, api_key=api_key, live_enabled=True).provider
        other_mode = "live" if mode == "test" else "test"
        assert _refused(provider.check_public_key, f"pk_{mode}_x") is None, f"a public key for {mode} money"
        for wrong in (f"pk_{other_mode}_x", f"sk_{mode}_x", "x"):
            assert _refused(provider.check_public_key, wrong) == "other", f"{mode}: {wrong}"


@th.django_unit_test("stripe adapter: a bank transfer is asked for without a page")
def test_transfer(opts):
    driver, reference = Driver(), uuid.uuid4().hex
    payer, since = driver.customer(), dates.utcnow()
    driver.stripe.server.lose(on="POST payment_intents")
    assert _refused(suite.transfer, driver, payer, reference) == "no answer", "it did its work"
    assert driver.sent("POST payment_intents") == {
        "customer": payer, "amount": "1250", "currency": "usd", "description": "INV-1",
        "metadata": {"billing_reference": reference}, "confirm": "true", "expand": ["latest_charge"],
        "allowed_payment_method_types": [TRANSFER], "payment_method_data": {"type": TRANSFER},
        "payment_method_options": {
            TRANSFER: {"funding_type": "bank_transfer", "bank_transfer": {"type": "us_bank_transfer"}}}}, "exactly this"
    found = driver.provider.call("find_payment", reference, payer, since)
    assert found.instructions_url and found.ref == suite.transfer(driver, payer, reference).ref, f"found again: {found}"
    assert len(driver.stripe.rows("payment_intent")) == 1 and not driver.stripe.rows("checkout.session"), "one, no page"
    where = driver.provider.call("get_transfer_details", found.ref)
    assert where == {
        "bank_name": "US Test Bank", "account_holder": "Test Business", "routing_number": "999999999",
        "account_number": "11119987600453127", "reference": f"REF{found.ref[-8:].upper()}"}, \
        f"the account for a sender in the country, and nothing else of it: {where}"
    asked = driver.stripe.objects[found.ref]["next_action"]["display_bank_transfer_instructions"]
    asked["financial_addresses"].pop()
    assert driver.provider.call("get_transfer_details", found.ref) is None, "without one there is only the page"


@th.django_unit_test("stripe adapter: the page to save a method")
def test_setup_page(opts):
    driver = Driver()
    customer = driver.customer()
    url = driver.provider.call("start_save_method", customer_ref=customer, return_url=suite.PAGE)
    assert driver.sent("POST checkout/sessions") == {
        "mode": "setup", "customer": customer, "currency": "usd", "success_url": suite.PAGE, "cancel_url": suite.PAGE,
        "allowed_payment_method_types": [CARD, DEBIT], "wallet_options": {"link": {"display": "never"}},
        "payment_method_options": {DEBIT: {"verification_method": "instant"}}}, "never a transfer, and no saved methods"
    assert url in [page["url"] for page in driver.stripe.rows("checkout.session")], f"its address: {url}"
    bank = driver.stripe.add_method(customer, DEBIT)
    assert [row.needs_action for row in driver.provider.call("list_methods", customer)] == [False], "it can be charged"
    driver.stripe.end_mandate(bank)
    (row,) = driver.provider.call("list_methods", customer)
    assert row.needs_action and (row.brand, row.last4, row.exp_year) == ("TEST BANK", "6789", None), \
        f"without its authorization it cannot, though it looks the same: {row}"


@th.django_unit_test("stripe adapter: a no is final, no answer is not")
def test_refusal_or_no_answer(opts):
    driver, route = Driver(), "POST checkout/sessions"
    server, customer = driver.stripe.server, driver.customer()
    for status, expected in ((400, "other"), (404, "other"), (None, "no answer"), (401, "no answer"),
                             (403, "no answer"), (409, "no answer"), (429, "no answer"), (500, "no answer")):
        server.fail(status, on=route)
        assert _refused(driver.start, customer) == expected, f"{status} is {expected}"
    assert not driver.stripe.rows("checkout.session"), "none of them did anything"
    reference, ends = uuid.uuid4().hex, dates.utcnow() + datetime.timedelta(minutes=30)
    server.lose(on=route)
    assert _refused(driver.start, customer, reference=reference, expires_at=ends) == "no answer", "it did its work"
    again = driver.start(customer, reference=reference, expires_at=ends)
    assert [page["id"] for page in driver.stripe.rows("checkout.session")] == [again.ref], "and a repeat gives that page"
    server.fail(400, on="GET checkout/sessions/{id}")
    assert _refused(driver.provider.call, "get_payment", again.ref) == "no answer", \
        "a read that is refused says nothing about the payment"
    assert driver.provider.call("get_payment", new_id("pi")) is None, "one that is not there"
    assert driver.provider.call("get_payment", new_id("cs_test")) is None, "nor this page"


@th.django_unit_test("stripe adapter: a PaymentIntent that needs another method is closed, with its reason")
def test_dead_intent(opts):
    driver = Driver()
    customer, since = driver.customer(), dates.utcnow()
    for code, decline, expected in (
            ("card_declined", "generic_decline", "declined"), ("card_declined", "do_not_honor", "declined"),
            ("card_declined", "insufficient_funds", "insufficient_funds"),
            ("card_declined", "lost_card", "method_unusable"), ("card_declined", "stolen_card", "method_unusable"),
            ("expired_card", "expired_card", "expired_card"), ("bank_account_unusable", None, "method_unusable"),
            ("charge_exceeds_source_limit", None, "other")):
        error = {"code": code, **({"decline_code": decline} if decline else {})}
        method = driver.stripe.add_method(customer, CARD, error=error)
        assert _refused(driver.charge, customer, method) == expected, f"{code} {decline} is {expected}"
        assert driver.stripe.rows("payment_intent")[-1]["status"] == "canceled", \
            f"{code}: Stripe would take money for it with another card"
    # The same when the answer was lost, and the reason stays.
    lost = {"code": "card_declined", "decline_code": "lost_card"}
    reference, bad = uuid.uuid4().hex, driver.stripe.add_method(customer, CARD, error=lost)
    driver.stripe.server.lose(on="POST payment_intents")
    assert _refused(driver.charge, customer, bad, reference=reference) == "no answer", "nobody knows"
    for _ in range(2):
        found = driver.provider.call("find_payment", reference, customer, since)
        assert (found.status, found.failure_code) == ("failed", "method_unusable"), f"refused, and closed: {found}"
    # It could not be closed, so perhaps it was paid meanwhile.
    driver.stripe.server.fail(400, on="POST payment_intents/{id}/cancel")
    assert _refused(driver.charge, customer, bad) == "no answer", "then it has to be read again"
    # A debit that comes back unpaid, days after its page was finished.
    page = driver.start(customer, methods=["bank_debit"])
    intent = driver.stripe.pay(driver.stripe.objects[page.ref], DEBIT)
    driver.stripe.clear_debit(intent, "account_closed")
    for _ in range(2):
        found = driver.provider.call("get_payment", page.ref)
        assert (found.status, found.failure_code) == ("failed", "method_unusable"), f"a closed account: {found}"
    # A bank account whose authorization has ended.
    bank = driver.stripe.add_method(customer, DEBIT)
    driver.stripe.end_mandate(bank)
    assert _refused(driver.charge, customer, bank) == "method_unusable", "autopay must not try it again"
    assert driver.stripe.rows("payment_intent")[-1]["status"] == "canceled", "and it is closed"
    # Another program may use the same Stripe account.
    theirs = driver.stripe._new_intent(500, "usd", customer, {})
    found = driver.provider.call("get_payment", theirs["id"])
    assert (found.reference, theirs["status"]) == ("", "requires_payment_method"), f"never touch what is not ours: {theirs}"


@th.django_unit_test("stripe adapter: a bank that wants the customer, with and without them")
def test_customer_present(opts):
    driver = Driver()
    customer = driver.customer()
    asks = driver.stripe.add_method(customer, CARD, asks=True)
    there = driver.charge(customer, asks, return_url=suite.PAGE)
    sent = driver.sent("POST payment_intents")
    assert (sent["return_url"], "off_session" in sent) == (suite.PAGE, False), f"they are there: {sent}"
    assert sent["allowed_payment_method_types"] == [CARD] and "payment_method_types" not in sent, f"{sent}"
    assert there.status == "action_required" and there.redirect_url.startswith("https://hooks"), \
        f"the page of their bank: {there}"
    away, charged = driver.charge(customer, asks), driver.charge(customer, driver.stripe.add_method(
        customer, CARD, error={"code": "authentication_required"}))     # some banks leave a failed charge
    sent = driver.sent("POST payment_intents")
    assert (sent["off_session"], "return_url" in sent) == ("true", False), f"they are not: {sent}"
    assert (away.status, away.redirect_url) == ("action_required", None), f"billing closes it: {away}"
    for state in (there, away, charged):
        assert driver.provider.call("get_payment", state.ref).status == "action_required", "a read says the same"
        driver.provider.call("cancel_payment", state.ref)
        found = driver.provider.call("get_payment", state.ref)
        assert (found.status, found.failure_code) == ("canceled", ""), f"closed, not failed: {found}"
    page = driver.start(customer)
    driver.provider.call("cancel_payment", page.ref)
    assert driver.stripe.objects[page.ref]["status"] == "expired", "an open page is closed as a page"
    assert _refused(driver.provider.call, "cancel_payment", page.ref) == "other", "once"


@th.django_unit_test("stripe adapter: only what Stripe can take is offered")
def test_dropped_method(opts):
    driver = Driver()
    offers, every = driver.provider.offers, ["card", "bank_debit", "bank_transfer"]
    for amount, currency, expected in (
            (49, "USD", []), (50, "USD", every), (99_999_999, "USD", every),
            (100_000_000, "USD", ["card", "bank_transfer"]), (999_999_999, "USD", ["card", "bank_transfer"]),
            (1_000_000_000, "USD", ["bank_transfer"]), (99, "GBP", []), (100, "GBP", ["card"]),
            (100, "EUR", ["card"]), (99, "JPY", []), (100, "JPY", ["card"]), (1_000_000_000, "JPY", []),
            (5000, "ISK", []), (5000, "UGX", [])):
        assert offers(amount, currency) == expected, f"{amount} {currency}: {offers(amount, currency)}"
    page = driver.start(amount=100_000_000, methods=["card", "bank_debit"])
    assert driver.stripe.objects[page.ref]["payment_method_types"] == [CARD], \
        "asked for it anyway, Stripe leaves debits off the page and does not say so"


@th.django_unit_test("stripe adapter: only a webhook signed with our secret counts")
def test_signature(opts):
    from mojo.apps.billing.services.providers.base import WebhookRefused
    driver = Driver()
    body = driver.stripe.event("payment_intent.succeeded", {"id": "pi_x"})

    def accepts(header, provider=driver.provider):
        try:
            return provider.call("verify_webhook", body, {"Stripe-Signature": header}).object_ref == "pi_x"
        except WebhookRefused:
            return False
    good = _signature(body, [SECRET])
    assert accepts(good), "one signature"
    assert accepts(_signature(body, ["whsec_old", SECRET])) and accepts(_signature(body, [SECRET, "whsec_old"])), \
        "while a secret is replaced Stripe signs with both, in any order"
    assert accepts(good + ",v0=00"), "a v0 beside it is ignored"
    for why, header in (("another secret", _signature(body, ["whsec_other"])), ("a v0 only", good.replace("v1=", "v0=")),
                        ("no time", good.split(",", 1)[1]), ("a time that is none", "t=soon,v1=00"),
                        ("too old", _signature(body, [SECRET], 301)), ("from tomorrow", _signature(body, [SECRET], -86400)),
                        ("another alphabet", good.split(",")[0] + ",v1=é")):
        assert not accepts(header), f"{why} must be refused"
    for secret in (None, ""):
        provider = Driver(webhook_secret=secret).provider
        assert not accepts(_signature(body, [""]), provider), "without a stored secret nothing is accepted"


@th.django_unit_test("stripe adapter: a key for the other kind of money is never used")
def test_key_and_mode(opts):
    from mojo.apps.billing.models import BillingProvider
    from mojo.apps.billing.services import providers
    for mode, key, is_fine in (("test", KEY, True), ("test", "rk_test_x", True), ("live", KEY, False),
                               ("test", "sk_live_x", False), ("test", "rk_live_x", False), ("test", "pk_test_x", False)):
        driver = Driver(mode=mode, api_key=key, live_enabled=True)
        driver.stripe.server.key = key
        assert (_refused(driver.provider.call, "check_connection") is None) is is_fine, f"{key[:8]} for {mode} money"
        assert is_fine or _refused(driver.customer) == "other", f"{key[:8]}: and no other call either"
        assert bool(driver.stripe.server.calls) is is_fine, f"{key[:8]}: Stripe is not even asked"
    driver = Driver()
    found = driver.provider.call("check_connection")
    assert (found.account_ref, found.mode) == (driver.stripe.account, "test"), f"{found}"
    driver.stripe.livemode = True
    assert driver.provider.call("check_connection").mode == "live", "what the balance says, whatever the key looks like"
    row = BillingProvider(kind="stripe", mode="test", account_ref="acct_x")
    assert providers.connect(row, api_key=KEY).account_ref == "acct_x", \
        "Stripe's answers name no account, so the stored one goes with it"


@th.django_unit_test("stripe adapter: a key Stripe does not accept is told apart from an outage")
def test_bad_key(opts):
    driver = Driver()
    server, check = driver.stripe.server, ("check_connection",)
    for status, expected in ((401, "other"), (403, "other"), (500, "no answer"), (429, "no answer"), (None, "no answer")):
        for route in ("GET account", "GET balance"):
            server.fail(status, on=route)
            assert _refused(driver.provider.call, *check) == expected, f"{status} for {route} is {expected}"
    server.key = "sk_test_another"
    assert _refused(driver.provider.call, *check) == "other", "a key that is not this account's"
    assert _refused(driver.customer) == "no answer", "elsewhere a bad key says nothing about the payment"


@th.django_unit_test("stripe adapter: which record each webhook is about")
def test_event_mapping(opts):
    driver = Driver()
    customer, pi = new_id("cus"), new_id("pi")
    page, setup = {"mode": "payment", "payment_intent": pi, "customer": customer}, {
        "mode": "setup", "payment_intent": None, "customer": customer}
    part, method = {"payment_intent": pi}, {"id": new_id("pm"), "customer": customer}
    cash = "customer_cash_balance_transaction.created"
    for name, row, previous, expected in (
            ("payment_intent.succeeded", {"id": pi}, {}, ("payment", pi)),
            ("payment_intent.partially_funded", {"id": pi}, {}, ("payment", pi)),
            ("checkout.session.completed", page, {}, ("payment", pi)),
            ("checkout.session.expired", dict(page, payment_intent=None), {}, ("ignored", "")),
            ("charge.succeeded", part, {}, ("payment", pi)), ("charge.dispute.created", part, {}, ("payment", pi)),
            ("charge.refund.updated", part, {}, ("payment", pi)), ("refund.failed", part, {}, ("payment", pi)),
            ("refund.created", {"payment_intent": None}, {}, ("ignored", "")),      # of unused money
            ("checkout.session.completed", setup, {}, ("methods", customer)),
            ("setup_intent.succeeded", {"customer": customer}, {}, ("methods", customer)),
            ("payment_method.attached", method, {}, ("methods", customer)),
            ("payment_method.detached", dict(method, customer=None), {"customer": customer}, ("methods", customer)),
            ("payment_method.updated", dict(method, customer=None), {}, ("ignored", "")),
            ("cash_balance.funds_available", {"customer": customer}, {}, ("funds", customer)),
            *((cash, {"type": kind, "customer": customer}, {}, ("funds", customer)) for kind in (
                "funding_reversed", "adjusted_for_overdraft", "transferred_to_balance", "return_initiated",
                "return_canceled")),
            *((cash, {"type": kind, "customer": customer}, {}, ("ignored", "")) for kind in (
                "funded", "applied_to_payment", "unapplied_from_payment")),
            ("customer.updated", {"id": customer}, {}, ("ignored", "")),
            ("payout.paid", {"id": new_id("po")}, {}, ("ignored", ""))):
        body = driver.stripe.event(name, row, **previous)
        found = driver.provider.call("verify_webhook", body, {"Stripe-Signature": _signature(body, [SECRET])})
        assert (found.object_kind, found.object_ref) == expected, f"{name} {row} became {found}"
        assert (found.kind, found.event_ref, found.account_ref, found.mode) == (
            name, json.loads(body)["id"], driver.stripe.account, "test"), f"{name}: {found}"


@th.django_unit_test("stripe adapter: each dispute status, and what it has taken")
def test_dispute_statuses(opts):
    driver = Driver()

    def read(status, moves=None, kind=CARD):
        intent = driver.paid(kind)
        row = driver.stripe.dispute(intent, 1000, status)
        if moves is not None:
            row["balance_transactions"] = [{"amount": amount, "fee": fee, "net": amount - fee} for amount, fee in moves]
        found = driver.provider.call("get_payment", intent["id"])
        (dispute,) = found.disputes
        assert found.returned_amount == dispute.taken_amount, f"{status}: the payment has the same: {found}"
        return dispute.kind, dispute.status, dispute.taken_amount
    taken, both = [(-1000, 1500)], [(-1000, 1500), (1000, 0)]
    for status, moves, expected in (
            ("warning_needs_response", [], ("dispute", "open", 0)), ("warning_under_review", [], ("dispute", "open", 0)),
            ("warning_closed", [], ("dispute", "won", 0)), ("needs_response", taken, ("dispute", "open", 1000)),
            # Seen for a moment, before Stripe has taken the money.
            ("needs_response", [], ("dispute", "open", 0)), ("under_review", taken, ("dispute", "open", 1000)),
            ("appeal_needs_response", taken, ("dispute", "open", 1000)),
            ("appeal_under_review", both, ("dispute", "open", 0)), ("won", both, ("dispute", "won", 0)),
            ("lost", taken, ("dispute", "lost", 1000)), ("prevented", taken, ("dispute", "lost", 1000)),
            ("prevented", [], ("dispute", "won", 0)),
            # In another currency, so only the sign says something. The amount is the dispute's.
            ("needs_response", [(-1071, 1500)], ("dispute", "open", 1000))):
        assert read(status, moves) == expected, f"{status} {moves}: {read(status, moves)}"
    assert read("lost", kind=DEBIT) == ("return", "lost", 1000), "a debit that the bank took back"
    for kind, is_known in ((CARD, True), (DEBIT, False)):
        found = driver.provider.call("get_payment", driver.paid(kind)["id"])
        assert (found.cleared_at is not None) is is_known, f"the date of a debit is from before Stripe knew: {found}"
    won = driver.paid()
    row = driver.stripe.dispute(won, 1000, due_by=0)
    assert driver.provider.call("get_payment", won["id"]).disputes[0].due_at is None, f"no day to answer by: {row}"


@th.django_unit_test("stripe adapter: every kind of row in the balance")
def test_transaction_kinds(opts):
    driver, reference = Driver(), uuid.uuid4().hex
    stripe = driver.stripe
    intent = driver.paid(reference=reference)
    driver.provider.call("refund", reference="1" * 32, payment_ref=intent["id"], amount=100, currency="USD", email="")
    stripe.settle_refund(stripe.rows("refund")[0], "failed", "declined")
    stripe.settle_dispute(stripe.dispute(intent), "won")
    debit = stripe.pay(stripe.objects[driver.start(methods=["bank_debit"], amount=13000).ref], DEBIT)
    stripe.clear_debit(debit, "insufficient_funds")
    payer = driver.customer()
    transfer = driver.intent(suite.transfer(driver, payer).ref)
    driver.fund(payer, 1300)
    driver.take_back(payer, 1300)
    stripe._move("stripe_fee", "fee", -200, 0, None)
    now, some = dates.utcnow(), datetime.timedelta(minutes=1)
    rows = driver.provider.call("list_transactions", now - some, now + some)[::-1]
    whose = {row["id"]: row["customer"] for row in (intent, debit)}
    assert [(row.kind, row.gross, row.fee, row.payment_ref, row.customer_ref, row.reference) for row in rows] == [
        ("payment", 1250, 66, intent["id"], whose[intent["id"]], reference),
        ("refund", -100, 0, intent["id"], "", "1" * 32), ("refund", 100, 0, intent["id"], "", "1" * 32),
        ("return", -1250, 1500, intent["id"], "", ""), ("return", 1250, 0, intent["id"], "", ""),
        ("payment", 13000, 104, debit["id"], whose[debit["id"]], debit["metadata"]["billing_reference"]),
        ("payment", -13000, 296, debit["id"], whose[debit["id"]], debit["metadata"]["billing_reference"]),
        ("payment", 1250, 500, transfer["id"], payer, transfer["metadata"]["billing_reference"]),
        ("return", -1250, 0, "", payer, ""),            # 50 of it was unused, and never in the balance
        ("fee", -200, 0, "", "", "")], f"{rows}"
    assert all(row.gross - row.fee == row.net and row.currency == "USD" for row in rows), "gross less the fee is net"
    first = rows[0].created
    assert rows[0].ref in [row.ref for row in driver.provider.call(
        "list_transactions", first, first + datetime.timedelta(milliseconds=1))], "Stripe counts whole seconds"
    stripe._move("payout_minimum_balance_hold", "something_new", 5, 0, None)
    assert driver.provider.call("list_transactions", now - some, now + some)[0].kind == "other", "and what comes later"


@th.django_unit_test("stripe adapter: a customer that somebody deleted at Stripe has no money")
def test_deleted_customer(opts):
    driver = Driver()
    payer = driver.customer()
    driver.fund(payer, 500)
    assert driver.provider.call("get_funds", payer, "USD").unused_amount == 500, "it waits there"
    del driver.stripe.objects[payer]
    found = driver.provider.call("get_funds", payer, "USD")
    assert (found.unused_amount, found.reversals, found.kept) == (0, [], []), \
        f"or one deleted customer would stop every daily check: {found}"


@th.django_unit_test("stripe adapter: a guest never sees what the guest before them typed")
def test_guest_customer_is_emptied(opts):
    driver = Driver()
    stripe, guest = driver.stripe, driver.customer(name="", email="")
    assert set(driver.sent("POST customers")) == {"metadata"}, "it is made without a name or an email"
    page = driver.start(guest, guest=True)
    stripe.pay(stripe.objects[page.ref], CARD, name="First Guest", email="first@example.com", phone="+15550100",
               address={"line1": "1 Main Street"})
    assert stripe.objects[guest]["email"] == "first@example.com", "Stripe keeps it on the customer"
    page = driver.start(guest, guest=True)
    assert stripe.shows(stripe.objects[page.ref]) == (None, []), "the next page shows nothing of it"
    left = {name: stripe.objects[guest][name] for name in ("name", "email", "phone", "address")}
    assert not any(left.values()), f"because all of it is gone: {left}"
    stripe.objects[guest].update(name="Second Guest", email="second@example.com")
    suite.transfer(driver, guest, guest=True)
    left = {name: stripe.objects[guest][name] for name in left}
    assert not any(left.values()), f"and before the next bank transfer: {left}"
    own = driver.customer()
    driver.start(own)
    suite.transfer(driver, own)
    assert stripe.objects[own]["email"] == "ap@example.com", "the account's own customer keeps theirs"


@th.django_unit_test("stripe adapter: a transfer refund asks the customer for their bank account")
def test_refund_email(opts):
    driver = Driver()
    payer = driver.customer()
    transfer = driver.intent(suite.transfer(driver, payer).ref)
    driver.fund(payer, 1250)
    for intent, expected in ((transfer, "ap@example.com"), (driver.paid(), None), (driver.paid(DEBIT), None)):
        driver.provider.call("refund", reference=uuid.uuid4().hex, payment_ref=intent["id"], amount=100,
                             currency="USD", email="ap@example.com")
        assert driver.sent("POST refunds").get("instructions_email") == expected, "only a transfer needs the email"
    assert _refused(driver.provider.call, "refund", reference=uuid.uuid4().hex, payment_ref=intent["id"], amount=100,
                    currency="EUR", email="") == "other", "never an amount in another currency"
    row = driver.stripe.rows("refund")[0]
    for status, reason, expected in (("pending", None, ("submitted", "")), ("succeeded", None, ("succeeded", "")),
                                     ("canceled", "merchant_request", ("failed", "canceled"))):
        driver.stripe.settle_refund(row, status, reason)
        found = driver.provider.call("get_payment", transfer["id"])
        assert (found.refunds[0].status, found.refunds[0].failure_code) == expected, f"{status}: {found.refunds}"
    assert found.refunded_amount == 0, "a canceled one gives nothing back"


@th.django_unit_test("stripe adapter: a transfer taken back names its payment only when nothing else fits")
def test_which_transfer_was_returned(opts):
    driver = Driver()

    def returned(meanwhile):
        payer = driver.customer()
        intent = driver.intent(suite.transfer(driver, payer).ref)
        driver.fund(payer, 1250)
        driver.take_back(payer, 1250)
        meanwhile(payer, intent)
        found = driver.provider.call("get_funds", payer, "USD")
        return [row.payment_ref == intent["id"] for row in found.reversals]

    def euros(payer, intent):
        for row in driver.stripe.rows("customer_cash_balance_transaction", customer=payer):
            row["currency"] = "eur"
    assert returned(lambda payer, intent: None) == [True], "it was this one"
    assert returned(lambda payer, intent: driver.fund(payer, 100)) == [False], "or a transfer nobody has used"
    assert returned(lambda payer, intent: driver.stripe.refund(intent, 1)) == [False], "this one has less left"
    assert returned(euros) == [], "another currency is not asked for"
