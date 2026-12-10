from django.db import models


class MediaBlobChunk(models.Model):
    """A bounded, ordered segment of a private object."""

    blob = models.ForeignKey("fileman.MediaBlob", on_delete=models.CASCADE, db_index=False)
    index = models.PositiveIntegerField()
    data = models.BinaryField(editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["blob", "index"], name="fileman_media_blob_chunk_order"),
        ]
