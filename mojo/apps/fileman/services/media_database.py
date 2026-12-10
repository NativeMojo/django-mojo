"""Bounded binary reads and writes in Fileman's shared database."""

from io import RawIOBase

from django.db import DEFAULT_DB_ALIAS, transaction

from mojo import errors

from ..models import MediaBlob, MediaBlobChunk


BLOCK_BYTES = 1024 * 1024
WRITE_BATCH = 4


def put(key, path):
    with transaction.atomic(using=DEFAULT_DB_ALIAS), path.open("rb") as source:
        MediaBlob.objects.using(DEFAULT_DB_ALIAS).create(key=key, size=path.stat().st_size)
        chunks = MediaBlobChunk.objects.using(DEFAULT_DB_ALIAS)
        batch = []
        index = 0
        while data := source.read(BLOCK_BYTES):
            batch.append(MediaBlobChunk(blob_id=key, index=index, data=data))
            index += 1
            if len(batch) == WRITE_BATCH:
                chunks.bulk_create(batch)
                batch.clear()
        if batch:
            chunks.bulk_create(batch)


def open_blob(key, start, end):
    # The lease and blob writes use the primary. Keep every byte read there
    # as well, including when an HTTP request normally uses a read replica.
    size = MediaBlob.objects.using(DEFAULT_DB_ALIAS).filter(pk=key).values_list("size", flat=True).first()
    if size is None:
        return None
    stop = size if end is None else min(size, end + 1)
    return BlobReader(key, start, stop)


def remove(key):
    MediaBlob.objects.using(DEFAULT_DB_ALIAS).filter(pk=key).delete()


class BlobReader(RawIOBase):
    def __init__(self, key, start, stop):
        super().__init__()
        self.key = key
        self.offset = start
        self.stop = stop
        self.block_index = None
        self.block = b""

    def readable(self):
        return True

    def readinto(self, target):
        wanted = min(len(target), self.stop - self.offset)
        if wanted <= 0:
            return 0
        index, within = divmod(self.offset, BLOCK_BYTES)
        if self.block_index != index:
            data = MediaBlobChunk.objects.using(DEFAULT_DB_ALIAS).filter(
                blob_id=self.key, index=index,
            ).values_list("data", flat=True).first()
            if data is None:
                raise errors.ValueException("Media content unavailable", 404, 404)
            self.block = data
            self.block_index = index
        count = min(wanted, len(self.block) - within)
        if count <= 0:
            raise errors.ValueException("Media content unavailable", 404, 404)
        target[:count] = self.block[within:within + count]
        self.offset += count
        return count
