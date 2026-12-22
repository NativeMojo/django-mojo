"""The parts every money call shares.

Each call runs in one transaction: `begin` locks the account and answers a
repeat, `check` tests revision and state, the work moves money, the recounts
rebuild every balance from the rows, and `finish` writes the audit event.

The account row is the only lock, apart from the number sequence, which is
always taken last. Apart from a write-off, no balance is added to or subtracted from.
"""
import json

from django.db.models import Sum

from mojo.apps.account.services import group_hierarchy
from mojo.helpers.crypto.hash import hash_to_hex
from mojo.helpers.request import safe_actor_context
from mojo.models.rest import _resolve_stamp_actor
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import (
    BillingAccount, BillingEvent, Invoice, IssuerProfile, NumberSequence, Payment,
    PaymentAllocation)
from mojo.apps.billing.services import inputs


def lock_account(account_id):
    return group_hierarchy.lock_rows(BillingAccount.objects.filter(pk=account_id)).get()


def begin(account_id, kind, key, values):
    """Lock the account. Returns it, an earlier event with this key, and the fingerprint."""
    account = lock_account(account_id)
    fingerprint = hash_to_hex(json.dumps([kind, values], sort_keys=True, default=str))
    event = None
    if key is not None:
        event = BillingEvent.objects.filter(
            account=account, request_key=inputs.request_key(key)).first()
    if event is not None and event.fingerprint != fingerprint:
        raise BillingError("idempotency_conflict", "This request ID was used for something else")
    return account, event, fingerprint


def check(row, expected_revision, *states):
    if expected_revision is not None and row.revision != expected_revision:
        raise BillingError("record_changed", "This record changed. Reload and try again.")
    if states and row.state not in states:
        raise BillingError("wrong_state", f"This record is {row.state}")


def _actor(request):
    if request is None:
        return {"credential_kind": "system"}
    actor = safe_actor_context(request)
    # For a plain group key, request.user stands in for the key and has its id.
    if actor["credential_kind"] == "api_key" and not request.api_key.override_user:
        actor.pop("user_id")
    return actor


def _event(request, **values):
    event = BillingEvent(user=_resolve_stamp_actor(request), actor=_actor(request), **values)
    inputs.clean(event)
    event.save()


def finish(account, kind, fingerprint, key, request, reason="", invoice=None, payment=None, **data):
    _event(request, issuer_id=account.issuer_id, account=account, invoice=invoice, payment=payment,
           kind=kind, reason=reason, data=data, fingerprint=fingerprint,
           request_key=None if key is None else inputs.request_key(key))


def log_edit(row, verb, changed=()):
    """Record a plain create or edit, with field names only."""
    record = {IssuerProfile: "issuer", BillingAccount: "account", Invoice: "invoice"}[type(row)]
    links = {"issuer": row} if record == "issuer" else {"issuer_id": row.issuer_id, record: row}
    if record == "invoice":
        links["account_id"] = row.account_id
    _event(row.active_request, kind=f"{record}.{verb}", data={"fields": list(changed)}, **links)


def next_number(issuer, mode, kind):
    """Take it last. A rollback gives the number back, so there are no gaps."""
    row, _ = NumberSequence.objects.get_or_create(issuer=issuer, mode=mode, kind=kind)
    row = group_hierarchy.lock_rows(NumberSequence.objects.filter(pk=row.pk)).get()
    number = row.next_number
    row.next_number += 1
    row.save()
    prefix = issuer.invoice_prefix if kind == "invoice" else issuer.credit_prefix
    return f"{'TEST-' if mode == 'test' else ''}{prefix}{number:05d}"


def move(payment, invoice, amount, kind):
    """The only place an allocation is written. A negative amount takes money back."""
    PaymentAllocation.objects.create(payment=payment, invoice=invoice, amount=amount, kind=kind)


def net(row):
    return row.allocations.aggregate(net=Sum("amount"))["net"] or 0


def net_rows(row):
    """What is still allocated on a payment or invoice, per payment, invoice and kind."""
    return list(row.allocations.values("payment", "invoice", "kind")
                .annotate(net=Sum("amount")).filter(net__gt=0).order_by("payment", "invoice", "kind"))


def _save(row):
    row.revision += 1
    row.save()


def recount_payment(payment):
    payment.unused_amount = payment.amount - net(payment) if payment.state == "cleared" else 0
    _save(payment)


def recount_invoice(invoice):
    # Money that arrives after a write-off shrinks the write-off.
    owed = invoice.total_amount - net(invoice) if invoice.state == "issued" else 0
    invoice.written_off_amount = min(invoice.written_off_amount, owed)
    invoice.balance_amount = owed - invoice.written_off_amount
    _save(invoice)


def recount_account(account):
    account.credit_amount = Payment.objects.filter(account=account).aggregate(
        credit=Sum("unused_amount"))["credit"] or 0
    _save(account)
