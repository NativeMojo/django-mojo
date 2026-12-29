from django.db import models
from django.db.models import Q

from mojo.apps.account.services import fresh_auth, group_hierarchy
from mojo.apps.billing.errors import BillingError
from mojo.models import MojoModel, MojoSecrets
from .revisioned import MODES, Revisioned


class AccountingConnection(MojoSecrets, Revisioned, MojoModel):
    """An issuer's books in one accounting system, for live or for test documents.

    `kind` names a connector in services.accounting. Documents recorded on or after
    `starts_on` are sent. Switched on again it goes on with the same row, so nothing
    is sent twice.

    Where staff sign in at the system itself, `company_ref` and `company_name` say which
    company they chose there, and its tokens are stored encrypted. `posts_to` has the
    accounts and products they chose in it. Such a connection starts switched off.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    issuer = models.ForeignKey("billing.IssuerProfile", on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=32)
    mode = models.CharField(max_length=8, choices=MODES)
    starts_on = models.DateField()
    is_active = models.BooleanField(default=True)
    company_ref = models.CharField(max_length=64, blank=True, default="")
    company_name = models.CharField(max_length=255, blank=True, default="")
    posts_to = models.JSONField(blank=True, default=dict)
    _chosen = None

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["issuer", "kind", "mode"], name="billing_accounting_once"),
            # Two businesses never post to one company.
            models.UniqueConstraint(fields=["kind", "mode", "company_ref"],
                                    condition=~Q(company_ref=""), name="billing_accounting_company"),
        ]

    class RestMeta:
        VIEW_PERMS = ["view_billing", "manage_billing", "configure_billing"]
        CREATE_PERMS = ["configure_billing"]
        SAVE_PERMS = ["configure_billing"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["connect"]
        SEARCH_FIELDS = ["kind", "company_name"]
        # MojoSecrets has set_secret and set_secrets, which the framework would
        # call for a posted `secret` or `secrets`.
        NO_SAVE_FIELDS = ["modified", "revision", "issuer", "kind", "mode", "company_ref",
                          "company_name", "secret", "secrets", "mojo_secrets"]
        GRAPHS = {
            "basic": {"fields": ["id", "revision", "issuer_id", "kind", "mode", "starts_on",
                                 "is_active"]},
            "list": {"fields": ["id", "revision", "created", "issuer_id", "kind", "mode",
                                "starts_on", "is_active", "company_name"]},
            "default": {
                "fields": ["id", "revision", "created", "modified", "kind", "mode", "starts_on",
                           "is_active", "company_ref", "company_name", "posts_to"],
                "extra": [("queue_counts", "queue"), ("is_connected", "is_connected"),
                          ("still_missing", "missing")],
                "graphs": {"issuer": "basic"}},
        }

    def queue_counts(self):
        from mojo.apps.billing.services.accounting import queue
        return queue.counts(self)

    def is_connected(self):
        """Whether staff are signed in there. Always, where nobody has to."""
        from mojo.apps.billing.services import accounting
        return not accounting.find_class(self.kind).needs_sign_in or bool(self.get_secret("refresh_token"))

    def still_missing(self):
        from mojo.apps.billing.services import accounting
        return accounting.find_class(self.kind)(mode=self.mode, row=self).missing()

    def lock_stored(self):
        return group_hierarchy.lock_rows(AccountingConnection.objects.filter(pk=self.pk)).get()

    def changed_from(self, stored):
        # A job may have saved new tokens since this copy was read. An edit never writes them.
        return [name for name in super().changed_from(stored) if name != "mojo_secrets"]

    def set_starts_on(self, value):
        # The framework would make it a moment in UTC, which can be the day before.
        from mojo.apps.billing.services import inputs
        self.starts_on = inputs.day(value, "starts_on")

    def set_posts_to(self, value):
        """Only the names that are sent change. on_rest_pre_save looks up what they may be."""
        from mojo.apps.billing.services import accounting, inputs
        self._chosen = inputs.only(value, *accounting.find_class(self.kind).posts_to)
        self.posts_to = {**self.posts_to, **self._chosen}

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
            if self._chosen:
                accounting.check_choices(self, self._chosen)
            if self.is_active and "is_active" in changed_fields:
                accounting.check_ready(self)
            return
        self.is_active = not accounting.connect(self).needs_sign_in
        if AccountingConnection.objects.filter(
                issuer=self.issuer_id, kind=self.kind, mode=self.mode).exists():
            raise BillingError("already_exists", "This issuer already has this connection")

    def on_action_connect(self, value):
        """The address where staff let billing into their company. It saves nothing, so it
        takes no request ID and no revision."""
        from mojo.apps.billing.services import inputs
        from mojo.apps.billing.services.accounting import quickbooks_sign_in
        fresh_auth.require_fresh(self.active_request, 900)
        data = quickbooks_sign_in.start(
            self, inputs.only(value, "return_url").get("return_url"), request=self.active_request)
        return {"status": True, "data": data}
