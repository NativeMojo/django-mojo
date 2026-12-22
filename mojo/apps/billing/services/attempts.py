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
from mojo.apps.billing.errors import BillingError, PaymentInProgress
from mojo.apps.billing.models import Invoice, Payment, PaymentAttempt, PaymentMethod
from mojo.apps.billing.models.payment_attempt import AUTOPAY, GUEST
from mojo.apps.billing.services import inputs, ledger, methods, payments, providers
from mojo.apps.billing.services.providers.base import ProviderRefused, ProviderUnavailable

EXPIRES = datetime.timedelta(minutes=30)
RETRY = datetime.timedelta(minutes=5)       # nobody knows yet, or it has expired
WAIT = datetime.timedelta(hours=6)          # a bank debit takes days
POLL = datetime.timedelta(seconds=3)
TRIES = 6                   # several requests may read one attempt at once
LOST = datetime.timedelta(days=14)          # longer than any bank debit takes
MAX_DUE = 200


def run(call):
    """Run a money call. When an open payment is in its way, close that payment
    at the provider and run the call again."""
    closed = set()
    while True:
        try:
            return call()
        except PaymentInProgress as busy:
            if connection.in_atomic_block or busy.attempt.pk in closed:
                raise
            closed.add(busy.attempt.pk)
            close_open(busy.attempt)


def start_payment(invoice, return_url, method=None, amount=None, key=None, expected_revision=None,
                  request=None, source=""):
    """Start paying an invoice. Without `amount` it pays the balance. `method` is
    the uuid of a saved method. The attempt's `_redirect_url` is where to send the
    customer, or None when nothing is left for them to do. `source` is `guest`
    for someone who is not signed in.

    The same `key` returns the same attempt, and never charges twice."""
    attempt, is_new = run(lambda: _open(
        invoice, return_url, method, amount, key, expected_revision, request, source))
    if not is_new:
        # A closed or expired one is never started again.
        if not attempt.is_open() or attempt.expires_at <= dates.utcnow():
            return attempt
        attempt = sync(attempt)
        if attempt.status not in ("created", "unknown"):
            return attempt          # the provider has it, or a person must look first
    return start(attempt, return_url)


@transaction.atomic
def _open(invoice, return_url, method, amount, key, expected_revision, request, source=""):
    """Save the attempt before anyone is called. Returns it, and whether it is new."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "payment.started", key,
        {"invoice": invoice.pk, "method": method, "amount": amount, "source": source})
    if event:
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
    providers.connect(provider).check("start_payment" if method is None else "charge_saved_method")
    inputs.return_url(return_url, row.issuer)
    saved = None if method is None else _own_method(account, provider, method)
    return create(account, row, provider, amount, saved, source=source, fingerprint=fingerprint,
                  key=key, request=request), True


def create(account, invoice, provider, amount, method=None, source="", expires=EXPIRES,
           fingerprint="", key=None, request=None):
    """Save an attempt, for `start` to call the provider after the commit. The caller
    has the lock."""
    ledger.check_no_attempt(invoice)
    attempt = PaymentAttempt(
        account=account, invoice=invoice, provider=provider, payment_method=method, amount=amount,
        currency=account.currency, source=source, expires_at=dates.utcnow() + expires)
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


def start(attempt, return_url=None):
    """Ask the provider to take the money. Without a `return_url` the customer is not there."""
    provider = providers.connect(attempt.provider)
    values = dict(reference=attempt.uuid, amount=attempt.amount, currency=attempt.currency,
                  description=attempt.invoice.number, return_url=return_url)
    try:
        values["customer_ref"] = methods.customer(attempt.account, attempt.provider).provider_ref
        if attempt.payment_method_id:
            state = provider.call(
                "charge_saved_method", method_ref=attempt.payment_method.provider_ref, **values)
        else:
            # Billing cannot follow a bank transfer yet, so no page offers one.
            offers = [name for name in provider.offers(attempt.amount, attempt.currency)
                      if name != "bank_transfer"]
            state = provider.call("start_payment", expires_at=attempt.expires_at, methods=offers,
                                  guest=attempt.source == GUEST, **values)
    except (ProviderRefused, ProviderUnavailable) as err:
        if _no_answer(attempt, getattr(err, "failure_code", None)):
            raise
        return sync(attempt)        # a webhook or another request settled it first
    return _apply(attempt, state) or sync(attempt)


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


def _read(attempt):
    provider = providers.connect(attempt.provider)
    if attempt.provider_ref:
        return provider.call("get_payment", attempt.provider_ref)
    customer = methods.find_customer(attempt.account_id, attempt.provider_id)
    if customer is None:
        return None             # nothing was asked for: a payment needs the customer first
    return provider.call("find_payment", attempt.uuid, customer.provider_ref, attempt.created)


def sync(attempt):
    """Read the payment at the provider and apply the answer. Safe to repeat.

    An answer read before the attempt last changed may be old, so it is read
    again. `_problem` on the result says why an answer was not used."""
    for _ in range(TRIES):
        attempt = PaymentAttempt.objects.select_related("provider").get(pk=attempt.pk)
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
    row = sync(attempt)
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


def due(now=None):
    """Attempts to read again, for when a webhook never came."""
    now = now or dates.utcnow()
    unread = Q(checked_at=None) | Q(checked_at__lte=now - RETRY)
    return PaymentAttempt.objects.filter(
        Q(status__in=("created", "unknown"), created__lte=now - RETRY) & unread
        | Q(status="action_required", expires_at__lte=now) & unread
        | Q(status__in=("submitted", "held"))
        & (Q(checked_at=None) | Q(checked_at__lte=now - WAIT))
    ).order_by(F("checked_at").asc(nulls_first=True), "pk")


def sweep(rows, limit=MAX_DUE):
    """Read each one again, at most `limit` for each provider. One that does not
    answer is left for the next run."""
    for provider in rows.order_by().values_list("provider", flat=True).distinct():
        for attempt in rows.filter(provider=provider)[:limit]:
            # First, so an attempt that cannot be read goes to the back of the line.
            PaymentAttempt.objects.filter(pk=attempt.pk).update(checked_at=dates.utcnow())
            try:
                if attempt.expires_at <= dates.utcnow() \
                        and attempt.status not in ("submitted", "held"):
                    close_open(attempt)
                else:
                    sync(attempt)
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
        row = PaymentAttempt.objects.select_related("provider", "invoice", "account__issuer").get(
            pk=attempt.pk)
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
    customer = methods.find_customer(row.account_id, row.provider_id)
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
        if row.source == AUTOPAY and not row.failure_code:      # nobody is there to do it
            row.failure_code = "action_required"
            ledger.finish(account, "payment.action_required", "", None, None,
                          invoice=row.invoice, attempt=row.uuid, amount=row.amount)
    elif row.status == "succeeded":
        row._problem = "went_back"
    else:
        row._problem = "still_open"     # closed here, so it must not stay payable there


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
    if payment.state == "returned":
        if state.returned_amount < row.amount:
            row._problem = "return_reversed"
    elif state.returned_amount == row.amount:
        payments.take_back(account, payment)
        ledger.finish(account, "payment.returned", "", None, None, payment=payment,
                      reason="Returned by the bank", attempt=row.uuid, amount=payment.amount)
    elif state.returned_amount or state.refunded_amount:
        row._problem = "part_returned" if state.returned_amount else "refunded"


def _record(account, row, state):
    """The provider confirmed the money. Late money on an invoice that no longer
    needs it becomes the account's credit."""
    invoice = Invoice.objects.get(pk=row.invoice_id)
    cleared_at = state.cleared_at or dates.utcnow()
    payment = Payment(
        account=account, attempt=row, amount=row.amount, currency=row.currency,
        method_kind=state.method_kind, provider_ref=state.payment_ref,
        received_on=dates.get_local_time(row.account.issuer.timezone, cleared_at).date())
    inputs.clean(payment)
    payment.save()
    row.status, row.failure_code = "succeeded", ""
    row.save(update_fields=["status"])      # so the invoice counts nothing as on its way
    used = min(row.amount, invoice.balance_amount + invoice.written_off_amount)
    if used:
        ledger.move(payment, invoice, used, "payment")
    ledger.recount_invoice(invoice)
    ledger.recount_payment(payment)
    ledger.recount_account(account)
    ledger.finish(account, "payment.cleared", "", None, None, invoice=invoice, payment=payment,
                  attempt=row.uuid, amount=payment.amount)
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


def _incident(category, row, details):
    """After the commit, so a failing rule cannot undo a payment. It names no
    group: a customer's own group can read incidents filed against it."""
    transaction.on_commit(lambda: report_event_suppressed(
        details, key=row.pk, category=category, level=6, group=None, attempt=row.pk,
        invoice=row.invoice_id))
