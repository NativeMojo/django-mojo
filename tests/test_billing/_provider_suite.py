"""What every payment provider must do, whoever it is.

A driver stands between these checks and one provider's test account:

    driver.provider                      the BillingProviderBase object
    driver.complete(ref, outcome, amount=None)
                                         play the customer or the bank. False when
                                         the provider does not let it happen
    driver.add_method(customer, kind, confirm=False)
                                         save a method, returns its reference. With `confirm`
                                         its bank wants the customer for every charge.
    driver.shown                         the brand and last four digits of its test "card" and
                                         "bank", or two empty texts when the provider never says
    driver.guest_page(ref)               True when the page of this payment is for a guest: it
                                         shows, uses and saves no payment method, and shows no email
    driver.settle_refund(ref, status)    a refund becomes `succeeded` or `failed`
    driver.dispute(ref, amount=None, is_question=False)
                                         the bank disputes a card payment, or only asks about it.
                                         Returns the reference of the dispute
    driver.settle_dispute(ref, status)   it becomes `won`, `lost`, or `open` after a question
    driver.fund(customer, amount)        a bank transfer of this customer arrives
    driver.take_back(customer, amount)   the bank takes one back
    driver.keep(customer)                money unused for too long moves to the business
    driver.pay_out(contents="ready")     pay out what is waiting, returns its reference
    driver.webhook(object_ref, age=0, object_kind="payment")
                                         a signed webhook: body, headers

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


def _customer(driver, **values):
    return driver.provider.call("create_customer", **{
        "reference": uuid.uuid4().hex, "name": "Customer", "email": "ap@example.com", **values})


def _start(driver, customer, amount=1250, reference=None, **values):
    from mojo.apps.billing.services.providers.base import METHODS
    return driver.provider.call("start_payment", **{
        "reference": reference or uuid.uuid4().hex, "customer_ref": customer, "amount": amount, "currency": "USD",
        "description": "INV-1", "return_url": PAGE, "methods": [name for name in driver.provider.offers(amount, "USD") if name in METHODS],
        "expires_at": dates.utcnow() + datetime.timedelta(minutes=30), **values})


def transfer(driver, customer, reference=None, **values):
    """A bank transfer that billing asks this customer for."""
    return driver.provider.call(
        "start_transfer", reference=reference or uuid.uuid4().hex, customer_ref=customer, amount=1250,
        currency="USD", description="INV-1", **values)


def _paid(driver, customer=None, *outcomes, **values):
    """A payment after these outcomes, as the provider has it then."""
    payment = _start(driver, customer or _customer(driver), **values)
    for outcome in outcomes or ("succeeded",):
        driver.complete(payment.ref, outcome)
    return driver.provider.call("get_payment", payment.ref)


def _charge(driver, customer, method, amount=1250, reference=None, return_url=PAGE):
    return driver.provider.call(
        "charge_saved_method", reference=reference or uuid.uuid4().hex, customer_ref=customer,
        method_ref=method, amount=amount, currency="USD", description="INV-1",
        return_url=return_url)


def _check_paid_with(driver, state, paid_with):
    kind = {"card": "card", "bank_debit": "bank"}.get(paid_with)
    assert (state.paid_with, state.brand, state.last4) == (paid_with, *driver.shown.get(kind, ("", ""))), \
        f"what they paid with, {paid_with or 'nothing yet'}: {state}"


def _find(driver, reference, customer):
    since = dates.utcnow() - datetime.timedelta(minutes=1)
    return driver.provider.call("find_payment", reference, customer, since)


def _funds(driver, customer):
    return driver.provider.call("get_funds", customer, "USD")


def _rows(driver, **match):
    now, some = dates.utcnow(), datetime.timedelta(minutes=5)
    return [row for row in driver.provider.call("list_transactions", now - some, now + some)
            if all(row[name] == value for name, value in match.items())]


def check_basics(driver):
    provider = driver.provider
    found = provider.call("check_connection")
    assert found.account_ref and found.mode == provider.mode, f"the key's account and mode: {found}"
    reference = uuid.uuid4().hex
    refs = {_customer(driver, reference=reference) for _ in range(2)}
    assert len(refs) == 1, "the same reference must not make a second customer"
    assert _customer(driver) not in refs, "another reference is another customer"


def check_offers(driver):
    from mojo.apps.billing.services.providers.base import METHODS
    offers = driver.provider.offers
    assert set(offers(1250, "USD")) <= {*METHODS, "bank_transfer"} and "card" in offers(1250, "USD"), \
        f"{offers(1250, 'USD')}"
    assert ("bank_transfer" in offers(1250, "USD")) is ("bank_transfer" in driver.provider.capabilities), \
        "a transfer is offered only when billing can follow it"
    assert offers(0, "USD") == [], "nothing can take nothing"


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
    for found in (provider.call("get_payment", first.ref), _find(driver, reference, customer)):
        assert (found.ref, found.status) == (first.ref, "action_required"), f"both reads find it: {found}"
        _check_paid_with(driver, found, "")
    assert provider.call("get_payment", f"{first.ref}x") is None, "an unknown payment is None"
    assert driver.complete(first.ref, "declined") is not False, "a card can be declined"
    assert provider.call("get_payment", first.ref).status == "action_required", \
        "a declined card on an open page is not final"
    driver.complete(first.ref, "succeeded")
    paid = provider.call("get_payment", first.ref)
    assert (paid.status, paid.returned_amount, paid.refunded_amount) == ("succeeded", 0, 0), f"then paid: {paid}"
    assert paid.cleared_at.tzinfo is not None and paid.payment_ref, f"with a time and a reference: {paid}"
    assert paid.method_kind in ("card", "bank"), f"and how it was paid: {paid.method_kind}"
    _check_paid_with(driver, paid, "card")
    for outcomes in (("submitted",), ("submitted", "succeeded")):       # also while it is on its way
        _check_paid_with(driver, _paid(driver, None, *outcomes), "bank_debit")
    assert provider.call("get_payment", paid.payment_ref).ref == first.ref, "its payment_ref finds it too"
    from mojo.apps.billing.services.providers.base import ProviderRefused
    assert _raises(ProviderRefused, provider.call, "cancel_payment", first.ref), "too late to cancel"


def check_form(driver):
    """The same payment, as a form inside the project's own page."""
    provider = driver.provider
    if "embedded_form" not in provider.capabilities:
        return
    from mojo.apps.billing.services.providers.base import ProviderRefused
    customer = _customer(driver)
    asked = dict(reference=uuid.uuid4().hex, embedded=True, expires_at=dates.utcnow() + datetime.timedelta(minutes=30))
    first = _start(driver, customer, **asked)
    assert (first.status, first.redirect_url) == ("action_required", None) and first.form_secret, \
        f"it waits for the customer in a form, not on a page: {first}"
    for again in (_start(driver, customer, **asked), provider.call("get_payment", first.ref),
                  _find(driver, asked["reference"], customer)):
        assert (again.ref, again.form_secret) == (first.ref, first.form_secret), \
            f"the same form, so it can be closed and opened again: {again}"
    driver.complete(first.ref, "declined")
    assert provider.call("get_payment", first.ref).form_secret == first.form_secret, "after a declined card too"
    driver.complete(first.ref, "succeeded")
    paid, closed = provider.call("get_payment", first.ref), _start(driver, customer, embedded=True)
    assert (paid.status, paid.form_secret) == ("succeeded", ""), f"no form once it is paid: {paid}"
    provider.call("cancel_payment", closed.ref)
    closed = provider.call("get_payment", closed.ref)
    assert (closed.status, closed.form_secret) == ("canceled", ""), f"nor when it was closed: {closed}"
    page = _start(driver, customer)
    assert page.redirect_url and page.form_secret == "", f"and a page is not a form: {page}"
    assert _raises(ProviderRefused, provider.check_public_key, provider.api_key), "a secret key is no public one"


def check_find_by_customer(driver):
    """A lost answer is found again by our reference, among all the customer has."""
    if "hosted_payment" not in driver.provider.capabilities:
        return
    customer, wanted = _customer(driver), {}
    for n in range(3):
        reference = uuid.uuid4().hex
        wanted[reference] = _start(driver, customer, reference=reference).ref
    if {"save_method", "charge_saved_method"} <= driver.provider.capabilities:
        reference = uuid.uuid4().hex
        wanted[reference] = _charge(driver, customer, driver.add_method(customer, "card"), reference=reference).ref
    for reference, ref in wanted.items():
        assert _find(driver, reference, customer).ref == ref, "each one is found, with a page or without"
    assert _find(driver, uuid.uuid4().hex, customer) is None, "an unknown reference is None"
    assert _find(driver, uuid.uuid4().hex, _customer(driver)) is None, "also for a customer without payments"


def check_guest_page(driver):
    """Whoever holds a pay link is not signed in, so nothing of the account shows on the page."""
    if "hosted_payment" not in driver.provider.capabilities:
        return
    account = uuid.uuid4().hex
    own = _customer(driver, reference=account)
    guest = _customer(driver, reference=f"{account}-guest", name="", email="")
    assert own != guest, "a guest pays as a customer of its own"
    if "save_method" in driver.provider.capabilities:
        driver.add_method(own, "card")
    for customer, is_guest in ((guest, True), (own, False)):
        payment = _start(driver, customer, guest=is_guest)
        assert payment.customer_ref == customer, f"the payment names the customer it was started for: {payment}"
        assert driver.guest_page(payment.ref) is is_guest, f"guest={is_guest} opened the other kind of page"


def check_final(driver):
    """`failed` and `canceled` can never take money. Billing opens a new payment then."""
    if "hosted_payment" not in driver.provider.capabilities:
        return
    from mojo.apps.billing.services.providers.base import FAILURES
    customer = _customer(driver)
    failed, canceled = _start(driver, customer), _start(driver, customer)
    driver.complete(failed.ref, "submitted")
    found = driver.provider.call("get_payment", failed.ref)
    assert (found.status, found.cleared_at) == ("submitted", None), f"money on its way: {found}"
    driver.complete(failed.ref, "failed")
    driver.provider.call("cancel_payment", canceled.ref)
    for payment, status in ((failed, "failed"), (canceled, "canceled")):
        for _ in range(2):
            found = driver.provider.call("get_payment", payment.ref)
            driver.complete(payment.ref, "succeeded")
            assert found.status == status, f"a {status} payment was completed: {found.status}"
            assert status != "failed" or found.failure_code in FAILURES, f"with one of our reasons: {found}"
            assert found.redirect_url is None, f"a {status} payment must have no page"


def check_money_back(driver):
    """A bank debit taken back, and a refund made at the provider itself, are told apart."""
    if "hosted_payment" not in driver.provider.capabilities:
        return
    back = _paid(driver, None, "submitted", "succeeded", "returned")
    assert (back.status, back.method_kind, back.returned_amount, back.refunded_amount) == (
        "succeeded", "bank", 1250, 0), f"taken back by the bank: {back}"
    (row,) = back.disputes
    assert (row.kind, row.status, row.amount, row.taken_amount) == ("return", "lost", 1250, 1250), f"for good: {row}"
    assert row.ref and row.opened_at.tzinfo is not None, f"with its reference and day: {row}"
    back = _paid(driver, None, "succeeded", "refunded")
    assert (back.status, back.returned_amount, back.refunded_amount) == ("succeeded", 0, 1250), f"refunded: {back}"
    assert [row.reference for row in back.refunds] == [""], f"it has no reference of ours: {back.refunds}"


def check_disputes(driver):
    """What the bank took counts from the day it is gone, and no longer once we win."""
    provider = driver.provider
    if "hosted_payment" not in provider.capabilities:
        return
    paid = _paid(driver)

    def read():
        found = provider.call("get_payment", paid.ref)
        assert found.status == "succeeded", f"a disputed payment is still a paid one: {found.status}"
        return found
    question = driver.dispute(paid.ref, is_question=True)
    (row,) = read().disputes
    assert (row.ref, row.kind, row.status, row.amount, row.taken_amount) == (question, "dispute", "open", 1250, 0), \
        f"a question takes nothing: {row}"
    driver.settle_dispute(question, "won")
    assert ([row.status for row in read().disputes], read().returned_amount) == (["won"], 0), "answered, and closed"
    driver.complete(paid.ref, "refunded", 250)
    first = driver.dispute(paid.ref, 1000)
    row = next(row for row in read().disputes if row.ref == first)
    assert (row.status, row.taken_amount, read().returned_amount, read().refunded_amount) == ("open", 1000, 1000, 250), \
        f"a dispute about what is left takes it at once: {row}"
    assert row.due_at.tzinfo is not None and row.reason, f"with a day to answer by, and why: {row}"
    driver.settle_dispute(first, "won")
    row = next(row for row in read().disputes if row.ref == first)
    assert (row.status, row.taken_amount, read().returned_amount) == ("won", 0, 0), f"a win gives it back: {row}"
    if "transactions" in provider.capabilities:
        assert [row.gross for row in _rows(driver, payment_ref=paid.payment_ref, kind="return")] in (
            [1000, -1000], [-1000, 1000]), "out and in again, both as a return"
    other = _paid(driver)
    lost = driver.dispute(other.ref)
    driver.settle_dispute(lost, "lost")
    found = provider.call("get_payment", other.ref)
    assert ([row.status for row in found.disputes], found.returned_amount) == (["lost"], 1250), f"lost: {found}"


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
        debit = _charge(driver, customer, bank)
        assert debit.status == "submitted", "a bank debit is on its way"
        for state, method, paid_with in ((paid[0], rows[card], "card"), (debit, rows[bank], "bank_debit")):
            assert (method.brand, method.last4) == driver.shown[method.kind], f"which one it is: {method}"
            _check_paid_with(driver, state, paid_with)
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


def _refund(driver, payment, amount, reference=None):
    driver.provider.call("refund", reference=reference or uuid.uuid4().hex, payment_ref=payment.payment_ref,
                         amount=amount, currency="USD", email="ap@example.com")


def check_refunds(driver):
    provider = driver.provider
    if not {"refund", "hosted_payment"} <= provider.capabilities:
        return
    from mojo.apps.billing.services.providers.base import FAILURES, ProviderRefused
    paid, reference = _paid(driver), uuid.uuid4().hex
    for _ in range(2):
        _refund(driver, paid, 250, reference)
    found = provider.call("get_payment", paid.ref)
    (row,) = found.refunds
    assert (row.reference, row.amount, row.status, row.failure_code) == (reference, 250, "succeeded", ""), f"{row}"
    assert found.refunded_amount == 250, "the same reference must not refund twice"
    assert _raises(ProviderRefused, _refund, driver, paid, 1001), "more than is left"
    driver.settle_refund(row.ref, "failed")
    found = provider.call("get_payment", paid.ref)
    assert ([row.status for row in found.refunds], found.refunded_amount) == (["failed"], 0), \
        f"one that went through can still fail, and the money is back: {found}"
    assert found.refunds[0].failure_code in FAILURES, f"with one of our reasons: {found.refunds}"
    _refund(driver, paid, 1250)
    assert provider.call("get_payment", paid.ref).refunded_amount == 1250, "so all of it can be refunded"
    debit = _paid(driver, None, "submitted", "succeeded")
    _refund(driver, debit, 1250)
    (row,) = provider.call("get_payment", debit.ref).refunds
    assert row.status == "submitted", f"back to a bank account takes days: {row}"
    driver.settle_refund(row.ref, "succeeded")
    assert provider.call("get_payment", debit.ref).refunds[0].status == "succeeded", "then it is there"
    disputed = _paid(driver)
    driver.dispute(disputed.ref)
    assert _raises(ProviderRefused, _refund, driver, disputed, 1), "the bank already has this money"


def check_transfer(driver):
    """It has no page: billing asks for it, and the money comes days or weeks later."""
    provider = driver.provider
    if "bank_transfer" not in provider.capabilities:
        return
    from mojo.apps.billing.services.providers.base import TRANSFER_DETAILS, ProviderRefused
    customer, reference = _customer(driver), uuid.uuid4().hex
    waiting = transfer(driver, customer, reference)

    def read():
        return provider.call("get_payment", waiting.ref)
    assert (waiting.status, waiting.method_kind, waiting.received_amount) == ("action_required", "bank", 0), \
        f"it waits for the transfer: {waiting}"
    assert waiting.instructions_url.startswith("https://") and waiting.redirect_url is None, \
        f"with the bank details, and nothing left to choose: {waiting}"
    _check_paid_with(driver, waiting, "bank_transfer")
    assert (waiting.reference, waiting.customer_ref, waiting.amount, waiting.currency) == (
        reference, customer, 1250, "USD"), f"it is what we asked for: {waiting}"
    for again in (transfer(driver, customer, reference), _find(driver, reference, customer), read()):
        assert (again.ref, again.instructions_url) == (waiting.ref, waiting.instructions_url), \
            f"asked for twice, or found again, it is the same one: {again}"
    def details(ref):
        return provider.call("get_transfer_details", ref)
    where = details(waiting.ref)
    assert where is None or (set(where) == set(TRANSFER_DETAILS) and where.account_number and where.reference), \
        f"where to send it, or nothing when it only has its page: {where and set(where)}"
    assert where == details(waiting.ref), "the same each time"
    driver.fund(customer, 1000)
    assert details(waiting.ref) == where, "and for the rest of a short one"
    assert (read().status, read().received_amount, read().cleared_at) == ("action_required", 1000, None), \
        f"a short one still waits: {read()}"
    driver.fund(customer, 300)
    paid = read()
    assert (paid.status, paid.method_kind, paid.instructions_url) == ("succeeded", "bank", None), f"now paid: {paid}"
    assert paid.cleared_at.tzinfo is not None and paid.transaction_ref, f"with a time: {paid}"
    _check_paid_with(driver, paid, "bank_transfer")
    assert details(paid.ref) is None, "nobody should send money for one that is paid"
    assert _funds(driver, customer).unused_amount == 50, "what was too much waits for the next one"
    second = transfer(driver, customer)
    assert (second.received_amount, _funds(driver, customer).unused_amount) == (50, 0), \
        f"which takes it at once: {second}"
    third = transfer(driver, customer)
    driver.fund(customer, 1300)
    found = [provider.call("get_payment", row.ref) for row in (second, third)]
    assert [(row.status, row.received_amount) for row in found] == [("succeeded", 0), ("action_required", 100)], \
        f"the one that waited longest goes first: {found}"
    provider.call("cancel_payment", third.ref)
    assert provider.call("get_payment", third.ref).status == "canceled", "a waiting one can be closed"
    assert details(third.ref) is None, "nor for one that is closed"
    assert _funds(driver, customer).unused_amount == 100, "and its money is free again"
    assert _raises(ProviderRefused, provider.call, "cancel_payment", second.ref), "a paid one cannot"
    driver.fund(customer, 1150)
    enough = transfer(driver, customer)
    assert (enough.status, enough.method_kind, enough.instructions_url) == ("succeeded", "bank", None), \
        f"with all of it there already, it is paid at once: {enough}"
    if "refund" in provider.capabilities:
        _refund(driver, paid, 400)
        (row,) = read().refunds
        assert (row.status, read().refunded_amount) == ("action_required", 400), \
            f"the customer must say where to, and it is gone from us already: {row}"


def check_funds(driver):
    provider = driver.provider
    if "bank_transfer" not in provider.capabilities:
        return
    from mojo.apps.billing.services.providers.base import ProviderRefused
    customer, reference = _customer(driver), uuid.uuid4().hex

    def charge(amount, reference):
        return provider.call("charge_funds", reference=reference, customer_ref=customer, amount=amount,
                             currency="USD", description="INV-1")
    found = _funds(driver, customer)
    assert (found.unused_amount, found.reversals, found.kept) == (0, [], []), f"a new customer sent nothing: {found}"
    driver.fund(customer, 1000)
    assert _funds(driver, customer).unused_amount == 1000, "money that no payment waits for"
    try:
        charge(1001, uuid.uuid4().hex)
        refused = None
    except ProviderRefused as err:
        refused = err.failure_code
    assert refused == "insufficient_funds", f"more than there is: {refused}"
    assert _funds(driver, customer).unused_amount == 1000, "and nothing was taken"
    paid = [charge(600, reference) for _ in range(2)]
    assert {(row.status, row.method_kind, row.amount, row.customer_ref, row.reference) for row in paid} == {
        ("succeeded", "bank", 600, customer, reference)}, f"paid at once: {paid}"
    assert len({row.ref for row in paid}) == 1 and paid[0].cleared_at, "the same reference pays once"
    _check_paid_with(driver, paid[0], "bank_transfer")
    assert _find(driver, reference, customer).ref == paid[0].ref, "and is found again"
    assert _funds(driver, customer).unused_amount == 400, "the rest is still there"
    driver.keep(customer)
    found = _funds(driver, customer)
    assert (found.unused_amount, [row.amount for row in found.kept]) == (0, [400]), f"moved to the business: {found}"
    assert found.kept[0].ref and found.kept[0].created.tzinfo is not None, f"it can be told apart: {found.kept}"


def check_funds_returned(driver):
    """A bank transfer that is taken back leaves the payment as it is, so only this shows it."""
    if "bank_transfer" not in driver.provider.capabilities:
        return
    customer = _customer(driver)
    driver.fund(customer, 1250)
    driver.take_back(customer, 1250)
    found = _funds(driver, customer)
    assert (found.unused_amount, found.reversals) == (0, []), f"unused money that goes again was never ours: {found}"

    def paid_transfers(count):
        payer, rows = _customer(driver), []
        for _ in range(count):
            rows.append(transfer(driver, payer))
            driver.fund(payer, 1250)
        return payer, rows
    payer, (payment,) = paid_transfers(1)
    driver.take_back(payer, 1250)
    (row,) = _funds(driver, payer).reversals
    assert (row.amount, row.payment_ref) == (1250, payment.payment_ref), f"only one payment can be meant: {row}"
    assert row.ref and row.created.tzinfo is not None, f"{row}"
    found = driver.provider.call("get_payment", payment.ref)
    assert (found.status, found.returned_amount) == ("succeeded", 0), f"the payment does not say so: {found}"
    if "transactions" in driver.provider.capabilities:
        (row,) = _rows(driver, kind="return", customer_ref=payer)
        assert (row.gross, row.payment_ref) == (-1250, ""), f"the balance names the customer only: {row}"
    payer, _ = paid_transfers(2)
    driver.take_back(payer, 1250)
    assert [row.payment_ref for row in _funds(driver, payer).reversals] == [""], "either of two could be meant"
    payer, _ = paid_transfers(1)
    transfer(driver, payer)
    driver.fund(payer, 700)
    driver.take_back(payer, 700)
    assert [row.payment_ref for row in _funds(driver, payer).reversals] == [""], \
        "and so could the money on a payment that still waits"


def check_payouts(driver):
    provider = driver.provider
    if not {"transactions", "payouts"} <= provider.capabilities:
        return
    from mojo.apps.billing.services.providers.base import ProviderUnavailable
    since = dates.utcnow() - datetime.timedelta(minutes=5)
    reference, customer = uuid.uuid4().hex, _customer(driver)
    paid = _paid(driver, customer, "succeeded", "refunded", reference=reference)
    failed = _paid(driver, None, "submitted", "failed")
    rows = _rows(driver, payment_ref=paid.payment_ref)
    assert {row.kind: row.gross for row in rows} == {"payment": 1250, "refund": -1250}, f"both: {rows}"
    (row,) = [row for row in rows if row.kind == "payment"]
    assert (row.reference, row.customer_ref, row.currency, row.ref) == (
        reference, customer, "USD", paid.transaction_ref), f"it names our payment, and the payment names it: {row}"
    assert row.fee > 0 and row.created.tzinfo is not None, f"with the fee and the day: {row}"
    tried = _rows(driver, payment_ref=failed.payment_ref)
    assert sorted((row.kind, row.gross) for row in tried) == [("payment", -1250), ("payment", 1250)], \
        f"a debit that failed came and went: {tried}"
    ref = driver.pay_out()
    (payout,) = [row for row in provider.call("list_payouts", since) if row.ref == ref]
    assert (payout.currency, payout.status, payout.contents) == ("USD", "paid", "ready"), f"{payout}"
    assert payout.created.tzinfo is not None and payout.arrives_on, f"with its days: {payout}"
    items = provider.call("get_payout_items", ref)
    assert sum(row.net for row in items) == payout.amount, "the items add up to it, without its own row"
    assert {row.ref for row in rows + tried} <= {row.ref for row in items}, "and hold what was paid out"
    assert all(row.gross - row.fee == row.net for row in items), f"gross less the fee is net: {items}"
    own = [row for row in _rows(driver, kind="other") if row.gross == -payout.amount]
    assert len(own) == 1, "the balance itself shows the payout leaving"
    for contents, status in (("not_listed", "paid"), ("waiting", "pending")):
        _paid(driver)
        ref = driver.pay_out(contents)
        (payout,) = [row for row in provider.call("list_payouts", since) if row.ref == ref]
        assert (payout.contents, payout.status) == (contents, status), f"{contents}: {payout}"
        if contents == "not_listed":
            assert _raises(ProviderUnavailable, provider.call, "get_payout_items", ref), "made by hand: no items"
            _paid(driver)
            following = driver.pay_out()
            (after,) = [row for row in provider.call("list_payouts", since) if row.ref == following]
            items = provider.call("get_payout_items", following)
            assert sum(row.net for row in items) == after.amount, f"the next one adds up as well: {items}"
            assert [row.gross for row in items if row.kind == "other"] == [-payout.amount], \
                f"because what went out by hand is in it: {items}"


def check_webhooks(driver):
    from mojo.apps.billing.services.providers.base import WebhookRefused
    provider, account = driver.provider, driver.provider.call("check_connection")
    body, headers = driver.webhook("some_ref")
    found = provider.call("verify_webhook", body, headers)
    assert (found.object_kind, found.object_ref, found.account_ref, found.mode) == (
        "payment", "some_ref", account.account_ref, account.mode), f"what it is about: {found}"
    assert found.event_ref and found.kind, f"and which event: {found}"
    for kind in ("methods", "funds"):
        saved = provider.call("verify_webhook", *driver.webhook("some_customer", object_kind=kind))
        assert (saved.object_kind, saved.object_ref) == (kind, "some_customer"), f"{kind} name whose: {saved}"
    old, old_headers = driver.webhook("some_ref", age=3600)
    bad = {name: "x" for name in headers}
    for why, sent in (("a changed body", (body + b" ", headers)), ("no signature", (body, {})),
                      ("a wrong signature", (body, bad)), ("another body's signature", (body, old_headers)),
                      ("an old one", (old, old_headers))):
        assert _raises(WebhookRefused, provider.call, "verify_webhook", *sent), f"{why} must be refused"


CHECKS = [
    check_basics, check_offers, check_payment, check_form, check_find_by_customer, check_guest_page, check_final,
    check_money_back, check_disputes, check_saved_methods, check_refunds, check_transfer, check_funds,
    check_funds_returned, check_payouts, check_webhooks]
