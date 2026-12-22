from django.db.models import BigIntegerField

import mojo.decorators as md
from mojo.apps.account.services import fresh_auth
from mojo.db.pinning import use_primary
from mojo.apps.billing.errors import billing_errors
from mojo.apps.billing.models import BillingAccount, Invoice, PaymentAttempt, PaymentMethod
from mojo.apps.billing.services import attempts, inputs, methods, providers
from mojo.apps.billing.services.customer import PAY, VIEW, accounts, find, invoices

# Every customer action may carry these two, also where they change nothing.
COMMON = ("idempotency_key", "expected_revision")


def _page(request, rows, model, **more):
    start = min(max(request.DATA.get_typed("start", 0, int), 0), BigIntegerField.MAX_BIGINT)
    size = min(max(request.DATA.get_typed("size", 10, int), 1), 100)
    return {"status": True, "count": rows.count(), "start": start, "size": size,
            "data": model.queryset_to_dict(rows.order_by("-id")[start:start + size], "customer"), **more}


@md.GET('my/accounts')
@md.requires_auth()
@billing_errors
def on_my_accounts(request):
    return _page(request, accounts(request, VIEW), BillingAccount)


@md.GET('my/invoices')
@md.requires_auth()
@billing_errors
def on_my_invoices(request):
    return _page(request, invoices(request, VIEW, request.DATA.get("account")), Invoice)


@md.GET('my/invoice/<str:uuid>')
@md.requires_auth()
@billing_errors
def on_my_invoice(request, uuid):
    return find(invoices(request, VIEW), uuid).to_dict("customer_detail")


@md.POST('my/pay/<str:uuid>')
@md.requires_auth()
@billing_errors
def on_my_pay(request, uuid):
    """Start a payment. `redirect_url` is where to send the customer, if anywhere."""
    invoice = find(invoices(request, PAY), uuid)
    values = inputs.only(request.DATA, "return_url", "method", "amount", *COMMON)
    revision = values.get("expected_revision")
    attempt = attempts.start_payment(
        invoice, values.get("return_url"), method=values.get("method"),
        amount=values.get("amount"), key=inputs.request_key(values.get("idempotency_key")),
        expected_revision=None if revision is None else inputs.revision(revision), request=request)
    return {"status": True, "data": {
        "payment": attempt.to_dict("customer"), "redirect_url": attempt._redirect_url}}


@md.GET('my/payment/<str:uuid>')
@md.requires_auth()
@billing_errors
@use_primary()
def on_my_payment(request, uuid):
    """How a payment is doing. The page asks until it is no longer `waiting`."""
    mine = PaymentAttempt.objects.filter(account__in=accounts(request, VIEW))
    attempt = attempts.refresh(find(mine, uuid))
    return {"status": True, "data": attempt.to_dict("customer")}


@md.GET('my/methods')
@md.requires_auth()
@billing_errors
@use_primary()
def on_my_methods(request):
    """Saved methods that can pay. `refresh=1` asks the provider for changes first."""
    account = find(accounts(request, VIEW), request.DATA.get("account"))
    provider = providers.find_active(account)
    if provider is not None and request.DATA.get_typed("refresh", False, bool):
        methods.refresh(account, provider)
    rows = PaymentMethod.objects.filter(account=account, provider=provider).exclude(status="removed")
    return _page(request, rows.select_related("account"), PaymentMethod,
                 can_save=providers.can(account, "start_save_method"))


@md.POST('my/save_method')
@md.requires_auth()
@billing_errors
def on_my_save_method(request):
    """The provider's page where the customer adds a method."""
    account = find(accounts(request, PAY), request.DATA.get("account"))
    fresh_auth.require_fresh(request, 900)
    values = inputs.only(request.DATA, "account", "return_url", *COMMON)
    return {"status": True, "data": {
        "redirect_url": methods.start_save(account, values.get("return_url"))}}


def _change_method(request, uuid, call):
    mine = PaymentMethod.objects.filter(account__in=accounts(request, PAY)).exclude(status="removed")
    method = find(mine, uuid)
    fresh_auth.require_fresh(request, 900)
    inputs.only(request.DATA, *COMMON)
    call(method, request)
    return {"status": True, "data": PaymentMethod.objects.get(pk=method.pk).to_dict("customer")}


@md.POST('my/default_method/<str:uuid>')
@md.requires_auth()
@billing_errors
def on_my_default_method(request, uuid):
    return _change_method(request, uuid, methods.set_default)


@md.POST('my/remove_method/<str:uuid>')
@md.requires_auth()
@billing_errors
def on_my_remove_method(request, uuid):
    return _change_method(request, uuid, methods.remove)
