from django.db import models


class MediaBlob(models.Model):
    """Private object manifest in the shared Fileman database."""

    key = models.CharField(primary_key=True, max_length=32)
    size = models.PositiveBigIntegerField()
    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
