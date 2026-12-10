from django.db import models

from mojo.models import MojoModel


class MediaProject(models.Model, MojoModel):
    """An editable document identified by its typed FileMan file."""

    IMAGE = "image"
    VIDEO = "video"
    FILE_CATEGORY = "media_project"
    FILE_MIME = "application/vnd.mojo.media-project+json"

    file = models.OneToOneField(
        "fileman.File", primary_key=True, on_delete=models.CASCADE,
        related_name="media_project",
    )
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    kind = models.CharField(max_length=8, choices=[(IMAGE, "Image"), (VIDEO, "Video")])
    head = models.ForeignKey(
        "fileman.MediaRevision", null=True, on_delete=models.SET_NULL, related_name="+",
    )

    class RestMeta:
        VIEW_PERMS = ["files", "view_media_projects", "manage_media_projects", "owner"]
        SAVE_PERMS = ["files", "manage_media_projects", "owner"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        GRAPHS = {"default": {"fields": ["file_id", "kind"]}}
