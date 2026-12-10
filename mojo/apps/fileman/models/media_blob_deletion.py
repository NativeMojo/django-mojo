from django.db import models
from django.utils import timezone


class MediaBlobDeletion(models.Model):
    """A private storage key whose owning database row has been removed."""

    key = models.CharField(primary_key=True, max_length=32)
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    next_attempt = models.DateTimeField(default=timezone.now, db_index=True)
    attempts = models.PositiveIntegerField(default=0)
