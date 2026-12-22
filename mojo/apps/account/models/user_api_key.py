import datetime as _dt
import secrets as _secrets
from django.db import models
from django.utils import timezone
from objict import objict
from mojo.models import MojoModel
from mojo.models.secrets import MojoSecrets
from mojo.helpers import dates
from mojo.helpers.settings import settings
from mojo.apps.account.utils.jwtoken import JWToken


# Same floor as ApiKey (mojo/apps/account/models/api_key.py, #6565): last_used
# is rewritten at most this often, not on every authenticated request.
API_KEY_TOUCH_SECONDS = settings.get_static("API_KEY_TOUCH_SECONDS", 300)


class UserAPIKey(MojoSecrets, MojoModel):
    """
    A long-lived JWT API token record for a user.

    Each token is signed with a per-key auth_key stored in mojo_secrets.
    This decouples API key lifetime from session key rotation — revoking a
    user's session does not affect their API keys.

    Revocation: set is_active=False. The validate_jwt path checks this before
    verifying the signature, so the token is immediately rejected.

    The JWT payload carries:
        token_type = "api_key"
        jti        = this record's jti (links token → record)
        uid        = user pk
    """
    user = models.ForeignKey(
        "account.User",
        related_name="api_tokens",
        on_delete=models.CASCADE,
    )
    jti = models.CharField(max_length=64, unique=True, db_index=True)
    label = models.CharField(max_length=200, default="", blank=True)
    allowed_ips = models.JSONField(default=list, blank=True)
    expires = models.DateTimeField(db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    last_used = models.DateTimeField(null=True, default=None)
    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ["-created"]

    class RestMeta:
        SENSITIVE_FIELDS = ['jti']
        VIEW_PERMS = ["owner", "manage_users", "users"]
        SAVE_PERMS = ["owner", "manage_users", "users"]
        OWNER_FIELD = "user"
        NO_SHOW_FIELDS = ["mojo_secrets"]
        # `secrets` / `mojo_secrets` hold the key's JWT signing secret. The REST
        # save would hand a posted `secrets` to MojoSecrets.set_secrets, and
        # whoever sets the signing secret can mint this key's tokens.
        NO_SAVE_FIELDS = ["jti", "expires", "user", "last_used",
                          "secrets", "mojo_secrets", "secret"]
        POST_SAVE_ACTIONS = ["revoke"]
        GRAPHS = {
            "default": {
                "fields": [
                    "id", "label", "allowed_ips", "expires",
                    "is_active", "last_used", "created",
                ],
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

    def touch_last_used(self):
        """Stamp last_used, at most once per API_KEY_TOUCH_SECONDS.

        Compared against the value loaded with the row, so a fresh stamp
        costs no query. A single-column queryset UPDATE, not save(): no
        secret re-encryption, signal or `modified` bump rides along. Never
        raises — a failed stamp must not fail the request it describes.
        """
        if self.last_used is not None and not dates.has_time_elsapsed(
                self.last_used, seconds=API_KEY_TOUCH_SECONDS):
            return False
        now = dates.utcnow()
        try:
            type(self).objects.filter(pk=self.pk).update(last_used=now)
        except Exception:
            return False
        self.last_used = now
        return True

    def get_auth_key(self):
        """Return the per-key JWT signing secret."""
        return self.get_secret("auth_key")

    def on_action_revoke(self, value):
        self.set_secret("auth_key", _secrets.token_hex(32))
        self.is_active = False
        self.save(update_fields=["is_active", "mojo_secrets", "modified"])
        self.user.log(f"API Key Revoked {self.jti}", "api_key:revoked")
        return {"status": True}

    @classmethod
    def create_for_user(cls, user, expire_days=360, allowed_ips=None, label=""):
        if allowed_ips is None:
            allowed_ips = []
        expire_seconds = expire_days * 24 * 60 * 60
        expires = timezone.now() + _dt.timedelta(seconds=expire_seconds)
        key_secret = _secrets.token_hex(32)
        token = JWToken(key_secret, access_token_expiry=expire_seconds, refresh_token_expiry=expire_seconds)
        package = token.create(uid=user.pk, allowed_ips=allowed_ips, token_type="user_api_key")
        key_record = cls(user=user, jti=token.payload.jti, label=label, allowed_ips=allowed_ips, expires=expires)
        key_record.set_secret("auth_key", key_secret)
        key_record.save()
        return objict(id=key_record.pk, jti=token.payload.jti, expires=token.payload.exp, token=package.access_token)
