import mojo.decorators as md
from mojo.apps.billing.errors import billing_errors
from mojo.apps.billing.models import BillingAccount, Invoice
from mojo.apps.billing.services import customer


def _page(request, rows, model):
    start = max(request.DATA.get_typed("start", 0, int), 0)
    size = min(max(request.DATA.get_typed("size", 10, int), 1), 100)
    return {"status": True, "count": rows.count(), "start": start, "size": size,
            "data": model.queryset_to_dict(rows.order_by("-id")[start:start + size], "customer")}


@md.GET('my/accounts')
@md.requires_auth()
@billing_errors
def on_my_accounts(request):
    return _page(request, customer.accounts(request), BillingAccount)


@md.GET('my/invoices')
@md.requires_auth()
@billing_errors
def on_my_invoices(request):
    return _page(request, customer.invoices(request, request.DATA.get("account")), Invoice)


@md.GET('my/invoice/<str:uuid>')
@md.requires_auth()
@billing_errors
def on_my_invoice(request, uuid):
    return customer.find(customer.invoices(request), uuid).to_dict("customer_detail")
