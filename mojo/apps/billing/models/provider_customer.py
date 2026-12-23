from django.db import models

from .revisioned import MONEY, Revisioned


class ProviderCustomer(Revisioned):
    """What a provider calls one of our accounts. No REST access.

    Someone who pays by link gets a second customer, `is_guest`, so that nothing of the
    account's own shows on their page. `unplaced_amount` came by bank transfer and waits
    at the provider: no payment took it. `revision` rises each time the saved methods or
    that money are read, so an older answer cannot replace a newer one.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    provider = models.ForeignKey("billing.BillingProvider", on_delete=models.PROTECT, related_name="+")
    provider_ref = models.CharField(max_length=255)
    checked_at = models.DateTimeField(null=True, blank=True)
    is_guest = models.BooleanField(default=False)
    unplaced_amount = models.BigIntegerField(default=0, validators=MONEY)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["provider", "account", "is_guest"],
                                    name="billing_customer_account"),
            models.UniqueConstraint(fields=["provider", "provider_ref"], name="billing_customer_ref"),
        ]
