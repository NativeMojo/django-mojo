from django.db import models

from mojo.models import MojoModel

# The events that send an email, and which one. services.notices says when.
KINDS = {
    "invoice.issued": "invoice", "invoice.send_requested": "invoice",
    "payment.cleared": "receipt", "payment.failed": "payment_failed",
    "payment.action_required": "payment_failed", "payment.returned": "payment_failed",
    "autopay.failed": "payment_failed", "refund.succeeded": "refund",
    "account.reminder_due": "reminder", "subscription.renewal_notice": "renewal",
    "subscription.change_scheduled": "plan_change"}


class Notice(models.Model, MojoModel):
    """One email about one event to one address. It is written before the email goes out.

    Without `sent_at` nobody knows whether it arrived, so it is never sent again
    by itself. `invoice` is empty when it is about several invoices, or none.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    event = models.ForeignKey("billing.BillingEvent", on_delete=models.PROTECT, related_name="+")
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    invoice = models.ForeignKey("billing.Invoice", null=True, blank=True,
                                on_delete=models.PROTECT, related_name="+")
    recipient = models.EmailField()
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["event", "recipient"], name="billing_notice_once")]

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
        SEARCH_FIELDS = ["recipient", "account__name"]
        NO_SAVE_FIELDS = ["modified", "event", "account", "invoice", "recipient", "sent_at"]
        GRAPHS = {
            "default": {
                "fields": ["id", "created", "recipient", "sent_at", "account_id", "invoice_id"],
                "extra": [("shown_kind", "kind"), ("shown_status", "status"),
                          ("bill_number", "invoice_number")],
                "graphs": {"account": "basic"}},
        }

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related("account", "invoice", "event"))

    def shown_kind(self):
        """Sent as `kind`: `invoice`, `receipt`, `payment_failed`, `refund`, `reminder`,
        `renewal` or `plan_change`."""
        return KINDS[self.event.kind]

    def shown_status(self):
        """Sent as `status`."""
        return "sent" if self.sent_at else "unknown"

    def bill_number(self):
        return self.invoice and self.invoice.number
