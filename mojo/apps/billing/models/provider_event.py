from django.db import models

from mojo.models import MojoModel

STATUSES = [("received", "Received"), ("done", "Done"), ("ignored", "Ignored"), ("held", "Held")]


class ProviderEvent(models.Model, MojoModel):
    """A signed webhook. It only says what to read again, so its body is not kept."""

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    provider = models.ForeignKey("billing.BillingProvider", on_delete=models.PROTECT, related_name="+")
    event_ref = models.CharField(max_length=255)
    kind = models.CharField(max_length=100)
    object_kind = models.CharField(max_length=32)
    object_ref = models.CharField(max_length=255, blank=True, default="", db_index=True)
    status = models.CharField(max_length=8, choices=STATUSES, default="received", db_index=True)
    error = models.CharField(max_length=32, blank=True, default="")

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["provider", "event_ref"], name="billing_provider_event_ref")]

    class RestMeta:
        VIEW_PERMS = ["view_billing", "manage_billing", "configure_billing"]
        CREATE_PERMS = ["configure_billing"]
        SAVE_PERMS = ["configure_billing"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["event_ref", "object_ref"]
        NO_SAVE_FIELDS = ["modified", "provider", "event_ref", "kind", "object_kind",
                          "object_ref", "status", "error"]
        GRAPHS = {
            "list": {"fields": ["id", "created", "provider_id", "event_ref", "kind",
                                "object_kind", "object_ref", "status", "error"]},
            "default": {"fields": ["id", "created", "modified", "provider_id", "event_ref", "kind",
                                   "object_kind", "object_ref", "status", "error"]},
        }

    def __str__(self):
        return f"ProviderEvent({self.pk})"
