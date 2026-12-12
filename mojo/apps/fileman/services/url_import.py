"""Job-based HTTPS imports. Never store the URL on File or expose it in a receipt."""
import hashlib
import json
import mimetypes
from datetime import timedelta
import time
from types import SimpleNamespace
from urllib.parse import unquote

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from objict import objict

from mojo import errors
from mojo.apps.fileman.models import File, FileManager
from mojo.apps.fileman.services.remote_source import ImportErrorCode, download, target, versioned_object
from mojo.apps.fileman.utils.upload import BoundedUpload
from mojo.helpers.crypto import aes

MAX_BYTES = 512 * 1024 * 1024
HANDLER = "mojo.apps.fileman.asyncjobs.import_source"
LIFETIME = 900


def describe(url, filename=None, content_type=None, file_size=None):
    """Normalize client metadata before creating an upload or dispatching work."""
    try:
        parts = target(url)
        if filename is None:
            filename = unquote(parts.path.rsplit("/", 1)[-1], errors="strict")
    except (ValueError, UnicodeError):
        raise errors.ValueException("A valid public HTTPS source_url is required") from None
    name = FileManager.normalize_upload_filename(filename)
    if content_type is None:
        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    mime = FileManager.normalize_upload_mime_type(content_type)
    if file_size is not None and not 0 < FileManager.normalize_upload_size(file_size) <= MAX_BYTES:
        raise errors.ValueException("Invalid import size")
    return name, mime, file_size


def _binding(file):
    manager = file.file_manager
    values = [file.pk, file.user_id, file.group_id, file.file_manager_id, file.storage_file_path,
              file.filename, file.content_type, file.file_size, manager.user_id, manager.group_id,
              manager.backend_type, manager.backend_url, manager.use, manager._location()]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def _context(file_id, handler, reference):
    return f"fileman:import:{file_id}:{handler}:{reference}"


def schedule(file, url, *, handler=HANDLER, reference=None, failed=None, publisher=None):
    """Called by a trusted writer inside its transaction for a new pending File."""
    from mojo.apps import jobs

    if file.upload_status != File.PENDING or file.is_public or file.file_manager.is_public:
        raise errors.ValueException("Source imports require a new file in private storage")
    target(url)
    file.metadata = dict(file.metadata or {}, fileman_import=True)
    file.save(update_fields=["metadata", "modified"])
    pk = file.pk
    sealed = aes.encrypt_v2(dict(url=url, binding=_binding(file), expires=int(time.time()) + LIFETIME),
                            settings.SECRET_KEY, _context(pk, handler, reference))
    payload = dict(file_id=pk, reference=reference, ticket=sealed)

    def dispatch():
        try:
            (publisher or jobs.publish)(handler, payload, channel="renditions",
                max_retries=1, max_exec_seconds=420, idempotency_key=f"fileman-import:{pk}")
        except Exception:
            if File.objects.filter(pk=pk, upload_status=File.PENDING).update(
                    upload_status=File.FAILED, modified=timezone.now()):
                file.upload_status = File.FAILED
                if failed:
                    failed("queue_unavailable")
    transaction.on_commit(dispatch)


def _authorize(file):
    request = SimpleNamespace(user=file.user, group=file.group, DATA=objict())
    file.file_manager.authorize_for_upload(request)


def _limit(file, maximum):
    manager = file.file_manager
    if (not file.is_active or not file.user or not file.user.is_active or file.is_public
            or not manager.is_active or manager.is_public
            or not manager.can_upload_file(file.filename, file.file_size)[0]
            or not manager.can_upload_mime_type(file.content_type)):
        raise ImportErrorCode("upload_denied")
    limit = min(MAX_BYTES, maximum, manager.max_file_size if manager.max_file_size > 0 else MAX_BYTES)
    if file.file_size is not None and not 0 < file.file_size <= limit:
        raise ImportErrorCode("invalid_size")
    return limit


class _Stream:
    """Sample before sending bytes and replay the prefix to a non-seekable backend."""
    def __init__(self, response, file, limit, size):
        self.reader = BoundedUpload(response, limit, file.content_type)
        self.size = size
        self.prefix = self.reader.read(min(limit + 1, BoundedUpload.SAMPLE_SIZE))
        if not self.prefix:
            raise ImportErrorCode("invalid_size")
        kind = file.file_manager.normalize_upload_mime_type(self.reader.detected_content_type)
        if not file.file_manager.can_upload_mime_type(kind):
            raise ImportErrorCode("invalid_content")
        # Don't turn a login page (or other non-media response) into an image.
        if file.content_type.startswith(("image/", "video/", "audio/")) and kind != file.content_type:
            raise ImportErrorCode("invalid_content")

    def read(self, size=-1):
        if size == 0:
            return b""
        if size is None or size < 0:
            size = len(self.prefix) + self.reader.limit - self.reader.size + 1
        data, self.prefix = self.prefix[:size], self.prefix[size:]
        if len(data) < size:
            data += self.reader.read(min(size - len(data), self.reader.limit - self.reader.size + 1))
        if not data and self.size is not None and self.reader.size != self.size:
            raise ImportErrorCode("invalid_size")
        return data


def transfer(file, url, *, maximum=MAX_BYTES, fetch=download):
    """Stream to the assigned backend, with no caller-selected bucket or key."""
    limit = _limit(file, maximum)
    backend = file.file_manager.backend
    with fetch(url) as (parts, response, length):
        if length is not None and (not 0 < length <= limit or file.file_size not in (None, length)):
            raise ImportErrorCode("invalid_size")
        expected = file.file_size or length
        stream = _Stream(response, file, expected or limit, expected)
        disposition = file.upload_content_disposition()
        dest = file.storage_file_path
        if file.file_manager.backend_type == "s3":
            source = versioned_object(parts, response) if length else None
            if backend.save_import(stream, dest, file.content_type, disposition, source):
                return length, None
        else:
            backend.save(stream, dest, file.content_type, content_disposition=disposition)
        if stream.read(1) or (expected is not None and stream.reader.size != expected):
            raise ImportErrorCode("invalid_size")
        return stream.reader.size, stream.reader.checksum


def run(payload, *, handler=HANDLER, authorize=_authorize, maximum=MAX_BYTES, fetch=download):
    """Claim once. The authenticated envelope binds the originating writer and destination."""
    pk = payload["file_id"]
    query = File.objects.select_related("file_manager", "user", "group")
    file = query.filter(pk=pk).first()
    if not file or not (file.metadata or {}).get("fileman_import"):
        return "skipped"
    stale = timezone.now() - timedelta(seconds=420)
    if file.upload_status != File.PENDING and not (
            file.upload_status == File.UPLOADING and file.modified < stale):
        return "skipped"
    context = _context(pk, handler, payload.get("reference"))
    try:
        ticket, _ = aes.decrypt_v2(payload["ticket"], [settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS], context)
    except Exception:
        return "invalid_ticket"
    claimed = timezone.now()
    if not File.objects.filter(pk=pk, modified=file.modified, upload_status=file.upload_status).update(
            upload_status=File.UPLOADING, modified=claimed):
        return "skipped"
    wrote = False
    try:
        if time.time() >= ticket["expires"]:
            raise ImportErrorCode("source_expired")
        if _binding(file) != ticket["binding"]:
            raise ImportErrorCode("destination_changed")
        authorize(file)
        wrote = True
        size, checksum = transfer(file, ticket["url"], maximum=maximum, fetch=fetch)
        with transaction.atomic():
            current = query.select_for_update(of=("self", "file_manager")).get(pk=pk)
            if (_binding(current) != ticket["binding"] or current.upload_status != File.UPLOADING
                    or current.modified != claimed):
                raise ImportErrorCode("destination_changed")
            authorize(current)
            if size > _limit(current, maximum):
                raise ImportErrorCode("invalid_size")
            if not current.mark_as_completed(file_size=size, checksum=checksum, commit=True):
                raise ImportErrorCode("validation_failed")
        return "completed"
    except Exception as exc:
        # Avoid signed URLs, redirect locations or provider errors in logs/results.
        reason = str(exc) if isinstance(exc, ImportErrorCode) else "import_failed"
        if File.objects.filter(pk=pk, upload_status=File.COMPLETED).exists():
            return "completed"
        owned = File.objects.filter(pk=pk, upload_status=File.UPLOADING, modified=claimed).update(
            upload_status=File.FAILED, modified=timezone.now())
        if wrote and (owned or not File.objects.filter(pk=pk).exists()):
            try:
                file.file_manager.backend.delete(file.storage_file_path)
            except Exception:
                pass
        return reason
