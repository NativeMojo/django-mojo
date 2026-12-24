"""Paying an invoice through a provider.

A `PaymentAttempt` is one try. Money is recorded only from a fresh read of the
provider, never from what a webhook or a return page says. Each step is its own
transaction, and the provider is never called inside one.
"""
import datetime

from django.db import connection, transaction
from django.db.models import F, Q

from mojo.apps.incident import report_event_suppressed
from mojo.helpers import dates, logit
from mojo.apps.billing.errors import BillingError, PaymentInProgress, TaxNeeded
from mojo.apps.billing.models import Invoice, Payment, PaymentAttempt, PaymentMethod
from mojo.apps.billing.models.payment_attempt import AUTOPAY, GUEST, STAFF
from mojo.apps.billing.services import (
    changes, credits, disputes, inputs, ledger, methods, providers, refunds, taxes)
from mojo.apps.billing.services.providers.base import (
    METHODS, TRANSFER_DETAILS, ProviderRefused, ProviderUnavailable)

EXPIRES = datetime.timedelta(minutes=30)
RETRY = datetime.timedelta(minutes=5)       # nobody knows yet, or it has expired
WAIT = datetime.timedelta(hours=6)          # a bank debit or transfer takes days
POLL = datetime.timedelta(seconds=3)
TRIES = 12                  # a provider sends many webhooks for one payment at once
LOST = datetime.timedelta(days=14)          # longer than any bank debit takes
MAX_DUE = 200
OFFERS = {"card": "card", "bank": "bank_debit"}     # what a saved method is charged as
PAID = ("submitted", "succeeded")


def run(call):
    """Run a money call. When an open payment is in its way, close that payment
    at the provider and run the call again. When a draft needs its tax first, work
    that out, once. Neither can be done inside a transaction."""
    closed, asked = set(), False
    while True:
        try:
            return call()
        except PaymentInProgress as busy:
            if connection.in_atomic_block or busy.attempt.pk in closed:
                raise
            closed.add(busy.attempt.pk)
            close_open(busy.attempt)
        except TaxNeeded as need:
            if connection.in_atomic_block or asked:
                raise
            asked = True
            taxes.prepare(need.invoice, must=True)


def allowed(invoice, amount, provider=None):
    """Ways to pay this much online: what the provider can take, within the limits of the
    business. A bank transfer is only offered from the amount the business named.

    The bill of a change that waits for payment takes a card only, for all of it, as long as
    a payment that starts now is over in time."""
    issuer, wants = invoice.issuer, None
    if invoice.pay_by:
        in_time = dates.utcnow() + EXPIRES <= invoice.pay_by
        wants = ("card",) if in_time and amount == invoice.total_amount else ()
    most = {"card": issuer.card_max_amount, "bank_debit": issuer.bank_debit_max_amount}
    least = issuer.bank_transfer_min_amount

    def fits(name):
        if wants is not None and name not in wants:
            return False
        if name == "bank_transfer":
            return least is not None and amount >= least
        return most[name] is None or amount <= most[name]
    client = providers.connect(provider or providers.active(invoice.account))
    return [name for name in client.offers(amount, invoice.currency) if fits(name)]


def start_payment(invoice, return_url=None, method=None, amount=None, key=None,
                  expected_revision=None, request=None, source="", embedded=False, transfer=False,
                  pay_with=None):
    """Start paying an invoice. Without `amount` it pays the balance. `method` is
    the uuid of a saved method. The attempt's `_redirect_url` is where to send the
    customer, or None when nothing is left for them to do. `source` is `guest`
    for someone who is not signed in. With `embedded` the customer stays on the
    project's page: `_form` is what that needs to show the provider's form, and
    `_redirect_url` is None. A saved method needs no form. With `transfer` the customer pays
    by bank transfer: they are sent nowhere, so it needs no `return_url`, and the attempt's
    `waiting_transfer()` says where the bank details are. With `pay_with`, `card` or
    `bank_debit`, the page or form offers only that.

    The same `key` returns the same attempt, and never charges twice."""
    attempt, is_new = run(lambda: _open(
        invoice, return_url, method, amount, key, expected_revision, request, source, embedded,
        transfer, pay_with))
    return go_on(attempt, is_new, return_url, embedded, transfer, pay_with)


def go_on(attempt, is_new, return_url=None, embedded=False, transfer=False, pay_with=None):
    """Call the provider for an attempt that `create` saved, or for a repeat of its request."""
    if not is_new:
        # A closed or expired one is never started again.
        if not attempt.is_open() or attempt.expires_at <= dates.utcnow():
            return attempt
        attempt = sync(attempt)
        if attempt.status not in ("created", "unknown"):
            return attempt          # the provider has it, or a person must look first
    return start(attempt, return_url, embedded, transfer, pay_with)


@transaction.atomic
def _open(invoice, return_url, method, amount, key, expected_revision, request, source="",
          embedded=False, transfer=False, pay_with=None):
    """Save the attempt before anyone is called. Returns it, and whether it is new."""
    if pay_with is not None and (pay_with not in METHODS or method is not None or transfer):
        raise BillingError(
            "invalid_field", "pay_with is card or bank_debit, without a saved method or transfer")
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "payment.started", key,
        {"invoice": invoice.pk, "method": method, "amount": amount, "source": source,
         "embedded": embedded, "transfer": transfer, "pay_with": pay_with})
    if event:
        if not transfer:
            inputs.return_url(return_url, account.issuer)       # a repeat may use it too
        return PaymentAttempt.objects.get(uuid=event.data["attempt"]), False
    row = Invoice.objects.select_related("issuer").get(pk=invoice.pk)
    ledger.check(row, expected_revision, "issued")
    if not row.balance_amount:
        raise BillingError("wrong_state", "This invoice has no balance")
    amount = row.balance_amount if amount is None else inputs.amount(amount)
    if not 0 < amount <= row.balance_amount:
        raise BillingError("over_limit", "More than the invoice owes")
    provider = providers.active(account)
    client = providers.connect(provider)
    client.check("start_transfer" if transfer else
                 "start_payment" if method is None else "charge_saved_method")
    if embedded and method is None and not transfer:
        client.check("check_public_key")
        if not provider.public_key:
            raise BillingError("not_supported", "Set the public key first")
    if not transfer:
        inputs.return_url(return_url, row.issuer)
    saved = None if method is None else _own_method(account, provider, method)
    wanted = {"bank_transfer"} if transfer else {OFFERS.get(saved.kind)} if saved else \
        {pay_with} if pay_with else set(METHODS)
    if not wanted & set(allowed(row, amount, provider)):
        raise BillingError("over_limit", "This amount cannot be paid online in this way")
    return create(account, row, provider, amount, saved, source=source, fingerprint=fingerprint,
                  key=key, request=request), True


def create(account, invoice, provider, amount, method=None, source="", expires=EXPIRES,
           fingerprint="", key=None, request=None, customer=None):
    """Save an attempt, for `start` to call the provider after the commit. The caller
    has the lock."""
    ledger.check_no_attempt(invoice)
    attempt = PaymentAttempt(
        account=account, invoice=invoice, provider=provider, payment_method=method, amount=amount,
        currency=account.currency, source=source, customer=customer,
        expires_at=dates.utcnow() + expires)
    inputs.clean(attempt)
    attempt.save()
    ledger.finish(account, "payment.started", fingerprint, key, request, invoice=invoice,
                  attempt=attempt.uuid, amount=amount)
    return attempt


def _own_method(account, provider, uuid):
    found = PaymentMethod.objects.filter(
        uuid=str(uuid), account=account, provider=provider, status="active").first()
    if found is None:
        raise BillingError("not_found", "Payment method not found")
    return found


def start(attempt, return_url=None, embedded=False, transfer=False, pay_with=None):
    """Ask the provider to take the money. Without a `return_url` the customer is not there."""
    provider = providers.connect(attempt.provider)
    values = dict(reference=attempt.uuid, amount=attempt.amount, currency=attempt.currency,
                  description=attempt.invoice.number)
    try:
        if attempt.customer_id is None:
            _set_customer(attempt)
        values["customer_ref"] = attempt.customer.provider_ref
        if attempt.source == STAFF:
            state = provider.call("charge_funds", **values)
        elif transfer:
            state = provider.call("start_transfer", guest=attempt.source == GUEST, **values)
        elif attempt.payment_method_id:
            state = provider.call(
                "charge_saved_method", method_ref=attempt.payment_method.provider_ref,
                return_url=return_url, **values)
        else:
            ways = allowed(attempt.invoice, attempt.amount, attempt.provider)
            state = provider.call(
                "start_payment", expires_at=attempt.expires_at, return_url=return_url,
                methods=[name for name in ways if name in METHODS and pay_with in (None, name)],
                guest=attempt.source == GUEST, embedded=embedded, **values)
    except (ProviderRefused, ProviderUnavailable) as err:
        if _no_answer(attempt, getattr(err, "failure_code", None)):
            raise
        return sync(attempt)        # a webhook or another request settled it first
    return _apply(attempt, state) or sync(attempt)


def _set_customer(attempt):
    """Save whom the provider is asked to charge, before it is asked. No new revision: it
    says nothing about the payment."""
    attempt.customer = methods.customer(
        attempt.account, attempt.provider, is_guest=attempt.source == GUEST)
    with transaction.atomic():
        ledger.lock_account(attempt.account_id)
        PaymentAttempt.objects.filter(pk=attempt.pk).update(customer=attempt.customer)


@transaction.atomic
def _no_answer(attempt, failure_code):
    """Close a refused attempt, or mark one nobody can tell about. False when it
    moved while we waited, because then our answer is the older one."""
    account = ledger.lock_account(attempt.account_id)
    row = PaymentAttempt.objects.get(pk=attempt.pk)
    if row.revision != attempt.revision:
        return False
    if failure_code is None:
        row.status = "unknown"
        ledger.save(row)
    else:
        _fail(account, row, failure_code)
    return True


def _fail(account, row, failure_code):
    row.status, row.failure_code = "failed", failure_code or "other"
    ledger.save(row)
    ledger.finish(account, "payment.failed", "", None, None, invoice=row.invoice,
                  attempt=row.uuid, amount=row.amount, failure_code=row.failure_code)


def _customer(attempt):
    # One started before billing saved this used the account's own.
    return attempt.customer or methods.find_customer(attempt.account_id, attempt.provider_id)


def _read(attempt):
    provider = providers.connect(attempt.provider)
    if attempt.provider_ref:
        return provider.call("get_payment", attempt.provider_ref)
    customer = _customer(attempt)
    if customer is None:
        return None             # nothing was asked for: a payment needs the customer first
    return provider.call("find_payment", attempt.uuid, customer.provider_ref, attempt.created)


def sync(attempt):
    """Read the payment at the provider and apply the answer. Safe to repeat.

    An answer read before the attempt last changed may be old, so it is read
    again. `_problem` on the result says why an answer was not used."""
    for _ in range(TRIES):
        attempt = PaymentAttempt.objects.select_related("provider", "customer").get(pk=attempt.pk)
        state = _read(attempt)
        row = _apply(attempt, state)
        if row is None:
            continue
        if row._problem != "still_open":
            return row
        _cancel(row, state.ref)
    raise ProviderUnavailable()


def _cancel(attempt, ref):
    try:
        providers.connect(attempt.provider).call("cancel_payment", ref)
    except ProviderRefused:
        pass                        # too late. The next read says what it became.


def close_open(attempt):
    """Close an open attempt at the provider, or raise `PaymentInProgress`."""
    return _close(sync(attempt))


def _close(row):
    if row.status == "action_required":
        _cancel(row, row.provider_ref)
        row = sync(row)
    if row.is_open():
        raise PaymentInProgress(row)
    return row


def refresh(attempt):
    """For a page that polls: read an open attempt at most every few seconds.
    When the provider cannot be read, what is stored is the answer."""
    now = dates.utcnow()
    if attempt.is_open() and PaymentAttempt.objects.filter(
            Q(checked_at=None) | Q(checked_at__lte=now - POLL), pk=attempt.pk).update(checked_at=now):
        try:
            return sync(attempt)
        except BillingError:
            pass
    return attempt


def transfer_details(invoice):
    """The bank details for the transfer this invoice waits for: `bank_name`, `account_holder`,
    `routing_number`, `account_number` and `reference`. None when the provider only has the page
    that `waiting_transfer()` names, or when the money arrived a moment ago. They are read from
    the provider each time and never stored, so keep them out of your own logs too."""
    attempt = PaymentAttempt.objects.select_related("provider").filter(
        PaymentAttempt.WAITS_FOR_TRANSFER, invoice=invoice).first()
    if attempt is None:
        raise BillingError("wrong_state", "This invoice waits for no bank transfer")
    found = providers.connect(attempt.provider).call("get_transfer_details", attempt.provider_ref)
    return found and {name: found.get(name) or "" for name in TRANSFER_DETAILS}


def due(now=None):
    """Attempts to read again, for when a webhook never came."""
    now = now or dates.utcnow()
    unread = Q(checked_at=None) | Q(checked_at__lte=now - RETRY)
    return PaymentAttempt.objects.filter(
        Q(status__in=("created", "unknown"), created__lte=now - RETRY) & unread
        | Q(status="action_required", expires_at__lte=now) & unread
        | (Q(status__in=("submitted", "held")) | PaymentAttempt.WAITS_FOR_TRANSFER)
        & (Q(checked_at=None) | Q(checked_at__lte=now - WAIT))
    ).order_by(F("checked_at").asc(nulls_first=True), "pk")


def sweep(rows, limit=MAX_DUE):
    """Read each one again, at most `limit` for each provider, and close what is still
    waiting for the customer after its time. One that does not answer is left for the
    next run."""
    for provider in rows.order_by().values_list("provider", flat=True).distinct():
        for attempt in rows.filter(provider=provider)[:limit]:
            # First, so an attempt that cannot be read goes to the back of the line.
            PaymentAttempt.objects.filter(pk=attempt.pk).update(checked_at=dates.utcnow())
            try:
                # The read may find a bank transfer that waits, which has more time.
                row = sync(attempt)
                if row.expires_at <= dates.utcnow():
                    _close(row)
            except PaymentInProgress:
                pass
            except ProviderUnavailable:
                break
            except Exception:       # one bad answer must not stop the others
                logit.exception(f"billing: payment attempt {attempt.pk} could not be read")


# ---- applying an answer, under the account lock ----

def _apply(attempt, state):
    """Move the attempt, and the money, to what the provider says. `attempt` is the
    copy from before the read. None when it changed since, so the answer may be old."""
    with transaction.atomic():
        account = ledger.lock_account(attempt.account_id)
        row = PaymentAttempt.objects.select_related(
            "provider", "customer", "invoice", "account__issuer").get(pk=attempt.pk)
        if row.revision != attempt.revision:
            return None
        was = row.status
        row.checked_at = dates.utcnow()
        if state is None:
            _nothing_there(account, row)
        elif was == "held" and _nothing_kept(state):
            _fail(account, row, state.failure_code)
        elif not _is_ours(row, state):
            _hold(row, "mismatch")
        else:
            row.provider_ref = state.ref
            row._redirect_url = state.redirect_url
            if state.form_secret:
                row._form = {"provider": row.provider.kind, "client_secret": state.form_secret,
                             "public_key": row.provider.public_key}
            row._transaction_ref = state.transaction_ref
            # An answer without these keeps what is known, but not a declined card's when
            # something else on the same page paid.
            is_paid_now = state.status in PAID and was not in PAID
            if state.paid_with or is_paid_now:
                row.paid_with, row.brand, row.last4 = state.paid_with, state.brand, state.last4
            APPLY[state.status](account, row, state)
        if row.status == "submitted" or was == "submitted":
            _save_with_pending(row)
        else:
            ledger.save(row)
        if row.status == "held" and was != "held":
            _incident("billing:payment_held", row, "A payment does not match the provider's record")
        return row


def _nothing_there(account, row):
    if row.status == "submitted":
        _hold(row, "missing")       # it was there before
    elif row.status == "held" and row.provider_ref and row.created <= dates.utcnow() - LOST:
        _fail(account, row, "other")
    elif row.status in ("created", "action_required", "unknown") \
            and row.expires_at <= dates.utcnow():
        row.status = "canceled"


def _nothing_kept(state):
    """No money of this payment is left with the business."""
    return state.status in ("failed", "canceled") or (
        state.status == "succeeded"
        and state.returned_amount + state.refunded_amount >= state.amount)


def _is_ours(row, state):
    customer = _customer(row)
    return (
        (state.account_ref, state.mode) == (row.provider.account_ref, row.provider.mode)
        and customer is not None and state.customer_ref == customer.provider_ref
        and (state.reference, state.amount, state.currency) == (row.uuid, row.amount, row.currency)
        and row.provider_ref in ("", state.ref))


def _hold(row, problem):
    """Move no money. A closed attempt stays as it is, and only the webhook is held."""
    row._problem = problem
    if row.is_open():
        row.status = "held"


def _action_required(account, row, state):
    if row.is_open():
        row.status = "action_required"
        if state.instructions_url and row.source != STAFF:
            _wait_for_transfer(row, state)
        if row.source == AUTOPAY and not row.failure_code:      # nobody is there to do it
            row.failure_code = "action_required"
            ledger.finish(account, "payment.action_required", "", None, None,
                          invoice=row.invoice, attempt=row.uuid, amount=row.amount)
    elif row.status == "succeeded":
        row._problem = "went_back"
    else:
        row._problem = "still_open"     # closed here, so it must not stay payable there


def _wait_for_transfer(row, state):
    """The customer chose to pay by bank transfer, which gets until some days after the due
    date. One that arrived short still waits, so that it can be completed, closed or used."""
    if not row.instructions_url:
        issuer = row.account.issuer
        day = max(row.invoice.due_on, issuer.local_day()) + datetime.timedelta(
            days=issuer.transfer_wait_days)
        row.instructions_url, row.expires_at = state.instructions_url, issuer.end_of_day(day)
    elif state.received_amount > row.received_amount:
        # What the first answer has was left over from an earlier transfer.
        _incident("billing:transfer_short", row, "A bank transfer was less than its invoice owes",
                  amount=row.amount, received_amount=state.received_amount)
    row.received_amount = state.received_amount


def _submitted(account, row, state):
    if not row.is_open():
        row._problem = "closed"
    elif row.status != "submitted":
        row.status = "submitted"
        ledger.finish(account, "payment.pending", "", None, None, invoice=row.invoice,
                      attempt=row.uuid, amount=row.amount)


def _failed(account, row, state):
    if row.is_open():
        _fail(account, row, state.failure_code)
    elif row.status == "succeeded":
        row._problem = "went_back"


def _canceled(account, row, state):
    if row.status == "submitted":
        _fail(account, row, "canceled")     # projects were told that it was on its way
    elif row.is_open():
        row.status = "canceled"
    elif row.status == "succeeded":
        row._problem = "went_back"


def _succeeded(account, row, state):
    payment = Payment.objects.filter(attempt=row).first()
    if payment is None:
        if _nothing_kept(state) and state.returned_amount < row.amount:
            # Paid and refunded before we ever read it. There is nothing to record.
            if row.is_open():
                _fail(account, row, "canceled")
            return
        payment = _record(account, row, state)
    refunds.apply(account, payment, state.refunds)
    disputes.apply(account, payment, state.disputes)


def _record(account, row, state):
    """The provider confirmed the money. Late money on an invoice that no longer
    needs it becomes the account's credit."""
    invoice = Invoice.objects.get(pk=row.invoice_id)
    cleared_at, issuer = state.cleared_at or dates.utcnow(), row.account.issuer
    payment = Payment(
        account=account, attempt=row, amount=row.amount, currency=row.currency,
        method_kind=state.method_kind, provider_ref=state.payment_ref,
        paid_with=row.paid_with, brand=row.brand, last4=row.last4,
        received_on=issuer.local_day(cleared_at),
        # A bank can take this money back, so nobody should ship goods for it yet.
        hold_until=cleared_at + datetime.timedelta(days=issuer.bank_hold_days)
        if state.method_kind == "bank" else None)
    inputs.clean(payment)
    payment.save()
    row.status, row.failure_code = "succeeded", ""
    row.save(update_fields=["status"])      # so the invoice counts nothing as on its way
    used = min(row.amount, invoice.balance_amount + invoice.written_off_amount)
    if used:
        ledger.move(payment, invoice, used, "payment")
    is_late = bool(invoice.pay_by and cleared_at > invoice.pay_by)
    if is_late:
        changes.close_offer(invoice)
    ledger.recount_invoice(invoice)
    ledger.recount_payment(payment)
    ledger.recount_account(account)
    ledger.finish(account, "payment.cleared", "", None, None, invoice=invoice, payment=payment,
                  attempt=row.uuid, amount=payment.amount)
    if is_late:         # the change it was for is over, so the money is the account's credit
        credits.credit(invoice, "The change was paid too late")
        payment.refresh_from_db()
        account.refresh_from_db()
    if used < row.amount:
        _incident("billing:payment_left_over", row,
                  "An online payment was more than its invoice still owed")
    return payment


APPLY = {"action_required": _action_required, "submitted": _submitted, "succeeded": _succeeded,
         "failed": _failed, "canceled": _canceled}


def _save_with_pending(row):
    ledger.save(row)
    invoice = Invoice.objects.get(pk=row.invoice_id)
    pending = row.amount if row.status == "submitted" else 0
    if invoice.pending_amount != pending:
        ledger.recount_invoice(invoice)


def _incident(category, row, details, **amounts):
    """After the commit, so a failing rule cannot undo a payment. It names no
    group: a customer's own group can read incidents filed against it."""
    transaction.on_commit(lambda: report_event_suppressed(
        details, key=row.pk, category=category, level=6, group=None, attempt=row.pk,
        invoice=row.invoice_id, **amounts))
