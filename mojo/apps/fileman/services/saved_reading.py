"""
A file's saved reading: the text the reader extracted and a detailed,
document-only summary, for the file's current version (maestro #13187).

    from mojo.apps.fileman.services.saved_reading import get_saved_reading

    result = get_saved_reading(file, request=request)
    if result.status == "ready":
        ...  # result.summary, result.text, result.sections

The reading job (`services/reading.py`) is the only writer: it calls
`begin`, `publish` and `mark` here, each a compare-and-set on the row's
version, so an answer about replaced bytes is never stored over the new
ones. `queue_wait` and `reset` mark a new version waiting.

`get_saved_reading` checks access with `File.rest_check_permission`,
compares the stored version with the file's current fingerprint, and serves
nothing stored when they differ. It never calls the model; with `queue=True`
it publishes the reading job and reports `pending`.

See docs/django_developer/fileman/saved_reading.md.
"""

import hashlib
import time
import re
import unicodedata

from django.db import transaction

from mojo import errors as me
from mojo.helpers import dates


DETAIL_LIMIT = 4000
DEFAULT_LIMIT = 8000
MAX_LIMIT = 20000

TEXT_FIELDS = ("text_state", "text_reason", "kind", "coverage", "extract_source",
               "pages_read", "pages_total", "text", "sections", "extracted_at")
SUMMARY_FIELDS = ("summary_state", "summary_reason", "summary", "summarized_at")

# Endings another attempt may clear; every other one stands for the version.
RETRY_REASONS = ("cap", "error")
WANT_SLOT = 900

_REASON_RE = re.compile(r"^[a-z0-9_]{1,32}$")


class SavedReading:
    """What `get_saved_reading` returns. See saved_reading.md for each field."""

    FIELDS = (
        ("file_id", None), ("version", None), ("current", False),
        ("status", "unavailable"), ("reason", ""), ("coverage", ""), ("kind", ""),
        ("source", ""), ("pages_read", 0), ("pages_total", 0), ("text", ""),
        ("text_length", 0), ("offset", 0), ("next_offset", None), ("sections", None),
        ("text_state", ""), ("summary", ""), ("summary_state", ""),
        ("extracted_at", None), ("summarized_at", None), ("queued", False))

    def __init__(self, **values):
        for name, default in self.FIELDS:
            setattr(self, name, values.pop(name, default))
        if self.sections is None:
            self.sections = []
        if values:
            raise TypeError(f"Unknown fields: {sorted(values)}")

    def as_dict(self):
        return {name: getattr(self, name) for name, _ in self.FIELDS}

    def __repr__(self):
        return "SavedReading(file_id=%s, status=%s, reason=%s, coverage=%s)" % (
            self.file_id, self.status, self.reason, self.coverage)


def opaque(version):
    """The version as callers see it: a short hash of the fingerprint."""
    if not version:
        return None
    return hashlib.sha256(version.encode()).hexdigest()[:24]


# ---------------------------------------------------------------------------
# Writes (the reading job only)
# ---------------------------------------------------------------------------

def _locked(file_id, create=True):
    from mojo.apps.fileman.models import FileReading

    if create:
        FileReading.objects.get_or_create(file_id=file_id)
    return FileReading.objects.select_for_update().filter(file_id=file_id).first()


def _clear(row, version):
    row.version = version
    for name in TEXT_FIELDS + SUMMARY_FIELDS:
        if name == "sections":
            value = []
        elif name in ("pages_read", "pages_total"):
            value = 0
        elif name.endswith("_at"):
            value = None
        else:
            value = ""
        setattr(row, name, value)


def _rebind(row, file, fp):
    """Bind a locked `row` to `fp`, clearing other bytes' reading, only while
    the file still has that version; False when it moved on (a newer row
    stays as it is)."""
    from mojo.apps.fileman.services import reading

    if row.version == fp:
        return True
    if reading.fingerprint(_fresh(file)) != fp:
        return False
    _clear(row, fp)
    return True


def reset(file, fp, *, create=True):
    """A new version: clear what was stored about other bytes and bind the
    row to `fp`. Nothing for an unverified version (`fp == ""`), or when the
    file has moved on past `fp`."""
    if not fp or getattr(file, "pk", None) is None:
        return False
    with transaction.atomic():
        row = _locked(file.pk, create)
        if row is None or row.version == fp or not _rebind(row, file, fp):
            return False
        row.save()
        return True


def queue_wait(file, fp):
    """The job is queued for `fp`: reset on a new version, then mark the
    summary step waiting unless it already has a final answer."""
    if not fp:
        return False
    with transaction.atomic():
        row = _locked(file.pk)
        if is_final(row, fp) or not _rebind(row, file, fp):
            return False
        row.summary_state = row.PENDING
        row.summary_reason = ""
        row.save()
        return True


def is_final(row, fp):
    """True when `row` holds a final answer for version `fp`."""
    from mojo.apps.fileman.services import reading

    if row is None or not fp or row.version != fp:
        return False
    return row.summary_state == row.DONE or (
        row.summary_state in (row.SKIPPED, row.FAILED)
        and row.summary_reason in reading.FINAL_REASONS)


def needed(file, fp):
    """True when the reading of version `fp` still has to be written."""
    from mojo.apps.fileman.models import FileReading

    if not fp:
        return False
    return not is_final(FileReading.objects.filter(file_id=file.pk).first(), fp)


def stored(file, fp):
    """The row when it is about version `fp`, else None."""
    from mojo.apps.fileman.models import FileReading

    row = FileReading.objects.filter(file_id=file.pk).first()
    return row if row is not None and fp and row.version == fp else None


def begin(file, fp):
    """The job starts on version `fp`: bind the row to it (clearing other
    bytes' reading) only while the file still has that version. Marks the
    summary step waiting. False when the file moved on."""
    with transaction.atomic():
        row = _locked(file.pk)
        if not _rebind(row, file, fp):
            return False
        row.summary_state = row.PENDING
        row.summary_reason = ""
        row.save()
        return True


def publish(file, fp, **values):
    """Write `values` (fields of FileReading) while the row is bound to `fp`
    and the file still has that version; True when written. A replacement
    resets the row first, so a late job writes nothing."""
    from mojo.apps.fileman.services import reading

    unknown = set(values) - set(TEXT_FIELDS + SUMMARY_FIELDS)
    if unknown or not fp:
        raise me.ValueException("Not a reading field")
    with transaction.atomic():
        row = _locked(file.pk, create=False)
        if row is None or row.version != fp:
            return False
        fresh = _fresh(file)
        if fresh is None or not fresh.is_active or reading.fingerprint(fresh) != fp:
            return False
        for name, value in values.items():
            setattr(row, name, value)
        row.save()
        return True


def mark(file, fp, state, reason, *, text=False):
    """End the summary step (and with `text`, the extraction step) as
    `state` with a coded `reason`, under the same compare-and-set."""
    if not isinstance(reason, str) or not _REASON_RE.match(reason):
        raise me.ValueException("A reason is a short lowercase word")
    values = {"summary_state": state, "summary_reason": reason}
    if text:
        values.update(text_state=state, text_reason=reason)
    return publish(file, fp, **values)


def fail_pending(file, fp):
    """The job reading version `fp` raised: its waiting summary step ends
    `failed: error`, so the sweep does not re-publish it for ever. Only while
    the row is still about `fp`: a newer version's wait (and its sweep
    recovery) stays. Nothing without a version."""
    from mojo.apps.fileman.models import FileReading

    if not fp:
        return False
    return bool(FileReading.objects.filter(
        file_id=file.pk, version=fp, summary_state=FileReading.PENDING).update(
        summary_state=FileReading.FAILED, summary_reason="error"))


def publish_text(file, fp, result):
    """Store what extraction returned for version `fp`, before the call."""
    if result.kind == "images":
        coverage = "images_only"
    elif result.truncated:
        coverage = "partial"
    else:
        coverage = "full"
    return publish(
        file, fp, text_state="done", text_reason="", kind=result.kind,
        coverage=coverage, extract_source=result.source or "original",
        pages_read=int(result.pages or 0), pages_total=int(getattr(result, "pages_total", 0) or 0),
        text=result.text or "", sections=list(getattr(result, "sections", None) or []),
        extracted_at=dates.utcnow())


def extracted(row):
    """An `Extracted` rebuilt from a stored text step, or None. Pictures are
    not stored, so only a text reading is reused."""
    from mojo.apps.fileman.services.extract import Extracted

    if row is None or row.text_state != row.DONE or row.kind != "text":
        return None
    return Extracted(kind="text", text=row.text, truncated=row.coverage != "full",
                     pages=row.pages_read, source=row.extract_source or "original",
                     sections=list(row.sections or []), pages_total=row.pages_total)


def clean_detail(text):
    """A detailed summary as stored, or "" when it is not usable text."""
    if not isinstance(text, str):
        return ""
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(
        char for char in text
        if char == "\n" or unicodedata.category(char) not in ("Cc", "Cf", "Zl", "Zp"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > DETAIL_LIMIT:
        cut = text[:DETAIL_LIMIT]
        space = max(cut.rfind(" "), cut.rfind("\n"))
        text = (cut[:space] if space > DETAIL_LIMIT // 2 else cut).rstrip()
    return text


def _fresh(file):
    from mojo.apps.fileman.models import File

    return (File.objects.select_related("group", "file_manager")
            .filter(pk=file.pk).first())


# ---------------------------------------------------------------------------
# The supported interface
# ---------------------------------------------------------------------------

def get_saved_reading(file, *, request, version=None, offset=0, limit=DEFAULT_LIMIT,
                      page=None, include_text=True, include_summary=True, queue=True,
                      installed=None):
    """The saved reading of `file` (a File or its pk) for the caller in
    `request`, bounded to a window of the extracted text.

    Raises `PermissionDeniedException` alike for a missing, inactive,
    unfinished or denied file. `installed` is a test seam standing in for
    `FILEMAN_READING`; leave it unset.
    """
    from mojo.apps.fileman.models import FileReading
    from mojo.apps.fileman.services import describe, reading

    file = _authorized(file, request)
    offset, limit = _window(offset, limit)
    fp = reading.fingerprint(file)
    result = SavedReading(file_id=file.pk, version=opaque(fp), offset=offset)
    if not fp:
        result.reason = "version_unverified"
        return result

    row = FileReading.objects.filter(file_id=file.pk).first()
    if version is not None and version != result.version:
        result.reason = "version_changed"
        return result
    if row is None or row.version != fp:
        enabled = describe.reading_enabled(file.group, installed=installed)
        if not enabled:
            result.reason = "off"
            return result
        result.status = "pending"
        result.reason = "version_changed" if row is not None and row.version else ""
        if queue:
            result.queued = reading.queue(file, installed=installed, key=_want_key(file, fp))
        return result

    result.current = True
    result.coverage = row.coverage
    result.kind = row.kind
    result.source = row.extract_source
    result.pages_read = row.pages_read
    result.pages_total = row.pages_total
    result.text_state = row.text_state
    result.summary_state = row.summary_state
    result.extracted_at = row.extracted_at
    result.summarized_at = row.summarized_at
    if row.text_state == row.DONE:
        if include_text:
            _fill_text(result, row, offset, limit, page)
    elif row.text_state in (row.SKIPPED, row.FAILED):
        result.coverage = "unavailable"
    if row.summary_state == row.DONE:
        result.status = "ready"
        if include_summary:
            result.summary = row.summary
        return result
    if row.summary_state in (row.SKIPPED, row.FAILED):
        result.reason = row.summary_reason
        if row.summary_reason not in RETRY_REASONS:
            return result
    # Waiting, or ended for a reason another attempt may clear.
    enabled = describe.reading_enabled(file.group, installed=installed)
    if not enabled:
        result.reason = result.reason or "off"
        return result
    result.status = "pending"
    if queue and row.summary_state != row.PENDING:
        result.queued = reading.queue(file, installed=installed, key=_want_key(file, fp))
    return result


def _want_key(file, fp):
    # Requests for one version within one slot publish one job.
    return f"reading:{file.pk}:want:{opaque(fp)}:{int(time.time()) // WANT_SLOT}"


def _authorized(file, request):
    from mojo.apps.fileman.models import File

    pk = getattr(file, "pk", file)
    try:
        pk = int(pk)
    except (TypeError, ValueError):
        raise me.PermissionDeniedException("File not found or not allowed")
    row = (File.objects.select_related("group", "file_manager", "user")
           .filter(pk=pk, is_active=True, upload_status=File.COMPLETED).first())
    if row is None or request is None or getattr(request, "user", None) is None:
        raise me.PermissionDeniedException("File not found or not allowed")
    original = getattr(request, "group", None)
    try:
        allowed = File.rest_check_permission(request, "VIEW_PERMS", row)
    finally:
        # The check rebinds request.group to the file's group.
        request.group = original
    if not allowed:
        raise me.PermissionDeniedException("File not found or not allowed")
    return row


def _window(offset, limit):
    try:
        offset = max(0, int(offset or 0))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    return offset, max(1, min(MAX_LIMIT, limit))


def _fill_text(result, row, offset, limit, page):
    text = row.text or ""
    sections = list(row.sections or [])
    result.text_length = len(text)
    if page is not None:
        match = [s for s in sections if s.get("page") == page]
        if not match:
            result.offset = 0
            result.text = ""
            result.next_offset = None
            return
        start, stop = match[0]["start"], min(match[0]["end"], len(text))
        offset = max(offset, start)
    else:
        stop = len(text)
    end = max(offset, min(stop, offset + limit))
    result.offset = offset
    result.text = text[offset:end]
    # The window ends at the page's (or the text's) end; a cursor always advances.
    result.next_offset = end if end < stop else None
    result.sections = [s for s in sections if s["start"] < end and s["end"] > offset]
