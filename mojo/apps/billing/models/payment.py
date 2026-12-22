from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q

from mojo.apps.account.services import fresh_auth
from mojo.models import MojoModel
from .revisioned import CURRENCY, MAX_AMOUNT, MONEY, Revisioned, new_uuid

METHODS = [("bank", "Bank"), ("check", "Check"), ("cash", "Cash"), ("other", "Other")]
STATES = [("cleared", "Cleared"), ("returned", "Returned")]


class Payment(Revisioned, MojoModel):
    """Money received from an account.

    What is not allocated to an invoice stays in `unused_amount` and is the
    account's credit. Only services.ledger writes it.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    method_kind = models.CharField(max_length=8, choices=METHODS)
    amount = models.BigIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(MAX_AMOUNT)])
    unused_amount = models.BigIntegerField(default=0, validators=MONEY)
    currency = models.CharField(max_length=3, validators=CURRENCY)
    state = models.CharField(max_length=8, choices=STATES, default="cleared", db_index=True)
    reference = models.CharField(max_length=128, blank=True, default="", db_index=True)
    received_on = models.DateField(db_index=True)
    hold_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0, amount__lte=MAX_AMOUNT),
                                   name="billing_payment_amount"),
            models.CheckConstraint(condition=Q(unused_amount__gte=0, unused_amount__lte=F("amount")),
                                   name="billing_payment_unused"),
        ]

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing", "record_payments"]
        CREATE_PERMS = ["record_payments"]
        SAVE_PERMS = ["record_payments"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["return_payment"]
        SEARCH_FIELDS = ["reference"]
        NO_SAVE_FIELDS = [
            "modified", "revision", "account", "method_kind", "amount", "unused_amount",
            "currency", "state", "reference", "received_on", "hold_until", "allocations"]
        GRAPHS = {
            "basic": {"fields": [
                "id", "uuid", "revision", "account_id", "method_kind", "amount", "unused_amount",
                "currency", "state", "reference", "received_on", "hold_until"]},
            "list": {
                "fields": [
                    "id", "uuid", "revision", "created", "account_id", "method_kind", "amount",
                    "unused_amount", "currency", "state", "reference", "received_on",
                    "hold_until"],
                "graphs": {"account": "basic"}},
            "default": {
                "fields": [
                    "id", "uuid", "revision", "created", "modified", "method_kind", "amount",
                    "unused_amount", "currency", "state", "reference", "received_on",
                    "hold_until"],
                "graphs": {"account": "basic", "allocations": "default"}},
        }

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related("account"))

    @classmethod
    def create_from_request(cls, request, **kwargs):
        from mojo.apps.billing.models import BillingAccount
        from mojo.apps.billing.services import inputs, payments
        data = request.DATA
        account = BillingAccount.get_instance_or_404(inputs.pk(data.get("account")))
        # The framework only checked the group in the request, not the account's.
        cls.rest_check_permission_or_raise(request, "CREATE_PERMS", cls(account=account))
        fresh_auth.require_fresh(request, 900)
        data = inputs.only(data, "account", "expected_revision", "idempotency_key", "amount",
                           "method_kind", "received_on", "reference", "hold_until", "invoices",
                           create=True)
        return payments.record_payment(
            account, data.get("amount"), data.get("method_kind"), data.get("received_on"),
            inputs.request_key(data.get("idempotency_key")), invoices=data.get("invoices") or (),
            reference=data.get("reference", ""), hold_until=data.get("hold_until"),
            expected_revision=inputs.revision(data.get("expected_revision")), request=request)

    def on_action_return_payment(self, value):
        from mojo.apps.billing.services import inputs, payments
        fresh_auth.require_fresh(self.active_request, 900)
        payments.return_payment(self, request=self.active_request, **inputs.action(value, "reason"))
        self.refresh_from_db()
