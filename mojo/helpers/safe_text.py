"""Pure, settings-free redaction and UTF-8 bounding for scalar text, and the
values a request can hold that PostgreSQL cannot store."""

import json
import math
import re
from urllib.parse import urlsplit, urlunsplit


REDACTED = "[redacted]"
TRUNCATED = "[truncated]"
NUL_REFUSED = "Text cannot contain a NUL character"
SURROGATE_REFUSED = "Text cannot contain a lone surrogate"
NOT_FINITE_REFUSED = "Numbers must be finite"

# How deep the lists and objects of one request value may nest. Python stops at
# 1000 nested calls, and a value is walked by code that uses two for each level:
# past about 450 levels an incident could not be built, and a row that stored
# such JSON could not be read again.
MAX_DEPTH = 200
TOO_DEEP_REFUSED = f"JSON cannot be nested more than {MAX_DEPTH} levels deep"
TOO_MANY_DIGITS_REFUSED = "A number has too many digits"

# The characters PostgreSQL stores in neither a text nor a JSON column. A lone
# surrogate is half of a pair: JSON can escape one ("\ud800") and Python keeps
# it, but UTF-8 has no bytes for it. A whole pair is parsed to one character.
_NUL = re.compile("\x00")
_SURROGATE = re.compile("[\ud800-\udfff]")
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")

# The same, or its JSON escape: a view or a setter may parse JSON sent as text.
# Two escapes that make a whole pair are not a lone surrogate.
_HIGH = r"\\u[dD][89abAB][0-9a-fA-F]{2}"
_LOW = r"\\u[dD][c-fC-F][0-9a-fA-F]{2}"
_NUL_SENT = re.compile("\x00|" + r"\\u0000")
_SURROGATE_SENT = re.compile(
    f"[\ud800-\udfff]|{_HIGH}(?!{_LOW})|(?<!{_HIGH}){_LOW}")

_AWS_KEY = re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_PEM = re.compile(r"-----BEGIN [^-]*(?:PRIVATE KEY|CREDENTIAL)[^-]*-----", re.I)
_LABELED_SECRET = re.compile(
    r"(?i)\b(?:password|secret|token|credential|authorization|private[_ -]?key|"
    r"access[_ -]?key)\s*[:=]\s*[^\s,;]+")
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{8,}=*")
_OPAQUE_TOKEN = re.compile(
    r"(?<![A-Za-z0-9/+=_-])[A-Za-z0-9/+=_-]{32,8192}(?![A-Za-z0-9/+=_-])")
_URL = re.compile(r"https?://[^\s<>'\"]+", re.I)


def _holds(pattern, value):
    """True when `pattern` is in text anywhere in a JSON-like value, keys included.

    A loop, not recursion: a request body may nest deeper than Python's stack.
    """
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if pattern.search(item):
                return True
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return False


def sent_nul(value):
    """True when text in a request holds a NUL, or its escape in JSON sent as text."""
    return _holds(_NUL_SENT, value)


def sent_surrogate(value):
    """True when text in a request holds a lone surrogate, or its escape in JSON
    sent as text."""
    return _holds(_SURROGATE_SENT, value)


def is_not_finite(value):
    """True for a float that is infinite or NaN. The request parser makes one of
    a number too large for a float (1e309), and of the words Infinity and NaN."""
    return isinstance(value, float) and not math.isfinite(value)


def sent_not_finite(value):
    """True when a request holds an infinite number or a NaN, as a number or in
    text that is JSON as a whole. Those words inside a longer text do not count."""
    pending = [value]
    while pending:
        item = pending.pop()
        if is_not_finite(item):
            return True
        if isinstance(item, str):
            try:
                pending.append(json.loads(item))
            except (ValueError, RecursionError):
                pass
        elif isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return False


def is_too_deep(value):
    """True when lists and objects nest more than MAX_DEPTH levels in a value."""
    level = [value] if isinstance(value, (dict, list, tuple)) else []
    for _ in range(MAX_DEPTH):
        if not level:
            return False
        level = [child for item in level
                 for child in (item.values() if isinstance(item, dict) else item)
                 if isinstance(child, (dict, list, tuple))]
    return bool(level)


def sent_too_deep(data):
    """True when the data of a request holds JSON that nests too deeply: in text,
    or as a value a view unpacked from text, since the parser lets none in.

    Brackets in text that is not JSON do not count, unless there are so many
    (thousands) that Python gives up before it can tell.
    """
    if isinstance(data, dict) and any(is_too_deep(value) for value in data.values()):
        return True
    pending = [data]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            try:
                item = json.loads(item)
            except RecursionError:
                return True
            except ValueError:
                continue
            if is_too_deep(item):
                return True
            pending.append(item)
        elif isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return False


def unstorable_reason(value):
    """The message for text in a JSON-like value the database cannot store, or None."""
    if _holds(_NUL, value):
        return NUL_REFUSED
    if _holds(_SURROGATE, value):
        return SURROGATE_REFUSED
    return None


def strip_unstorable(value):
    """A copy of a JSON-like value the database can store: without the characters
    it refuses, and with an infinite number or a NaN as text."""
    if isinstance(value, str):
        return _UNSTORABLE.sub("", value)
    if is_not_finite(value):
        return str(value)
    if isinstance(value, dict):
        return {strip_unstorable(k): strip_unstorable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [strip_unstorable(item) for item in value]
    if isinstance(value, tuple):
        return tuple(strip_unstorable(item) for item in value)
    return value


def bound_utf8(value, max_bytes, marker=TRUNCATED):
    """Return valid UTF-8 text no larger than max_bytes, marker included."""
    text = str(value)
    maximum = max(0, int(max_bytes))
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= maximum:
        return text
    marker_raw = str(marker).encode("utf-8", errors="replace")
    if len(marker_raw) >= maximum:
        return marker_raw[:maximum].decode("utf-8", errors="ignore")
    prefix = raw[:maximum - len(marker_raw)].decode("utf-8", errors="ignore")
    return prefix + marker_raw.decode("utf-8", errors="ignore")


def sanitize_scalar(value, max_input_characters=8192, max_bytes=1000,
                    redacted=REDACTED, truncated=TRUNCATED):
    """Redact secret-shaped scalar text and apply one hard UTF-8 byte cap."""
    if (isinstance(value, (bytes, bytearray)) and
            len(value) > max_input_characters):
        return truncated
    text = str(value)
    if len(text) > max_input_characters:
        return truncated
    if (_AWS_KEY.search(text) or _JWT.search(text) or _PEM.search(text) or
            _LABELED_SECRET.search(text) or _BEARER.search(text)):
        return redacted
    for match in _OPAQUE_TOKEN.finditer(text):
        token = match.group(0)
        counts = {character: token.count(character) for character in set(token)}
        entropy = -sum(
            (count / len(token)) * math.log2(count / len(token))
            for count in counts.values())
        if entropy >= 4.2:
            return redacted
    for match in _URL.finditer(text):
        if match.start() == 0 and match.end() == len(text):
            continue
        try:
            embedded = urlsplit(match.group(0))
        except ValueError:
            return redacted
        if (embedded.netloc and
                (embedded.username is not None or embedded.password is not None or
                 embedded.query or embedded.fragment)):
            # A prose-wrapped URL cannot be safely reconstructed without
            # guessing where punctuation stops. Redact the complete scalar.
            return redacted
    try:
        parsed = urlsplit(text)
    except ValueError:
        parsed = None
    if parsed and parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        host = parsed.hostname or ""
        display_host = f"[{host}]" if ":" in host else host
        try:
            port = parsed.port
        except ValueError:
            return redacted
        default_port = 443 if parsed.scheme.lower() == "https" else 80
        netloc = display_host if port in (None, default_port) else f"{display_host}:{port}"
        query = "redacted" if parsed.query else ""
        text = urlunsplit((parsed.scheme.lower(), netloc, parsed.path, query, ""))
    return bound_utf8(text, max_bytes, marker=truncated)
