from django.db import models


class MediaSource(models.Model):
    """A project-owned copy, independent of the original FileMan lifecycle."""

    project = models.ForeignKey(
        "fileman.MediaProject", on_delete=models.CASCADE, related_name="sources",
    )
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    file = models.ForeignKey("fileman.File", null=True, on_delete=models.SET_NULL, related_name="+")
    name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=64)
    size = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    key = models.CharField(max_length=32, unique=True)
