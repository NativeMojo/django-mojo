from django.db import models

from mojo.models import MojoModel


class MediaRender(models.Model, MojoModel):
    """A single export of an immutable revision with a versioned preset."""

    revision = models.ForeignKey(
        "fileman.MediaRevision", on_delete=models.CASCADE, related_name="renders",
    )
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    preset = models.CharField(max_length=24)
    job_id = models.CharField(max_length=32, blank=True)
    state = models.CharField(max_length=16, default="queued")
    problem = models.CharField(max_length=32, blank=True)
    attempt = models.PositiveIntegerField(default=0)
    key = models.CharField(max_length=32, null=True, unique=True)
    size = models.PositiveBigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["revision", "preset"], name="fileman_mediarender_revision_preset",
            ),
        ]

    class RestMeta:
        VIEW_PERMS = ["files", "view_media_projects", "manage_media_projects", "owner"]
        SAVE_PERMS = ["files", "manage_media_projects", "owner"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        GRAPHS = {"default": {"fields": ["id", "revision_id", "preset", "state"]}}
