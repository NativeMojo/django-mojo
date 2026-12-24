from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from mojo.models import MojoModel
from .revisioned import CURRENCY, MAX_AMOUNT, MONEY, PAID_WITH, Revisioned, new_uuid

STATUSES = [
    ("created", "Created"), ("action_required", "Waiting for the customer"),
    ("submitted", "On its way"), ("unknown", "No answer yet"), ("held", "Held"),
    ("succeeded", "Succeeded"), ("failed", "Failed"), ("canceled", "Canceled")]
# These may still take money, so an invoice has at most one.
OPEN = ("created", "action_required", "submitted", "unknown", "held")
AUTOPAY = "autopay"         # `source` of a try the customer did not start
GUEST = "guest"             # `source` of a try from a pay link, by someone not signed in
STAFF = "staff"             # `source` of one paid with a bank transfer that had arrived already
SHOWN = {"submitted": "pending", "succeeded": "cleared", "failed": "failed", "canceled": "canceled"}


class PaymentAttempt(Revisioned, MojoModel):
    """One try at paying an invoice through a provider. It is not money: a
    `Payment` is created when the provider confirms it.

    `uuid` is our reference at the provider, and makes a repeated call safe.
    `revision` rises on every read, so an older answer cannot replace a newer
    one. Only services.attempts writes it. `source` is empty when a signed-in
    customer started it. `failure_code` is one of a provider's, or `action_required` when
    autopay met a bank that wants the customer.

    With `instructions_url` the customer pays by bank transfer. While that is waited for it
    is `action_required` until `expires_at`, and `received_amount` is what arrived so far.
    `customer` is whom the provider was asked to charge.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    invoice = models.ForeignKey("billing.Invoice", on_delete=models.PROTECT, related_name="+")
    provider = models.ForeignKey("billing.BillingProvider", on_delete=models.PROTECT, related_name="+")
    payment_method = models.ForeignKey("billing.PaymentMethod", null=True, blank=True,
                                       on_delete=models.PROTECT, related_name="+")
    customer = models.ForeignKey("billing.ProviderCustomer", null=True, blank=True,
                                 on_delete=models.PROTECT, related_name="+")
    amount = models.BigIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(MAX_AMOUNT)])
    currency = models.CharField(max_length=3, validators=CURRENCY)
    status = models.CharField(max_length=16, choices=STATUSES, default="created", db_index=True)
    provider_ref = models.CharField(max_length=255, blank=True, default="", db_index=True)
    failure_code = models.CharField(max_length=20, blank=True, default="")
    source = models.CharField(max_length=8, blank=True, default="")
    expires_at = models.DateTimeField()
    checked_at = models.DateTimeField(null=True, blank=True)
    instructions_url = models.CharField(max_length=500, blank=True, default="")
    received_amount = models.BigIntegerField(default=0, validators=MONEY)
    # What the customer paid with. `brand` is the card's or the bank's name. All of it is
    # empty when the provider does not say, and a bank transfer has only `paid_with`.
    paid_with = models.CharField(max_length=16, choices=PAID_WITH, blank=True, default="")
    brand = models.CharField(max_length=64, blank=True, default="")
    last4 = models.CharField(max_length=4, blank=True, default="")

    WAITS_FOR_TRANSFER = Q(status="action_required") & ~Q(instructions_url="")
    WAITS_FOR_RESULT = Q(status="held") | Q(source=AUTOPAY, status__in=("created", "unknown"))

    # From the last read, never stored: the page to send the customer to, or what the form on
    # the project's own page needs, its row in the provider's balance, and why an answer was
    # not used.
    _redirect_url = None
    _form = None
    _transaction_ref = ""
    _problem = ""

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["invoice"], condition=Q(status__in=OPEN), name="billing_attempt_open")]

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing", "record_payments"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["uuid", "provider_ref", "account__name"]
        NO_SAVE_FIELDS = [
            "modified", "revision", "account", "invoice", "provider", "payment_method", "amount",
            "currency", "status", "provider_ref", "failure_code", "source", "expires_at",
            "checked_at", "customer", "instructions_url", "received_amount", "paid_with", "brand",
            "last4", "payment"]
        GRAPHS = {
            "basic": {"fields": [
                "id", "uuid", "revision", "account_id", "invoice_id", "provider_id", "amount",
                "currency", "status", "failure_code", "source"]},
            "list": {
                "fields": [
                    "id", "uuid", "revision", "created", "account_id", "invoice_id",
                    "provider_id", "amount", "currency", "status", "provider_ref",
                    "failure_code", "source", "expires_at", "checked_at", "paid_with", "brand",
                    "last4"],
                "extra": [("bill_number", "invoice_number"), ("waiting_transfer", "transfer")],
                "graphs": {"account": "basic"}},
            "default": {
                "fields": [
                    "id", "uuid", "revision", "created", "modified", "account_id", "invoice_id",
                    "provider_id", "amount", "currency", "status", "provider_ref",
                    "failure_code", "source", "expires_at", "checked_at", "paid_with", "brand",
                    "last4"],
                "extra": [("bill_number", "invoice_number"), ("waiting_transfer", "transfer")],
                "graphs": {"payment_method": "default"}},
            "customer": {
                "fields": ["uuid", "amount", "currency", "paid_with", "brand", "last4"],
                "extra": [("customer_status", "status"), ("waiting_transfer", "transfer")]},
        }

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related("account__issuer", "invoice"))

    def bill_number(self):
        return self.invoice.number

    def is_open(self):
        return self.status in OPEN

    def waits_for_transfer(self):
        return self.status == "action_required" and self.instructions_url != ""

    def waiting_transfer(self):
        """Where to send a bank transfer, and what is missing. None when no transfer is
        waited for. Sent as `transfer`."""
        if not self.waits_for_transfer():
            return None
        return {"url": self.instructions_url,
                "waits_until": self.account.issuer.local_day(self.expires_at).isoformat(),
                "missing_amount": self.amount - self.received_amount}

    def customer_status(self):
        if self.status == "succeeded" and self.payment.state == "returned":
            return "returned"
        if self.waits_for_transfer():
            return "awaiting_transfer"
        return SHOWN.get(self.status, "waiting")
