from django.db import models

from mojo.models import MojoModel


class Passkey(MojoModel, models.Model):
    """
    FIDO2 / WebAuthn credential bound to a user.

    Simple model:
    - User can have multiple passkeys for different portals (different rp_id)
    - rp_id is derived from the origin hostname during registration
    - Challenges are stored in Redis (not in database)
    """

    user = models.ForeignKey(
        "account.User",
        related_name="passkeys",
        on_delete=models.CASCADE,
    )
    token = models.TextField(
        help_text="Base64url encoded AttestedCredentialData payload"
    )
    credential_id = models.CharField(max_length=255, unique=True)
    rp_id = models.CharField(
        max_length=255,
        db_index=True,
        help_text="Relying Party ID (hostname of the portal)",
    )
    is_enabled = models.BooleanField(default=True, db_index=True)
    sign_count = models.BigIntegerField(default=0)
    transports = models.JSONField(default=list, blank=True)
    friendly_name = models.CharField(max_length=255, null=True, blank=True)
    aaguid = models.CharField(max_length=36, null=True, blank=True)

    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)
    last_used = models.DateTimeField(null=True, blank=True, default=None)

    class Meta:
        indexes = [
            models.Index(fields=["user", "rp_id", "is_enabled"]),
        ]

    class RestMeta:
        SENSITIVE_FIELDS = ['token']
        VIEW_PERMS = ["owner", "manage_users", "users"]
        SAVE_PERMS = ["owner", "manage_users", "users"]
        DELETE_PERMS = ["owner", "manage_users", "users"]
        CAN_DELETE = True
        OWNER_FIELD = "user"
        UNIQUE_LOOKUP = ["credential_id"]
        NO_SHOW_FIELDS = ["token"]
        NO_SAVE_FIELDS = [
            "token",
            "credential_id",
            "rp_id",
            "sign_count",
            "transports",
            "aaguid",
            "created",
            "modified",
            "last_used",
            "user",
        ]
        SEARCH_FIELDS = ["friendly_name", "credential_id"]
        GRAPHS = {
            "basic": {
                "fields": [
                    "id",
                    "friendly_name",
                    "credential_id",
                    "rp_id",
                    "is_enabled",
                    "last_used",
                    "created",
                ]
            },
            "default": {
                "fields": [
                    "id",
                    "friendly_name",
                    "credential_id",
                    "rp_id",
                    "is_enabled",
                    "sign_count",
                    "transports",
                    "aaguid",
                    "last_used",
                    "created",
                    "modified",
                ],
                "graphs": {"user": "basic"},
            },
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
        name = self.friendly_name or self.credential_id[:8]
        return f"{self.user.username} - {name} ({self.rp_id})"
