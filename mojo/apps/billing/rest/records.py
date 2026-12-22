import mojo.decorators as md
from mojo.apps.billing.errors import billing_errors
from mojo.apps.billing.models import BillingAccount, BillingEvent, Invoice, IssuerProfile, Payment


@md.URL('issuer')
@md.URL('issuer/<int:pk>')
@md.uses_model_security(IssuerProfile)
@billing_errors
def on_issuer(request, pk=None):
    return IssuerProfile.on_rest_request(request, pk)


@md.URL('account')
@md.URL('account/<int:pk>')
@md.uses_model_security(BillingAccount)
@billing_errors
def on_account(request, pk=None):
    return BillingAccount.on_rest_request(request, pk)


@md.URL('invoice')
@md.URL('invoice/<int:pk>')
@md.uses_model_security(Invoice)
@billing_errors
def on_invoice(request, pk=None):
    return Invoice.on_rest_request(request, pk)


@md.URL('payment')
@md.URL('payment/<int:pk>')
@md.uses_model_security(Payment)
@billing_errors
def on_payment(request, pk=None):
    return Payment.on_rest_request(request, pk)


@md.URL('event')
@md.URL('event/<int:pk>')
@md.uses_model_security(BillingEvent)
@billing_errors
def on_event(request, pk=None):
    return BillingEvent.on_rest_request(request, pk)
