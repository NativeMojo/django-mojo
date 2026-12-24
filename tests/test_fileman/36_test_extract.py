"""Text out of documents (maestro #12681): services/extract.py.

Every fixture is made inside the tests: text, a Pillow image, PDFs written as
bytes. Nothing changes a setting; limits are exercised through the pure clamp
function and the max_chars / max_images arguments. The real-tool tests need
poppler (pdftotext, pdftoppm) and return early without it.
"""
import io
import os
import shutil
import struct
import subprocess
import sys
import tempfile

from testit import helpers as th
from testit.helpers import assert_eq, assert_true

TEST_USER = "fileman_extract_user"
MANAGER_NAME = "extract_regression"


def _text_pdf(pages):
    """A minimal PDF with one line of Helvetica text per page."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", None,
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for index, line in enumerate(pages):
        page_id = 4 + 2 * index
        kids.append(page_id)
        stream = ("BT /F1 12 Tf 72 720 Td (%s) Tj ET" % line).encode("latin-1")
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (page_id + 1))
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (
        b" ".join(b"%d 0 R" % kid for kid in kids), len(kids))
    pdf = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(pdf)
    pdf += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    pdf += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    pdf += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, xref)
    return pdf


def _picture_pdf(pages=1):
    """A PDF holding only pictures, one per page: no text layer, like a scan."""
    from PIL import Image
    buf = io.BytesIO()
    images = [Image.new("RGB", (800, 600), (200, 30 * n, 30)) for n in range(pages)]
    images[0].save(buf, format="PDF", save_all=True, append_images=images[1:])
    return buf.getvalue()


def _png(width, height):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", (width, height), (10, 120, 200, 128)).save(buf, format="PNG")
    return buf.getvalue()


def _lossless_jpeg(width, height, components):
    """A valid lossless (SOF3) JPEG of one flat grey; Pillow cannot write one.

    Every pixel equals the predictor's starting value, so each difference is
    zero and is stored as the single bit 0.
    """
    def segment(marker, body):
        return b"\xff" + bytes([marker]) + struct.pack(">H", len(body) + 2) + body

    ids = {1: b"\x01", 3: b"RGB"}[components]
    huffman = segment(0xC4, bytes([0, 1] + [0] * 15 + [0]))
    frame = segment(0xC3, struct.pack(">BHHB", 8, height, width, components)
                    + b"".join(bytes([i, 0x11, 0]) for i in ids))
    scan = segment(0xDA, bytes([components]) + b"".join(bytes([i, 0]) for i in ids)
                   + bytes([1, 0, 0]))
    pixels = bytes((width * height * components + 7) // 8)
    return b"\xff\xd8" + huffman + frame + scan + pixels + b"\xff\xd9"


def _make_file(opts, filename, content_type, category, data, status=None):
    from mojo.apps.fileman.models import File
    f = File(filename=filename, content_type=content_type, category=category,
             file_size=len(data), file_manager_id=opts.fm_id, user=opts.user,
             upload_status=status or File.COMPLETED)
    f.generate_storage_filename()
    f.save()
    full_path = os.path.join(opts.tmpdir, f.storage_file_path.lstrip("/"))
    os.makedirs(os.path.dirname(full_path), exist_ok=True)
    with open(full_path, "wb") as fh:
        fh.write(data)
    return f


def _add_rendition(opts, f, role, status, data=None):
    from mojo.apps.fileman.models import FileRendition
    storage_path = ""
    if data is not None:
        storage_path = os.path.join(os.path.dirname(f.storage_file_path), "copy-%s.pdf" % f.pk)
        full_path = os.path.join(opts.tmpdir, storage_path.lstrip("/"))
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, "wb") as fh:
            fh.write(data)
    return FileRendition.objects.create(
        original_file=f, filename="copy.pdf", storage_path=storage_path,
        content_type="application/pdf", category="pdf", role=role, upload_status=status)


def _age(f, seconds):
    from datetime import timedelta
    from django.utils import timezone
    from mojo.apps.fileman.models import File
    File.objects.filter(pk=f.pk).update(created=timezone.now() - timedelta(seconds=seconds))
    f.refresh_from_db()


def _workdirs():
    base = tempfile.gettempdir()
    return {name for name in os.listdir(base) if name.startswith("fileman-extract-")}


class _Log:
    """Captures what extract() logs, in place of the fileman logger."""

    def __init__(self):
        self.lines = []

    def _add(self, msg, *args):
        self.lines.append(msg % args if args else msg)

    error = warning = info = debug = _add


@th.django_unit_setup()
def setup_extract(opts):
    from mojo.apps.account.models import User
    from mojo.apps.fileman.models import File, FileManager
    from mojo.helpers import paths

    user = User.objects.filter(username=TEST_USER).last()
    if user is None:
        user = User(username=TEST_USER, email="%s@example.com" % TEST_USER)
        user.save()
    opts.user = user

    File.objects.filter(user=user).delete()
    FileManager.objects.filter(name=MANAGER_NAME).delete()
    opts.tmpdir = os.path.join(str(paths.VAR_ROOT), "test_fileman_extract")
    shutil.rmtree(opts.tmpdir, ignore_errors=True)
    os.makedirs(opts.tmpdir)

    manager = FileManager(name=MANAGER_NAME, backend_type="file", backend_url="file://",
                          user=user, is_active=True, is_default=False)
    manager.save()
    manager.set_setting("base_path", opts.tmpdir)
    manager.save(update_fields=["mojo_secrets", "modified"])
    opts.fm_id = manager.pk
    opts.has_poppler = bool(shutil.which("pdftotext") and shutil.which("pdftoppm"))


# ---------------------------------------------------------------------------
# Pure functions
# ---------------------------------------------------------------------------

@th.unit_test("route sends each content type to the right reader")
def test_route_table(opts):
    from mojo.apps.fileman.services.extract import route

    cases = [
        (("application/pdf", "a.pdf", "pdf", True), "pdf"),
        (("text/plain", "a.txt", "text", False), "text"),
        (("text/markdown", "a.md", "text", False), "text"),
        (("text/csv", "a.csv", "csv", False), "text"),
        (("application/json", "a.json", "other", False), "text"),
        (("application/vnd.ms-excel", "export.csv", "spreadsheet", True), "text"),
        (("application/octet-stream", "main.py", "other", False), "text"),
        (("image/png", "a.png", "image", False), "image"),
        (("image/svg+xml", "a.svg", "image", False), None),
        (("application/msword", "a.doc", "document", True), "pdf_copy"),
        (("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
          "a.xlsx", "spreadsheet", True), "pdf_copy"),
        (("application/vnd.openxmlformats-officedocument.presentationml.presentation",
          "a.pptx", "other", False), None),
        (("application/zip", "a.zip", "archive", False), None),
        (("audio/mpeg", "a.mp3", "audio", False), None),
        (("video/mp4", "a.mp4", "video", False), None),
        (("image/png", "a.csv", "image", False), "image"),
        (("application/x-unknown", "a.bin", "other", False), None),
    ]
    for args, expected in cases:
        assert_eq(route(*args), expected, "route%r must be %r" % (args, expected))


@th.unit_test("decode_text honours BOMs, drops a cut character and spots binary")
def test_decode_text(opts):
    import codecs
    from mojo.apps.fileman.services.extract import decode_text

    assert_eq(decode_text(codecs.BOM_UTF8 + "héllo".encode()), "héllo",
              "a UTF-8 BOM must be stripped")
    assert_eq(decode_text("hi there".encode("utf-16")), "hi there",
              "a UTF-16 file with a BOM must decode")
    cut = "naïve café".encode()[:-1]
    assert_eq(decode_text(cut), "naïve caf",
              "a multi-byte character cut at the read boundary must be dropped, not fail")
    assert_eq(decode_text("caf\xe9 au lait".encode("cp1252")), "caf\xe9 au lait",
              "bytes that are not UTF-8 must fall back to cp1252")
    assert_true(decode_text(b"abc\x00def") is None, "a NUL byte without a UTF-16 BOM is binary")
    assert_true(decode_text(bytes(range(1, 9)) * 20) is None,
                "mostly control characters is binary")
    assert_eq(decode_text(b"a\tb\nc"), "a\tb\nc", "tabs and newlines are text")


@th.unit_test("clean_text normalises, collapses blank lines and cuts at whitespace")
def test_clean_text(opts):
    from mojo.apps.fileman.services.extract import clean_text

    text, cut = clean_text("one\r\ntwo\x07\n\n\n\n three ", 100)
    assert_eq(text, "one\ntwo\n\n three", "newlines normalised, controls dropped, blank runs collapsed")
    assert_true(not cut, "short text is not cut")
    text, cut = clean_text("alpha beta gamma delta", 13)
    assert_eq(text, "alpha beta", "the cut must fall on a whitespace boundary")
    assert_true(cut, "a cut must be reported")
    assert_eq(clean_text(" \n\x01\n ", 10)[0], "", "nothing but whitespace cleans to empty")


@th.unit_test("join_pages: pages cleaned one by one, joined by a blank line, with their offsets")
def test_join_pages(opts):
    from mojo.apps.fileman.services.extract import join_pages

    text, cut, sections = join_pages("Page one\n\n\n\nmore\fPage two  \f\fFour\f", 1000)
    assert_eq(text, "Page one\n\nmore\n\nPage two\n\nFour", "pages are joined with one blank line")
    assert_true(not cut, "short text is not cut")
    assert_eq([s["page"] for s in sections], [1, 2, 4], "an empty page has no section; numbers keep their place")
    for section in sections:
        piece = text[section["start"]:section["end"]]
        assert_true(piece and "\n\n\n" not in piece and piece == piece.strip(),
                    f"page {section['page']} offsets frame its text, got {piece!r}")
    assert_eq(text[sections[2]["start"]:sections[2]["end"]], "Four", "the last page is framed exactly")

    text, cut, sections = join_pages("aaaa bbbb\fcccc dddd\feeee", 12)
    assert_true(cut, "a join past max_chars is cut")
    assert_eq(text, "aaaa bbbb", "the cut falls on a whitespace boundary")
    assert_eq(sections, [{"page": 1, "start": 0, "end": 9}], "sections past the cut are dropped")
    text, cut, sections = join_pages("aaaa bbbb\fcccc dddd eeee ffff", 22)
    assert_eq(sections[-1], {"page": 2, "start": 11, "end": len(text)},
              "a section the cut falls inside is shortened to the text kept")


@th.unit_test("pdftotext output: pages counted from raw form feeds, first pages kept")
def test_scan_pdftotext(opts):
    from mojo.apps.fileman.services.extract import is_scan, scan_pdftotext

    raw = b"page one\fpage two\fpage three\f"
    kept, ends, over = scan_pdftotext(io.BytesIO(raw), 2, 1000)
    assert_eq(kept, b"page one\fpage two\f", "only the first two pages are kept")
    assert_eq(ends, 3, "every form feed is counted, past the cap too")
    assert_true(not over, "within budget")
    kept, ends, over = scan_pdftotext(io.BytesIO(raw), 5, 4)
    assert_eq((kept, ends, over), (b"page", 3, True), "the byte budget cuts the kept text")
    assert_true(is_scan(10, 1), "10 characters on one page is a scan")
    assert_true(not is_scan(400, 2), "200 characters a page is text")
    assert_true(is_scan(0, 0), "no pages read is a scan")


@th.unit_test("tool command lines: fixed local names, limiter in front")
def test_argv(opts):
    from mojo.apps.fileman.services import extract as ex

    assert_eq(ex.pdftotext_argv(30),
              ["-q", "-enc", "UTF-8", "-eol", "unix", "-f", "1", "-l", "31",
               "source.pdf", "out.txt"],
              "pdftotext asks for one page past the cap and writes out.txt")
    assert_eq(ex.pdftoppm_argv(3, 1568),
              ["-q", "-f", "1", "-l", "3", "-scale-to", "1568", "-jpeg", "-jpegopt",
               "quality=80", "source.pdf", "page"],
              "pdftoppm makes at most `count` JPEG pages at reading size")
    argv = ex.limiter_argv("/usr/bin/pdftotext", ["a"], {"memory_mb": 1024, "timeout": 60})
    if os.name == "posix":
        assert_eq(argv, [sys.executable, ex.CHILD, str(ex.OUTPUT_MAX_BYTES), "1024", "60",
                         "/usr/bin/pdftotext", "a"],
                  "every POSIX tool run goes through the limiter child")
    else:
        assert_eq(argv, ["/usr/bin/pdftotext", "a"], "other platforms run the tool directly")


@th.unit_test("limits can only be lowered, and pictures never exceed the AI helper's cap")
def test_clamps(opts):
    from mojo.apps.fileman.services import extract as ex
    from mojo.helpers import llm_images

    assert_eq(ex.clamp(20000, requested=500), 500, "a caller may lower max_chars")
    assert_eq(ex.clamp(20000, requested=50000), 20000, "a caller may not raise max_chars")
    assert_eq(ex.clamp(9, llm_images.MAX_IMAGES), llm_images.MAX_IMAGES,
              "a picture setting over five is clamped to the helper's cap")
    assert_eq(ex.clamp(9000, llm_images.MAX_IMAGE_SIDE), llm_images.MAX_IMAGE_SIDE,
              "the picture side is clamped to the helper's cap")
    assert_eq(ex.clamp(3, 5, "junk"), 3, "a junk request is ignored")
    limits = ex._limits(max_chars=10, max_images=99)
    assert_eq(limits["max_chars"], 10, "max_chars argument lowers the limit")
    assert_true(limits["max_images"] <= llm_images.MAX_IMAGES, "max_images can never pass five")


@th.unit_test("copy_state: not_ready only while a copy can still appear")
def test_copy_state(opts):
    from mojo.apps.fileman.services.extract import COPY_WAIT_SECONDS, copy_state

    auto = ("document_pdf", "document_preview", "thumbnail")
    old = COPY_WAIT_SECONDS + 1
    assert_eq(copy_state([], ("thumbnail",), 0), "no_pdf", "both PDF roles off is no_pdf at once")
    assert_eq(copy_state([], auto, 10), "not_ready", "a young file may still get its copy")
    assert_eq(copy_state([("document_pdf", "failed")], auto, 10), "not_ready",
              "a young FAILED row is retried, so still not_ready")
    assert_eq(copy_state([("document_pdf", "failed")], auto, old), "convert_failed",
              "an old FAILED row is final")
    assert_eq(copy_state([], auto, old), "no_pdf", "an old file with no copy is no_pdf")


# ---------------------------------------------------------------------------
# File backend
# ---------------------------------------------------------------------------

@th.django_unit_test("text files are read directly, cut to the limit, binary refused")
def test_text_files(opts):
    from mojo.apps.fileman.services.extract import extract

    short = _make_file(opts, "notes.txt", "text/plain", "text", b"Hello reader.\nSecond line.")
    result = extract(short)
    assert_eq((result.kind, result.text, result.truncated), ("text", "Hello reader.\nSecond line.", False),
              "a short text file comes back whole")

    long_file = _make_file(opts, "long.md", "text/markdown", "text", b"word " * 5000)
    result = extract(long_file, max_chars=50)
    assert_eq(result.kind, "text", "a long text file is still text")
    assert_true(len(result.text) <= 50 and result.truncated,
                "a long file is cut to max_chars and marked truncated")

    csv = _make_file(opts, "export.csv", "application/vnd.ms-excel", "spreadsheet", b"a,b\n1,2\n")
    assert_eq(extract(csv).text, "a,b\n1,2", "an Excel-typed CSV is read as text")

    binary = _make_file(opts, "fake.txt", "text/plain", "text", b"\x00\x01\x02binary\x00" * 50)
    assert_eq(extract(binary).reason, "type", "binary bytes behind a text name are `type`")

    archive = _make_file(opts, "bundle.zip", "application/zip", "archive", b"PK\x03\x04junk")
    assert_eq(extract(archive).reason, "type", "an archive is `type`")


@th.django_unit_test("the download stops at the byte limit")
def test_fetch_stops_at_limit(opts):
    from mojo.apps.fileman.models import File
    from mojo.apps.fileman.services import extract as ex

    big = _make_file(opts, "big.pdf", "application/pdf", "pdf", b"x" * (3 * 1024 * 1024))
    big = File.objects.get(pk=big.pk)
    dest = os.path.join(opts.tmpdir, "fetch-dest.bin")
    refused = None
    try:
        ex._fetch(big.file_manager.backend, big.storage_file_path, dest, 1024 * 1024)
    except ex._Skip as skip:
        refused = skip.reason
    assert_eq(refused, "too_large", "a source over the limit is `too_large`")
    assert_true(os.path.getsize(dest) <= 1024 * 1024,
                "the copy must stop at the limit, not after downloading everything")


@th.django_unit_test("Word files: not_ready while young, then no_pdf or convert_failed")
def test_office_copy_states(opts):
    from mojo.apps.fileman.services.extract import COPY_WAIT_SECONDS, extract

    docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    young = _make_file(opts, "young.docx", docx, "document", b"PK\x03\x04docx")
    assert_eq(extract(young).reason, "not_ready", "a young Word file with no copy is not_ready")

    old = _make_file(opts, "old.docx", docx, "document", b"PK\x03\x04docx")
    _age(old, COPY_WAIT_SECONDS + 60)
    assert_eq(extract(old).reason, "no_pdf", "an old Word file with no copy is no_pdf")

    failed = _make_file(opts, "failed.docx", docx, "document", b"PK\x03\x04docx")
    _add_rendition(opts, failed, "document_pdf", "failed")
    _age(failed, COPY_WAIT_SECONDS + 60)
    assert_eq(extract(failed).reason, "convert_failed",
              "an old Word file whose copy failed is convert_failed")


@th.django_unit_test("an image comes back as one JPEG at reading size the AI helper accepts")
def test_image(opts):
    from mojo.apps.fileman.services import extract as ex
    from mojo.helpers import llm_images
    from PIL import Image

    photo = _make_file(opts, "photo.png", "image/png", "image", _png(3000, 2000))
    result = ex.extract(photo)
    assert_eq((result.kind, len(result.images)), ("images", 1), "an image gives one picture")
    data, media_type = result.images[0]
    assert_eq(media_type, "image/jpeg", "pictures are JPEG")
    assert_true(len(data) <= ex.IMAGE_MAX_BYTES, "within the Bedrock byte cap")
    with Image.open(io.BytesIO(data)) as img:
        assert_true(max(img.size) <= ex.DEFAULT_IMAGE_SIDE,
                    "long side within the setting, got %r" % (img.size,))
    llm_images.image_block(data, "image/jpeg")

    junk = _make_file(opts, "junk.png", "image/png", "image", b"not an image at all")
    assert_eq(ex.extract(junk).reason, "type", "an image Pillow will not open is `type`")


@th.django_unit_test("a lossless JPEG is refused, and never crashes the process that shrinks it")
def test_lossless_jpeg(opts):
    """Pillow before 13 writes past its buffer here (CVE-2026-112403, maestro #5141)."""
    from mojo.apps.fileman.renderer.image import ImageRenderer
    from mojo.apps.fileman.services import extract as ex
    import PIL
    from PIL import Image

    grey = _make_file(opts, "grey.jpg", "image/jpeg", "image", _lossless_jpeg(4000, 3400, 1))
    colour = _make_file(opts, "colour.jpg", "image/jpeg", "image", _lossless_jpeg(4000, 3400, 3))
    paths = [os.path.join(opts.tmpdir, f.storage_file_path.lstrip("/")) for f in (grey, colour)]

    # A child goes first: an unsafe Pillow must fail this test, not kill the runner.
    # At this size Pillow 12.3 crashed 20 times out of 20; at 1200x1100, about half.
    script = ("import sys\nfrom PIL import Image\n"
              "for path in sys.argv[1:]:\n"
              "    with Image.open(path, formats=['JPEG']) as img:\n"
              "        assert img.size == (4000, 3400), img.size\n"
              "        try:\n"
              "            img.thumbnail((150, 150))\n"
              "        except OSError:\n"
              "            pass\n")
    child = subprocess.run([sys.executable, "-I", "-c", script, *paths],
                           capture_output=True, text=True, timeout=60)
    assert_eq(child.returncode, 0,
              "shrinking a lossless JPEG crashed Pillow: %s" % child.stderr[-300:])
    # Not every system notices the overwrite, so the version is checked too.
    assert_true(int(PIL.__version__.split(".")[0]) >= 13,
                "Pillow %s is older than the fixed 13.0.0" % PIL.__version__)

    log = _Log()
    assert_eq(ex.extract(grey, log=log).reason, "error", "the file reader refuses the picture")
    assert_eq(log.lines, ["fileman extract failed for file %s: OSError" % grey.pk],
              "the refusal is logged once, without the file's name")
    try:
        ImageRenderer(colour)._process_image(paths[1], 150, 150)
        refused = False
    except OSError:
        refused = True
    assert_true(refused, "the preview maker refuses the picture")

    # An ordinary JPEG still shrinks on both paths.
    buf = io.BytesIO()
    Image.new("RGB", (1200, 1100), (200, 40, 40)).save(buf, format="JPEG")
    plain = _make_file(opts, "plain.jpg", "image/jpeg", "image", buf.getvalue())
    assert_eq(ex.extract(plain).kind, "images", "an ordinary JPEG is still read")
    path = os.path.join(opts.tmpdir, plain.storage_file_path.lstrip("/"))
    preview = ImageRenderer(plain)._process_image(path, 150, 150)[0]
    with Image.open(preview) as img:
        assert_eq(img.size, (150, 138), "an ordinary JPEG still gets its preview")
        red, green, blue = img.convert("RGB").getpixel((75, 69))
    assert_true(abs(red - 200) < 6 and abs(green - 40) < 6 and abs(blue - 40) < 6,
                "the preview keeps the colour, got %r" % ((red, green, blue),))


@th.django_unit_test("upload state: pending is not_ready, failed is error")
def test_upload_state(opts):
    from mojo.apps.fileman.models import File
    from mojo.apps.fileman.services.extract import extract

    pending = _make_file(opts, "pending.txt", "text/plain", "text", b"x", status=File.PENDING)
    assert_eq(extract(pending).reason, "not_ready", "a pending upload is not_ready")
    failed = _make_file(opts, "failed.txt", "text/plain", "text", b"x", status=File.FAILED)
    assert_eq(extract(failed).reason, "error", "a failed upload is error")


# ---------------------------------------------------------------------------
# Limiter child (real process, no poppler)
# ---------------------------------------------------------------------------

@th.unit_test("the limiter stops a tool at the output cap; a missing tool exits 127")
def test_limiter_child(opts):
    from mojo.apps.fileman.services.extract import CHILD

    if os.name != "posix":
        return
    workdir = tempfile.mkdtemp(prefix="extract-child-test-")
    try:
        subprocess.run([sys.executable, CHILD, "4096", "1024", "10", "/bin/sh", "-c",
                        "yes > out.txt"], cwd=workdir, timeout=20)
        size = os.path.getsize(os.path.join(workdir, "out.txt"))
        assert_true(0 < size <= 4096, "the tool must stop at the 4096-byte cap, wrote %d" % size)
        missing = subprocess.run([sys.executable, CHILD, "4096", "1024", "10",
                                  "/nonexistent/extract-tool"], timeout=20)
        assert_eq(missing.returncode, 127, "a tool that cannot exec exits 127")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Real tools
# ---------------------------------------------------------------------------

@th.tier("extended")
@th.django_unit_test("pdftotext: a two-page PDF capped at one page is text, one page, truncated")
def test_real_pdf_text(opts):
    from mojo.apps.fileman.services import extract as ex

    if not opts.has_poppler:
        return
    workdir = tempfile.mkdtemp(prefix="extract-real-test-")
    try:
        with open(os.path.join(workdir, "source.pdf"), "wb") as fh:
            fh.write(_text_pdf(["The first page carries enough words to count as real text.",
                                "The second page carries enough words to count as text too."]))
        limits = dict(ex._limits(), max_pages=1)
        result = ex._pdf(workdir, "original", ex.find_tools(), limits, _Log())
        assert_eq((result.kind, result.pages, result.truncated), ("text", 1, True),
                  "one page read of two must be text, one page, truncated")
        assert_true("first page" in result.text and "second page" not in result.text,
                    "only the first page's words come back")
        assert_eq(result.sections, [{"page": 1, "start": 0, "end": len(result.text)}],
                  "the page read has its section")
        assert_eq(result.pages_total, 0, "a document going on past the cap has no known total")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@th.tier("extended")
@th.django_unit_test("pdftoppm: a picture-only PDF becomes page pictures")
def test_real_pdf_scan(opts):
    from mojo.apps.fileman.services.extract import extract
    from mojo.helpers import llm_images

    if not opts.has_poppler:
        return
    scan = _make_file(opts, "scan.pdf", "application/pdf", "pdf", _picture_pdf())
    result = extract(scan)
    assert_eq((result.kind, len(result.images)), ("images", 1), "a scan gives one picture per page")
    llm_images.image_block(result.images[0][0], "image/jpeg")


@th.tier("extended")
@th.django_unit_test("a Word file is read through its finished PDF copy")
def test_real_office_copy(opts):
    from mojo.apps.fileman.services.extract import extract

    if not opts.has_poppler:
        return
    docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    word = _make_file(opts, "letter.docx", docx, "document", b"PK\x03\x04docx")
    _add_rendition(opts, word, "document_pdf", "completed",
                   _text_pdf(["Dear reader, this letter has enough words to be read as text."]))
    result = extract(word)
    assert_eq((result.kind, result.source), ("text", "document_pdf"),
              "the Word file's words come from document_pdf")
    assert_true("Dear reader" in result.text, "the copy's words come back")


@th.tier("extended")
@th.django_unit_test("a scan's pictures stop at the page cap and say the document goes on")
def test_real_scan_page_cap(opts):
    from mojo.apps.fileman.services import extract as ex

    if not opts.has_poppler:
        return
    workdir = tempfile.mkdtemp(prefix="extract-real-test-")
    try:
        with open(os.path.join(workdir, "source.pdf"), "wb") as fh:
            fh.write(_picture_pdf(4))
        limits = dict(ex._limits(), max_pages=1, max_images=3)
        result = ex._pdf(workdir, "original", ex.find_tools(), limits, _Log())
        assert_eq(result.kind, "images", "a four-page scan is pictures")
        assert_eq((len(result.images), result.pages), (1, 1),
                  "a page cap of 1 allows one picture, even with an image cap of 3")
        assert_true(result.truncated, "pages past the cap must be reported as truncated")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@th.tier("extended")
@th.django_unit_test("a scan's thin text cut by max_chars is reported as truncated")
def test_real_scan_text_cut(opts):
    from mojo.apps.fileman.services import extract as ex

    if not opts.has_poppler:
        return
    workdir = tempfile.mkdtemp(prefix="extract-real-test-")
    try:
        with open(os.path.join(workdir, "source.pdf"), "wb") as fh:
            fh.write(_text_pdf(["one two three four five"]))
        limits = dict(ex._limits(), max_chars=5)
        result = ex._pdf(workdir, "original", ex.find_tools(), limits, _Log())
        assert_eq((result.kind, len(result.images)), ("images", 1),
                  "a page with too little text is read as a scan")
        assert_true(len(result.text) <= 5, "the thin text is cut to max_chars")
        assert_true(result.truncated, "text cut by max_chars must be reported as truncated")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@th.tier("extended")
@th.django_unit_test("a Word file read from a preview at its page cap is reported as partial")
def test_real_preview_fallback_partial(opts):
    from mojo.apps.fileman.services.extract import extract

    if not opts.has_poppler:
        return
    docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    word = _make_file(opts, "long-report.docx", docx, "document", b"PK\x03\x04docx")
    line = "This page of the long report carries enough words to read as text."
    _add_rendition(opts, word, "document_preview", "completed", _text_pdf([line] * 20))
    result = extract(word)
    assert_eq((result.kind, result.source, result.pages), ("text", "document_preview", 20),
              "the preview's 20 pages are read")
    assert_true(result.truncated,
                "a preview at the renderer's 20-page cap may have lost the original's later "
                "pages, so it must be reported as partial")


@th.tier("extended")
@th.django_unit_test("a preview below today's page cap is still partial; a full PDF copy is not")
def test_real_preview_short_still_partial(opts):
    from mojo.apps.fileman.services.extract import extract

    if not opts.has_poppler:
        return
    docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    line = "This page of the short report carries enough words to read as text."
    preview = _make_file(opts, "short-preview.docx", docx, "document", b"PK\x03\x04docx")
    _add_rendition(opts, preview, "document_preview", "completed", _text_pdf([line] * 5))
    result = extract(preview)
    assert_eq((result.kind, result.source, result.pages), ("text", "document_preview", 5),
              "the preview's 5 pages are read")
    assert_true(result.truncated,
                "a stored preview does not record the page cap it was cut with, so even "
                "5 pages under today's cap of 20 must be reported as partial")

    full = _make_file(opts, "short-full.docx", docx, "document", b"PK\x03\x04docx")
    _add_rendition(opts, full, "document_pdf", "completed", _text_pdf([line] * 5))
    result = extract(full)
    assert_eq((result.kind, result.source, result.pages), ("text", "document_pdf", 5),
              "the full PDF copy's 5 pages are read")
    assert_true(not result.truncated, "a complete document_pdf copy is not partial")


@th.django_unit_test("the text reader never reads past the source-byte limit")
def test_text_honours_max_bytes(opts):
    from mojo.apps.fileman.services import extract as ex

    big = _make_file(opts, "big-notes.txt", "text/plain", "text", b"abcd " * 1000)
    limits = dict(ex._limits(), max_bytes=10)
    result = ex._text(big, limits)
    assert_eq(result.kind, "text", "the first bytes of a long text file are still text")
    assert_true(len(result.text) <= 10,
                "at most max_bytes of source may be read, got %d characters" % len(result.text))
    assert_true(result.truncated, "a text file longer than max_bytes is reported as truncated")


@th.django_unit_test("with no pdftotext the PDF reader is tool_missing")
def test_tool_missing(opts):
    from mojo.apps.fileman.services import extract as ex

    reason = None
    try:
        ex._pdf(tempfile.gettempdir(), "original", {"pdftotext": None, "pdftoppm": None},
                ex._limits(), _Log())
    except ex._Skip as skip:
        reason = skip.reason
    assert_eq(reason, "tool_missing", "a missing tool is tool_missing, never a crash")


# ---------------------------------------------------------------------------
# Logs, the runner pin, the work folder
# ---------------------------------------------------------------------------

@th.django_unit_test("a failing read logs neither the file name nor the storage path")
def test_logs_carry_no_names(opts):
    from mojo.apps.fileman.services.extract import extract

    marker = "zz-private-quarterly-numbers"
    doc = _make_file(opts, marker + ".pdf", "application/pdf", "pdf", b"%PDF-1.4")
    os.remove(os.path.join(opts.tmpdir, doc.storage_file_path.lstrip("/")))
    log = _Log()
    result = extract(doc, log=log)
    assert_eq(result.reason, "error", "an unreadable file is error")
    assert_true(log.lines, "the failure must be logged")
    joined = "\n".join(log.lines)
    assert_true(marker not in joined and doc.storage_file_path not in joined,
                "logs must not carry the name or path: %r" % joined)


@th.unit_test("extract does not bypass the bounded process runner")
def test_no_raw_subprocess_run(opts):
    import inspect
    from mojo.apps.fileman.services import extract

    assert_true("subprocess.run(" not in inspect.getsource(extract),
                "extract must use renderer.process.run instead of raw subprocess.run")


@th.django_unit_test("the work folder is removed after a success, a skip and an error")
def test_workdir_removed(opts):
    from mojo.apps.fileman.services.extract import COPY_WAIT_SECONDS, extract

    before = _workdirs()
    photo = _make_file(opts, "clean.png", "image/png", "image", _png(64, 64))
    assert_eq(extract(photo).kind, "images", "success path")
    docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    word = _make_file(opts, "clean.docx", docx, "document", b"PK\x03\x04docx")
    _age(word, COPY_WAIT_SECONDS + 60)
    assert_eq(extract(word).reason, "no_pdf", "skip path")
    gone = _make_file(opts, "gone.pdf", "application/pdf", "pdf", b"%PDF-1.4")
    os.remove(os.path.join(opts.tmpdir, gone.storage_file_path.lstrip("/")))
    assert_eq(extract(gone).reason, "error", "error path")
    assert_eq(_workdirs() - before, set(), "no fileman-extract- folder may be left behind")
