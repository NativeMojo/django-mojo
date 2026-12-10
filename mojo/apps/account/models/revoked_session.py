from django.db import models

from mojo.models import MojoModel


class RevokedSession(models.Model, MojoModel):
    """
    One signed-out session (maestro #13119).

    Every sign-in stamps a random `sid` claim on its token pair and refreshes
    carry it forward. `POST /api/auth/session/revoke` adds the caller's own
    sid here, and `User.validate_jwt` refuses any token carrying a listed sid,
    so that session's access and refresh tokens stop working while the
    account's other sessions are untouched.

    A row is kept until every token of its session would have expired anyway
    (`expires`), then purged opportunistically by the next revoke.
    """
    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    user = models.ForeignKey(
        "account.User", related_name="revoked_sessions", on_delete=models.CASCADE)
    sid = models.CharField(max_length=32, unique=True)
    expires = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ["-created"]

    class RestMeta:
        VIEW_PERMS = ["manage_users", "users"]
        SAVE_PERMS = ["manage_users", "users"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        DENY_AI = True
        SENSITIVE_FIELDS = ["sid"]
        NO_SHOW_FIELDS = ["sid"]
        GRAPHS = {
            "default": {
                "fields": ["id", "expires", "created"],
            },
        }

    def __str__(self):
        return f"revoked session {self.pk} of user {self.user_id}"

    @classmethod
    def revoke(cls, user, sid, expires):
        """List `sid` as signed out until `expires`. True when this call
        listed it, False when it already was."""
        from mojo.helpers import dates

        _, created = cls.objects.get_or_create(
            sid=sid, defaults={"user": user, "expires": expires})
        # Opportunistic purge: a row is worthless once its tokens have
        # expired, and this keeps the table from needing a cron job.
        try:
            cls.objects.filter(expires__lt=dates.utcnow()).delete()
        except Exception:
            pass
        return created

    @classmethod
    def is_revoked(cls, sid):
        """True when `sid` was signed out. Read on the primary, so a revoke
        is seen at once."""
        from mojo.db import use_primary

        with use_primary():
            return cls.objects.filter(sid=sid).exists()
