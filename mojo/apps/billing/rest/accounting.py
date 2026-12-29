from django.db.models import BigIntegerField
from django.http import HttpResponse, HttpResponseRedirect

import mojo.decorators as md
from mojo.apps.billing.errors import BillingError, billing_errors
from mojo.apps.billing.models import AccountingConnection, AccountingLink, IssuerProfile
from mojo.apps.billing.models.revisioned import MODES
from mojo.apps.billing.services import accounting, accounts, inputs
from mojo.apps.billing.services.accounting import documents, export, quickbooks_sign_in


@md.URL('accounting')
@md.URL('accounting/<int:pk>')
@md.uses_model_security(AccountingConnection)
@billing_errors
def on_accounting(request, pk=None):
    return AccountingConnection.on_rest_request(request, pk)


@md.URL('accounting_link')
@md.URL('accounting_link/<int:pk>')
@md.uses_model_security(AccountingLink)
@billing_errors
def on_accounting_link(request, pk=None):
    return AccountingLink.on_rest_request(request, pk)


@md.GET('accounting/callback')
@md.handles_invalid_group
@md.public_endpoint("QuickBooks sends staff back here. The one-time state says for which connection")
@md.strict_rate_limit("billing_accounting_callback", ip_limit=30, include_request_in_incident=False)
@billing_errors
def on_accounting_callback(request):
    """It goes on to the page they came from, so that no code stays in the address bar."""
    data = request.DATA
    url = quickbooks_sign_in.finish(data.get("state"), data.get("code"), data.get("realmId"))
    return HttpResponseRedirect(url, headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})


@md.GET('accounting/choices')
@md.requires_global_perms("configure_billing")
@billing_errors
def on_accounting_choices(request):
    """The accounts and products that each name in `posts_to` may be."""
    row = AccountingConnection.get_instance_or_404(inputs.pk(request.DATA.get("connection"), "connection"))
    return {"status": True, "data": accounting.choices(row)}


def _books(request):
    """The issuer and the mode asked for. An issuer that closed still has books."""
    mode, slug = request.DATA.get("mode"), request.DATA.get("issuer")
    if mode not in dict(MODES):
        raise BillingError("invalid_field", "mode must be live or test")
    closed = IssuerProfile.objects.filter(slug=slug, is_active=False).first()
    return closed or accounts.find_issuer(slug), mode


def _range(request):
    return (*_books(request), request.DATA.get("starts_on"), request.DATA.get("ends_on"))


@md.GET('accounting/export')
@md.requires_global_perms("view_billing", "manage_billing")
@billing_errors
def on_accounting_export(request):
    """Every document of the days asked for, as a spreadsheet."""
    issuer, mode, starts_on, ends_on = _range(request)
    response = HttpResponse(export.export(issuer, mode, starts_on, ends_on),
                            content_type="text/csv; charset=utf-8")
    name = f"accounting-{issuer.slug}-{mode}-{starts_on}-{ends_on}.csv"
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    return response


@md.GET('accounting/summary')
@md.requires_global_perms("view_billing", "manage_billing")
@billing_errors
def on_accounting_summary(request):
    """What that spreadsheet adds up to."""
    return {"status": True, "data": export.totals(*_range(request))}


@md.GET('accounting/missing')
@md.requires_global_perms("view_billing", "manage_billing")
@billing_errors
def on_accounting_missing(request):
    """Lines of bills without an accounting code."""
    rows = documents.missing(*_books(request)).select_related("invoice")
    start = min(max(request.DATA.get_typed("start", 0, int), 0), BigIntegerField.MAX_BIGINT)
    size = min(max(request.DATA.get_typed("size", 10, int), 1), 100)
    return {"status": True, "count": rows.count(), "start": start, "size": size, "data": [
        {"invoice": row.invoice_id, "number": row.invoice.number, "line": row.pk, "kind": row.kind,
         "description": row.description, "net_amount": row.net_amount,
         "currency": row.invoice.currency} for row in rows[start:start + size]]}
