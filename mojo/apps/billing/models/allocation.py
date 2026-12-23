from django.db import models
from django.db.models import Q

from mojo.models import MojoModel


class PaymentAllocation(models.Model, MojoModel):
    """Money moved between a payment and an invoice. Never edited: a negative
    row takes money back. `credit` rows used money left over earlier."""

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    payment = models.ForeignKey("billing.Payment", on_delete=models.PROTECT,
                                related_name="allocations")
    invoice = models.ForeignKey("billing.Invoice", on_delete=models.PROTECT,
                                related_name="allocations")
    amount = models.BigIntegerField()
    kind = models.CharField(max_length=8, choices=[("payment", "Payment"), ("credit", "Credit")])
    # Which dispute or bank return moved it. Empty for everything else.
    dispute = models.ForeignKey("billing.Dispute", null=True, blank=True,
                                on_delete=models.PROTECT, related_name="+")

    class Meta:
        constraints = [models.CheckConstraint(condition=~Q(amount=0),
                                              name="billing_allocation_nonzero")]

    class RestMeta:
        GROUP_FIELD = "payment__account__group"
        VIEW_PERMS = ["view_billing", "manage_billing", "record_payments"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["kind"]
        NO_SAVE_FIELDS = ["modified", "payment", "invoice", "amount", "kind", "dispute"]
        GRAPHS = {"default": {"fields": ["id", "created", "payment_id", "invoice_id", "amount", "kind"]}}

    def __str__(self):
        return f"PaymentAllocation({self.pk})"
