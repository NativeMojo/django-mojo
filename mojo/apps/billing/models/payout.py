from django.db import models

from mojo.models import MojoModel
from .revisioned import CURRENCY, new_uuid


class Payout(models.Model, MojoModel):
    """Money the provider sent to the business's bank. Only services.reconcile writes it.

    `amount` below zero was taken from that bank. `contents` says whether its items are
    here and add up. `not_listed` was made by hand at the provider, which cannot say what
    is in it.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    provider = models.ForeignKey("billing.BillingProvider", on_delete=models.PROTECT, related_name="+")
    provider_ref = models.CharField(max_length=255)
    amount = models.BigIntegerField()
    currency = models.CharField(max_length=3, validators=CURRENCY)
    status = models.CharField(max_length=8, db_index=True, choices=[
        ("pending", "On its way"), ("paid", "Paid"), ("failed", "Failed")])
    arrives_on = models.DateField(db_index=True)
    contents = models.CharField(max_length=12, db_index=True, default="waiting", choices=[
        ("waiting", "Waiting"), ("complete", "Complete"), ("mismatch", "Does not add up"),
        ("not_listed", "Cannot be read")])

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["provider", "provider_ref"], name="billing_payout_ref")]

    class RestMeta:
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["provider_ref"]
        NO_SAVE_FIELDS = ["modified", "provider", "provider_ref", "amount", "currency", "status",
                          "arrives_on", "contents", "items"]
        GRAPHS = {
            "basic": {"fields": ["id", "uuid", "provider_id", "provider_ref", "amount", "currency",
                                 "status", "arrives_on", "contents"]},
            "list": {"fields": ["id", "uuid", "created", "provider_id", "provider_ref", "amount",
                                "currency", "status", "arrives_on", "contents"]},
            "default": {
                "fields": ["id", "uuid", "created", "modified", "provider_ref", "amount",
                           "currency", "status", "arrives_on", "contents"],
                "graphs": {"provider": "basic", "items": "default"}},
        }

    def __str__(self):
        return f"Payout({self.pk})"
