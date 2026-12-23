from django.db import models

from mojo.apps.account.services import fresh_auth
from mojo.models import MojoModel
from .revisioned import CURRENCY, MONEY, Revisioned

STATES = [("waiting", "Waits for the goods"), ("credited", "Credited"), ("canceled", "Canceled"),
          ("closed", "Closed")]


class CreditRefund(Revisioned, MojoModel):
    """A part of an invoice that is credited and sent back to what paid it, as one step.

    `lines` and both amounts are what was asked for, and what a second person approved.
    `refund_amount` is lower than `credit_amount` when a part was paid by check or as
    goodwill, or was never paid. While it is `waiting` nothing has moved. `closed` is one
    whose refund failed and that nobody tries again. Only services.credit_refunds writes it.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    invoice = models.ForeignKey("billing.Invoice", on_delete=models.PROTECT, related_name="+")
    currency = models.CharField(max_length=3, validators=CURRENCY)
    lines = models.JSONField(blank=True, default=list)
    credit_amount = models.BigIntegerField(default=0, validators=MONEY)
    refund_amount = models.BigIntegerField(default=0, validators=MONEY)
    reason = models.CharField(max_length=500)
    customer_note = models.TextField(blank=True, default="")
    state = models.CharField(max_length=8, choices=STATES, default="waiting", db_index=True)
    credit_note = models.OneToOneField("billing.CreditNote", null=True, blank=True,
                                       on_delete=models.PROTECT, related_name="+")

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing", "refund_payments"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing", "refund_payments"]      # each action checks its own
        CREDIT_PERMS = ["manage_billing"]
        REFUND_PERMS = ["refund_payments"]
        CAN_CREATE = False          # the invoice's `credit_refund` action makes it
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["go_ahead", "retry", "cancel"]
        SEARCH_FIELDS = ["reason", "invoice__number", "account__name"]
        FILTER_RELATED = ["account__mode"]      # to leave out test money
        NO_SAVE_FIELDS = ["modified", "revision", "account", "invoice", "currency", "lines",
                          "credit_amount", "refund_amount", "reason", "customer_note", "state",
                          "credit_note", "refunds"]
        GRAPHS = {
            "basic": {
                "fields": ["id", "revision", "created", "account_id", "invoice_id",
                           "credit_amount", "refund_amount", "currency", "reason",
                           "credit_note_id"],
                "extra": [("shown_status", "status")]},
            "list": {
                "fields": ["id", "revision", "created", "account_id", "invoice_id",
                           "credit_amount", "refund_amount", "currency", "reason",
                           "credit_note_id"],
                "extra": [("shown_status", "status"), ("bill_number", "invoice_number")],
                "graphs": {"account": "basic"}},
            "default": {
                "fields": ["id", "revision", "created", "modified", "invoice_id", "lines",
                           "credit_amount", "refund_amount", "currency", "reason",
                           "customer_note"],
                "extra": [("shown_status", "status"), ("bill_number", "invoice_number")],
                "graphs": {"account": "basic", "credit_note": "basic", "refunds": "basic"}},
        }

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(
            request, queryset.select_related("account", "invoice").prefetch_related("refunds"))

    def bill_number(self):
        return self.invoice.number

    def failed_refunds(self):
        """For each payment that nothing was sent back of, the last refund that failed."""
        tries = {}
        for row in sorted(self.refunds.all(), key=lambda row: row.pk):
            tries.setdefault(row.payment_id, []).append(row)
        return [rows[-1] for rows in tries.values() if all(row.status == "failed" for row in rows)]

    def shown_status(self):
        """Sent as `status`. Once credited it says how the refund is doing."""
        if self.state != "credited":
            return self.state
        if self.failed_refunds():
            return "refund_failed"
        is_over = all(row.status in ("succeeded", "failed") for row in self.refunds.all())
        return "refunded" if is_over else "refunding"

    def _run_action(self, call, value, perms, *names):
        from mojo.apps.billing.services import attempts, inputs
        for each in perms:
            self.rest_check_permission_or_raise(self.active_request, each, self)
        if "REFUND_PERMS" in perms:
            fresh_auth.require_fresh(self.active_request, 900)
        values = inputs.action(value, *names)
        values.pop("key")       # a repeat is answered from the row's own state
        attempts.run(lambda: call(self, request=self.active_request, **values))
        self.refresh_from_db()

    def on_action_go_ahead(self, value):
        """The goods are back."""
        from mojo.apps.billing.services import credit_refunds
        self._run_action(credit_refunds.go_ahead, value, ("CREDIT_PERMS", "REFUND_PERMS"))

    def on_action_retry(self, value):
        """Send again what failed. The credit note stays as it is."""
        from mojo.apps.billing.services import credit_refunds
        self._run_action(credit_refunds.retry, value, ("REFUND_PERMS",))

    def on_action_cancel(self, value):
        """Drop one that waits, or stop trying one whose refund failed."""
        from mojo.apps.billing.services import credit_refunds
        self._run_action(credit_refunds.cancel, value, ("CREDIT_PERMS",), "reason")
