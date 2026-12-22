from django.db import models

from mojo.models import MojoModel
from mojo.models.secrets import MojoSecrets


class OAuthConnection(MojoSecrets, MojoModel):
    """
    Links a MOJO user account to an external OAuth provider identity.

    Tokens stored in mojo_secrets. provider_uid is the stable ID from
    the provider (e.g. Google's 'sub' claim).

    One connection per (user, provider) pair.
    """

    PROVIDER_GOOGLE = "google"

    user = models.ForeignKey(
        "account.User",
        related_name="oauth_connections",
        on_delete=models.CASCADE,
    )
    provider = models.CharField(max_length=32, db_index=True)
    provider_uid = models.CharField(max_length=255, db_index=True)
    email = models.EmailField(blank=True, null=True, default=None)
    is_active = models.BooleanField(default=True, db_index=True)
    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        unique_together = [("provider", "provider_uid")]

    class RestMeta:
        VIEW_PERMS = ["owner", "manage_users", "users"]
        SAVE_PERMS = ["manage_users", "users"]
        CAN_DELETE = True
        OWNER_FIELD = "user"
        # OAuth connection ties an external identity to a local user — never
        # body-settable. Framework auto-stamps user from request.
        #
        # `provider`, `provider_uid` and `email` ARE the external identity:
        # sign-in resolves a provider account to this row's user by
        # (provider, provider_uid). SAVE_PERMS admits manage_users/users, so
        # a writable one let an admin re-point another user's connection at
        # their own provider account and sign in as that user. The OAuth
        # callback is the only writer; `is_active` stays writable.
        #
        # `secrets` / `mojo_secrets` hold the provider tokens; the REST save
        # would otherwise hand a posted `secrets` to MojoSecrets.set_secrets.
        NO_SAVE_FIELDS = ["user", "provider", "provider_uid", "email",
                          "secrets", "mojo_secrets", "secret"]
        NO_SHOW_FIELDS = ["mojo_secrets"]
        GRAPHS = {
            "default": {
                "fields": ["id", "provider", "email", "is_active", "created"],
            }
        }

    def _require_login_change(self):
        # How the account's owner signs in: see services/billing_access.py.
        from mojo.apps.account.services import billing_access
        billing_access.require_login_change(self.user, self.active_user)

    def on_rest_pre_save(self, changed_fields, created):
        if not created:
            self._require_login_change()

    def on_rest_delete(self, request):
        self._require_login_change()
        return super().on_rest_delete(request)

    def __str__(self):
        return f"{self.user.username} via {self.provider}"
