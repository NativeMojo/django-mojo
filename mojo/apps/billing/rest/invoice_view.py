import mojo.decorators as md
from mojo.apps.billing.errors import billing_errors
from mojo.apps.billing.models import InvoiceView


@md.URL('invoice_view')
@md.URL('invoice_view/<int:pk>')
@md.uses_model_security(InvoiceView)
@billing_errors
def on_invoice_view(request, pk=None):
    return InvoiceView.on_rest_request(request, pk)
