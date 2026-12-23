import mojo.decorators as md
from mojo.apps.billing.errors import billing_errors
from mojo.apps.billing.models import CreditRefund, Dispute, Invoice, Payout, PayoutItem, Refund
from mojo.apps.billing.services import attempts, credit_refunds, inputs, keys


@md.GET('transfer/<int:pk>')
@md.requires_auth()
@billing_errors
def on_transfer(request, pk):
    """Where the customer sends the bank transfer that invoice `pk` waits for."""
    invoice = Invoice.get_instance_or_404(pk)
    Invoice.rest_check_permission_or_raise(request, "VIEW_PERMS", invoice)
    keys.require_private_bodies()
    return {"status": True, "data": attempts.transfer_details(invoice)}


@md.URL('refund')
@md.URL('refund/<int:pk>')
@md.uses_model_security(Refund)
@billing_errors
def on_refund(request, pk=None):
    return Refund.on_rest_request(request, pk)


@md.URL('credit_refund')
@md.URL('credit_refund/<int:pk>')
@md.uses_model_security(CreditRefund)
@billing_errors
def on_credit_refund(request, pk=None):
    return CreditRefund.on_rest_request(request, pk)


@md.POST('credit_refund/preview')
@md.requires_auth()
@billing_errors
def on_credit_refund_preview(request):
    """What the invoice's `credit_refund` action would do. It needs what that needs."""
    values = inputs.only(request.DATA, "invoice", "lines")
    invoice = Invoice.get_instance_or_404(inputs.pk(values.get("invoice"), "invoice"))
    for perms in ("SAVE_PERMS", "REFUND_PERMS"):
        Invoice.rest_check_permission_or_raise(request, perms, invoice)
    return {"status": True, "data": credit_refunds.preview(invoice, values.get("lines"))}


@md.URL('dispute')
@md.URL('dispute/<int:pk>')
@md.uses_model_security(Dispute)
@billing_errors
def on_dispute(request, pk=None):
    return Dispute.on_rest_request(request, pk)


@md.URL('payout')
@md.URL('payout/<int:pk>')
@md.uses_model_security(Payout)
@billing_errors
def on_payout(request, pk=None):
    return Payout.on_rest_request(request, pk)


@md.URL('payout_item')
@md.URL('payout_item/<int:pk>')
@md.uses_model_security(PayoutItem)
@billing_errors
def on_payout_item(request, pk=None):
    return PayoutItem.on_rest_request(request, pk)
