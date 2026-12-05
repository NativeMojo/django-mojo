from django.db import models

from mojo.models import MojoModel


class FileDescription(models.Model, MojoModel):
    """A file's short summary and the state of describing it (maestro #12677).

    One row per file, kept off `fileman_file` so a stale `File.save()` can
    never overwrite a summary written meanwhile. Written only by
    `mojo.apps.fileman.services.describe`; the file payload shows it as
    `description` (`File.description_payload`). No REST route.
    """

    PENDING = "pending"
    DONE = "done"
    SKIPPED = "skipped"
    FAILED = "failed"
    STATES = ("", PENDING, DONE, SKIPPED, FAILED)

    class RestMeta:
        # No VIEW_PERMS on purpose: a list filter or search that walks into
        # this table (`?file_description__...`) fails closed for every caller.
        DENY_AI = True
        # No REST caller writes this row: services.describe is its only
        # writer. An empty list would allow every caller, so name a
        # permission nobody is granted.
        SAVE_PERMS = ["fileman_description_service_only"]

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    # Not `description`: that is the payload key and the save action, and a
    # reverse relation of the same name would be treated as a related field
    # when a client sends the payload back.
    file = models.OneToOneField(
        "fileman.File",
        related_name="file_description",
        on_delete=models.CASCADE)

    summary = models.TextField(default="", blank=True)

    # "" | pending | done | skipped | failed. Checked in the service; no `choices`.
    state = models.CharField(max_length=12, default="", blank=True)

    # Why a file was skipped or failed: a known word (off, type, too_large, ...)
    # or a host word matching ^[a-z0-9_]{1,32}$.
    reason = models.CharField(max_length=32, default="", blank=True)

    # user | ai | a short host word.
    source = models.CharField(max_length=16, default="", blank=True)

    # "<algo>:<hex>" of the bytes the summary was made from.
    checksum = models.CharField(max_length=128, default="", blank=True)

    described_at = models.DateTimeField(null=True, blank=True, default=None)

    def __str__(self):
        return f"{self.file_id}: {self.state or 'none'}"
