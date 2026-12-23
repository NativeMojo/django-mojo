from django.db import models

from mojo.models import MojoModel


class PayoutItem(models.Model, MojoModel):
    """One thing that is in a payout. Its gross less its fee is its net, and the nets add up
    to the payout. Below zero it left the business. `payment` is ours, when there is one."""

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    payout = models.ForeignKey("billing.Payout", on_delete=models.PROTECT, related_name="items")
    provider_ref = models.CharField(max_length=255)
    kind = models.CharField(max_length=8, choices=[
        ("payment", "Payment"), ("refund", "Refund"), ("return", "Return"), ("fee", "Fee"),
        ("other", "Other")])
    payment = models.ForeignKey("billing.Payment", null=True, blank=True,
                                on_delete=models.PROTECT, related_name="+")
    gross_amount = models.BigIntegerField()
    fee_amount = models.BigIntegerField()
    net_amount = models.BigIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["payout", "provider_ref"], name="billing_payout_item_ref")]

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
        NO_SAVE_FIELDS = ["modified", "payout", "provider_ref", "kind", "payment", "gross_amount",
                          "fee_amount", "net_amount"]
        GRAPHS = {"default": {"fields": [
            "id", "created", "payout_id", "provider_ref", "kind", "payment_id", "gross_amount",
            "fee_amount", "net_amount"]}}

    def __str__(self):
        return f"PayoutItem({self.pk})"
