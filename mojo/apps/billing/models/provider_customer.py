from django.db import models

from .revisioned import Revisioned


class ProviderCustomer(Revisioned):
    """What a provider calls one of our accounts. No REST access.

    `revision` rises each time the saved methods are read, so an older answer
    cannot replace a newer one.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    provider = models.ForeignKey("billing.BillingProvider", on_delete=models.PROTECT, related_name="+")
    provider_ref = models.CharField(max_length=255)
    checked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["provider", "account"], name="billing_customer_account"),
            models.UniqueConstraint(fields=["provider", "provider_ref"], name="billing_customer_ref"),
        ]
