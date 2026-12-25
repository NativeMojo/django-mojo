"""A second person for money calls above the issuer's `second_approval_amount`.

This is a rule for REST callers. A project's own Python calls are trusted and
call the services directly.
"""
import datetime

from django.db import transaction

from mojo.helpers import dates
from mojo.helpers.request import is_key_backed_session
from mojo.models.rest import _resolve_stamp_actor
from mojo.apps.billing.errors import ApprovalNeeded, BillingError, PaymentInProgress, TaxNeeded
from mojo.apps.billing.models import ApprovalRequest, BillingEvent
from mojo.apps.billing.services import (
    credit_refunds, credits, discounts, inputs, invoices, ledger, payments, pending,
    plan_changes, refunds, replacements)

EXPIRES_DAYS = 7
WINDOW = datetime.timedelta(hours=24)
LIMIT = "second_approval_amount"
# kind: the call, what it is called on, and the amount it moves
CALLS = {
    "manual_payment": (payments.record_payment, "account", lambda r: r.amount),
    "goodwill": (payments.record_payment, "account", lambda r: r.amount),
    "payment_return": (payments.return_payment, "payment", lambda r: r.amount),
    "refund": (refunds.create, "payment", lambda r: r.amount),
    "credit_note": (credits.credit, "invoice", lambda r: r.total_amount),
    "credit_refund": (credit_refunds.start, "invoice", lambda r: r.credit_amount),
    # A percent discount has no amount yet, so it always needs a second person.
    "discount": (discounts.add_discount, "account", lambda r: r.fixed_amount),
    "pending_item": (pending.add_pending, "account", pending.amount),
    "invoice_issue": (invoices.issue, "invoice", replacements.approval_amount),
    "subscription_change": (plan_changes.start, "account", lambda r: r.credit_amount),
}


# Events of calls that let a customer pay less. They count together, whichever way it is done.
# An issued invoice counts with its `lower_amount` only.
LOWERS = ("credit_note.issued", "credit_refund.asked", "subscription.change_scheduled",
          "credit.granted", "discount.created", "invoice.issued")
# So do those that send money back: a refund, and a credit with its refund.
SENDS_BACK = ("refund.started", "credit_refund.asked")


class _Undo(Exception):
    pass


def _note(event, **found):
    """Add to the event a call just wrote, in the same transaction."""
    event.data.update(found)
    event.save(update_fields=["data", "modified"])


def _lowers(kind, amount, lower_amount):
    """How much less a customer pays after such an event."""
    if kind == "invoice.issued":
        return lower_amount or 0
    return amount if kind in LOWERS else 0


def _with_recent(event, amount, lower_amount):
    """This amount with what went through without a second person in the last 24 hours, of the
    same kind or of one that counts together with it."""
    own = (event.kind, amount, lower_amount)
    rows = [own, *BillingEvent.objects.filter(
        account=event.account_id, created__gte=dates.utcnow() - WINDOW,
        data__has_key="limit_amount").values_list(
        "kind", "data__limit_amount", "data__lower_amount")]
    sums = [sum(row[1] for row in rows if row[0] == event.kind)]
    if event.kind in SENDS_BACK:
        sums.append(sum(row[1] for row in rows if row[0] in SENDS_BACK))
    if _lowers(*own):
        sums.append(sum(_lowers(*row) for row in rows))
    return max(sums)


def _refund_of(result):
    """What a credit with its refund sends back. Other calls have one amount only."""
    return getattr(result, "refund_amount", None)


def _person(request):
    """The person behind a request: signed in, or whom a key acts as. A group key that
    only names a person, or nobody, has none, and neither has a group token."""
    key = getattr(request, "api_key", None)
    if is_key_backed_session(request) and not (key is not None and key.override_user):
        return None
    return _resolve_stamp_actor(request)


def _save_request(request, issuer, kind, values, reason="", **fields):
    if _person(request) is None:    # or nobody could tell whether someone else approves it
        raise BillingError("person_needed", "This needs a second person, so a person must ask for "
                           "it. Sign in, or use an API key that acts as a person")
    row = ApprovalRequest(
        issuer=issuer, kind=kind, values=values, reason=reason,
        requested_by=_resolve_stamp_actor(request), requested_actor=ledger.actor_of(request),
        expires_at=dates.utcnow() + datetime.timedelta(days=EXPIRES_DAYS), **fields)
    inputs.clean(row)
    row.save()
    _record(row, request, "requested", row.reason)
    return row


def _record(row, request, verb, reason=""):
    ledger.record(request, issuer_id=row.issuer_id, account_id=row.account_id,
                  invoice_id=row.invoice_id, payment_id=row.payment_id, kind=f"approval.{verb}",
                  reason=reason, data={"approval": row.pk, "kind": row.kind, "amount": row.amount})


def run_or_ask(request, kind, target, key, expected_revision=None, **values):
    """Run the call, or save it for a second person and raise `ApprovalNeeded`.

    The account is locked before anything else, so a repeat with the same
    request ID finds either the finished call or the waiting request.
    """
    call, link, amount_of = CALLS[kind]
    key = inputs.request_key(key)
    revision = {} if expected_revision is None else {"expected_revision": expected_revision}

    def run():
        return call(target, key=key, request=request, **revision, **values)
    with transaction.atomic():
        account = ledger.lock_account(target.pk if link == "account" else target.account_id)
        if BillingEvent.objects.filter(account=account, request_key=key).exists():
            return run()        # answered from the first result
        fingerprint = ledger.fingerprint_of(kind, [target.pk, values])
        waiting = ApprovalRequest.objects.filter(account=account, request_key=key).first()
        if waiting is not None and waiting.fingerprint != fingerprint:
            raise BillingError("idempotency_conflict", "This request ID was used for something else")
        limit = account.issuer.second_approval_amount
        if waiting is None and limit is None:
            return run()
        if waiting is None:
            try:
                # A trial run checks everything and gives the amount.
                with transaction.atomic():
                    result = run()
                    amount, refund_amount = amount_of(result), _refund_of(result)
                    if amount == 0:
                        return result
                    event = BillingEvent.objects.get(account=account, request_key=key)
                    lower = {"lower_amount": replacements.lower_amount(result)} \
                        if kind == "invoice_issue" else {}
                    if amount is not None and _with_recent(
                            event, amount, lower.get("lower_amount")) < limit:
                        _note(event, limit_amount=amount, **lower)
                        return result
                    raise _Undo
            except _Undo:
                pass
            if kind == "invoice_issue":     # what is approved is this draft, as it is now
                values = {**values, **revision}
            values.pop("version", None)     # it says what was right today
            if kind == "subscription_change":       # what is planned after this stays
                values["replaces"] = result.replaces
            waiting = _save_request(
                request, account.issuer, kind, values, values.get("reason") or "", account=account,
                amount=amount, currency=account.currency, request_key=key, fingerprint=fingerprint,
                refund_amount=refund_amount,
                **({} if link == "account" else {link: target}))
    raise ApprovalNeeded(waiting)


def _involved(row):
    """The people who may not approve: whoever asked, and for a draft whoever worked
    on it. Deciding an earlier request for it is not work on it."""
    people = {row.requested_by_id}
    if row.kind == "invoice_issue":
        people.update(BillingEvent.objects.filter(invoice=row.invoice).exclude(
            kind__startswith="approval.").values_list("user", flat=True))
    return people


def _decide(row, state, request, reason="", **found):
    for name, value in found.items():
        setattr(row, name, value)
    row.state, row.decision_reason, row.decided_at = state, reason, dates.utcnow()
    row.decided_by, row.decided_actor = _resolve_stamp_actor(request), ledger.actor_of(request)
    inputs.clean(row)
    ledger.save(row)
    _record(row, request, state, reason)
    return row


def _run_saved(row, request):
    call, link, amount_of = CALLS[row.kind]
    result = call(getattr(row, link), key=row.request_key, request=request, **row.values)
    amount, refund_amount = amount_of(result), _refund_of(result)
    if row.kind == "subscription_change":       # each day there is less left to give back
        amount = max(amount, row.amount)
    if (amount, refund_amount) != (row.amount, row.refund_amount):
        raise BillingError("record_changed", "The amount changed since this was asked for")
    _note(BillingEvent.objects.get(account=row.account, request_key=row.request_key),
          approval=row.pk)
    return result.pk


@transaction.atomic
def approve(approval, request, expected_revision=None):
    """Do what was asked for. If it is refused now, the request fails and nothing moves."""
    row = approval.lock_stored()
    if row.state == "approved":
        return row
    if row.shown_status() != "waiting":
        raise BillingError("wrong_state", f"This request is {row.shown_status()}")
    ledger.check(row, expected_revision)
    if row.requested_actor.get("user_id") is None:      # saved before a person had to ask
        raise BillingError("person_needed", "An API key asked for this, not a person. Reject it, "
                           "and let a person ask again")
    user = _person(request)
    if user is None or user.pk in _involved(row):
        raise BillingError("own_request", "A person who was not part of this must approve it")
    try:
        with transaction.atomic():
            result = _raise_limit(row, request) if row.kind == "limit_change" \
                else _run_saved(row, request)
    except (PaymentInProgress, TaxNeeded):
        raise                   # nothing is decided until that is settled
    except BillingError as err:
        return _decide(row, "failed", request, error=err.reason)
    return _decide(row, "approved", request, result_id=result)


@transaction.atomic
def reject(approval, request, reason=None, expected_revision=None):
    """Refuse it. Whoever asked may also use this to take the request back."""
    row = approval.lock_stored()
    if row.state == "rejected":
        return row
    if row.shown_status() != "waiting":
        raise BillingError("wrong_state", f"This request is {row.shown_status()}")
    ledger.check(row, expected_revision)
    return _decide(row, "rejected", request, inputs.text(reason, "reason"))


def ask_to_raise_limit(issuer):
    """Called before an issuer is edited over REST. Lowering the limit is an ordinary edit.
    Raising or removing it waits for a second person, or one person could lift
    the limit, act, and put it back."""
    inputs.clean(issuer)
    new, request = getattr(issuer, LIMIT), issuer.active_request
    with transaction.atomic():
        stored = issuer.lock_stored()
        old = getattr(stored, LIMIT)
        if old is None or (new is not None and new <= old):
            return
        if issuer.changed_from(stored) != [LIMIT]:
            raise BillingError("invalid_field", "Raise the approval limit in an edit of its own")
        ledger.check(stored, inputs.revision(issuer._expected_revision))
        values, actor = {LIMIT: new, "was": old}, ledger.actor_of(request)
        waiting = ApprovalRequest.objects.filter(
            issuer=stored, kind="limit_change", state="waiting", expires_at__gt=dates.utcnow(),
            values=values, requested_actor=actor).first()
        waiting = waiting or _save_request(request, stored, "limit_change", values)
    raise ApprovalNeeded(waiting)


def _raise_limit(row, request):
    issuer = row.issuer
    if getattr(issuer, LIMIT) != row.values["was"]:
        raise BillingError("record_changed", "The limit changed since this was asked for")
    setattr(issuer, LIMIT, row.values[LIMIT])
    ledger.save(issuer)
    ledger.record(request, issuer=issuer, kind="issuer.updated",
                  data={"fields": [LIMIT], "approval": row.pk})
    return issuer.pk
