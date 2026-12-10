"""Server-only storage for immutable Media Project sources and exports."""

import hashlib
import re
import shutil
import tempfile
import uuid
from datetime import timedelta
from io import BufferedReader
from pathlib import Path

import magic
from asgiref.sync import sync_to_async
from botocore.exceptions import ClientError
from django.conf import settings as django_settings
from django.core.handlers.asgi import ASGIRequest
from django.db import transaction
from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone
from django.utils.functional import cached_property

from mojo import errors
from mojo.helpers import logit, paths
from mojo.helpers.settings import settings
from ..utils.disposition import content_disposition
from . import media_database


MAX_OBJECT_BYTES = 128 * 1024 * 1024
CHUNK_BYTES = 256 * 1024
UPLOAD_LEASE = timedelta(hours=2)
MEDIA_TYPES = {
    "image/png", "image/jpeg", "image/webp", "video/mp4", "video/quicktime",
    "video/webm", "audio/wav", "audio/mpeg", "audio/mp4", "audio/aac",
    "audio/flac", "audio/ogg", "audio/webm",
}
MIME_ALIASES = {"audio/x-wav": "audio/wav", "audio/x-flac": "audio/flac",
                "application/ogg": "audio/ogg", "image/jpg": "image/jpeg"}
RANGE = re.compile(r"bytes=([0-9]{0,20})-([0-9]{0,20})")
EXTERNAL_KEY = re.compile(r"[0-9a-f]{32}")
DATABASE_KEY = re.compile(r"g[0-9a-f]{31}")
BLOCK_SETTINGS = ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy",
                  "RestrictPublicBuckets")


def unavailable():
    return errors.ValueException("Private media storage unavailable", 503, 503)


def object_key():
    key = uuid.uuid4().hex
    if (settings.get_static("FILEMAN_MEDIA_STORAGE_MANAGER_ID")
            or settings.get_static("FILEMAN_MEDIA_STORAGE_ROOT")):
        return key
    # Historic keys are all hexadecimal. Keep the destination in the key so
    # retries and lease cleanup still know the store after an object is gone.
    return "g" + key[1:]


def transfer(stream, destination, *, byte_limit=MAX_OBJECT_BYTES):
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(CHUNK_BYTES):
        size += len(chunk)
        if size > byte_limit:
            raise errors.ValueException("Media exceeds the allowed size", 413, 413)
        digest.update(chunk)
        destination.write(chunk)
    if not size:
        raise errors.ValueException("Media is empty")
    return size, digest.hexdigest()


def identify(path, declared_type):
    declared = str(declared_type or "").split(";", 1)[0].strip().lower()
    declared = MIME_ALIASES.get(declared, declared)
    detected = magic.from_file(str(path), mime=True)
    detected = MIME_ALIASES.get(detected, detected)
    if detected not in MEDIA_TYPES:
        raise errors.ValueException("Unsupported media format")
    # An audio-only MP4 or WebM can receive its container's video MIME from libmagic.
    matching_container = (detected, declared) in {
        ("video/mp4", "audio/mp4"), ("video/webm", "audio/webm"),
    }
    if declared not in ("", "application/octet-stream", detected) and not matching_container:
        raise errors.ValueException("Media format does not match its file type")
    return declared if matching_container else detected


def require_private_unversioned_bucket(client, bucket):
    """A successful delete-by-key must erase the only supported object version."""
    try:
        block = client.get_public_access_block(Bucket=bucket)["PublicAccessBlockConfiguration"]
        versioning = client.get_bucket_versioning(Bucket=bucket)
        try:
            client.get_object_lock_configuration(Bucket=bucket)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ObjectLockConfigurationNotFoundError":
                raise
        else:
            raise unavailable()
    except errors.MojoException:
        raise
    except Exception:
        logit.warning("Could not verify Media Project S3 retention settings")
        raise unavailable() from None
    if not all(block.get(key) is True for key in BLOCK_SETTINGS) or versioning.get("Status"):
        raise unavailable()


class PrivateStorage:
    @cached_property
    def override(self):
        return ConfiguredStorage(
            settings.get_static("FILEMAN_MEDIA_STORAGE_MANAGER_ID"),
            settings.get_static("FILEMAN_MEDIA_STORAGE_ROOT"),
        )

    def put(self, key, path, content_type):
        if DATABASE_KEY.fullmatch(key or ""):
            media_database.put(key, path)
        else:
            self.override.put(key, path, content_type)

    def open(self, key, start=0, end=None):
        if not DATABASE_KEY.fullmatch(key or ""):
            return self.override.open(key, start, end)
        stream = media_database.open_blob(key, start, end)
        if stream is None:
            raise errors.ValueException("Media content unavailable", 404, 404)
        return BufferedReader(stream, buffer_size=CHUNK_BYTES)

    def remove(self, key):
        if DATABASE_KEY.fullmatch(key or ""):
            media_database.remove(key)
        else:
            self.override.remove(key)


class ConfiguredStorage:
    def __init__(self, manager_id, root):
        from ..models import FileManager

        self.backend = None
        self.root = None
        if manager_id:
            manager = FileManager.objects.filter(
                pk=manager_id, user__isnull=True, group__isnull=True, parent__isnull=True,
                is_active=True, is_public=False, backend_type=FileManager.AWS_S3,
            ).first()
            if manager is None or manager.uses_cdn:
                raise unavailable()
            try:
                self.backend = manager.backend
                self.prefix = "/".join(part for part in (manager.root_path.strip("/"), "media-projects-v1") if part)
                require_private_unversioned_bucket(self.backend.client, self.backend.bucket_name)
            except errors.MojoException:
                raise
            except Exception:
                raise unavailable() from None
            return
        if not root:
            raise unavailable()
        self.root = Path(root).resolve()
        media_roots = [paths.MEDIA_ROOT, getattr(django_settings, "MEDIA_ROOT", None)]
        if any(base and self.root.is_relative_to(Path(base).resolve()) for base in media_roots):
            raise unavailable()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _location(self, key):
        if not EXTERNAL_KEY.fullmatch(key or ""):
            raise unavailable()
        if self.backend is not None:
            return f"{self.prefix}/{key}"
        return self.root / key

    def put(self, key, path, content_type):
        location = self._location(key)
        if self.backend is not None:
            with path.open("rb") as source:
                self.backend.save(source, location, content_type)
            return
        # Exclusive write prevents even accidental reuse of an existing key.
        with location.open("xb") as target, path.open("rb") as source:
            location.chmod(0o600)
            shutil.copyfileobj(source, target, CHUNK_BYTES)

    def open(self, key, start=0, end=None):
        location = self._location(key)
        try:
            if self.backend is not None:
                params = {"Bucket": self.backend.bucket_name, "Key": location}
                if end is not None:
                    params["Range"] = f"bytes={start}-{end}"
                return self.backend.client.get_object(**params)["Body"]
            source = location.open("rb")
            source.seek(start)
            return source
        except Exception:
            raise errors.ValueException("Media content unavailable", 404, 404) from None

    def remove(self, key):
        location = self._location(key)
        if self.backend is not None:
            if not self.backend.delete(location):
                raise unavailable()
        else:
            location.unlink(missing_ok=True)


def active_leases(purpose, scope):
    from ..models import MediaBlobLease

    return MediaBlobLease.objects.filter(purpose=purpose, scope=scope, expires__gt=timezone.now())


def reserve(purpose, *, scope="", size=0):
    from ..models import MediaBlobLease

    return MediaBlobLease.objects.create(
        key=object_key(), purpose=purpose, scope=scope, reserved_bytes=size,
        expires=timezone.now() + UPLOAD_LEASE,
    )


def _lock_lease(key):
    from ..models import MediaBlobLease

    return MediaBlobLease.objects.select_for_update().filter(pk=key).first()


def put_reserved(storage, reservation, path, content_type):
    """Exclude cleanup during PUT, and leave a committed recovery window on death."""
    with transaction.atomic(durable=True):
        held = _lock_lease(reservation.pk)
        if held is None or held.expires <= timezone.now() or held.purpose == held.COPY_SLOT:
            raise unavailable()
        if held.reserved_bytes < path.stat().st_size:
            raise errors.ValueException("Media exceeds the reserved size", 413, 413)
        held.expires = timezone.now() + UPLOAD_LEASE
        held.save(update_fields=["expires", "modified"])
    with transaction.atomic(durable=True):
        held = _lock_lease(reservation.pk)
        if held is None or held.expires <= timezone.now():
            raise unavailable()
        storage.put(held.pk, path, content_type)


def consume(reservation):
    """Remove a lease in the same transaction that publishes its new owner."""
    held = _lock_lease(reservation.pk)
    if held is None or held.expires <= timezone.now():
        raise unavailable()
    held.delete()


def queue_deletion(key, *, using=None):
    from ..models import MediaBlobDeletion, MediaBlobLease

    if key and not MediaBlobLease.objects.using(using).filter(pk=key).exists():
        MediaBlobDeletion.objects.using(using).get_or_create(key=key)


def remember_deleted_object(sender, instance, using, **kwargs):
    # Active writers keep their own lease. Its expiry job owns cleanup in
    # that case, even when deletion removes the project and render rows first.
    queue_deletion(instance.key, using=using)


def expire_leases():
    from ..models import MediaBlobDeletion, MediaBlobLease

    with transaction.atomic():
        stale = list(MediaBlobLease.objects.select_for_update(skip_locked=True).filter(
            expires__lte=timezone.now(),
        ).order_by("expires")[:100])
        for reservation in stale:
            if reservation.purpose != MediaBlobLease.COPY_SLOT:
                MediaBlobDeletion.objects.get_or_create(key=reservation.pk)
        MediaBlobLease.objects.filter(pk__in=[row.pk for row in stale]).delete()


def purge_deleted_objects():
    from ..models import MediaBlobDeletion, MediaBlobLease

    candidates = list(MediaBlobDeletion.objects.filter(next_attempt__lte=timezone.now())
                      .order_by("next_attempt").values_list("pk", flat=True)[:100])
    if not candidates:
        return
    storage = PrivateStorage()
    for key in candidates:
        with transaction.atomic():
            entry = MediaBlobDeletion.objects.select_for_update(skip_locked=True).filter(
                key=key, next_attempt__lte=timezone.now(),
            ).first()
            if entry is None or MediaBlobLease.objects.filter(pk=key).exists():
                continue
            try:
                with transaction.atomic():
                    storage.remove(key)
            except Exception:
                entry.attempts += 1
                entry.next_attempt = timezone.now() + timedelta(minutes=2 ** min(10, entry.attempts))
                entry.save(update_fields=["attempts", "next_attempt", "modified"])
            else:
                entry.delete()


def fs_temp_directory():
    return tempfile.TemporaryDirectory(prefix="mojo-media-")


def _range(header, size):
    if not header:
        return 0, size - 1
    match = RANGE.fullmatch(header)
    if match is None:
        return None
    first, last = match.groups()
    if not first:
        if not last or (length := int(last)) == 0:
            return None
        return max(0, size - length), size - 1
    start = int(first)
    end = min(size - 1, int(last)) if last else size - 1
    return (start, end) if start <= end else None


def response(request, *, key, size, name, content_type, attachment=False):
    bounds = _range(request.headers.get("Range"), size)
    if bounds is None:
        response = HttpResponse(status=416, headers={"Content-Range": f"bytes */{size}"})
    else:
        start, end = bounds
        count = end - start + 1
        partial = bool(request.headers.get("Range"))
        if request.method == "HEAD":
            response = HttpResponse(status=206 if partial else 200, content_type=content_type)
        else:
            stream = PrivateStorage().open(key, start, end if partial else None)

            def chunks():
                remaining = count
                while remaining:
                    chunk = stream.read(min(CHUNK_BYTES, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

            async def async_chunks():
                remaining = count
                read = sync_to_async(stream.read)
                while remaining:
                    chunk = await read(min(CHUNK_BYTES, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

            body = async_chunks() if isinstance(request, ASGIRequest) else chunks()
            response = StreamingHttpResponse(
                body, status=206 if partial else 200, content_type=content_type,
            )
            response._resource_closers.append(stream.close)
        response["Content-Length"] = count
        # Keep range offsets and the byte count stable under Django GZipMiddleware.
        response["Content-Encoding"] = "identity"
        if partial:
            response["Content-Range"] = f"bytes {start}-{end}/{size}"
        response["Content-Disposition"] = content_disposition(
            name, "attachment" if attachment else "inline",
        )
    response["Accept-Ranges"] = "bytes"
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response
