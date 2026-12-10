"""Text out of documents: one bounded read of one completed file.

``extract(file)`` returns an ``Extracted``: the document's words (cut to a
character limit), or a few page pictures at a size an AI can read, or one
coded reason why neither. It never raises for a bad file and stores nothing.

- Text files are read directly from their first bytes.
- A PDF's own text comes from ``pdftotext``.
- Word and Excel are read through the PDF copy fileman already made
  (``document_pdf``, else ``document_preview``). LibreOffice is never run here.
- A scan, or a photo, becomes page pictures (``pdftoppm`` or Pillow).

Every tool runs through ``extract_child.py`` (output, memory, CPU and core
limits) under the bounded runner in ``renderer/process.py`` (deadline and
process-group kill). Nothing a tool prints is read, and no log line carries
a file name, a storage path, extracted text or tool output.

See docs/django_developer/fileman/extract.md.
"""

import codecs
import glob
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile

from mojo.helpers import logit

logger = logit.get_logger("fileman", "fileman.log")


REASONS = ("type", "too_large", "no_text", "not_ready", "no_pdf",
           "convert_failed", "tool_missing", "timeout", "error")

# Defaults for the seven settings.
DEFAULT_MAX_BYTES = 52428800      # 50 MB of source
DEFAULT_MAX_PAGES = 30
DEFAULT_MAX_CHARS = 20000
DEFAULT_MAX_IMAGES = 3
DEFAULT_IMAGE_SIDE = 1568
DEFAULT_TIMEOUT = 60              # seconds per tool run
DEFAULT_MEMORY_MB = 1024          # per tool run; Linux only

OUTPUT_MAX_BYTES = 16 * 1024 * 1024   # RLIMIT_FSIZE: what one tool may write
IMAGE_MAX_BYTES = 3750000             # Bedrock's per-image cap for Claude
MAX_PIXELS = 50000000
MIN_CHARS_PER_PAGE = 40
COPY_WAIT_SECONDS = 7200

CHILD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "extract_child.py")
COPY_ROLES = ("document_pdf", "document_preview")
IMAGE_FORMATS = ["JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF"]

TEXT_CONTENT_TYPES = frozenset((
    "application/json", "application/xml", "application/yaml",
    "application/x-yaml", "application/javascript", "application/typescript",
    "application/sql", "application/x-sh", "application/csv",
))
TEXT_EXTENSIONS = frozenset((
    ".txt", ".text", ".md", ".markdown", ".rst", ".csv", ".tsv", ".json",
    ".xml", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".log",
    ".html", ".htm", ".css", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".py",
    ".rb", ".go", ".rs", ".java", ".kt", ".swift", ".c", ".h", ".cpp",
    ".hpp", ".cs", ".php", ".sh", ".sql", ".tex",
))
SVG_CONTENT_TYPES = ("image/svg+xml", "image/svg")

_tool_warned = [False]


class Extracted:
    """What extract() found. ``not_ready`` is the only reason to ask again."""

    def __init__(self, kind="none", text="", truncated=False, images=None,
                 pages=0, reason=None, source="original", sections=None,
                 pages_total=0):
        self.kind = kind            # "text" | "images" | "none"
        self.text = text
        self.truncated = truncated
        self.images = images or []  # [(jpeg bytes, "image/jpeg"), ...]
        self.pages = pages
        self.reason = reason
        self.source = source        # "original" | "document_pdf" | "document_preview"
        # PDF text only: [{"page": n, "start": i, "end": j}] offsets into text.
        self.sections = sections or []
        self.pages_total = pages_total  # 0 when unknown

    def __repr__(self):
        return "Extracted(kind=%s, reason=%s, pages=%s, truncated=%s, chars=%s, images=%s)" % (
            self.kind, self.reason, self.pages, self.truncated, len(self.text), len(self.images))


class _Skip(Exception):
    """A coded reason, raised from deep inside a path."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _none(reason, source="original"):
    return Extracted(kind="none", reason=reason, source=source)


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------

def _setting(name, default):
    """A positive int from settings, else the default (svg_raster.py pattern)."""
    try:
        from mojo.helpers.settings import settings
        value = settings.get(name, default)
    except Exception:
        return default
    try:
        value = int(value)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def clamp(value, ceiling=None, requested=None):
    """``value`` lowered to ``ceiling`` and to ``requested``; never raised."""
    if ceiling is not None:
        value = min(value, ceiling)
    if requested is not None:
        try:
            requested = int(requested)
        except (TypeError, ValueError):
            requested = None
        if requested is not None and requested > 0:
            value = min(value, requested)
    return value


def _limits(max_chars=None, max_images=None):
    from mojo.helpers import llm_images
    return {
        "max_bytes": _setting("FILEMAN_EXTRACT_MAX_BYTES", DEFAULT_MAX_BYTES),
        "max_pages": _setting("FILEMAN_EXTRACT_MAX_PAGES", DEFAULT_MAX_PAGES),
        "max_chars": clamp(_setting("FILEMAN_EXTRACT_MAX_CHARS", DEFAULT_MAX_CHARS),
                           requested=max_chars),
        "max_images": clamp(_setting("FILEMAN_EXTRACT_MAX_IMAGES", DEFAULT_MAX_IMAGES),
                            llm_images.MAX_IMAGES, max_images),
        "image_side": clamp(_setting("FILEMAN_EXTRACT_IMAGE_SIDE", DEFAULT_IMAGE_SIDE),
                            llm_images.MAX_IMAGE_SIDE),
        "timeout": _setting("FILEMAN_EXTRACT_TIMEOUT", DEFAULT_TIMEOUT),
        "memory_mb": _setting("FILEMAN_EXTRACT_MEMORY_MB", DEFAULT_MEMORY_MB),
    }


def text_budget(max_chars):
    """Bytes read for ``max_chars`` characters: four per character, plus slack."""
    return 4 * max_chars + 4096


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

def route(content_type, filename, category, renderer_supports):
    """"pdf" | "text" | "image" | "pdf_copy" | None (None means ``type``)."""
    ct = (content_type or "").split(";")[0].strip().lower()
    ext = os.path.splitext(filename or "")[1].lower()
    if ct == "application/pdf" or category == "pdf":
        return "pdf"
    if ct.startswith("text/") or ct in TEXT_CONTENT_TYPES:
        return "text"
    if ext in TEXT_EXTENSIONS and not ct.startswith(("image/", "audio/", "video/")):
        return "text"
    if category == "image" and ct not in SVG_CONTENT_TYPES:
        return "image"
    if renderer_supports:
        return "pdf_copy"
    return None


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

_CONTROL_RE = re.compile("[\x00-\x08\x0b-\x1f\x7f]")
_BLANK_RUN_RE = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)+")


def decode_text(raw):
    """Decode the first bytes of a text file; None when it looks binary.

    A character cut at the end of ``raw`` is dropped, not an error.
    """
    if raw.startswith(codecs.BOM_UTF8):
        text = codecs.getincrementaldecoder("utf-8")("replace").decode(raw[3:])
    elif raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = codecs.getincrementaldecoder("utf-16")("replace").decode(raw)
    else:
        if b"\x00" in raw:
            return None
        try:
            text = codecs.getincrementaldecoder("utf-8")("strict").decode(raw)
        except UnicodeDecodeError:
            text = raw.decode("cp1252", errors="replace")
    if text:
        controls = len(_CONTROL_RE.findall(text.replace("\r", "").replace("\f", "")))
        if controls > 0.3 * len(text):
            return None
    return text


def clean_text(text, max_chars):
    """Normalise and cut at a whitespace boundary. Returns (text, cut)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_RE.sub("", text)
    text = _BLANK_RUN_RE.sub("\n\n", text).strip()
    if len(text) <= max_chars:
        return text, False
    head = text[:max_chars]
    space = max(head.rfind(" "), head.rfind("\n"), head.rfind("\t"))
    if space > max_chars // 2:
        head = head[:space]
    return head.rstrip(), True


def join_pages(decoded, max_chars):
    """PDF text page by page. Returns (text, cut, sections).

    pdftotext ends every page with a form feed. Each page is cleaned on its
    own and pages are joined with one blank line; ``sections`` holds each
    page's offsets in the joined text. The join is cut like ``clean_text``,
    and sections past the cut are dropped or shortened.
    """
    pages, sections, pos = [], [], 0
    for number, page in enumerate(decoded.split("\f"), 1):
        page, _ = clean_text(page, len(page) + 1)
        if not page:
            continue
        if pages:
            pos += 2
        sections.append({"page": number, "start": pos, "end": pos + len(page)})
        pages.append(page)
        pos += len(page)
    text, cut = clean_text("\n\n".join(pages), max_chars)
    kept = []
    for section in sections:
        if section["start"] >= len(text):
            break
        kept.append(dict(section, end=min(section["end"], len(text))))
    return text, cut, kept


def _read_head(backend, storage_path, budget):
    """The first ``budget`` bytes and whether the file goes on past them."""
    stream = backend.open(storage_path, "rb")
    try:
        chunks = []
        remaining = budget
        while remaining > 0:
            chunk = stream.read(min(remaining, 1 << 16))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        more = remaining <= 0 and bool(stream.read(1))
    finally:
        stream.close()
    return b"".join(chunks), more


def _text(file, limits):
    # Never read more of the source than max_bytes, however many characters
    # are wanted; a longer file is read as a prefix and marked truncated.
    budget = min(text_budget(limits["max_chars"]), limits["max_bytes"])
    raw, more = _read_head(file.file_manager.backend, file.storage_file_path, budget)
    text = decode_text(raw)
    if text is None:
        return _none("type")
    text, cut = clean_text(text, limits["max_chars"])
    if not text:
        return _none("no_text")
    return Extracted(kind="text", text=text, truncated=more or cut)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def limiter_argv(tool_path, args, limits):
    """The command for one bounded tool run."""
    if os.name != "posix":
        return [tool_path] + list(args)
    return [sys.executable, CHILD, str(OUTPUT_MAX_BYTES), str(limits["memory_mb"]),
            str(limits["timeout"]), tool_path] + list(args)


def pdftotext_argv(pages):
    # One page past the cap, to learn whether the document goes on.
    return ["-q", "-enc", "UTF-8", "-eol", "unix", "-f", "1", "-l", str(pages + 1),
            "source.pdf", "out.txt"]


def pdftoppm_argv(count, side):
    return ["-q", "-f", "1", "-l", str(count), "-scale-to", str(side),
            "-jpeg", "-jpegopt", "quality=80", "source.pdf", "page"]


def _child_env():
    # The tool needs none of the worker's database or cloud credentials.
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }


def _run(tool_path, args, limits, cwd):
    """Run one tool; returns its exit code. Raises _Skip on timeout or failure."""
    from mojo.apps.fileman.renderer.process import (
        RendererProcessFailed, RendererProcessTimeout, run as run_process)
    try:
        result = run_process(
            limiter_argv(tool_path, args, limits), timeout=limits["timeout"],
            env=_child_env(), cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except RendererProcessTimeout:
        raise _Skip("timeout")
    except RendererProcessFailed:
        raise _Skip("error")
    if result.returncode == 127:
        raise _Skip("error")
    return result.returncode


def _tool_missing(log):
    if not _tool_warned[0]:
        _tool_warned[0] = True
        log.warning("fileman extract: poppler-utils (pdftotext/pdftoppm) is not installed")
    raise _Skip("tool_missing")


def find_tools():
    return {"pdftotext": shutil.which("pdftotext"), "pdftoppm": shutil.which("pdftoppm")}


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def scan_pdftotext(stream, pages, budget):
    """Read pdftotext output. Returns (kept_bytes, page_ends, kept_over_budget).

    pdftotext ends every page with a form feed. Form feeds are counted over
    the whole output, on raw bytes, before any cleaning. Only the first
    ``pages`` pages are kept, up to ``budget`` bytes.
    """
    kept = []
    kept_len = 0
    page_ends = 0
    over = False
    while True:
        chunk = stream.read(1 << 16)
        if not chunk:
            break
        if page_ends < pages and not over:
            pos = 0
            take_to = len(chunk)
            seen = page_ends
            while seen < pages:
                ff = chunk.find(b"\f", pos)
                if ff < 0:
                    break
                seen += 1
                pos = ff + 1
            if seen >= pages:
                take_to = pos
            piece = chunk[:take_to]
            if kept_len + len(piece) > budget:
                piece = piece[:budget - kept_len]
                over = True
            kept.append(piece)
            kept_len += len(piece)
        page_ends += chunk.count(b"\f")
    return b"".join(kept), page_ends, over


def is_scan(chars, pages_read):
    """True when the text layer is too thin to be the document's words."""
    if pages_read <= 0:
        return True
    return chars / float(pages_read) < MIN_CHARS_PER_PAGE


def _encode_jpeg(path, side):
    """One picture at reading size, JPEG, within the Bedrock byte cap; or None.

    Raises _Skip("too_large") for a picture over MAX_PIXELS and _Skip("type")
    for a format Pillow will not open.
    """
    from PIL import Image, ImageOps
    try:
        img = Image.open(path, formats=IMAGE_FORMATS)
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise _Skip("too_large")
    except Exception:
        raise _Skip("type")
    with img:
        width, height = img.size
        if width * height > MAX_PIXELS:
            raise _Skip("too_large")
        if img.format == "JPEG":
            img.draft("RGB", (side, side))
        img.seek(0)
        frame = ImageOps.exif_transpose(img)
        if frame.mode in ("RGBA", "LA", "P", "PA"):
            frame = frame.convert("RGBA")
            background = Image.new("RGB", frame.size, (255, 255, 255))
            background.paste(frame, mask=frame.split()[-1])
            frame = background
        elif frame.mode != "RGB":
            frame = frame.convert("RGB")
        frame.thumbnail((side, side))
        for quality in (85, 70):
            out = io.BytesIO()
            frame.save(out, format="JPEG", quality=quality)
            data = out.getvalue()
            if len(data) <= IMAGE_MAX_BYTES:
                return data
    return None


def _image_ok(data):
    from mojo.helpers import llm_images
    try:
        llm_images.image_block(data, "image/jpeg")
    except llm_images.ImageInputError:
        return False
    return True


def _pdf_pictures(tool, workdir, limits, count):
    code = _run(tool, pdftoppm_argv(count, limits["image_side"]), limits, workdir)
    if code != 0:
        raise _Skip("error")
    images = []
    for path in sorted(glob.glob(os.path.join(workdir, "page*.jpg")))[:count]:
        with open(path, "rb") as fh:
            data = fh.read()
        if len(data) > IMAGE_MAX_BYTES:
            try:
                data = _encode_jpeg(path, limits["image_side"])
            except _Skip:
                data = None
        if data and _image_ok(data):
            images.append((data, "image/jpeg"))
    return images


def _pdf(workdir, source, tools, limits, log, copy_cut=False):
    """Read ``workdir/source.pdf``: text, or pictures when it is a scan.

    ``copy_cut``: True when this PDF may itself be a cut copy of the
    original (a ``document_preview``), so the result is always partial.
    """
    if not tools.get("pdftotext"):
        _tool_missing(log)
    pages = limits["max_pages"]
    code = _run(tools["pdftotext"], pdftotext_argv(pages), limits, workdir)
    out_path = os.path.join(workdir, "out.txt")
    size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
    if code != 0 and size == 0:
        raise _Skip("error")    # damaged or password-protected
    with open(out_path, "rb") as fh:
        raw, page_ends, over = scan_pdftotext(fh, pages, text_budget(limits["max_chars"]))
    capped = size >= OUTPUT_MAX_BYTES
    pages_read = min(page_ends, pages) or (1 if raw.strip() else 0)
    decoded = codecs.getincrementaldecoder("utf-8")("replace").decode(raw)
    text, cut, sections = join_pages(decoded, limits["max_chars"])
    partial = page_ends > pages or capped or over or cut or copy_cut
    # Known only when the document ended within the pages read.
    total = page_ends if page_ends <= pages and not capped else 0
    chars = len("".join(decoded.split()))
    if not is_scan(chars, pages_read):
        return Extracted(kind="text", text=text, pages=pages_read, source=source,
                         truncated=partial, sections=sections, pages_total=total)
    if not tools.get("pdftoppm"):
        _tool_missing(log)
    # Pictures are bounded by the page cap as well as the picture cap.
    count = min(limits["max_images"], pages)
    images = _pdf_pictures(tools["pdftoppm"], workdir, limits, count)
    if not images:
        raise _Skip("no_text")
    return Extracted(kind="images", text=text, images=images, pages=len(images),
                     source=source, truncated=partial or max(page_ends, 1) > len(images),
                     sections=sections, pages_total=total)


# ---------------------------------------------------------------------------
# Fetching, the PDF copy, images
# ---------------------------------------------------------------------------

def _fetch(backend, storage_path, dest, limit):
    """Copy a stored object to ``dest``; _Skip("too_large") past ``limit`` bytes."""
    stream = backend.open(storage_path, "rb")
    try:
        total = 0
        with open(dest, "wb") as out:
            while True:
                chunk = stream.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise _Skip("too_large")
                out.write(chunk)
    finally:
        stream.close()


def copy_state(rows, automatic_roles, age_seconds):
    """Why there is no finished PDF copy. ``rows`` is [(role, upload_status)]."""
    if not any(role in automatic_roles for role in COPY_ROLES):
        return "no_pdf"
    if age_seconds < COPY_WAIT_SECONDS:
        return "not_ready"
    if any(status == "failed" for _, status in rows):
        return "convert_failed"
    return "no_pdf"


def _document_config(file):
    """(options_by_role, automatic_roles) for the file's group, as the renderer sees them."""
    from mojo.apps.fileman.renderer import config
    from mojo.apps.fileman.renderer.document import DocumentRenderer
    group = getattr(file, "group", None)
    if group is None:
        group = getattr(getattr(file, "file_manager", None), "group", None)
    override = config.load("document", group=group)
    return config.merge(DocumentRenderer.default_renditions,
                        DocumentRenderer.default_automatic_roles(), override)


def _age_seconds(file):
    from django.utils import timezone
    if not file.created:
        return 0
    return (timezone.now() - file.created).total_seconds()


def _pdf_copy(file, workdir, tools, limits, log):
    from mojo.apps.fileman.models import FileRendition
    rows = list(FileRendition.objects.filter(
        original_file=file, role__in=COPY_ROLES).only("role", "upload_status", "storage_path"))
    done = {r.role: r for r in rows
            if r.upload_status == FileRendition.COMPLETED and r.storage_path}
    candidates = [done[role] for role in COPY_ROLES if role in done]
    if not candidates:
        state = copy_state([(r.role, r.upload_status) for r in rows],
                           _document_config(file)[1], _age_seconds(file))
        raise _Skip(state)
    backend = file.file_manager.backend
    dest = os.path.join(workdir, "source.pdf")
    for row in candidates:
        try:
            _fetch(backend, row.storage_path, dest, limits["max_bytes"])
        except _Skip as skip:
            if skip.reason == "too_large":
                continue
            raise
        # A stored preview does not record the page cap it was cut with,
        # so its text can never be shown to be the whole document.
        copy_cut = row.role == "document_preview"
        return _pdf(workdir, row.role, tools, limits, log, copy_cut)
    raise _Skip("too_large")


def _image(file, workdir, limits):
    dest = os.path.join(workdir, "source.img")
    _fetch(file.file_manager.backend, file.storage_file_path, dest, limits["max_bytes"])
    data = _encode_jpeg(dest, limits["image_side"])
    if not data or not _image_ok(data):
        raise _Skip("no_text")
    return Extracted(kind="images", images=[(data, "image/jpeg")])


def _workdir():
    from mojo.helpers.settings import settings
    base = settings.get("MOJO_TEMP_DIR", None) or None
    if base:
        os.makedirs(base, exist_ok=True)
    return tempfile.mkdtemp(prefix="fileman-extract-", dir=base)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def extract(file, max_chars=None, max_images=None, log=None):
    """Text, pictures or a coded reason for one File. Never raises for a bad file.

    ``max_chars`` and ``max_images`` can only lower the configured limits.
    ``log`` is a seam for tests; production leaves it as the fileman logger.
    """
    from mojo.apps.fileman.models import File
    log = log or logger
    if file.upload_status in (File.PENDING, File.UPLOADING):
        return _none("not_ready")
    if file.upload_status != File.COMPLETED:
        return _none("error")
    workdir = None
    try:
        from mojo.apps.fileman.renderer.document import DocumentRenderer
        path = route(file.content_type, file.filename, file.category,
                     DocumentRenderer.supports_file(file))
        if path is None:
            return _none("type")
        limits = _limits(max_chars, max_images)
        if path == "text":
            return _text(file, limits)
        workdir = _workdir()
        tools = find_tools()
        if path == "image":
            return _image(file, workdir, limits)
        if path == "pdf":
            _fetch(file.file_manager.backend, file.storage_file_path,
                   os.path.join(workdir, "source.pdf"), limits["max_bytes"])
            return _pdf(workdir, "original", tools, limits, log)
        return _pdf_copy(file, workdir, tools, limits, log)
    except _Skip as skip:
        return _none(skip.reason)
    except Exception as exc:
        # The pk and the class only: backend and botocore messages carry the
        # storage path, which holds the uploaded name.
        log.error("fileman extract failed for file %s: %s", file.pk, type(exc).__name__)
        return _none("error")
    finally:
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)
