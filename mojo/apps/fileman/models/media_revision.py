from django.db import models

from mojo.models import MojoModel


class MediaRevision(models.Model, MojoModel):
    """A committed composition document. Writes only append revisions."""

    project = models.ForeignKey(
        "fileman.MediaProject", on_delete=models.CASCADE, related_name="revisions",
    )
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    number = models.PositiveIntegerField()
    manifest = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "number"], name="fileman_mediarevision_project_number",
            ),
        ]

    class RestMeta:
        VIEW_PERMS = ["files", "view_media_projects", "manage_media_projects", "owner"]
        SAVE_PERMS = ["files", "manage_media_projects", "owner"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        GRAPHS = {"default": {"fields": ["id", "project_id", "number", "manifest", "created"]}}
