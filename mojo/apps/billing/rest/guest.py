import secrets

from django.http import HttpResponse
from django.template.loader import render_to_string

import mojo.decorators as md
from mojo.decorators.limits import check_account_attempt
from mojo.helpers.request import API_ROOT
from mojo.apps.billing.errors import billing_errors
from mojo.apps.billing.services import inputs, links, methods, money, views
from mojo.apps.billing.services.customer import VIEW, find, invoices
from .customer import COMMON

PATHS = {name: f"{API_ROOT}/billing/guest/{name}" for name in ("invoice", "lines", "pay", "payment")}
HEADERS = {"Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY", "X-Robots-Tag": "noindex"}
# Styles are inline because a bill brings its own.
POLICY = ("default-src 'none'; script-src 'nonce-{}'; style-src 'unsafe-inline'; img-src https:; "
          "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


@md.GET('pay')
@md.handles_invalid_group
@md.public_endpoint("The page behind a pay link. It is the same for everyone")
@md.strict_rate_limit("billing_guest", ip_limit=120, include_request_in_incident=False)
def on_pay_page(request):
    nonce = secrets.token_urlsafe(16)
    return HttpResponse(
        render_to_string("billing/pay.html", {"nonce": nonce, "paths": PATHS}),
        headers={**HEADERS, "Content-Security-Policy": POLICY.format(nonce)})


def _payment(attempt):
    transfer, name = attempt.waiting_transfer(), methods.name_of(attempt)
    return {"status": attempt.customer_status(), "amount": attempt.amount,
            "currency": attempt.currency, "method_text": name[:1].upper() + name[1:],
            "transfer": transfer and {
                **transfer, "missing_text": money.short(transfer["missing_amount"], attempt.currency)}}


@md.POST('guest/invoice')
@md.handles_invalid_group
@md.public_endpoint("The token in the body opens one invoice")
@md.strict_rate_limit("billing_guest", ip_limit=120, include_request_in_incident=False)
@billing_errors
def on_guest_invoice(request):
    values = inputs.only(request.DATA, "token", "refresh")
    refresh = inputs.flag(values.get("refresh", False), "refresh")
    link = links.find(values.get("token"))
    data = links.show(link)
    views.record(link.invoice, request, link=link, refresh=refresh)
    return {"status": True, "data": data}


@md.POST('guest/pay')
@md.handles_invalid_group
@md.public_endpoint("The token in the body lets its holder pay one invoice")
@md.strict_rate_limit("billing_guest", ip_limit=120, include_request_in_incident=False)
@billing_errors
def on_guest_pay(request):
    """The revision is the amount they saw, so it cannot be left out."""
    values = inputs.only(request.DATA, "token", "transfer", *COMMON)
    link = links.find(values.get("token"))
    _, refused = check_account_attempt("billing_guest_pay", link.pk, 10, 3600, request=request)
    if refused is not None:
        return refused
    attempt = links.pay(link, inputs.request_key(values.get("idempotency_key")),
                        inputs.revision(values.get("expected_revision")), request=request,
                        transfer=inputs.flag(values.get("transfer", False), "transfer"))
    return {"status": True, "data": {
        "payment": _payment(attempt), "redirect_url": attempt._redirect_url}}


@md.POST('guest/payment')
@md.handles_invalid_group
@md.public_endpoint("The token in the body shows how a payment made with it is doing")
@md.strict_rate_limit("billing_guest", ip_limit=120, include_request_in_incident=False)
@billing_errors
def on_guest_payment(request):
    """The page asks until it is no longer `waiting`."""
    values = inputs.only(request.DATA, "token")
    return {"status": True, "data": _payment(links.payment(links.find(values.get("token"))))}


@md.POST('my/print/<str:uuid>')
@md.requires_auth()
@billing_errors
def on_my_print(request, uuid):
    """The page to print an invoice or receipt from. It opens for 15 minutes."""
    invoice = find(invoices(request, VIEW), uuid)
    inputs.only(request.DATA, *COMMON)
    link, url = links.make(invoice, can_pay=False, minutes=15, request=request)
    return {"status": True, "data": {"url": url, "expires_at": link.expires_at}}
