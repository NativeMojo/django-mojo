from django.db import models

from mojo.models import MojoModel
from .revisioned import new_uuid

KINDS = [("card", "Card"), ("bank", "Bank"), ("other", "Other")]
STATUSES = [("active", "Active"), ("needs_action", "Needs action"), ("removed", "Removed")]


class PaymentMethod(models.Model, MojoModel):
    """A card or bank account the provider keeps for an account. Only what may
    be shown is stored. `removed` is final."""

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    provider = models.ForeignKey("billing.BillingProvider", on_delete=models.PROTECT, related_name="+")
    provider_ref = models.CharField(max_length=255)
    kind = models.CharField(max_length=8, choices=KINDS)
    brand = models.CharField(max_length=64, blank=True, default="")
    last4 = models.CharField(max_length=4, blank=True, default="")
    exp_month = models.PositiveSmallIntegerField(null=True, blank=True)
    exp_year = models.PositiveSmallIntegerField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=STATUSES, default="active", db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["provider", "provider_ref"], name="billing_method_ref")]

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing", "record_payments"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["brand", "last4"]
        NO_SAVE_FIELDS = ["modified", "account", "provider", "provider_ref", "kind", "brand",
                          "last4", "exp_month", "exp_year", "status"]
        GRAPHS = {
            "default": {"fields": ["id", "uuid", "kind", "brand", "last4", "exp_month", "exp_year",
                                   "status"]},
            "customer": {
                "fields": ["uuid", "kind", "brand", "last4", "exp_month", "exp_year"],
                "extra": [("is_account_default", "is_default"), ("is_unusable", "needs_action")]},
        }

    def __str__(self):
        return f"PaymentMethod({self.pk})"

    def is_account_default(self):
        return self.account.default_payment_method_id == self.pk

    def is_unusable(self):
        return self.status == "needs_action"
