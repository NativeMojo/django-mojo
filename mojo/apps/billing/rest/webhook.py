import mojo.decorators as md
from mojo.apps.billing.errors import BillingError, billing_errors
from mojo.apps.billing.services import webhooks


# A provider's own `group` means nothing here, and billing never reads request.group.
@md.POST('webhook/<str:uuid>')
@md.handles_invalid_group
@md.public_endpoint("Payment provider webhooks. The signature on the raw body is checked")
@md.strict_rate_limit("billing_webhook", ip_limit=600, include_request_in_incident=False)
@billing_errors
def on_webhook(request, uuid):
    if request.content_type != "application/json":
        raise BillingError("invalid_field", "Send JSON")
    webhooks.receive(uuid, request.body, request.headers)
    return {"status": True}
