import mojo.decorators as md
from mojo.apps.account.services import fresh_auth
from mojo.db.pinning import use_primary
from mojo.apps.billing.errors import BillingError, billing_errors
from mojo.apps.billing.models import (
    BillingAccount, Invoice, PaymentAttempt, PaymentMethod, Subscription, SubscriptionChange)
from mojo.apps.billing.services import (
    attempts, autopay, inputs, keys, methods, payments, plan_changes, plans, providers,
    subscriptions, taxes, views)
from mojo.apps.billing.services.customer import (
    CHANGE, PAY, VIEW, accounts, chosen, find, invoices, overview)
from .bill_lines import paging, texts

# Every customer action may carry these two, also where they change nothing.
COMMON = ("idempotency_key", "expected_revision")


def _page(request, rows, model, ready=list, **more):
    """`ready` gets the rows of the page, to add what their graph needs."""
    start, size = paging(request)
    return {"status": True, "count": rows.count(), "start": start, "size": size,
            "data": model.queryset_to_dict(
                ready(rows.order_by("-id")[start:start + size]), "customer"), **more}


def _values(request, *names):
    """A posted action. It needs a request ID, and the revision may be left out."""
    values = inputs.only(request.DATA, *names, *COMMON)
    key, revision = (values.pop(name, None) for name in COMMON)
    return {**values, "key": inputs.request_key(key),
            "expected_revision": None if revision is None else inputs.revision(revision)}


@md.GET('my/accounts')
@md.requires_auth()
@billing_errors
def on_my_accounts(request):
    """With `can`, which says what this caller may do there."""
    def rights(rows):
        rows = list(rows)
        exemptions = taxes.shown_exemptions(rows)
        pay, change = (set(accounts(request, perm).filter(
            pk__in=[row.pk for row in rows]).values_list("pk", flat=True)) for perm in (PAY, CHANGE))
        for row in rows:
            row._exemptions = exemptions[row.pk]
            row._can = {"pay": row.pk in pay,
                        "cancel": row.pk in change and row.issuer.customer_can_cancel,
                        "change": row.pk in change and row.issuer.customer_can_change}
        return rows
    return _page(request, accounts(request, VIEW).select_related("issuer"), BillingAccount, rights)


@md.GET('my/overview')
@md.requires_auth()
@billing_errors
def on_my_overview(request):
    account = find(accounts(request, VIEW), request.DATA.get("account"))
    return {"status": True, "data": overview(account)}


@md.GET('my/invoices')
@md.requires_auth()
@billing_errors
def on_my_invoices(request):
    """`open=1` leaves out what is paid."""
    def dated(rows):
        rows = list(rows)
        days = autopay.charge_dates(rows)
        for row in rows:
            row._charge_day = days[row.pk]
        return rows
    rows = invoices(request, VIEW, request.DATA.get("account"))
    if request.DATA.get_typed("open", False, bool):
        rows = rows.filter(state="issued", balance_amount__gt=0)
    return _page(request, rows, Invoice, dated)


@md.GET('my/invoice/<str:uuid>')
@md.requires_auth()
@billing_errors
def on_my_invoice(request, uuid):
    row = find(invoices(request, VIEW), uuid)
    data = row.to_dict("customer_detail")
    views.record(row, request, refresh=request.DATA.get_typed("refresh", False, bool))
    return data


@md.POST('my/pay/<str:uuid>')
@md.requires_auth()
@billing_errors
def on_my_pay(request, uuid):
    """Start a payment. `redirect_url` is where to send the customer, if anywhere. With
    `embedded`, `form` is what the page needs to show the provider's form instead. With
    `transfer` they pay by bank transfer, and the payment says where to. With `pay_with`
    only a card, or only a bank debit, is offered."""
    invoice = find(invoices(request, PAY), uuid)
    values = _values(request, "return_url", "method", "amount", "embedded", "transfer", "pay_with")
    for name in ("embedded", "transfer"):
        values[name] = inputs.flag(values.get(name, False), name)
    attempt = attempts.start_payment(invoice, request=request, **values)
    return {"status": True, "data": {
        "payment": attempt.to_dict("customer"), "redirect_url": attempt._redirect_url,
        "form": attempt._form}}


@md.GET('my/payment/<str:uuid>')
@md.requires_auth()
@billing_errors
@use_primary()
def on_my_payment(request, uuid):
    """How a payment is doing. The page asks until it is no longer `waiting`."""
    mine = PaymentAttempt.objects.filter(account__in=accounts(request, VIEW))
    attempt = attempts.refresh(find(mine, uuid))
    return {"status": True, "data": attempt.to_dict("customer")}


@md.GET('my/transfer/<str:uuid>')
@md.requires_auth()
@billing_errors
@use_primary()
def on_my_transfer(request, uuid):
    """Where to send the bank transfer that an invoice waits for. Only for who may pay it."""
    invoice = find(invoices(request, PAY), uuid)
    keys.require_private_bodies()
    return {"status": True, "data": attempts.transfer_details(invoice)}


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


def _change_invoice(request, uuid, call, *names):
    invoice = find(invoices(request, PAY), uuid)
    values = _values(request, *names)
    attempts.run(lambda: call(invoice, request=request, **values))
    return {"status": True, "data": Invoice.objects.get(pk=invoice.pk).to_dict("customer_detail")}


@md.POST('my/approve_charge/<str:uuid>')
@md.requires_auth()
@billing_errors
def on_my_approve_charge(request, uuid):
    """Let autopay charge a bill that waits for approval."""
    return _change_invoice(request, uuid, autopay.approve)


@md.POST('my/use_credit/<str:uuid>')
@md.requires_auth()
@billing_errors
def on_my_use_credit(request, uuid):
    return _change_invoice(request, uuid, payments.use_credit, "amount")


def _autopay(account):
    consent, method = autopay.find(account), autopay.find_method(account)
    text, version = autopay.text(account)
    return {"status": True, "data": {
        "enabled": consent is not None, "max_amount": consent and consent.max_amount,
        "starts_on": consent and consent.starts_on.isoformat(),
        "method": method and method.to_dict("customer"), "text": text, "version": version}}


@md.GET('my/autopay')
@md.requires_auth()
@billing_errors
def on_my_autopay(request):
    """`text` is always what the customer would agree to now."""
    return _autopay(find(accounts(request, VIEW), request.DATA.get("account")))


@md.POST('my/autopay')
@md.requires_auth()
@billing_errors
def on_my_autopay_change(request):
    """Turning it off asks for no login, so that nothing is in the way of a no."""
    account = find(accounts(request, PAY), request.DATA.get("account"))
    values = _values(request, "account", "enabled", "version", "max_amount")
    if inputs.flag(values.get("enabled"), "enabled"):
        fresh_auth.require_fresh(request, 900)
        autopay.turn_on(account, values.get("version"), values.get("max_amount"),
                        key=values["key"], request=request)
    else:
        autopay.turn_off(account, key=values["key"], request=request)
    return _autopay(account)


@md.GET('my/subscriptions')
@md.requires_auth()
@billing_errors
def on_my_subscriptions(request):
    """`open=1` leaves out those that ended. `ids_only=1` answers with the IDs of all that were
    found, for a page that lets a person choose them all."""
    rows = subscriptions.search(
        Subscription.objects.filter(account__in=chosen(request, VIEW, request.DATA.get("account"))),
        **texts(request, plan="plan", text="search"))
    if request.DATA.get_typed("open", False, bool):
        rows = rows.exclude(state="ended")
    if request.DATA.get_typed("ids_only", False, bool):
        found = list(rows.order_by("-id").values_list("uuid", flat=True))
        return {"status": True, "count": len(found), "data": found}
    return _page(request, Subscription.for_list(rows), Subscription)


@md.GET('my/subscription_groups')
@md.requires_auth()
@billing_errors
def on_my_subscription_groups(request):
    """The same as a row for each plan and price, for an account that has many."""
    account = find(accounts(request, VIEW).select_related("issuer"), request.DATA.get("account"))
    return {"status": True, "data": subscriptions.groups(account)}


@md.POST('my/cancel/<str:uuid>')
@md.requires_auth()
@billing_errors
def on_my_cancel(request, uuid):
    """End a subscription with the period that is paid. Until then `my/change_undo` takes it
    back, unless a change by staff waited for it: that one would be gone."""
    row = find(Subscription.objects.filter(account__in=accounts(request, CHANGE)), uuid)
    _allow_end(row.account)
    fresh_auth.require_fresh(request, 900)
    values = _values(request, "reason")
    today = row.account.issuer.local_day()
    if row.ends_on and row.ends_on <= max(row.period_end or today, today):
        pass                    # it ends then already, or this is a repeat
    elif row.is_unpaid_signup() or row.changes.filter(
            state="waiting", change__by_customer=False).exists():
        attempts.run(lambda: subscriptions.cancel(row, request=request, **values))
    else:
        attempts.run(lambda: plan_changes.start(
            row.account, [{"subscription": row.uuid, "ends": True}], by_customer=True,
            request=request, **values))
    return {"status": True, "data": Subscription.objects.get(pk=row.pk).to_dict("customer")}


def _allow_end(account):
    if not account.issuer.customer_can_cancel:
        raise BillingError("not_supported", "Ask the business to end this subscription")


def _changing(request):
    """The account that a change is for, when the business lets its customers do this."""
    account = find(accounts(request, CHANGE).select_related("issuer"), request.DATA.get("account"))
    if not account.issuer.customer_can_change:
        raise BillingError("not_supported", "Ask the business to change this subscription")
    return account


@md.GET('my/plans')
@md.requires_auth()
@billing_errors
def on_my_plans(request):
    """The plans that customers may choose, with their price today. None when the business
    makes changes itself."""
    account = find(accounts(request, VIEW).select_related("issuer"), request.DATA.get("account"))
    can_change = account.issuer.customer_can_change
    return {"status": True, "data": plans.options(
        account, customer_can_choose=True) if can_change else []}


@md.POST('my/change_preview')
@md.requires_auth()
@billing_errors
def on_my_change_preview(request):
    """What a change would do and cost. Its `version` goes back with `my/change`."""
    account = _changing(request)
    values = inputs.only(request.DATA, "account", "changes", *COMMON)
    return {"status": True, "data": plan_changes.preview(
        account, values.get("changes"), by_customer=True)}


@md.POST('my/change')
@md.requires_auth()
@billing_errors
def on_my_change(request):
    """Change or end subscriptions. When the answer has a `pay_invoice`, nothing changes until
    that is paid."""
    account = _changing(request)
    fresh_auth.require_fresh(request, 900)
    values = _values(request, "account", "changes", "version", "reason")
    row = attempts.run(lambda: plan_changes.start(
        account, values.get("changes"), reason=values.get("reason") or "",
        version=inputs.text(values.get("version"), "version"), by_customer=True,
        key=values["key"], request=request))
    return _change(row)


def _change(row):
    row = SubscriptionChange.for_list(SubscriptionChange.objects.filter(pk=row.pk)).get()
    return {"status": True, "data": row.to_dict("customer")}


@md.GET('my/changes')
@md.requires_auth()
@billing_errors
def on_my_changes(request):
    """`open=1` leaves out what is over."""
    rows = SubscriptionChange.objects.filter(
        account__in=chosen(request, VIEW, request.DATA.get("account")))
    if request.DATA.get_typed("open", False, bool):
        rows = rows.filter(state__in=("unpaid", "waiting"))
    return _page(request, SubscriptionChange.for_list(rows), SubscriptionChange)


@md.POST('my/change_undo/<str:uuid>')
@md.requires_auth()
@billing_errors
def on_my_change_undo(request, uuid):
    """Take back what has not started. Only of what a customer asked for."""
    row = find(SubscriptionChange.objects.filter(account__in=accounts(request, CHANGE)), uuid)
    if not row.by_customer:
        raise BillingError("not_supported", "The business made this change. Ask them")
    fresh_auth.require_fresh(request, 900)
    values = _values(request, "reason")
    return _change(attempts.run(lambda: plan_changes.undo(row, request=request, **values)))
