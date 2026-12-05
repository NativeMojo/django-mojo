from django.db import models
from pgvector.django import VectorField

from mojo.models import MojoModel

# The column dimension is fixed by migration 0001. Every vector's length is
# checked before it is stored or used, since EMBEDDINGS_DIM is configurable.
EMBEDDING_DIM = 1024


class FileFingerprint(models.Model, MojoModel):
    """One search fingerprint per file, from its name, tags and summary.

    Written only by `mojo.apps.fileman_search.services.fingerprints`. A row
    exists for every file the service has judged; a file that may not be sent
    to the embedding provider has a row with `embedding` NULL and an empty
    hash, which keeps it out of the sweep's "never judged" step. No REST
    route and no vector index: search is an exact scan over the files the
    caller may list.
    """

    class RestMeta:
        # No VIEW_PERMS on purpose: a list filter or search that walks into
        # this table fails closed for every caller.
        DENY_AI = True
        # An empty list would allow every caller; name a permission nobody
        # is granted.
        SAVE_PERMS = ["fileman_search_service_only"]

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    file = models.OneToOneField(
        "fileman.File",
        related_name="search_fingerprint",
        on_delete=models.CASCADE)

    # sha256 of model id + text; "" for a file held back.
    text_hash = models.CharField(max_length=64, blank=True, default="")

    # The model id that made `embedding`.
    embed_model = models.CharField(max_length=100, blank=True, default="")

    embedding = VectorField(dimensions=EMBEDDING_DIM, null=True, blank=True)

    # True when the text may have changed or the last call was refused; the
    # sweep re-makes stale rows within its fixed budget.
    stale = models.BooleanField(default=False, db_index=True)

    # When the service last judged this file.
    checked = models.DateTimeField(db_index=True)

    def __str__(self):
        return f"fingerprint of file {self.file_id}"
