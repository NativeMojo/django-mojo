"""The parts every money call shares.

Each call runs in one transaction: `begin` locks the account and answers a
repeat, `check` tests revision and state, the work moves money, the recounts
rebuild every balance from the rows, and `finish` writes the audit event.

The account row is the lock for all money. The number sequence is locked after
it. An edit of an issuer, a plan or a shipping option, which has no account, locks
that row alone. Apart from a write-off, no balance is added to or subtracted from.
"""
import json

from django.db.models import Sum

from mojo.apps import jobs
from mojo.apps.account.services import group_hierarchy
from mojo.helpers import dates
from mojo.helpers.crypto.hash import hash_to_hex
from mojo.helpers.request import safe_actor_context
from mojo.models.rest import _resolve_stamp_actor
from mojo.apps.billing.errors import BillingError, PaymentInProgress
from mojo.apps.billing.models import (
    AccountingConnection, BillingAccount, BillingEvent, BillingProvider, Invoice, IssuerProfile,
    NumberSequence, Payment, PaymentAllocation, PaymentAttempt, Plan, ShippingOption, Subscription,
    TaxExemption)
from mojo.apps.billing.models.payment_attempt import OPEN
from mojo.apps.billing.services import events, inputs, live, pricing


def lock_account(account_id):
    return group_hierarchy.lock_rows(BillingAccount.objects.filter(pk=account_id)).get()


def fingerprint_of(kind, values):
    return hash_to_hex(json.dumps([kind, values], sort_keys=True, default=str))


def begin(account_id, kind, key, values):
    """Lock the account. Returns it, an earlier event with this key, and the fingerprint.
    Without an earlier one, live money must be set up."""
    account = lock_account(account_id)
    fingerprint = fingerprint_of(kind, values)
    event = None
    if key is not None:
        event = BillingEvent.objects.filter(
            account=account, request_key=inputs.request_key(key)).first()
    if event is not None and event.fingerprint != fingerprint:
        raise BillingError("idempotency_conflict", "This request ID was used for something else")
    if event is None and account.mode == "live" and kind not in live.STOPS:
        live.require()
    return account, event, fingerprint


def check(row, expected_revision, *states):
    if expected_revision is not None and row.revision != expected_revision:
        raise BillingError("record_changed", "This record changed. Reload and try again.")
    if states and row.state not in states:
        raise BillingError("wrong_state", f"This record is {row.state}")


def check_no_attempt(invoice):
    """A payment that is open at the provider could still take this money."""
    attempt = PaymentAttempt.objects.filter(invoice=invoice, status__in=OPEN).first()
    if attempt is not None:
        raise PaymentInProgress(attempt)


def check_no_offer(invoice):
    """The bill of a change that waits for payment takes one card payment and no other money."""
    if invoice.pay_by:
        raise BillingError("wrong_state", "This invoice can only be paid by card, all at once")


def actor_of(request):
    if request is None:
        return {"credential_kind": "system"}
    actor = safe_actor_context(request)
    # For a plain group key, request.user stands in for the key and has its id.
    if actor["credential_kind"] == "api_key" and not request.api_key.override_user:
        actor.pop("user_id")
    return actor


def record(request, user=None, **values):
    """Write one audit event. When the project listens for its kind, a job that
    starts only if this is committed sends it. `user` is who began it, when the request
    itself says nothing of that."""
    event = BillingEvent(user=user or _resolve_stamp_actor(request), actor=actor_of(request), **values)
    inputs.clean(event)
    if not events.has_handler(event.kind):
        event.sent_at = dates.utcnow()
    event.save()
    if event.sent_at is None:
        jobs.publish("mojo.apps.billing.asyncjobs.send_event", {"event": event.pk}, max_retries=0,
                     idempotency_key=f"billing-event-{event.pk}")


def finish(account, kind, fingerprint, key, request, reason="", invoice=None, payment=None, **data):
    record(request, issuer_id=account.issuer_id, account=account, invoice=invoice, payment=payment,
           kind=kind, reason=reason, data=data, fingerprint=fingerprint,
           request_key=None if key is None else inputs.request_key(key))


def log_edit(row, verb, changed=()):
    """Record a plain create or edit, with field names only."""
    name = {IssuerProfile: "issuer", BillingAccount: "account", Invoice: "invoice",
            ShippingOption: "shipping_option", BillingProvider: "provider", Plan: "plan",
            Subscription: "subscription", AccountingConnection: "accounting",
            TaxExemption: "exemption"}[type(row)]
    data = {"fields": list(changed)}
    if name == "issuer":
        links = {"issuer": row}
    elif name in ("shipping_option", "provider", "plan", "accounting"):
        links, data[name] = {"issuer_id": row.issuer_id}, row.pk
    elif name in ("subscription", "exemption"):
        links, data[name] = {"issuer_id": row.account.issuer_id, "account_id": row.account_id}, row.pk
    else:
        links = {"issuer_id": row.issuer_id, name: row}
    if name == "invoice":
        links["account_id"] = row.account_id
    record(row.active_request, kind=f"{name}.{verb}", data=data, **links)


def _sequence(issuer, mode, kind):
    row, _ = NumberSequence.objects.get_or_create(issuer=issuer, mode=mode, kind=kind)
    return group_hierarchy.lock_rows(NumberSequence.objects.filter(pk=row.pk)).get()


def _is_used(issuer, mode, number):
    return Invoice.objects.filter(issuer=issuer, mode=mode, number=number).exists()


def next_number(issuer, mode, kind):
    """Take it last. A rollback gives the number back, so there are no gaps. One that an
    imported invoice has already is passed over."""
    row = _sequence(issuer, mode, kind)
    prefix = issuer.invoice_prefix if kind == "invoice" else issuer.credit_prefix
    number = None
    while number is None or (kind == "invoice" and _is_used(issuer, mode, number)):
        number = f"{'TEST-' if mode == 'test' else ''}{prefix}{row.next_number:05d}"
        row.next_number += 1
    row.save()
    return number


def claim_number(issuer, mode, number):
    """Refuse a number from somewhere else that an invoice has already. Nobody can take it
    until this is committed. Our own numbers go on where they were."""
    _sequence(issuer, mode, "invoice")
    if _is_used(issuer, mode, number):
        raise BillingError("already_exists", f"There is an invoice {number} already")


def move(payment, invoice, amount, kind, dispute=None):
    """The only place an allocation is written. A negative amount takes money back."""
    PaymentAllocation.objects.create(
        payment=payment, invoice=invoice, amount=amount, kind=kind, dispute=dispute)


def net(row):
    return row.allocations.aggregate(net=Sum("amount"))["net"] or 0


def net_rows(row):
    """What is still allocated on a payment or invoice, per payment, invoice and kind."""
    return list(row.allocations.values("payment", "invoice", "kind")
                .annotate(net=Sum("amount")).filter(net__gt=0).order_by("payment", "invoice", "kind"))


def release(invoice, amount):
    """Take money off an invoice. What a payment is short of goes first, because that money
    was sent back already. Then goodwill, then the newest payment, and it is the account's
    credit again. Each row keeps its kind, or a payment that is returned later would take
    back more than it put in."""
    rows = net_rows(invoice)
    payments = {row.pk: row for row in Payment.objects.filter(pk__in=[r["payment"] for r in rows])}

    def newest(row):
        payment = payments[row["payment"]]
        return payment.method_kind == "goodwill", payment.received_on, payment.pk
    rows.sort(key=newest, reverse=True)
    changed = {}
    for is_short in (True, False):
        for row in rows:
            payment = payments[row["payment"]]
            take = min(amount, row["net"], payment.shortfall_amount if is_short else amount)
            if take:
                changed[payment.pk] = payment
                move(payment, invoice, -take, row["kind"])
                amount -= take
                row["net"] -= take
                if is_short:
                    payment.shortfall_amount -= take
    for payment in changed.values():
        recount_payment(payment)


def save(row):
    row.revision += 1
    row.save()


def recount_payment(payment):
    """What was sent back and taken back comes from the rows. Only a payment that staff
    recorded has none, so what payments.take_back set stays."""
    if payment.attempt_id:
        payment.refunded_amount = payment.refunds.exclude(status="failed").aggregate(
            total=Sum("amount"))["total"] or 0
        payment.returned_amount = payment.disputes.aggregate(
            total=Sum("taken_amount"))["total"] or 0
    gone = payment.refunded_amount + payment.returned_amount
    payment.state = "returned" if payment.returned_amount and gone >= payment.amount else "cleared"
    left = payment.amount - gone - net(payment)
    payment.unused_amount, payment.shortfall_amount = max(left, 0), max(-left, 0)
    save(payment)


def recount_invoice(invoice):
    was = Invoice.objects.get(pk=invoice.pk)
    # Money or a credit note that arrives after a write-off shrinks the write-off.
    owed = 0
    if invoice.state == "issued":
        invoice.credited_amount = invoice.credit_notes.aggregate(
            total=Sum("total_amount"))["total"] or 0
        owed = invoice.total_amount - invoice.credited_amount - net(invoice)
    invoice.written_off_amount = min(invoice.written_off_amount, owed)
    invoice.balance_amount = owed - invoice.written_off_amount
    invoice.pending_amount = PaymentAttempt.objects.filter(
        invoice=invoice, status="submitted").aggregate(pending=Sum("amount"))["pending"] or 0
    save(invoice)
    if invoice.state == "issued":
        _note_paid(was, invoice)


def _note_paid(was, invoice):
    """An event of its own when an invoice becomes paid, or stops being paid.
    A sign-up or a change of plan that waited for it starts."""
    if invoice.shown_status() == "paid":
        kind = None if was.shown_status() == "paid" else "invoice.paid"
    else:
        reopened = was.state == "issued" and not was.balance_amount and invoice.balance_amount
        kind = "invoice.reopened" if reopened else None
    if kind:
        record(None, issuer_id=invoice.issuer_id, account_id=invoice.account_id, invoice=invoice,
               kind=kind, data={"total_amount": invoice.total_amount,
                                "balance_amount": invoice.balance_amount})
    if kind == "invoice.paid":
        for row in Subscription.objects.filter(
                pk__in=invoice.lines.values("subscription"), state="pending"):
            start_subscription(row)
        if invoice.pay_by:
            from mojo.apps.billing.services import changes
            changes.start_paid(invoice)


def recount_account(account):
    account.credit_amount = Payment.objects.filter(account=account).aggregate(
        credit=Sum("unused_amount"))["credit"] or 0
    save(account)


def recount_subscription(row, today=None):
    """Work out the next day it is billed. Nothing else writes `bills_on`.

    A calendar plan is billed on a 1st. One typed in late waits for the first one from
    `today` on, and a later call never moves that day sooner. The plan of the first day that
    is not billed decides, so a change of plan leaves the days before it on their own bill."""
    day = row.unbilled_from()
    if row.is_unpaid_signup() or (row.ends_on and day >= row.ends_on):
        day = None
    elif row.terms_on(day).plan.calendar_month:
        day = max(day, today or day, row.bills_on or day)
        if day.day > 1:
            day = pricing.anchors(day.replace(day=1), 1, day)[1]
    row.bills_on = day
    save(row)


def start_subscription(row, request=None):
    if row.is_unpaid_signup():      # paid late, the days until now are not billed
        row.period_end = max(row.period_end, row.account.issuer.local_day())
    row.state = "active"
    recount_subscription(row)
    record(request, issuer_id=row.account.issuer_id, account_id=row.account_id,
           kind="subscription.started", data=row.end_data())
