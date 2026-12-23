from django.db import models

from mojo.apps.account.services import fresh_auth, group_hierarchy
from mojo.apps.billing.errors import BillingError
from mojo.models import MojoModel
from .revisioned import MODES, Revisioned


class AccountingConnection(Revisioned, MojoModel):
    """An issuer's books in one accounting system, for live or for test documents.

    `kind` names a connector in services.accounting. Documents recorded on or after
    `starts_on` are sent. Switched on again it goes on with the same row, so nothing
    is sent twice.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    issuer = models.ForeignKey("billing.IssuerProfile", on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=32)
    mode = models.CharField(max_length=8, choices=MODES)
    starts_on = models.DateField()
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["issuer", "kind", "mode"], name="billing_accounting_once")]

    class RestMeta:
        VIEW_PERMS = ["view_billing", "manage_billing", "configure_billing"]
        CREATE_PERMS = ["configure_billing"]
        SAVE_PERMS = ["configure_billing"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["kind"]
        NO_SAVE_FIELDS = ["modified", "revision", "issuer", "kind", "mode"]
        GRAPHS = {
            "basic": {"fields": ["id", "revision", "issuer_id", "kind", "mode", "starts_on",
                                 "is_active"]},
            "list": {"fields": ["id", "revision", "created", "issuer_id", "kind", "mode",
                                "starts_on", "is_active"]},
            "default": {
                "fields": ["id", "revision", "created", "modified", "kind", "mode", "starts_on",
                           "is_active"],
                "extra": [("queue_counts", "queue")],
                "graphs": {"issuer": "basic"}},
        }

    def queue_counts(self):
        from mojo.apps.billing.services.accounting import queue
        return queue.counts(self)

    def lock_stored(self):
        return group_hierarchy.lock_rows(AccountingConnection.objects.filter(pk=self.pk)).get()

    def set_starts_on(self, value):
        # The framework would make it a moment in UTC, which can be the day before.
        from mojo.apps.billing.services import inputs
        self.starts_on = inputs.day(value, "starts_on")

    @classmethod
    def create_from_request(cls, request, **kwargs):
        from mojo.apps.billing.services import accounts, inputs
        data = inputs.only(request.DATA, "issuer", "kind", "mode", "starts_on")
        return super().create_from_request(
            request, issuer=accounts.find_issuer(data.get("issuer")), kind=data.get("kind"),
            mode=data.get("mode"), starts_on=inputs.day(data.get("starts_on"), "starts_on"))

    def on_rest_pre_save(self, changed_fields, created):
        from mojo.apps.billing.services import accounting
        fresh_auth.require_fresh(self.active_request, 900)
        if not created:
            return
        accounting.connect(self)
        if AccountingConnection.objects.filter(
                issuer=self.issuer_id, kind=self.kind, mode=self.mode).exists():
            raise BillingError("already_exists", "This issuer already has this connection")
