"""Billing events for a project's own code.

    from mojo.apps import billing
    billing.on("invoice.paid", start_the_job)       # in AppConfig.ready

A handler gets the `BillingEvent`. It runs in a job after the change is
committed, at least once and in no promised order, so it must be safe to repeat.
This module is loaded with the app itself, so it imports no models.
"""
KINDS = frozenset((
    "issuer.created", "issuer.updated", "account.created", "account.updated",
    "shipping_option.created", "shipping_option.updated",
    "provider.created", "provider.updated", "provider.keys_set",
    "invoice.created", "invoice.updated", "invoice.line_added", "invoice.line_removed",
    "invoice.discount_added", "invoice.discount_removed", "invoice.shipping_set",
    "invoice.issued", "invoice.imported", "invoice.import_undone", "invoice.credit_used", "invoice.paid", "invoice.reopened",
    "invoice.voided", "invoice.replaced", "invoice.written_off", "invoice.send_requested",
    "credit_note.issued",
    "payment.started", "payment.pending", "payment.failed", "payment.cleared",
    "payment.returned", "payment.return_reversed", "credit.granted", "credit.taken_back",
    "credit_refund.asked", "credit_refund.credited", "credit_refund.canceled",
    "credit_refund.closed", "refund.started", "refund.succeeded", "refund.failed", "dispute.opened", "dispute.closed",
    "payout.paid",
    "method.saved", "method.removed", "method.default_changed",
    "discount.created", "discount.ended", "pending_item.created", "pending_item.removed",
    "approval.requested", "approval.approved", "approval.rejected", "approval.failed",
    "plan.created", "plan.updated", "plan.price_added",
    "subscription.created", "subscription.updated", "subscription.started",
    "subscription.ended", "subscription.end_set", "subscription.end_cleared",
    "subscription.changed", "subscription.change_scheduled", "subscription.change_ended",
    "autopay.turned_on", "autopay.turned_off", "autopay.held", "autopay.approved",
    "autopay.failed", "payment.action_required",
    "link.created", "link.revoked",
    "accounting.created", "accounting.updated", "accounting.connected", "accounting.customer_set",
    "accounting.booked",
    "exemption.created", "exemption.updated", "account.tax_number_confirmed",
    "account.held", "account.hold_released", "account.reminder_due", "invoice.final_notice",
    "subscription.renewal_notice",
))
_handlers = {}


def _known(kind):
    if kind not in KINDS:
        raise ValueError(f"Unknown billing event: {kind}")
    return kind


def on(kind, handler):
    """Call `handler(event)` after every event of this kind."""
    _handlers.setdefault(_known(kind), []).append(handler)


def off(kind, handler):
    _handlers[_known(kind)].remove(handler)


def has_handler(kind, besides=None):
    return any(handler is not besides for handler in _handlers.get(_known(kind), ()))


def send(event):
    """Run every handler, then report the first failure. All of them run again."""
    failed = None
    for handler in list(_handlers.get(event.kind, ())):
        try:
            handler(event)
        except Exception as err:
            failed = failed or err
    if failed is not None:
        raise failed
