from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from mojo.models import MojoModel
from .revisioned import CURRENCY, MAX_AMOUNT, Revisioned, new_uuid

STATUSES = [("created", "Not confirmed yet"), ("submitted", "On its way"),
            ("action_required", "Waiting for the customer"), ("succeeded", "Succeeded"),
            ("failed", "Failed")]


class Refund(Revisioned, MojoModel):
    """Money sent back from an online payment. `uuid` is our reference at the provider.

    The money is off the payment from the start, and back on it only when the refund
    `failed`. That can still happen weeks after it `succeeded`. With `action_required` the
    customer has to tell the provider where to send it. `source` `provider` is one that was
    made at the provider, not here. Only services.refunds writes it.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    payment = models.ForeignKey("billing.Payment", on_delete=models.PROTECT, related_name="refunds")
    amount = models.BigIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(MAX_AMOUNT)])
    currency = models.CharField(max_length=3, validators=CURRENCY)
    reason = models.CharField(max_length=500, blank=True, default="")
    source = models.CharField(
        max_length=8, choices=[("staff", "Staff"), ("provider", "Provider")], default="staff")
    status = models.CharField(max_length=16, choices=STATUSES, default="created", db_index=True)
    provider_ref = models.CharField(max_length=255, blank=True, default="", db_index=True)
    failure_code = models.CharField(max_length=20, blank=True, default="")
    # Only on one that was made together with a credit note.
    credit_refund = models.ForeignKey("billing.CreditRefund", null=True, blank=True,
                                      on_delete=models.PROTECT, related_name="refunds")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["payment", "provider_ref"],
                                    condition=~Q(provider_ref=""), name="billing_refund_ref"),
            models.CheckConstraint(condition=Q(amount__gt=0), name="billing_refund_amount"),
        ]

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing", "record_payments", "refund_payments"]
        CREATE_PERMS = ["refund_payments"]
        SAVE_PERMS = ["refund_payments"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["provider_ref", "reason", "account__name"]
        FILTER_RELATED = ["account__mode"]      # to leave out test money
        NO_SAVE_FIELDS = ["modified", "revision", "account", "payment", "amount", "currency",
                          "reason", "source", "status", "provider_ref", "failure_code",
                          "credit_refund"]
        GRAPHS = {
            "basic": {"fields": [
                "id", "uuid", "revision", "created", "account_id", "payment_id", "amount",
                "currency", "reason", "source", "status", "provider_ref", "failure_code",
                "credit_refund_id"]},
            "list": {
                "fields": [
                    "id", "uuid", "revision", "created", "account_id", "payment_id", "amount",
                    "currency", "reason", "source", "status", "provider_ref", "failure_code",
                    "credit_refund_id"],
                "graphs": {"account": "basic"}},
            "default": {
                "fields": [
                    "id", "uuid", "revision", "created", "modified", "amount", "currency",
                    "reason", "source", "status", "provider_ref", "failure_code",
                    "credit_refund_id"],
                "graphs": {"account": "basic", "payment": "basic"}},
        }

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related("account"))
