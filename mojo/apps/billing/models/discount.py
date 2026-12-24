from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from mojo.models import MojoModel
from .revisioned import MAX_AMOUNT, Revisioned


class Discount(Revisioned, MojoModel):
    """A discount an account keeps. New drafts copy it, so ending it later
    changes no existing invoice.

    `ends_on` is the last day it applies. A `next_invoice_only` discount goes on
    one invoice, which `used_on` names. One for a `subscription` covers only its
    lines, and counts for each period whose first day is inside its dates.
    `end_set_at` is when a percentage that had no end got its `ends_on`.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    subscription = models.ForeignKey("billing.Subscription", null=True, blank=True,
                                     on_delete=models.PROTECT, related_name="+")
    name = models.CharField(max_length=128)
    percent_bps = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(10000)])
    fixed_amount = models.BigIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(MAX_AMOUNT)])
    covers = models.JSONField(blank=True, default=list)
    starts_on = models.DateField(null=True, blank=True)
    ends_on = models.DateField(null=True, blank=True)
    end_set_at = models.DateTimeField(null=True, blank=True, editable=False)
    next_invoice_only = models.BooleanField(default=False)
    used_on = models.ForeignKey("billing.Invoice", null=True, blank=True,
                                on_delete=models.PROTECT, related_name="+")
    reason = models.CharField(max_length=500)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        constraints = [models.CheckConstraint(
            condition=Q(percent_bps__isnull=False, fixed_amount__isnull=True)
            | Q(percent_bps__isnull=True, fixed_amount__isnull=False),
            name="billing_discount_one_kind")]

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["end"]
        SEARCH_FIELDS = ["name", "account__name"]
        NO_SAVE_FIELDS = [
            "modified", "revision", "account", "subscription", "name", "percent_bps",
            "fixed_amount", "covers", "starts_on", "ends_on", "end_set_at", "next_invoice_only",
            "used_on", "reason", "is_active"]
        GRAPHS = {
            "basic": {"fields": [
                "id", "revision", "account_id", "subscription_id", "name", "percent_bps",
                "fixed_amount", "starts_on", "ends_on", "next_invoice_only", "used_on_id",
                "is_active"]},
            "list": {
                "fields": [
                    "id", "revision", "created", "account_id", "subscription_id", "name",
                    "percent_bps", "fixed_amount", "covers", "starts_on", "ends_on",
                    "next_invoice_only", "used_on_id", "reason", "is_active"],
                "graphs": {"account": "basic"}},
            "default": {
                "fields": [
                    "id", "revision", "created", "modified", "subscription_id", "name",
                    "percent_bps", "fixed_amount", "covers", "starts_on", "ends_on",
                    "next_invoice_only", "used_on_id", "reason", "is_active"],
                "graphs": {"account": "basic"}},
        }

    def is_standing(self):
        """A percentage without an end. Any other one stops when a subscription moves
        between monthly and yearly."""
        return bool(self.percent_bps and not self.ends_on and not self.next_invoice_only)

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related("account"))

    @classmethod
    def create_from_request(cls, request, **kwargs):
        from mojo.apps.billing.services import approvals, inputs
        account = inputs.account(request, cls)
        data = inputs.only(request.DATA, "account", "idempotency_key", "name", "percent_bps",
                           "fixed_amount", "covers", "starts_on", "ends_on", "next_invoice_only",
                           "subscription", "reason")
        data.pop("account")
        return approvals.run_or_ask(request, "discount", account,
                                    data.pop("idempotency_key", None), **data)

    def on_action_end(self, value):
        from mojo.apps.billing.services import discounts, inputs
        discounts.end_discount(self, request=self.active_request,
                               **inputs.action(value, "reason", "ends_on"))
        self.refresh_from_db()
