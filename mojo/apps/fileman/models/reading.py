from django.db import models

from mojo.models import MojoModel


class FileReading(models.Model, MojoModel):
    """The text the reader extracted from a file and its detailed summary, for
    the file's current version only (maestro #13187).

    One row per file, kept off `fileman_file` and off `FileDescription`
    (which every file listing joins) so long text never rides a listing.
    Written only by `mojo.apps.fileman.services.saved_reading`, which the
    reading job calls; read through `saved_reading.get_saved_reading`. In no
    graph, no REST route.

    `text` is exactly what was extracted and sent to the model; generated
    prose is only ever in `summary`.
    """

    PENDING = "pending"
    DONE = "done"
    SKIPPED = "skipped"
    FAILED = "failed"
    STATES = ("", PENDING, DONE, SKIPPED, FAILED)

    class RestMeta:
        # No VIEW_PERMS on purpose: a list filter or search that walks into
        # this table (`?file_reading__...`) fails closed for every caller.
        DENY_AI = True
        # No REST caller writes this row. An empty list would allow every
        # caller, so name a permission nobody is granted.
        SAVE_PERMS = ["fileman_reading_service_only"]

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    file = models.OneToOneField(
        "fileman.File",
        related_name="file_reading",
        on_delete=models.CASCADE)

    # The reader's fingerprint of the version this row is about. Callers see
    # only an opaque hash of it.
    version = models.CharField(max_length=128, default="", blank=True)

    # The extraction step. States as on FileDescription; checked in the
    # service, no `choices`.
    text_state = models.CharField(max_length=12, default="", blank=True)
    text_reason = models.CharField(max_length=32, default="", blank=True)
    # text | images | none
    kind = models.CharField(max_length=12, default="", blank=True)
    # full | partial | images_only | unavailable
    coverage = models.CharField(max_length=16, default="", blank=True)
    # original | document_pdf | document_preview
    extract_source = models.CharField(max_length=32, default="", blank=True)
    pages_read = models.IntegerField(default=0)
    # 0 when unknown (the document goes on past the page cap).
    pages_total = models.IntegerField(default=0)
    text = models.TextField(default="", blank=True)
    # [{"page": n, "start": i, "end": j}] character offsets into `text`.
    sections = models.JSONField(default=list, blank=True)
    extracted_at = models.DateTimeField(null=True, blank=True, default=None)

    # The summary step: a detailed summary grounded only in the document.
    summary_state = models.CharField(max_length=12, default="", blank=True)
    summary_reason = models.CharField(max_length=32, default="", blank=True)
    summary = models.TextField(default="", blank=True)
    summarized_at = models.DateTimeField(null=True, blank=True, default=None)

    def __str__(self):
        return f"{self.file_id}: {self.summary_state or 'none'}"
