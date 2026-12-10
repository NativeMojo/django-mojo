from django.db import models


class MediaBlobLease(models.Model):
    """A durable reservation made before staging an object or a project copy."""

    SOURCE = "source"
    EXPORT = "export"
    COPY = "copy"
    COPY_SLOT = "copy_slot"

    key = models.CharField(primary_key=True, max_length=32)
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    expires = models.DateTimeField(db_index=True)
    purpose = models.CharField(max_length=12)
    scope = models.CharField(max_length=48, blank=True)
    reserved_bytes = models.PositiveBigIntegerField(default=0)

    class Meta:
        indexes = [models.Index(fields=["purpose", "scope", "expires"])]
