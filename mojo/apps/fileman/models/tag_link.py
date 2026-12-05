from django.db import models
from mojo.models import MojoModel


class FileTagLink(models.Model, MojoModel):
    """
    One tag on one file, with who added it and whether a person kept it.
    No REST route: mojo.apps.fileman.services.tags is the only writer.

    `removed` stays as a row on purpose: it stops the reader or host code from
    suggesting again a tag a person took off.
    """

    SUGGESTED = "suggested"
    KEPT = "kept"
    REMOVED = "removed"
    STATES = (SUGGESTED, KEPT, REMOVED)

    class RestMeta:
        DENY_AI = True

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    file = models.ForeignKey(
        "fileman.File", related_name="tag_links", on_delete=models.CASCADE)
    tag = models.ForeignKey(
        "fileman.FileTag", related_name="links", on_delete=models.CASCADE)
    # suggested | kept | removed; validated by the tags service, no choices.
    state = models.CharField(max_length=12)
    # user | ai | a short host word (^[a-z0-9_]{1,16}$). No choices: a closed
    # list would need a migration for every host word.
    source = models.CharField(max_length=16)
    added_by = models.ForeignKey(
        "account.User", related_name="+", null=True, blank=True, default=None,
        on_delete=models.SET_NULL)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["file", "tag"], name="fileman_filetaglink_file_tag"),
        ]
        indexes = [
            models.Index(fields=["tag", "state"]),
        ]

    def __str__(self):
        return f"{self.file_id}:{self.tag_id} ({self.state})"
