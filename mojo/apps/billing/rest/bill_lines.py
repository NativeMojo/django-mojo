"""Each subscription on a bill. The bill itself shows them as one row for many."""
from django.db.models import BigIntegerField

import mojo.decorators as md
from mojo.apps.billing.errors import billing_errors
from mojo.apps.billing.models import Invoice
from mojo.apps.billing.services import bill_lines, inputs, links, views
from mojo.apps.billing.services.customer import VIEW, find, invoices

ASKED = ("row", "title", "search", "start", "size", "download_format")


def paging(request):
    start = min(max(request.DATA.get_typed("start", 0, int), 0), BigIntegerField.MAX_BIGINT)
    return start, min(max(request.DATA.get_typed("size", 10, int), 1), 100)


def texts(request, **names):
    """What to look for: `{argument: the name it has in the request}`, without the empty ones."""
    return {name: inputs.text(request.DATA.get(asked), asked) for name, asked in names.items()
            if request.DATA.get(asked)}


def _answer(request, invoice, for_staff=False, link=None):
    """A page of the list, or with `download_format=csv` all of it as a file. Whoever has not
    opened the invoice today sees it here, so that is a view."""
    rows = bill_lines.listed(
        invoice, row=request.DATA.get_typed("row", None, int), for_staff=for_staff,
        **texts(request, title="title", search="search"))
    views.record(invoice, request, way="staff" if for_staff else "customer", link=link, refresh=True)
    if request.DATA.get("download_format") == "csv":
        return bill_lines.as_csv(invoice, rows)
    start, size = paging(request)
    return {"status": True, "count": len(rows), "start": start, "size": size,
            "data": rows[start:start + size]}


@md.GET('my/invoice_lines/<str:uuid>')
@md.requires_auth()
@billing_errors
def on_my_invoice_lines(request, uuid):
    return _answer(request, find(invoices(request, VIEW), uuid))


@md.GET('invoice_lines/<int:pk>')
@md.requires_auth()
@billing_errors
def on_invoice_lines(request, pk):
    """The same for staff, with the IDs of each line and its subscription."""
    invoice = Invoice.get_instance_or_404(pk)
    Invoice.rest_check_permission_or_raise(request, "VIEW_PERMS", invoice)
    return _answer(request, invoice, for_staff=True)


@md.POST('guest/lines')
@md.handles_invalid_group
@md.public_endpoint("The token in the body opens the list of one invoice")
@md.strict_rate_limit("billing_guest", ip_limit=120, include_request_in_incident=False)
@billing_errors
def on_guest_lines(request):
    values = inputs.only(request.DATA, "token", *ASKED)
    link = links.find(values.get("token"))
    return _answer(request, link.invoice, link=link)
