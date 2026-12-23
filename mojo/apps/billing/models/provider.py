from django.db import models
from django.db.models import Q

from mojo.apps.account.services import fresh_auth, group_hierarchy
from mojo.apps.billing.errors import BillingError
from mojo.models import MojoModel, MojoSecrets
from .revisioned import MODES, Revisioned, new_uuid


class BillingProvider(MojoSecrets, Revisioned, MojoModel):
    """An issuer's account at a payment provider, for live or for test money.

    `kind` names a module in services.providers. The keys are stored encrypted
    and are only written by services.keys. So is `public_key`, which is no secret: a
    page needs it to show the provider's payment form. `checked_through` is how far
    the daily check has come.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    uuid = models.CharField(max_length=32, unique=True, editable=False, default=new_uuid)
    issuer = models.ForeignKey("billing.IssuerProfile", on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=32)
    mode = models.CharField(max_length=8, choices=MODES)
    is_active = models.BooleanField(default=True)
    account_ref = models.CharField(max_length=255, blank=True, default="")
    public_key = models.CharField(max_length=255, blank=True, default="")
    checked_through = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["issuer", "mode"], condition=Q(is_active=True), name="billing_provider_active")]

    class RestMeta:
        VIEW_PERMS = ["view_billing", "manage_billing", "configure_billing"]
        CREATE_PERMS = ["configure_billing"]
        SAVE_PERMS = ["configure_billing"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["set_keys"]
        SEARCH_FIELDS = ["kind", "account_ref"]
        # MojoSecrets has set_secret and set_secrets, which the framework would
        # call for a posted `secret` or `secrets`.
        NO_SAVE_FIELDS = ["modified", "revision", "issuer", "kind", "mode", "account_ref",
                          "public_key", "checked_through", "secret", "secrets", "mojo_secrets"]
        GRAPHS = {
            "basic": {"fields": ["id", "uuid", "revision", "issuer_id", "kind", "mode", "is_active"]},
            "list": {
                "fields": ["id", "uuid", "revision", "created", "issuer_id", "kind", "mode",
                           "is_active", "account_ref", "public_key"],
                "extra": [("keys_are_set", "has_keys")]},
            "default": {
                "fields": ["id", "uuid", "revision", "created", "modified", "kind", "mode",
                           "is_active", "account_ref", "public_key", "checked_through"],
                "extra": [("keys_are_set", "has_keys"), ("can_do", "capabilities"),
                          ("webhook_address", "webhook_path")],
                "graphs": {"issuer": "basic"}},
        }

    def keys_are_set(self):
        return bool(self.get_secret("api_key"))

    def can_do(self):
        from mojo.apps.billing.services import providers
        return sorted(providers.find_class(self.kind).capabilities)

    def webhook_address(self):
        from mojo.helpers.request import API_ROOT
        return f"{API_ROOT}/billing/webhook/{self.uuid}"

    def lock_stored(self):
        return group_hierarchy.lock_rows(BillingProvider.objects.filter(pk=self.pk)).get()

    @classmethod
    def create_from_request(cls, request, **kwargs):
        from mojo.apps.billing.services import accounts, inputs
        data = inputs.only(request.DATA, "issuer", "kind", "mode", "is_active")
        issuer = accounts.find_issuer(data.get("issuer"))
        return super().create_from_request(
            request, issuer=issuer, kind=data.get("kind"), mode=data.get("mode"))

    def on_rest_pre_save(self, changed_fields, created):
        from mojo.apps.billing.services import keys, providers
        fresh_auth.require_fresh(self.active_request, 900)
        if created:
            providers.find_class(self.kind)
            keys.require_private_bodies()
        if self.is_active and BillingProvider.objects.exclude(pk=self.pk).filter(
                issuer=self.issuer_id, mode=self.mode, is_active=True).exists():
            raise BillingError("already_exists", "This issuer already has an active provider")

    def on_action_set_keys(self, value):
        from mojo.apps.billing.services import inputs, keys
        fresh_auth.require_fresh(self.active_request, 900)
        values = inputs.action(value, "api_key", "webhook_secret", "public_key")
        values.pop("key")       # sending it twice is refused by the revision
        keys.set_keys(self, request=self.active_request, **values)
        self.refresh_from_db()
