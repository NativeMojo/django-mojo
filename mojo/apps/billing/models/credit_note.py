from django.db import models
from django.db.models import Q

from mojo.models import MojoModel
from .revisioned import CURRENCY, MAX_AMOUNT, MODES, MONEY, new_uuid


class CreditNote(models.Model, MojoModel):
    """The only way to reduce an issued invoice. Never edited."""

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    issuer = models.ForeignKey("billing.IssuerProfile", on_delete=models.PROTECT, related_name="+")
    invoice = models.ForeignKey("billing.Invoice", on_delete=models.PROTECT,
                                related_name="credit_notes")
    mode = models.CharField(max_length=8, choices=MODES)
    currency = models.CharField(max_length=3, validators=CURRENCY)
    number = models.CharField(max_length=48)
    tax_amount = models.BigIntegerField(default=0, validators=MONEY)
    total_amount = models.BigIntegerField()
    reason = models.CharField(max_length=500)
    customer_note = models.TextField(blank=True, default="")
    issued_on = models.DateField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["issuer", "mode", "number"],
                                    name="billing_credit_number"),
            models.CheckConstraint(condition=Q(total_amount__gt=0, total_amount__lte=MAX_AMOUNT),
                                   name="billing_credit_total"),
        ]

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
        SEARCH_FIELDS = ["number", "account__name"]
        NO_SAVE_FIELDS = [
            "modified", "account", "issuer", "invoice", "mode", "currency", "number",
            "tax_amount", "total_amount", "reason", "customer_note", "issued_on", "lines"]
        GRAPHS = {
            "basic": {"fields": ["id", "uuid", "account_id", "invoice_id", "mode", "currency",
                                 "number", "tax_amount", "total_amount", "issued_on"]},
            "list": {
                "fields": ["id", "uuid", "created", "account_id", "invoice_id", "mode",
                           "currency", "number", "tax_amount", "total_amount", "reason",
                           "issued_on"],
                "graphs": {"account": "basic"}},
            "default": {
                "fields": ["id", "uuid", "created", "modified", "account_id", "invoice_id", "mode",
                           "currency", "number", "tax_amount", "total_amount", "reason",
                           "customer_note", "issued_on"],
                "graphs": {"issuer": "basic", "lines": "default"}},
            "customer": {"fields": ["number", "issued_on", "tax_amount", "total_amount",
                                    "customer_note"]},
        }

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related("account"))

    def __str__(self):
        return f"CreditNote({self.pk})"
