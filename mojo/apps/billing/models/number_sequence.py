from django.db import models


class NumberSequence(models.Model):
    """The next document number for one issuer, mode and kind. No REST access."""

    issuer = models.ForeignKey("billing.IssuerProfile", on_delete=models.PROTECT, related_name="+")
    mode = models.CharField(max_length=8)
    kind = models.CharField(max_length=16)
    next_number = models.PositiveBigIntegerField(default=1)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["issuer", "mode", "kind"], name="billing_sequence_unique")]

    def __str__(self):
        return f"NumberSequence({self.pk})"
