from django.db import models

from mojo.models import MojoModel
from .revisioned import MONEY, Revisioned, new_uuid

STATES = [("unpaid", "Waits for payment"), ("waiting", "Waits for the next period"),
          ("done", "Started"), ("canceled", "Canceled")]


class SubscriptionChange(Revisioned, MojoModel):
    """One request to change or end some of an account's subscriptions. All or nothing.

    Each of them has a row in `items`. While it is `unpaid` it is an offer: nothing has
    changed, and it starts when `invoice` is paid. It is `waiting` as long as one of its
    items still has to start, and `canceled` when none ever did. `credit_amount` is what a
    lower plan gave back before its period ended. `by_customer` marks one that a customer
    asked for: they can undo no other. Only services.changes, offers and plan_changes write it.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    by_customer = models.BooleanField(default=False)
    state = models.CharField(max_length=8, choices=STATES, default="waiting", db_index=True)
    invoice = models.OneToOneField("billing.Invoice", null=True, blank=True,
                                   on_delete=models.PROTECT, related_name="+")
    credit_amount = models.BigIntegerField(default=0, validators=MONEY)
    reason = models.CharField(max_length=500, blank=True, default="")

    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["undo"]
        SEARCH_FIELDS = ["reason", "account__name"]
        NO_SAVE_FIELDS = ["modified", "revision", "account", "by_customer", "state", "invoice",
                          "credit_amount", "reason", "items"]
        GRAPHS = {
            "basic": {
                "fields": ["id", "uuid", "revision", "created", "account_id", "by_customer",
                           "state", "invoice_id", "credit_amount", "reason"]},
            "list": {
                "fields": ["id", "uuid", "revision", "created", "account_id", "by_customer",
                           "state", "invoice_id", "credit_amount", "reason"],
                "extra": ["counts", "groups", "expires_at"],
                "graphs": {"account": "basic"}},
            "default": {
                "fields": ["id", "uuid", "revision", "created", "modified", "by_customer", "state",
                           "invoice_id", "credit_amount", "reason"],
                "extra": ["counts", "groups", "expires_at"],
                "graphs": {"account": "basic"}},
            "customer": {
                "fields": ["uuid", "revision", "created", "by_customer", "state"],
                "extra": ["counts", "groups", "expires_at", "pay_invoice"]},
        }

    def counts(self):
        """How many of its subscriptions are in each state."""
        states = [item.state for item in self._rows()]
        return {state: states.count(state) for state in sorted(set(states))}

    def groups(self):
        """The same change of many subscriptions as one row."""
        from mojo.apps.billing.services import changes
        return changes.groups(self._rows())

    def _rows(self):
        rows = self.items.all()
        is_loaded = "items" in getattr(self, "_prefetched_objects_cache", {})      # see for_list
        return rows if is_loaded else rows.prefetch_related("plan", "old_plan")

    def expires_at(self):
        """Until when an offer can be paid, in seconds as the invoice's `pay_by` is sent."""
        until = self.invoice and self.invoice.pay_by
        return until and int(until.timestamp())

    def pay_invoice(self):
        """The uuid of what the customer must pay to start it."""
        return self.invoice.uuid if self.state == "unpaid" else None

    @classmethod
    def for_list(cls, rows):
        """With all that the graphs read, so that a list takes no query per row."""
        return rows.select_related("account", "invoice").prefetch_related(
            "items__plan", "items__old_plan")

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, cls.for_list(queryset))

    @classmethod
    def create_from_request(cls, request, **kwargs):
        """`when` is `now` or `next_period`. Without it each one starts by the usual rules."""
        from mojo.apps.billing.services import approvals, attempts, inputs
        account = inputs.account(request, cls)
        data = inputs.only(request.DATA, "account", "idempotency_key", "changes", "when", "reason",
                           "version")
        key = data.pop("idempotency_key", None)
        data.pop("account")
        return attempts.run(lambda: approvals.run_or_ask(
            request, "subscription_change", account, key, **data))

    def on_action_undo(self, value):
        """Take back what has not started."""
        from mojo.apps.billing.services import attempts, inputs, plan_changes
        values = inputs.action(value, "reason")
        attempts.run(lambda: plan_changes.undo(self, request=self.active_request, **values))
        self.refresh_from_db()
