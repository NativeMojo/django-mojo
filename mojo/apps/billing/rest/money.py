import mojo.decorators as md
from mojo.apps.billing.errors import billing_errors
from mojo.apps.billing.models import Dispute, Payout, PayoutItem, Refund


@md.URL('refund')
@md.URL('refund/<int:pk>')
@md.uses_model_security(Refund)
@billing_errors
def on_refund(request, pk=None):
    return Refund.on_rest_request(request, pk)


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
