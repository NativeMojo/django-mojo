from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from .revisioned import MAX_AMOUNT


class AutopayConsent(models.Model):
    """A customer's permission to charge their default payment method. No REST access.

    A row is never edited, only ended. `text` is what they were shown. Invoices due
    from `starts_on` are charged. `user` is empty when a group's key gave it.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    account = models.ForeignKey("billing.BillingAccount", on_delete=models.PROTECT, related_name="+")
    max_amount = models.BigIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(MAX_AMOUNT)])
    text = models.TextField()
    starts_on = models.DateField()
    user = models.ForeignKey("account.User", null=True, blank=True,
                             on_delete=models.SET_NULL, related_name="+")
    ip = models.CharField(max_length=45, null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["account"], condition=Q(revoked_at__isnull=True), name="billing_autopay_once")]

    def __str__(self):
        return f"AutopayConsent({self.pk})"
