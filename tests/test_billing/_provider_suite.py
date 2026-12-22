"""What every payment provider must do, whoever it is.

A driver stands between these checks and one provider's test account:

    driver.provider                      the BillingProviderBase object
    driver.complete(ref, outcome)        play the customer or the bank. False when
                                         the provider does not let it happen
    driver.add_method(customer, kind, confirm=False)
                                         save a method, returns its reference. With `confirm`
                                         its bank wants the customer for every charge.
    driver.webhook(object_ref, age=0, object_kind="payment")
                                         a signed webhook: body, headers
    driver.pay_out()                     pay out what is waiting, returns its reference
    driver.guest_page(ref)               True when the page of this payment is for a guest: it
                                         shows, uses and saves no payment method, and shows no email

`outcome` is one of OUTCOMES in the fake provider. A check is skipped when the
provider does not have the capability.
"""
import datetime
import uuid

from mojo.helpers import dates

PAGE = "https://shop.example.com/billing"


def _raises(error, call, *args, **kwargs):
    try:
        call(*args, **kwargs)
    except error:
        return True
    return False


def _customer(driver):
    return driver.provider.call(
        "create_customer", reference=uuid.uuid4().hex, name="Customer", email="ap@example.com")


def _start(driver, customer, amount=1250, reference=None, **values):
    return driver.provider.call(
        "start_payment", reference=reference or uuid.uuid4().hex, customer_ref=customer,
        amount=amount, currency="USD", description="INV-1", return_url=PAGE,
        expires_at=dates.utcnow() + datetime.timedelta(minutes=30), **values)


def _charge(driver, customer, method, amount=1250, reference=None, return_url=PAGE):
    return driver.provider.call(
        "charge_saved_method", reference=reference or uuid.uuid4().hex, customer_ref=customer,
        method_ref=method, amount=amount, currency="USD", description="INV-1",
        return_url=return_url)


def check_basics(driver):
    provider = driver.provider
    found = provider.call("check_connection")
    assert found.account_ref and found.mode == provider.mode, f"the key's account and mode: {found}"
    reference = uuid.uuid4().hex
    refs = {provider.call("create_customer", reference=reference, name="A", email="a@example.com")
            for _ in range(2)}
    assert len(refs) == 1, "the same reference must not make a second customer"
    assert _customer(driver) not in refs, "another reference is another customer"


def check_payment(driver):
    provider = driver.provider
    if "hosted_payment" not in provider.capabilities:
        return
    customer, reference = _customer(driver), uuid.uuid4().hex
    first = _start(driver, customer, reference=reference)
    account = provider.call("check_connection")
    assert first.status == "action_required" and first.redirect_url.startswith("https://"), \
        f"a new payment waits for the customer on a page: {first}"
    assert (first.reference, first.customer_ref, first.amount, first.currency, first.account_ref, first.mode) == (
        reference, customer, 1250, "USD", account.account_ref, account.mode), f"it is what we asked for: {first}"
    assert _start(driver, customer, reference=reference).ref == first.ref, \
        "the same reference must not open a second payment"
    for found in (provider.call("get_payment", first.ref), provider.call("find_payment", reference)):
        assert (found.ref, found.status) == (first.ref, "action_required"), f"both reads find it: {found}"
    assert provider.call("find_payment", uuid.uuid4().hex) is None, "an unknown reference is None"
    assert provider.call("get_payment", f"{first.ref}x") is None, "and so is an unknown payment"
    assert driver.complete(first.ref, "declined") is not False, "a card can be declined"
    assert provider.call("get_payment", first.ref).status == "action_required", \
        "a declined card on an open page is not final"
    driver.complete(first.ref, "succeeded")
    paid = provider.call("get_payment", first.ref)
    assert (paid.status, paid.returned_amount, paid.refunded_amount) == ("succeeded", 0, 0), f"then paid: {paid}"
    assert paid.cleared_at.tzinfo is not None and paid.payment_ref, f"with a time and a reference: {paid}"
    assert paid.method_kind in ("card", "bank"), f"and how it was paid: {paid.method_kind}"
    assert provider.call("get_payment", paid.payment_ref).ref == first.ref, "its payment_ref finds it too"
    from mojo.apps.billing.services.providers.base import ProviderRefused
    assert _raises(ProviderRefused, provider.call, "cancel_payment", first.ref), "too late to cancel"


def check_guest_page(driver):
    """Whoever holds a pay link is not signed in, so the page keeps the customer's cards to itself."""
    if "hosted_payment" not in driver.provider.capabilities:
        return
    customer = _customer(driver)
    if "save_method" in driver.provider.capabilities:
        driver.add_method(customer, "card")
    for guest in (True, False):
        payment = _start(driver, customer, guest=guest)
        assert payment.customer_ref == customer, f"the payment is the account's either way: {payment}"
        assert driver.guest_page(payment.ref) is guest, f"guest={guest} opened the other kind of page"


def check_final(driver):
    """`failed` and `canceled` can never take money. Billing opens a new payment then."""
    if "hosted_payment" not in driver.provider.capabilities:
        return
    from mojo.apps.billing.services.providers.base import FAILURES
    customer = _customer(driver)
    failed, canceled = _start(driver, customer), _start(driver, customer)
    driver.complete(failed.ref, "submitted")
    assert driver.provider.call("get_payment", failed.ref).status == "submitted", "money on its way"
    driver.complete(failed.ref, "failed")
    driver.provider.call("cancel_payment", canceled.ref)
    for payment, status in ((failed, "failed"), (canceled, "canceled")):
        driver.complete(payment.ref, "succeeded")
        found = driver.provider.call("get_payment", payment.ref)
        assert found.status == status, f"a {status} payment was completed: {found.status}"
        assert status != "failed" or found.failure_code in FAILURES, f"with one of our reasons: {found.failure_code}"
        assert found.redirect_url is None, f"a {status} payment must have no page"


def check_money_back(driver):
    """A bank return and a refund are told apart."""
    if "hosted_payment" not in driver.provider.capabilities:
        return
    customer = _customer(driver)
    for outcome, expected in (("returned", (1250, 0)), ("refunded", (0, 1250))):
        payment = _start(driver, customer)
        driver.complete(payment.ref, "succeeded")
        driver.complete(payment.ref, outcome)
        found = driver.provider.call("get_payment", payment.ref)
        assert (found.status, found.returned_amount, found.refunded_amount) == ("succeeded", *expected), \
            f"{outcome}: {found}"


def check_saved_methods(driver):
    provider = driver.provider
    if "save_method" not in provider.capabilities:
        return
    from mojo.apps.billing.services.providers.base import ProviderRefused
    customer = _customer(driver)
    page = provider.call("start_save_method", customer_ref=customer, return_url=PAGE)
    assert page.startswith("https://"), f"a page to add a method: {page}"
    assert provider.call("list_methods", customer) == [], "a new customer has none"
    card, bank = driver.add_method(customer, "card"), driver.add_method(customer, "bank")
    rows = {row.ref: row for row in provider.call("list_methods", customer)}
    assert {ref: row.kind for ref, row in rows.items()} == {card: "card", bank: "bank"}, f"both: {rows}"
    for row in rows.values():
        assert set(row) == {"ref", "kind", "brand", "last4", "exp_month", "exp_year", "needs_action"}, \
            f"only what may be shown: {sorted(row)}"
        assert len(row.last4) == 4, f"four digits, never more: {row.last4}"
    if "charge_saved_method" in provider.capabilities:
        reference = uuid.uuid4().hex
        paid = [_charge(driver, customer, card, reference=reference) for _ in range(2)]
        assert {row.status for row in paid} == {"succeeded"} and len({row.ref for row in paid}) == 1, \
            f"the same reference must not charge twice: {paid}"
        assert _charge(driver, customer, bank).status == "submitted", "a bank debit is on its way"
        assert _raises(ProviderRefused, _charge, driver, _customer(driver), card), \
            "another customer's method is refused"
        assert _charge(driver, customer, card, return_url=None).status == "succeeded", \
            "it is charged without the customer too"
        asks = driver.add_method(customer, "card", confirm=True)
        for page in (PAGE, None):
            found = _charge(driver, customer, asks, return_url=page)
            assert (found.status, found.cleared_at) == ("action_required", None), \
                f"a bank that wants the customer takes nothing yet, with {page}: {found}"
        provider.call("remove_method", asks)
    for _ in range(2):
        provider.call("remove_method", card)
    assert [row.ref for row in provider.call("list_methods", customer)] == [bank], "gone, and twice is fine"
    if "charge_saved_method" in provider.capabilities:
        assert _raises(ProviderRefused, _charge, driver, customer, card), "a removed method is refused"


def check_refunds(driver):
    provider = driver.provider
    if "refund" not in provider.capabilities:
        return
    from mojo.apps.billing.services.providers.base import ProviderRefused
    payment = _start(driver, _customer(driver))
    driver.complete(payment.ref, "succeeded")
    paid, reference = provider.call("get_payment", payment.ref), uuid.uuid4().hex
    done = [provider.call("refund", reference=reference, payment_ref=paid.payment_ref, amount=250,
                          currency="USD") for _ in range(2)]
    assert len({row.ref for row in done}) == 1, "the same reference must not refund twice"
    assert provider.call("get_payment", payment.ref).refunded_amount == 250, "once"
    for found in (provider.call("get_refund", ref=done[0].ref), provider.call("get_refund", reference=reference)):
        assert (found.ref, found.amount, found.payment_ref) == (done[0].ref, 250, paid.payment_ref), f"{found}"
    assert provider.call("get_refund", reference=uuid.uuid4().hex) is None, "an unknown one is None"
    assert _raises(ProviderRefused, provider.call, "refund", reference=uuid.uuid4().hex,
                   payment_ref=paid.payment_ref, amount=1001, currency="USD"), "more than is left"


def check_payouts(driver):
    provider = driver.provider
    if not {"transactions", "payouts"} <= provider.capabilities:
        return
    since = dates.utcnow() - datetime.timedelta(minutes=5)
    payment = _start(driver, _customer(driver))
    driver.complete(payment.ref, "succeeded")
    driver.complete(payment.ref, "refunded")
    paid = provider.call("get_payment", payment.ref)
    rows = [row for row in provider.call("list_transactions", since, dates.utcnow())
            if row.payment_ref == paid.payment_ref]
    assert {row.kind: row.gross for row in rows} == {"payment": 1250, "refund": -1250}, f"both: {rows}"
    assert all(row.gross - row.fee == row.net for row in rows), f"gross less the fee is net: {rows}"
    ref = driver.pay_out()
    payout = next(row for row in provider.call("list_payouts", since) if row.ref == ref)
    items = provider.call("get_payout_items", ref)
    assert sum(row.net for row in items) == payout.amount, "the items add up to the payout"
    assert {row.ref for row in rows} <= {row.ref for row in items}, "and hold what was paid out"


def check_webhooks(driver):
    from mojo.apps.billing.services.providers.base import WebhookRefused
    provider, account = driver.provider, driver.provider.call("check_connection")
    body, headers = driver.webhook("some_ref")
    found = provider.call("verify_webhook", body, headers)
    assert (found.object_kind, found.object_ref, found.account_ref, found.mode) == (
        "payment", "some_ref", account.account_ref, account.mode), f"what it is about: {found}"
    assert found.event_ref and found.kind, f"and which event: {found}"
    saved = provider.call("verify_webhook", *driver.webhook("some_customer", object_kind="methods"))
    assert (saved.object_kind, saved.object_ref) == ("methods", "some_customer"), f"a saved method names whose: {saved}"
    old, old_headers = driver.webhook("some_ref", age=3600)
    bad = {name: "x" for name in headers}
    for why, sent in (("a changed body", (body + b" ", headers)), ("no signature", (body, {})),
                      ("a wrong signature", (body, bad)), ("another body's signature", (body, old_headers)),
                      ("an old one", (old, old_headers))):
        assert _raises(WebhookRefused, provider.call, "verify_webhook", *sent), f"{why} must be refused"


CHECKS = [check_basics, check_payment, check_guest_page, check_final, check_money_back, check_saved_methods,
          check_refunds, check_payouts, check_webhooks]
