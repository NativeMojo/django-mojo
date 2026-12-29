from django.db import models

from mojo.models import MojoModel

STATUSES = [("unknown", "Unknown"), ("sent", "Sent"), ("failed", "Failed")]


class AccountingLink(models.Model, MojoModel):
    """One document at one accounting connection. The unique pair sends it once.

    `unknown` is being sent, or had no answer. `failed` was refused and waits for a
    person. `tried_at` is the last try, and for `sent` when it was sent. `retries` is how
    often a person let it go again.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    connection = models.ForeignKey("billing.AccountingConnection", on_delete=models.PROTECT,
                                   related_name="+")
    event = models.ForeignKey("billing.BillingEvent", on_delete=models.PROTECT, related_name="+")
    status = models.CharField(max_length=8, choices=STATUSES, default="unknown", db_index=True)
    remote_ref = models.CharField(max_length=255, blank=True, default="")
    error = models.CharField(max_length=255, blank=True, default="")
    tried_at = models.DateTimeField(null=True, blank=True)
    retries = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["connection", "event"], name="billing_accounting_link_once")]

    class RestMeta:
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_CREATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["retry", "retry_all", "set_customer", "booked"]
        SEARCH_FIELDS = ["remote_ref"]
        NO_SAVE_FIELDS = ["modified", "connection", "event", "status", "remote_ref", "error",
                          "tried_at", "retries"]
        GRAPHS = {
            "list": {
                "fields": ["id", "created", "connection_id", "status", "remote_ref", "error",
                           "tried_at"],
                "graphs": {"event": "document"}},
            "default": {
                "fields": ["id", "created", "modified", "connection_id", "status", "remote_ref",
                           "error", "tried_at", "retries"],
                "graphs": {"event": "document"}},
        }

    def __str__(self):
        return f"AccountingLink({self.pk})"

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(request, queryset.select_related(
            "event__account", "event__invoice", "event__payment"))

    def on_action_retry(self, value):
        from mojo.apps.billing.services.accounting import queue
        queue.retry(self)
        self.refresh_from_db()

    def on_action_retry_all(self, value):
        from mojo.apps.billing.services.accounting import queue
        queue.retry_all(self)
        self.refresh_from_db()

    def on_action_set_customer(self, value):
        from mojo.apps.billing.services import inputs
        from mojo.apps.billing.services.accounting import queue
        queue.set_customer(self, inputs.only(value, "name").get("name"), request=self.active_request)
        self.refresh_from_db()

    def on_action_booked(self, value):
        from mojo.apps.billing.services import inputs
        from mojo.apps.billing.services.accounting import queue
        queue.booked(self, inputs.only(value, "remote_ref").get("remote_ref", ""),
                     request=self.active_request)
        self.refresh_from_db()
