"""Content-Disposition helpers for stored files (maestro #12345).

A store that accepts every file type must not let an uploaded HTML or SVG
document render in a reader's browser. The content type is client-declared, so
the control is how the object is served: an object stored with
`Content-Disposition: attachment` downloads from every link that reaches it —
presigned, CDN, or leaked.

`content_disposition()` builds the header value (RFC 6266, with the RFC 5987
`filename*` form for non-ASCII names). `is_inline_safe()` is the short list of
types a browser may display inline without running anything.
"""

import re
from urllib.parse import quote


# Types a browser displays without interpreting active content. SVG is
# deliberately absent: it is an XML document that can carry script.
INLINE_SAFE_TYPES = frozenset((
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/gif",
    "image/webp",
    "image/avif",
    "image/bmp",
    "audio/mpeg",
    "audio/mp4",
    "audio/aac",
    "audio/ogg",
    "audio/wav",
    "audio/x-wav",
    "audio/webm",
    "audio/flac",
    "video/mp4",
    "video/webm",
    "video/ogg",
    "video/quicktime",
    "application/pdf",
    "text/plain",
))

DISPOSITION_TYPES = ("attachment", "inline")

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def is_inline_safe(content_type):
    """True when `content_type` is on the inline-safe list.

    Parameters (`; charset=...`) are ignored and the match is case-insensitive.
    An empty or unknown type is not safe.
    """
    if not content_type:
        return False
    base = str(content_type).split(";", 1)[0].strip().lower()
    return base in INLINE_SAFE_TYPES


def content_disposition(filename=None, disposition="attachment"):
    """Return a Content-Disposition value for `filename`.

    `attachment; filename="report.pdf"` for an ASCII name, plus
    `filename*=UTF-8''...` when the name has characters outside printable
    ASCII. Control characters (including CR/LF) are stripped, so a filename
    can never inject a header. The result is always pure ASCII.
    """
    if disposition not in DISPOSITION_TYPES:
        raise ValueError("disposition must be 'attachment' or 'inline'")
    name = _CONTROL_RE.sub("", str(filename or "")).strip()
    # A path is never part of a download name.
    name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name:
        return disposition

    # The quoted fallback carries no quote at all: some parsers ignore
    # backslash escapes, and a crafted name could then end the value early.
    fallback = "".join(ch if 32 <= ord(ch) < 127 and ch != '"' else "_" for ch in name)
    value = '%s; filename="%s"' % (disposition, fallback)
    if fallback != name:
        value += "; filename*=UTF-8''%s" % quote(name, safe="")
    return value
