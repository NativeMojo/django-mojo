from django.db import models
from django.db.models import Q

from mojo.apps.account.services import fresh_auth, group_hierarchy
from mojo.helpers import dates
from mojo.models import MojoModel
from .event import name_of
from .issuer import IssuerProfile
from .revisioned import CURRENCY, Revisioned

KINDS = [
    ("manual_payment", "Manual payment"), ("goodwill", "Goodwill credit"),
    ("payment_return", "Returned payment"), ("refund", "Refund"), ("credit_note", "Credit note"),
    ("credit_refund", "Credit and refund"),
    ("discount", "Discount"), ("pending_item", "Charge for the next invoice"),
    ("invoice_issue", "Issue an invoice"), ("subscription_change", "Lower a plan early"),
    ("limit_change", "Approval limit"),
]
STATES = [("waiting", "Waiting"), ("approved", "Approved"), ("rejected", "Rejected"),
          ("failed", "Failed")]


class ApprovalRequest(Revisioned, MojoModel):
    """A money call that waits for a second person. Nothing has moved yet.

    `values` is the input of the call, which runs again when it is approved.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    issuer = models.ForeignKey("billing.IssuerProfile", on_delete=models.PROTECT, related_name="+")
    account = models.ForeignKey("billing.BillingAccount", null=True, blank=True,
                                on_delete=models.PROTECT, related_name="+")
    invoice = models.ForeignKey("billing.Invoice", null=True, blank=True,
                                on_delete=models.PROTECT, related_name="+")
    payment = models.ForeignKey("billing.Payment", null=True, blank=True,
                                on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=20, choices=KINDS, db_index=True)
    values = models.JSONField(blank=True, default=dict)
    amount = models.BigIntegerField(null=True, blank=True)
    refund_amount = models.BigIntegerField(null=True, blank=True)     # of a `credit_refund`
    currency = models.CharField(max_length=3, blank=True, default="", validators=CURRENCY)
    reason = models.CharField(max_length=500, blank=True, default="")
    state = models.CharField(max_length=8, choices=STATES, default="waiting", db_index=True)
    expires_at = models.DateTimeField(db_index=True)
    requested_by = models.ForeignKey("account.User", null=True, blank=True,
                                     on_delete=models.SET_NULL, related_name="+")
    requested_actor = models.JSONField(blank=True, default=dict)
    decided_by = models.ForeignKey("account.User", null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    decided_actor = models.JSONField(blank=True, default=dict)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_reason = models.CharField(max_length=500, blank=True, default="")
    error = models.CharField(max_length=500, blank=True, default="")
    result_id = models.BigIntegerField(null=True, blank=True)
    request_key = models.CharField(max_length=32, null=True, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["account", "request_key"], condition=Q(request_key__isnull=False),
            name="billing_approval_request")]

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing", "record_payments", "refund_payments",
                      "approve_money"]
        CREATE_PERMS = ["approve_money"]
        SAVE_PERMS = ["approve_money"]
        CAN_CREATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["approve", "reject"]
        SEARCH_FIELDS = ["kind", "reason", "account__name"]
        SENSITIVE_FIELDS = ["request_key", "fingerprint"]
        NO_SAVE_FIELDS = [
            "modified", "revision", "issuer", "account", "invoice", "payment", "kind", "values",
            "amount", "refund_amount", "currency", "reason", "state", "expires_at", "requested_by",
            "requested_actor", "decided_by", "decided_actor", "decided_at", "decision_reason",
            "error", "result_id", "request_key", "fingerprint"]
        GRAPHS = {
            "basic": {
                "fields": ["id", "revision", "issuer_id", "account_id", "invoice_id", "payment_id",
                           "kind", "amount", "refund_amount", "currency", "expires_at",
                           "requested_by_id"],
                "extra": [("shown_status", "status")]},
            "list": {
                "fields": ["id", "revision", "created", "issuer_id", "account_id", "invoice_id",
                           "payment_id", "kind", "amount", "refund_amount", "currency", "reason",
                           "expires_at",
                           "requested_by_id", "decided_by_id", "decided_at"],
                "extra": [("shown_status", "status"), ("bill_number", "invoice_number"),
                          ("asked_by", "requested_by_name"), ("settled_by", "decided_by_name")],
                "graphs": {"account": "name"}},      # `approve_money` reads no accounts
            "default": {
                "fields": ["id", "revision", "created", "modified", "account_id", "invoice_id",
                           "payment_id", "kind", "values", "amount", "refund_amount", "currency",
                           "reason",
                           "expires_at", "requested_by_id", "requested_actor", "decided_by_id",
                           "decided_actor", "decided_at", "decision_reason", "error", "result_id"],
                "extra": [("shown_status", "status"), ("bill_number", "invoice_number"),
                          ("asked_by", "requested_by_name"), ("settled_by", "decided_by_name")],
                "graphs": {"issuer": "basic"}},
        }

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related(
            "account", "invoice", "requested_by", "decided_by"))

    def lock_stored(self):
        """The row as stored, under the lock its call takes."""
        if self.account_id:
            super().lock_stored()
        else:
            group_hierarchy.lock_rows(IssuerProfile.objects.filter(pk=self.issuer_id)).get()
        return ApprovalRequest.objects.select_related(
            "issuer", "account", "invoice", "payment").get(pk=self.pk)

    def shown_status(self):
        """Sent as `status`. A request nobody decided in time shows as expired."""
        if self.state == "waiting" and self.expires_at <= dates.utcnow():
            return "expired"
        return self.state

    def bill_number(self):
        return self.invoice and self.invoice.number

    def asked_by(self):
        return name_of(self.requested_by, self.requested_actor)

    def settled_by(self):
        return name_of(self.decided_by, self.decided_actor)

    def _decide(self, call, value, *names):
        from mojo.apps.billing.services import attempts, inputs
        fresh_auth.require_fresh(self.active_request, 900)
        values = inputs.action(value, *names)
        values.pop("key")       # a repeat is answered from the row's own state
        attempts.run(lambda: call(self, self.active_request, **values))
        self.refresh_from_db()

    def on_action_approve(self, value):
        from mojo.apps.billing.services import approvals
        self._decide(approvals.approve, value)

    def on_action_reject(self, value):
        from mojo.apps.billing.services import approvals
        self._decide(approvals.reject, value, "reason")
