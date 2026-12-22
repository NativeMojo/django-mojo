from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import models

from mojo.models import MojoModel
from .revisioned import MONEY


class InvoiceLine(models.Model, MojoModel):
    """One line of an invoice. Read through the invoice, it has no route."""

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    invoice = models.ForeignKey("billing.Invoice", on_delete=models.PROTECT, related_name="lines")
    position = models.PositiveIntegerField()
    description = models.CharField(max_length=500, blank=True, default="")
    quantity = models.DecimalField(max_digits=14, decimal_places=4,
                                   validators=[MinValueValidator(Decimal("0.0001"))])
    unit_amount = models.BigIntegerField(default=0, validators=MONEY)
    net_amount = models.BigIntegerField(default=0, validators=MONEY)
    detail = models.JSONField(blank=True, default=dict)

    class Meta:
        ordering = ["position"]
        constraints = [models.UniqueConstraint(
            fields=["invoice", "position"], name="billing_line_position")]

    class RestMeta:
        GROUP_FIELD = "invoice__account__group"
        VIEW_PERMS = ["view_billing", "manage_billing", "record_payments"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["description"]
        NO_SAVE_FIELDS = ["modified", "invoice", "position", "description", "quantity",
                          "unit_amount", "net_amount", "detail"]
        GRAPHS = {
            "default": {"fields": ["id", "position", "description", "quantity", "unit_amount",
                                   "net_amount", "detail"]},
            "customer": {"fields": ["description", "quantity", "unit_amount", "net_amount",
                                    "detail"]},
        }

    def __str__(self):
        return f"InvoiceLine({self.pk})"
