from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q

from mojo.apps.account.services import fresh_auth
from mojo.models import MojoModel
from .revisioned import CURRENCY, MAX_AMOUNT, MONEY, Revisioned, new_uuid

# `goodwill` is credit the business gives. Nobody paid it, so it is never income.
# `card` comes only from a provider.
METHODS = [("bank", "Bank"), ("check", "Check"), ("cash", "Cash"), ("other", "Other"),
           ("goodwill", "Goodwill"), ("card", "Card")]
STATES = [("cleared", "Cleared"), ("returned", "Returned")]


class Payment(Revisioned, MojoModel):
    """Money received from an account.

    What is not allocated to an invoice stays in `unused_amount` and is the
    account's credit. `refunded_amount` was sent back, and `returned_amount` was taken
    back by a bank or by staff. What it paid beyond the money that is left is
    `shortfall_amount`. Only services.ledger writes these.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    method_kind = models.CharField(max_length=8, choices=METHODS)
    amount = models.BigIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(MAX_AMOUNT)])
    unused_amount = models.BigIntegerField(default=0, validators=MONEY)
    refunded_amount = models.BigIntegerField(default=0, validators=MONEY)
    returned_amount = models.BigIntegerField(default=0, validators=MONEY)
    shortfall_amount = models.BigIntegerField(default=0, validators=MONEY)
    currency = models.CharField(max_length=3, validators=CURRENCY)
    state = models.CharField(max_length=8, choices=STATES, default="cleared", db_index=True)
    reference = models.CharField(max_length=128, blank=True, default="", db_index=True)
    received_on = models.DateField(db_index=True)
    hold_until = models.DateTimeField(null=True, blank=True)
    # Only on money that came through a provider.
    attempt = models.OneToOneField("billing.PaymentAttempt", null=True, blank=True,
                                   on_delete=models.PROTECT, related_name="payment")
    provider_ref = models.CharField(max_length=255, blank=True, default="", db_index=True)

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
        SEARCH_FIELDS = ["reference", "provider_ref", "account__name"]
        FILTER_RELATED = ["account__mode"]      # to leave out test money
        NO_SAVE_FIELDS = [
            "modified", "revision", "account", "method_kind", "amount", "unused_amount",
            "refunded_amount", "returned_amount", "shortfall_amount",
            "currency", "state", "reference", "received_on", "hold_until", "attempt",
            "provider_ref", "allocations", "refunds", "disputes"]
        GRAPHS = {
            "basic": {"fields": [
                "id", "uuid", "revision", "account_id", "method_kind", "amount", "unused_amount",
                "refunded_amount", "returned_amount", "shortfall_amount",
                "currency", "state", "reference", "received_on", "hold_until", "attempt_id",
                "provider_ref"]},
            "list": {
                "fields": [
                    "id", "uuid", "revision", "created", "account_id", "method_kind", "amount",
                    "unused_amount", "refunded_amount", "returned_amount", "shortfall_amount",
                    "currency", "state", "reference", "received_on",
                    "hold_until", "attempt_id", "provider_ref"],
                "graphs": {"account": "basic"}},
            "default": {
                "fields": [
                    "id", "uuid", "revision", "created", "modified", "method_kind", "amount",
                    "unused_amount", "refunded_amount", "returned_amount", "shortfall_amount",
                    "currency", "state", "reference", "received_on",
                    "hold_until", "attempt_id", "provider_ref"],
                "graphs": {"account": "basic", "allocations": "default", "refunds": "basic",
                           "disputes": "basic"}},
        }

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related("account"))

    @classmethod
    def create_from_request(cls, request, **kwargs):
        from mojo.apps.billing.services import approvals, attempts, inputs
        account = inputs.account(request, cls)
        fresh_auth.require_fresh(request, 900)
        data = inputs.only(request.DATA, "account", "expected_revision", "idempotency_key",
                           "amount", "method_kind", "received_on", "reference", "hold_until",
                           "invoices", "reason")
        kind = "goodwill" if data.get("method_kind") == "goodwill" else "manual_payment"
        key = inputs.request_key(data.get("idempotency_key"))
        revision = inputs.revision(data.get("expected_revision"))
        return attempts.run(lambda: approvals.run_or_ask(
            request, kind, account, key, revision,
            amount=data.get("amount"), method_kind=data.get("method_kind"),
            received_on=data.get("received_on"), invoices=data.get("invoices") or [],
            reference=data.get("reference", ""), hold_until=data.get("hold_until"),
            reason=data.get("reason", "")))

    def on_action_return_payment(self, value):
        from mojo.apps.billing.services import approvals, inputs
        fresh_auth.require_fresh(self.active_request, 900)
        approvals.run_or_ask(self.active_request, "payment_return", self,
                             **inputs.action(value, "reason"))
        self.refresh_from_db()
