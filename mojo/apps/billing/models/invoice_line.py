from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Q

from mojo.models import MojoModel
from .revisioned import MONEY

LINE_KINDS = [("item", "Item"), ("subscription", "Subscription"), ("charge", "Charge"),
              ("shipping", "Shipping")]


class InvoiceLine(models.Model, MojoModel):
    """One line of an invoice. Read through the invoice, it has no route.

    `net = list - discount - waived`. `waived_amount` is shipping that became
    free. `discounts` says which discount took what. A subscription's line covers
    `period_start` up to `period_end`, and `list_amount` is its share of the full
    price. `is_void` is set with the invoice's, because a constraint cannot see that.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    invoice = models.ForeignKey("billing.Invoice", on_delete=models.PROTECT, related_name="lines")
    position = models.PositiveIntegerField()
    kind = models.CharField(max_length=12, choices=LINE_KINDS, default="item")
    description = models.CharField(max_length=500, blank=True, default="")
    quantity = models.DecimalField(max_digits=14, decimal_places=4,
                                   validators=[MinValueValidator(Decimal("0.0001"))])
    unit_amount = models.BigIntegerField(default=0, validators=MONEY)
    list_amount = models.BigIntegerField(default=0, validators=MONEY)
    discount_amount = models.BigIntegerField(default=0, validators=MONEY)
    waived_amount = models.BigIntegerField(default=0, validators=MONEY)
    net_amount = models.BigIntegerField(default=0, validators=MONEY)
    discounts = models.JSONField(blank=True, default=list)
    tax_category = models.CharField(max_length=64, blank=True, default="")
    accounting_code = models.CharField(max_length=64, blank=True, default="")
    detail = models.JSONField(blank=True, default=dict)
    subscription = models.ForeignKey("billing.Subscription", null=True, blank=True,
                                     on_delete=models.PROTECT, related_name="lines")
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    is_void = models.BooleanField(default=False)

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(fields=["invoice", "position"], name="billing_line_position"),
            models.UniqueConstraint(
                fields=["subscription", "period_start"],
                condition=Q(subscription__isnull=False, is_void=False),
                name="billing_line_period_once"),
            models.CheckConstraint(
                condition=Q(list_amount__gte=0, discount_amount__gte=0, waived_amount__gte=0,
                            net_amount__gte=0,
                            net_amount=F("list_amount") - F("discount_amount")
                            - F("waived_amount")),
                name="billing_line_net"),
        ]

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
        NO_SAVE_FIELDS = ["modified", "invoice", "position", "kind", "description", "quantity",
                          "unit_amount", "list_amount", "discount_amount", "waived_amount",
                          "net_amount", "discounts", "tax_category", "accounting_code", "detail",
                          "subscription", "period_start", "period_end", "is_void", "credits"]
        GRAPHS = {
            "default": {"fields": ["id", "position", "kind", "description", "quantity",
                                   "unit_amount", "list_amount", "discount_amount",
                                   "waived_amount", "net_amount", "discounts", "tax_category",
                                   "accounting_code", "detail", "subscription_id", "period_start", "period_end"]},
            "preview": {"fields": ["position", "kind", "description", "quantity", "unit_amount",
                                   "list_amount", "discount_amount", "waived_amount",
                                   "net_amount", "discounts", "tax_category", "accounting_code",
                                   "detail"]},
            "customer": {"fields": ["kind", "description", "quantity", "unit_amount",
                                    "list_amount", "discount_amount", "waived_amount",
                                    "net_amount", "detail", "period_start", "period_end"]},
        }

    def __str__(self):
        return f"InvoiceLine({self.pk})"
