import mojo.decorators as md
from mojo.apps.billing.errors import billing_errors
from mojo.apps.billing.models import Notice


@md.URL('notice')
@md.URL('notice/<int:pk>')
@md.uses_model_security(Notice)
@billing_errors
def on_notice(request, pk=None):
    return Notice.on_rest_request(request, pk)
