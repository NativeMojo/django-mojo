from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from mojo.apps.account.services import fresh_auth
from mojo.models import MojoModel
from .revisioned import CURRENCY, MAX_AMOUNT, MONEY, Revisioned, new_uuid


class Dispute(Revisioned, MojoModel):
    """Money that a customer's bank takes back, or asks about.

    A `return` is a bank debit or a bank transfer taken back. It is always `lost`.
    `taken_amount` is what is gone now, and 0 again after a win. Without a `payment`
    nobody knows yet which one the money had paid. When it had paid several, each has a
    row with the same `provider_ref`. Only services.disputes and services.funds write it.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    provider = models.ForeignKey("billing.BillingProvider", on_delete=models.PROTECT, related_name="+")
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    payment = models.ForeignKey("billing.Payment", null=True, blank=True,
                                on_delete=models.PROTECT, related_name="disputes")
    provider_ref = models.CharField(max_length=255, db_index=True)
    kind = models.CharField(max_length=8, choices=[("dispute", "Dispute"), ("return", "Return")])
    amount = models.BigIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(MAX_AMOUNT)])
    taken_amount = models.BigIntegerField(default=0, validators=MONEY)
    currency = models.CharField(max_length=3, validators=CURRENCY)
    reason = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(max_length=8, db_index=True, default="open", choices=[
        ("open", "Open"), ("won", "Won"), ("lost", "Lost")])
    due_at = models.DateTimeField(null=True, blank=True)
    opened_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["provider", "provider_ref", "payment"],
                                    name="billing_dispute_payment"),
            models.UniqueConstraint(fields=["provider", "provider_ref"],
                                    condition=Q(payment__isnull=True), name="billing_dispute_unmatched"),
        ]

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing", "record_payments", "refund_payments"]
        CREATE_PERMS = ["record_payments"]
        SAVE_PERMS = ["record_payments"]
        CAN_CREATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["set_payment"]
        SEARCH_FIELDS = ["provider_ref", "reason", "account__name"]
        FILTER_RELATED = ["account__mode"]      # to leave out test money
        NO_SAVE_FIELDS = ["modified", "revision", "provider", "account", "payment", "provider_ref",
                          "kind", "amount", "taken_amount", "currency", "reason", "status",
                          "due_at", "opened_at", "closed_at"]
        GRAPHS = {
            "basic": {"fields": [
                "id", "uuid", "revision", "created", "account_id", "payment_id", "provider_id",
                "provider_ref", "kind", "amount", "taken_amount", "currency", "reason", "status",
                "due_at", "opened_at", "closed_at"]},
            "list": {
                "fields": [
                    "id", "uuid", "revision", "created", "account_id", "payment_id", "provider_id",
                    "provider_ref", "kind", "amount", "taken_amount", "currency", "reason",
                    "status", "due_at", "opened_at", "closed_at"],
                "graphs": {"account": "basic"}},
            "default": {
                "fields": [
                    "id", "uuid", "revision", "created", "modified", "provider_id", "provider_ref",
                    "kind", "amount", "taken_amount", "currency", "reason", "status", "due_at",
                    "opened_at", "closed_at"],
                "graphs": {"account": "basic", "payment": "basic"}},
        }

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related("account"))

    def on_action_set_payment(self, value):
        """Say which payment a returned bank transfer had paid. `payment` is its id."""
        from mojo.apps.billing.services import disputes, inputs
        fresh_auth.require_fresh(self.active_request, 900)
        disputes.set_payment(self, request=self.active_request, **inputs.action(value, "payment"))
        self.refresh_from_db()
