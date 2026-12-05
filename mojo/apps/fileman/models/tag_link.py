from django.db import models

from mojo.models import MojoModel


class FileTagLink(models.Model, MojoModel):
    """One tag on one file, with where it came from and its state.

    `removed` stays as a row: it is what stops the reader or host code
    putting back a tag a person took off. Written only by
    `mojo.apps.fileman.services.tags`. No REST route.
    """

    SUGGESTED = "suggested"
    KEPT = "kept"
    REMOVED = "removed"
    STATES = (SUGGESTED, KEPT, REMOVED)

    class RestMeta:
        # No VIEW_PERMS on purpose: a list filter or search that walks into
        # this table (`?tag_links__...`) fails closed for every caller, a
        # superuser included (rest_viewer_can_list_all finds no perms).
        DENY_AI = True

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    file = models.ForeignKey(
        "fileman.File",
        related_name="tag_links",
        on_delete=models.CASCADE)

    tag = models.ForeignKey(
        "fileman.FileTag",
        related_name="links",
        on_delete=models.CASCADE)

    # suggested | kept | removed. Checked in the service; no `choices`.
    state = models.CharField(max_length=12)

    # user | ai | a short host word (^[a-z0-9_]{1,16}$). No `choices`: a
    # closed list would need a migration for every host word.
    source = models.CharField(max_length=16)

    added_by = models.ForeignKey(
        "account.User",
        related_name="+",
        null=True,
        blank=True,
        default=None,
        on_delete=models.SET_NULL)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["file", "tag"], name="fileman_filetaglink_file_tag"),
        ]
        indexes = [
            models.Index(fields=["tag", "state"]),
        ]

    def __str__(self):
        return f"{self.file_id}:{self.tag_id} {self.state}"
