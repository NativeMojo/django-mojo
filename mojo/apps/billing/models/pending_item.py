from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import models

from mojo.models import MojoModel
from .revisioned import MONEY, Revisioned


class PendingItem(Revisioned, MojoModel):
    """A charge that waits for the account's next invoice.

    `line` names the invoice line it became. Taking that line off a draft, or
    voiding the invoice, puts it back to waiting.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    description = models.CharField(max_length=500)
    quantity = models.DecimalField(max_digits=14, decimal_places=4, default=1,
                                   validators=[MinValueValidator(Decimal("0.0001"))])
    unit_amount = models.BigIntegerField(validators=MONEY)
    tax_category = models.CharField(max_length=64, blank=True, default="")
    accounting_code = models.CharField(max_length=64, blank=True, default="")
    detail = models.JSONField(blank=True, default=dict)
    reason = models.CharField(max_length=500)
    line = models.OneToOneField("billing.InvoiceLine", null=True, blank=True,
                                on_delete=models.PROTECT, related_name="+")
    is_active = models.BooleanField(default=True, db_index=True)

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["remove"]
        SEARCH_FIELDS = ["description", "account__name"]
        NO_SAVE_FIELDS = [
            "modified", "revision", "account", "description", "quantity", "unit_amount",
            "tax_category", "accounting_code", "detail", "reason", "line", "is_active"]
        GRAPHS = {
            "basic": {"fields": [
                "id", "revision", "account_id", "description", "quantity", "unit_amount",
                "tax_category", "accounting_code", "line_id", "is_active"]},
            "list": {
                "fields": [
                    "id", "revision", "created", "account_id", "description", "quantity",
                    "unit_amount", "tax_category", "accounting_code", "reason", "line_id",
                    "is_active"],
                "graphs": {"account": "basic"}},
            "default": {
                "fields": [
                    "id", "revision", "created", "modified", "description", "quantity",
                    "unit_amount", "tax_category", "accounting_code", "detail", "reason", "line_id",
                    "is_active"],
                "graphs": {"account": "basic"}},
        }

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related("account"))

    @classmethod
    def create_from_request(cls, request, **kwargs):
        from mojo.apps.billing.services import approvals, inputs
        account = inputs.account(request, cls)
        data = inputs.only(request.DATA, "account", "idempotency_key", "description", "quantity",
                           "unit_amount", "tax_category", "accounting_code", "detail", "reason")
        data.pop("account")
        return approvals.run_or_ask(request, "pending_item", account,
                                    data.pop("idempotency_key", None), **data)

    def on_action_remove(self, value):
        from mojo.apps.billing.services import inputs, pending
        pending.remove_pending(self, request=self.active_request, **inputs.action(value, "reason"))
        self.refresh_from_db()
