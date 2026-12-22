from django.db import models
from django.db.models import Q

from mojo.models import MojoModel
from .revisioned import new_uuid


class BillingEvent(models.Model, MojoModel):
    """One row per billing write: the audit entry, and the receipt that makes
    a retry with the same request ID return the first result."""

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    issuer = models.ForeignKey("billing.IssuerProfile", on_delete=models.PROTECT, related_name="+")
    account = models.ForeignKey("billing.BillingAccount", null=True, blank=True,
                                on_delete=models.PROTECT, related_name="+")
    invoice = models.ForeignKey("billing.Invoice", null=True, blank=True,
                                on_delete=models.PROTECT, related_name="+")
    payment = models.ForeignKey("billing.Payment", null=True, blank=True,
                                on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=40, db_index=True)
    user = models.ForeignKey("account.User", null=True, blank=True,
                             on_delete=models.SET_NULL, related_name="+")
    actor = models.JSONField(blank=True, default=dict)
    reason = models.CharField(max_length=500, blank=True, default="")
    data = models.JSONField(blank=True, default=dict)
    request_key = models.CharField(max_length=32, null=True, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True, default="")
    # When the project's handlers finished. Set at once when there are none.
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["account", "request_key"], condition=Q(request_key__isnull=False),
            name="billing_event_request")]
        indexes = [models.Index(fields=["created"], condition=Q(sent_at__isnull=True),
                                name="billing_event_unsent")]

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["kind"]
        SENSITIVE_FIELDS = ["request_key", "fingerprint"]
        NO_SAVE_FIELDS = ["modified", "issuer", "account", "invoice", "payment", "kind", "user",
                          "actor", "reason", "data", "request_key", "fingerprint", "sent_at"]
        GRAPHS = {
            "basic": {"fields": ["id", "uuid", "issuer_id", "account_id", "invoice_id", "payment_id",
                                 "kind", "user_id", "reason"]},
            "list": {"fields": ["id", "uuid", "created", "issuer_id", "account_id", "invoice_id",
                                "payment_id", "kind", "user_id", "reason"]},
            "default": {
                "fields": ["id", "uuid", "created", "modified", "account", "invoice", "payment",
                           "kind", "user", "actor", "reason", "data", "sent_at"],
                "graphs": {"issuer": "basic"}},
        }

    def __str__(self):
        return f"BillingEvent({self.pk})"
