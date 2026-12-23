from django.db import models
from django.db.models import Q

from mojo.models import MojoModel
from .revisioned import MONEY


class CreditNoteLine(models.Model, MojoModel):
    """How much of one invoice line was credited, and its tax on top. Read through the
    credit note."""

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    credit_note = models.ForeignKey("billing.CreditNote", on_delete=models.PROTECT,
                                    related_name="lines")
    invoice_line = models.ForeignKey("billing.InvoiceLine", on_delete=models.PROTECT,
                                     related_name="credits")
    net_amount = models.BigIntegerField()
    tax_amount = models.BigIntegerField(default=0, validators=MONEY)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["credit_note", "invoice_line"],
                                    name="billing_credit_line_once"),
            models.CheckConstraint(condition=Q(net_amount__gt=0), name="billing_credit_line_net"),
        ]

    class RestMeta:
        GROUP_FIELD = "credit_note__account__group"
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["id"]
        NO_SAVE_FIELDS = ["modified", "credit_note", "invoice_line", "net_amount", "tax_amount"]
        GRAPHS = {"default": {"fields": ["id", "invoice_line_id", "net_amount", "tax_amount"]}}

    def __str__(self):
        return f"CreditNoteLine({self.pk})"
