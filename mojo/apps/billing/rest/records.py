import mojo.decorators as md
from mojo.apps.billing.errors import billing_errors
from mojo.apps.billing.models import (
    ApprovalRequest, BillingAccount, BillingEvent, BillingProvider, CreditNote, Discount, Invoice,
    IssuerProfile, Payment, PaymentAttempt, PendingItem, Plan, ProviderEvent, ShippingOption,
    Subscription, SubscriptionChange)
from mojo.apps.billing.models.invoice import IMPORTED, PRICED
from mojo.apps.billing.services import inputs, invoices, plan_changes, plans, shipping, subscriptions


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


@md.URL('discount')
@md.URL('discount/<int:pk>')
@md.uses_model_security(Discount)
@billing_errors
def on_discount(request, pk=None):
    return Discount.on_rest_request(request, pk)


@md.URL('pending_item')
@md.URL('pending_item/<int:pk>')
@md.uses_model_security(PendingItem)
@billing_errors
def on_pending_item(request, pk=None):
    return PendingItem.on_rest_request(request, pk)


@md.URL('plan')
@md.URL('plan/<int:pk>')
@md.uses_model_security(Plan)
@billing_errors
def on_plan(request, pk=None):
    return Plan.on_rest_request(request, pk)


@md.URL('subscription')
@md.URL('subscription/<int:pk>')
@md.uses_model_security(Subscription)
@billing_errors
def on_subscription(request, pk=None):
    return Subscription.on_rest_request(request, pk)


@md.URL('shipping_option')
@md.URL('shipping_option/<int:pk>')
@md.uses_model_security(ShippingOption)
@billing_errors
def on_shipping_option(request, pk=None):
    return ShippingOption.on_rest_request(request, pk)


@md.URL('credit_note')
@md.URL('credit_note/<int:pk>')
@md.uses_model_security(CreditNote)
@billing_errors
def on_credit_note(request, pk=None):
    return CreditNote.on_rest_request(request, pk)


@md.URL('approval')
@md.URL('approval/<int:pk>')
@md.uses_model_security(ApprovalRequest)
@billing_errors
def on_approval(request, pk=None):
    return ApprovalRequest.on_rest_request(request, pk)


@md.URL('provider')
@md.URL('provider/<int:pk>')
@md.uses_model_security(BillingProvider)
@billing_errors
def on_provider(request, pk=None):
    return BillingProvider.on_rest_request(request, pk)


@md.URL('attempt')
@md.URL('attempt/<int:pk>')
@md.uses_model_security(PaymentAttempt)
@billing_errors
def on_attempt(request, pk=None):
    return PaymentAttempt.on_rest_request(request, pk)


@md.URL('provider_event')
@md.URL('provider_event/<int:pk>')
@md.uses_model_security(ProviderEvent)
@billing_errors
def on_provider_event(request, pk=None):
    return ProviderEvent.on_rest_request(request, pk)


@md.GET('subscription_groups')
@md.requires_auth()
@billing_errors
def on_subscription_groups(request):
    """The subscriptions of one account, as a row for each plan and price."""
    return {"status": True, "data": subscriptions.groups(
        inputs.account(request, Subscription, "VIEW_PERMS"))}


@md.URL('subscription_change')
@md.URL('subscription_change/<int:pk>')
@md.uses_model_security(SubscriptionChange)
@billing_errors
def on_subscription_change(request, pk=None):
    return SubscriptionChange.on_rest_request(request, pk)


@md.POST('subscription_change/preview')
@md.requires_auth()
@billing_errors
def on_subscription_change_preview(request):
    """What a change of subscriptions would do and cost. It needs what making one needs."""
    account = inputs.account(request, SubscriptionChange)
    values = inputs.only(request.DATA, "account", "changes", "when")
    values.pop("account")
    return {"status": True, "data": plan_changes.preview(account, **values)}


@md.POST('preview')
@md.requires_auth()
@billing_errors
def on_preview(request):
    """The price of an invoice that is not saved. It needs what creating one needs."""
    account = inputs.account(request, Invoice)
    values = inputs.only(request.DATA, "account", *PRICED)
    values.pop("account")
    return {"status": True, "data": invoices.preview(account, **values)}


@md.POST('invoice/import')
@md.requires_auth()
@billing_errors
def on_invoice_import(request):
    """Add an invoice that was sent from another system. It needs what creating one needs."""
    account = inputs.account(request, Invoice)
    values = inputs.only(request.DATA, "account", "idempotency_key", *IMPORTED)
    key = inputs.request_key(values.pop("idempotency_key", None))
    values.pop("account")
    row = invoices.import_issued(account, key=key, request=request, **values)
    return {"status": True, "data": row.to_dict("default")}


@md.GET('options')
@md.requires_auth()
@billing_errors
def on_options(request):
    """The plans and shipping options an account can have. Staff of one business cannot
    list those of the issuer, so it needs what creating an invoice needs."""
    account = inputs.account(request, Invoice)
    return {"status": True, "data": {
        "plans": plans.options(account),
        "shipping_options": [
            {name: getattr(row, name) for name in ("slug", "name", "rule", "amount", "unit_amount")}
            for row in shipping.available(account)]}}
