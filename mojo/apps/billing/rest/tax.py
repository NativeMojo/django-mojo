import mojo.decorators as md
from mojo.apps.billing.errors import billing_errors
from mojo.apps.billing.models import TaxExemption, TaxRecord


@md.URL('tax_exemption')
@md.URL('tax_exemption/<int:pk>')
@md.uses_model_security(TaxExemption)
@billing_errors
def on_tax_exemption(request, pk=None):
    return TaxExemption.on_rest_request(request, pk)


@md.URL('tax_record')
@md.URL('tax_record/<int:pk>')
@md.uses_model_security(TaxRecord)
@billing_errors
def on_tax_record(request, pk=None):
    return TaxRecord.on_rest_request(request, pk)
