from django.db import models


class GuestLink(models.Model):
    """A link that shows one invoice to whoever holds it. No REST access.

    Only the hash of its token is stored. `recipient` is set on a link that was
    emailed, which stops working when that address leaves the account.
    `can_pay` is False on a link that only prints. `user` and `actor` are who asked for it.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    invoice = models.ForeignKey("billing.Invoice", on_delete=models.PROTECT, related_name="+")
    recipient = models.EmailField(blank=True, default="")
    token_hash = models.CharField(max_length=64, unique=True)
    can_pay = models.BooleanField(default=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    user = models.ForeignKey("account.User", null=True, blank=True,
                             on_delete=models.SET_NULL, related_name="+")
    # A server that is not updated yet makes links without it.
    actor = models.JSONField(blank=True, default=dict, db_default={})

    def __str__(self):
        return f"GuestLink({self.pk})"
