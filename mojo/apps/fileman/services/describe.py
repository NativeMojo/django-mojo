"""
A file's summary and the state of describing it (maestro #12677).

One `FileDescription` row per file holds a short plain-text summary, its
state (`""`, `pending`, `done`, `skipped`, `failed`), a coded reason for
skipped and failed, the source (`user`, `ai`, or a short host word), the
checksum of the bytes it was made from, and when.

This module is the only code that writes `FileDescription`. REST
(`File.on_action_description`), host code and the reader all call it.

- A summary a person wrote (`source == "user"`) is never changed by another
  source. A person clearing their summary frees the file to be described
  again.
- A person sending back the text that is already stored changes nothing, so
  a payload returned unchanged never turns an AI summary into a person's.

`reading_enabled(group)` is the switch the reading job obeys: off unless the
install sets `FILEMAN_READING = True` (a Django setting) and the group, one
of its parents, or the global value sets `FILEMAN_READING_ENABLED`.
"""

import re
import unicodedata

from django.db import transaction

from mojo import errors as me
from mojo.helpers import dates
from mojo.helpers.settings import settings


SUMMARY_MAX = 1000

USER = "user"
SOURCE_RE = re.compile(r"^[a-z0-9_]{1,16}$")
REASON_RE = re.compile(r"^[a-z0-9_]{1,32}$")

# The reasons the framework itself uses; a host may add its own word.
REASONS = ("off", "type", "too_large", "secret", "host_veto", "cap",
           "no_text", "refused", "error", "bad_reply")


# ---------------------------------------------------------------------------
# The switch
# ---------------------------------------------------------------------------

def reading_enabled(group, *, installed=None):
    """True when files of `group` should be read.

    Off for a file with no group. Off unless the install turned reading on
    (`FILEMAN_READING`, a Django setting, default off); checked first, so an
    install that never did pays no query. Then `FILEMAN_READING_ENABLED` for
    the group, its parents (up to the settings walk's 10), or the global
    value; default off.

    `installed` is a test seam standing in for `FILEMAN_READING`; leave it
    unset.
    """
    if group is None:
        return False
    if installed is None:
        installed = settings.get_static("FILEMAN_READING", False, kind="bool")
    if not installed:
        return False
    return bool(settings.get("FILEMAN_READING_ENABLED", False, group=group, kind="bool"))


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def as_payload(row):
    """The file payload's `description`: `{summary, state, reason, source, at}`."""
    return {
        "summary": row.summary,
        "state": row.state,
        "reason": row.reason,
        "source": row.source,
        "at": _format_time(row.described_at),
    }


def _format_time(value):
    # The same format the serializer gives `created`, so one payload carries
    # one date format.
    from mojo.serializers.core import serializer

    if value is None:
        return None
    if serializer.SERIALIZE_DATETIME_TO_ISO:
        return value.isoformat()
    if serializer.SERIALIZE_DATETIME_TO_FLOAT:
        return value.timestamp()
    return int(value.timestamp())


def clean_summary(text):
    """A summary as stored: stripped, no control characters but newlines, cut
    to SUMMARY_MAX characters."""
    if not isinstance(text, str):
        raise me.ValueException("A summary must be text")
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(
        char for char in text
        if char == "\n" or unicodedata.category(char) not in ("Cc", "Cf", "Zl", "Zp"))
    return text.strip()[:SUMMARY_MAX].strip()


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

def set_summary(file, text, *, source, checksum="", user=None, expected_checksum=None):
    """Write a file's summary; return True when anything changed.

    - `source`: "user" for a person; `ai` or a short host word otherwise.
    - A row a person wrote is never changed by another source.
    - A person's empty text clears the summary and its state, freeing the
      file to be described again; the same text as stored changes nothing.
    - Otherwise the text, `state = "done"`, the source, the checksum and the
      time are written.
    - With `expected_checksum`, the write happens only while the row is
      `pending` with exactly that checksum; otherwise nothing changes and the
      return is False. The reader passes it so an answer about old bytes never
      lands over newer bytes marked waiting meanwhile.

    `user` is accepted for the record of who called; it is not stored.
    """
    _check_source(source)
    text = clean_summary(text)
    if not isinstance(checksum, str) or len(checksum) > 128:
        raise me.ValueException("A checksum is text of at most 128 characters")
    person = source == USER

    with transaction.atomic():
        row = _locked_row(file)
        if row.source == USER and not person:
            return False
        if expected_checksum is not None and (
                row.checksum != expected_checksum or row.state != row.PENDING):
            return False
        if person and not text:
            if not (row.summary or row.state or row.reason or row.source
                    or row.checksum or row.described_at):
                return False
            row.summary = ""
            row.state = ""
            row.reason = ""
            row.source = ""
            row.checksum = ""
            row.described_at = None
            row.save()
            _announce(file, {"summary", "state"})
            return True
        if person and text == row.summary:
            return False
        if not text:
            raise me.ValueException("A summary cannot be empty")
        changed = {"summary"} if text != row.summary else set()
        if row.state != row.DONE:
            changed.add("state")
        row.summary = text
        row.state = row.DONE
        row.reason = ""
        row.source = source
        row.checksum = checksum
        row.described_at = dates.utcnow()
        row.save()
        _announce(file, changed or {"summary"})
        return True


def mark_pending(file, checksum=None, expected_checksum=None):
    """The reader has the file queued. Never touches a person's summary.

    `checksum`, when given, is the fingerprint of the bytes the state is
    about: see `_set_state`. With `expected_checksum`, nothing changes unless
    the stored checksum is exactly that one, so a row that moved on to newer
    bytes is never set back.
    """
    return _set_state(file, "pending", "", checksum, expected_checksum)


def mark_skipped(file, reason, checksum=None):
    """The file will not be read, and why (`reason`, a short word)."""
    return _set_state(file, "skipped", _check_reason(reason), checksum)


def mark_failed(file, reason, checksum=None):
    """Reading the file failed, and why (`reason`, a short word)."""
    return _set_state(file, "failed", _check_reason(reason), checksum)


def _set_state(file, state, reason, checksum=None, expected_checksum=None):
    """Write a state and reason. A `checksum` that differs from the stored one
    is stored, and the summary and its time are cleared: they described other
    bytes. A person's row is never touched."""
    if checksum is not None and (not isinstance(checksum, str) or len(checksum) > 128):
        raise me.ValueException("A checksum is text of at most 128 characters")
    with transaction.atomic():
        row = _locked_row(file)
        if row.source == USER:
            return False
        if expected_checksum is not None and row.checksum != expected_checksum:
            return False
        new_bytes = checksum is not None and checksum != row.checksum
        if row.state == state and row.reason == reason and not new_bytes:
            return False
        changed = {"state"}
        if new_bytes:
            row.checksum = checksum
            changed.add("summary")
            row.summary = ""
            row.described_at = None
        row.state = state
        row.reason = reason
        row.save()
        _announce(file, changed)
        return True


def _locked_row(file):
    from mojo.apps.fileman.models import FileDescription

    file_id = getattr(file, "pk", None)
    if file_id is None:
        raise me.ValueException("Save the file before describing it")
    FileDescription.objects.get_or_create(file_id=file_id)
    return FileDescription.objects.select_for_update().get(file_id=file_id)


def _check_source(source):
    if not isinstance(source, str) or not SOURCE_RE.match(source):
        raise me.ValueException("A summary source is a short lowercase word, such as user or ai")


def _check_reason(reason):
    if not isinstance(reason, str) or not REASON_RE.match(reason):
        raise me.ValueException(
            "A reason is a short lowercase word, such as " + ", ".join(REASONS))
    return reason


def _announce(file, changed):
    from mojo.apps.fileman import signals
    from mojo.apps.fileman.models import File

    signals.announce(
        signals.file_described, File,
        file_id=file.pk, group_id=getattr(file, "group_id", None),
        changed=frozenset(changed))


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------

def set_from_rest(file, value, request):
    """`File.on_action_description`: a person's summary through the API.

    Takes `{"summary": "..."}`; every other key (`state`, `source`, ...) is
    the server's and is ignored, so the payload can be sent back as read.
    """
    from mojo.models.rest import _resolve_stamp_actor

    if value is None:
        return False
    if not isinstance(value, dict):
        raise me.ValueException('description must be an object, for example {"summary": "..."}')
    if "summary" not in value:
        return False
    text = value.get("summary")
    if text is None:
        text = ""
    return set_summary(file, text, source=USER, user=_resolve_stamp_actor(request))
