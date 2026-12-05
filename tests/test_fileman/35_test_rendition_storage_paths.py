"""Rendition storage paths are unique per file (maestro #12694).

Documents, audio and video used to store their renditions under a name built
from the file's display name, so two files called "Report.pdf" in one file
manager wrote their thumbnail, preview and PDF copy to one shared object: the
second upload overwrote the first one's copies, and deleting either removed
both. Renditions are now stored under the file's unique storage name, the way
image renditions always were.

The document, audio and video cases run the real renderers' create_rendition
(path building, storage write, rendition row); only the external tools
(Ghostscript, pdftoppm, ffmpeg) are replaced by local subclasses that copy the
source bytes, so these tests need none of them. The repair tests run the real
regenerate job.
"""
import io
import os
import shutil

from testit import helpers as th
from testit.helpers import assert_eq, assert_true

TEST_USER = "fileman_rpath_user"
MANAGER_PREFIX = "rpath_"


def _pdf_bytes(color):
    """A one-page PDF filled with `color`; distinct colors give distinct bytes."""
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=color).save(buf, format="PDF")
    return buf.getvalue()


def _png_bytes(color):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _stored_path(tmpdir, storage_path):
    return os.path.join(tmpdir, storage_path.lstrip("/"))


def _stored_bytes(tmpdir, storage_path):
    with open(_stored_path(tmpdir, storage_path), "rb") as fh:
        return fh.read()


def _center_color(tmpdir, storage_path):
    from PIL import Image
    with Image.open(_stored_path(tmpdir, storage_path)) as img:
        img = img.convert("RGB")
        return img.getpixel((img.width // 2, img.height // 2))


def _own_folder(f):
    """Where a file's renditions belong: <storage name stem>_renditions/."""
    stem = os.path.splitext(f.storage_filename)[0]
    return os.path.join(os.path.dirname(f.storage_file_path), stem + "_renditions")


def _make_file(opts, manager, filename, content_type, category, data):
    from mojo.apps.fileman.models import File
    f = File(filename=filename, content_type=content_type, category=category,
             file_size=len(data), file_manager=manager, user=opts.user,
             upload_status=File.COMPLETED)
    f.generate_storage_filename()
    f.save()
    full_path = _stored_path(opts.tmpdir, f.storage_file_path)
    os.makedirs(os.path.dirname(full_path), exist_ok=True)
    with open(full_path, "wb") as fh:
        fh.write(data)
    return f


def _copy_with_tag(renderer, source_path, tag, extension, mime_type):
    """Stand-in for an external tool: write `tag` + the source bytes."""
    out = renderer.get_temp_path(".rpath-%s%s" % (tag, extension))
    with open(source_path, "rb") as src, open(out, "wb") as dst:
        dst.write(tag.encode() + b":" + src.read())
    return out, mime_type, os.path.getsize(out)


def _fake_document_renderer():
    from mojo.apps.fileman.renderer.document import DocumentRenderer

    class FakeToolsDocumentRenderer(DocumentRenderer):
        def _check_dependencies(self):
            pass

        def _optimize_pdf(self, pdf_path, quality="medium", max_pages=None):
            out, _, size = _copy_with_tag(self, pdf_path, "pdf-" + quality, ".pdf",
                                          "application/pdf")
            return out, size

        def _create_pdf_thumbnail(self, pdf_path, width, height, page, output_format):
            return _copy_with_tag(self, pdf_path, "thumb%d" % width,
                                  "." + output_format, "image/jpeg")

    return FakeToolsDocumentRenderer


def _fake_audio_renderer():
    from mojo.apps.fileman.renderer.audio import AudioRenderer

    class FakeToolsAudioRenderer(AudioRenderer):
        def _check_ffmpeg(self):
            pass

        def _extract_audio_cover(self, source_path, width, height, output_format):
            return _copy_with_tag(self, source_path, "cover%d" % width,
                                  "." + output_format, "image/jpeg")

        def _create_waveform_image(self, source_path, width, height, output_format):
            return self._extract_audio_cover(source_path, width, height, output_format)

        def _convert_audio(self, source_path, options):
            return _copy_with_tag(self, source_path, "audio-" + options.get("bitrate", ""),
                                  "." + options.get("format", "mp3"), "audio/mpeg")

    return FakeToolsAudioRenderer


def _fake_video_renderer():
    from mojo.apps.fileman.renderer.video import VideoRenderer

    class FakeToolsVideoRenderer(VideoRenderer):
        def _check_ffmpeg(self):
            pass

        def _create_thumbnail(self, source_path, width, height, time_offset, output_format):
            return _copy_with_tag(self, source_path, "thumb%d" % width,
                                  "." + output_format, "image/jpeg")

        def _create_video_rendition(self, source_path, options):
            return _copy_with_tag(self, source_path, "video%d" % options.get("width", 0),
                                  "." + options.get("format", "mp4"), "video/mp4")

    return FakeToolsVideoRenderer


def _render_pair(opts, renderer_cls, filename, content_type, category, sources):
    """Two same-named files in one manager, each rendered with renderer_cls.
    Returns the files and the roles the renderer made automatically."""
    from mojo.apps.fileman.models import FileManager
    manager = FileManager.objects.get(pk=opts.fm_id)
    files, roles = [], ()
    for data in sources:
        f = _make_file(opts, manager, filename, content_type, category, data)
        renderer = renderer_cls(f)
        roles = renderer.get_automatic_rendition_roles()
        renderer.create_all_renditions()
        files.append(f)
    return files, list(roles)


def _rows_by_role(f):
    from mojo.apps.fileman.models import FileRendition
    return {r.role: r for r in FileRendition.objects.filter(
        original_file=f, upload_status=FileRendition.COMPLETED)}


def _assert_own_copies(opts, files, sources, roles, label):
    rows = [_rows_by_role(f) for f in files]
    for role in roles:
        for index, f in enumerate(files):
            assert_true(role in rows[index],
                        "%s: file %s should have a completed %s rendition, has %s"
                        % (label, f.pk, role, sorted(rows[index])))
        a_row, b_row = rows[0][role], rows[1][role]
        assert_true(a_row.storage_path != b_row.storage_path,
                    "%s: two files named %r must not share the %s copy; both use %r"
                    % (label, files[0].filename, role, a_row.storage_path))
        for index, (f, row) in enumerate(((files[0], a_row), (files[1], b_row))):
            ext = os.path.splitext(row.filename)[1]
            display_stem = os.path.splitext(f.filename)[0]
            assert_eq(row.filename, "%s_%s%s" % (display_stem, role, ext),
                      "%s: the rendition row's filename keeps its display-name shape" % label)
            assert_eq(row.storage_path, os.path.join(_own_folder(f), row.filename),
                      "%s: the %s copy must live under the file's own storage name, "
                      "keeping the row's filename as its download name" % (label, role))
            stored = _stored_bytes(opts.tmpdir, row.storage_path)
            assert_true(sources[index] in stored and sources[1 - index] not in stored,
                        "%s: file %s's %s copy must hold its own content, not the other file's"
                        % (label, f.pk, role))


@th.django_unit_setup()
def setup_rendition_paths(opts):
    from mojo.apps.account.models import User
    from mojo.apps.fileman.models import FileManager, File
    from mojo.helpers import paths

    user = User.objects.filter(username=TEST_USER).last()
    if user is None:
        user = User(username=TEST_USER, email="%s@example.com" % TEST_USER)
        user.save()
    opts.user = user

    # Long-lived database and disk: remove leftovers before creating anything.
    # The scratch folder is per checkout (testproject/var), so clearing it
    # never touches another worktree's run.
    File.objects.filter(user=user).delete()
    FileManager.objects.filter(name__startswith=MANAGER_PREFIX).delete()
    opts.tmpdir = os.path.join(str(paths.VAR_ROOT), "test_fileman_rendition_paths")
    shutil.rmtree(opts.tmpdir, ignore_errors=True)
    os.makedirs(opts.tmpdir)

    def make_manager(name, backend_url, base_path):
        manager = FileManager(name=name, backend_type="file", backend_url=backend_url,
                              user=user, is_active=True, is_default=False)
        manager.save()
        if base_path:
            manager.set_setting("base_path", base_path)
            manager.save(update_fields=["mojo_secrets", "modified"])
        return manager.pk

    opts.fm_id = make_manager(MANAGER_PREFIX + "main", "file://", opts.tmpdir)
    # A clone shares the original's storage (on_action_clone copies
    # backend_url), so one path in either manager names the same object.
    opts.clone_fm_id = make_manager(MANAGER_PREFIX + "clone", "file://", opts.tmpdir)
    # A root path that itself contains "_renditions/": old-layout copies there
    # match that text, so only the per-file folder check tells them apart.
    opts.archive_fm_id = make_manager(MANAGER_PREFIX + "archive",
                                      "file:///rpath_archive_renditions", opts.tmpdir)


# ---------------------------------------------------------------------------
# New renditions: one copy per file, whatever it is called
# ---------------------------------------------------------------------------

@th.django_unit_test("Rendition paths: two same-named documents keep their own copies")
def test_documents_keep_own_copies(opts):
    renderer_cls = _fake_document_renderer()
    sources = [_pdf_bytes((200, 30, 30)), _pdf_bytes((30, 30, 200))]
    files, roles = _render_pair(opts, renderer_cls, "rpath-report.pdf", "application/pdf",
                                "document", sources)
    _assert_own_copies(opts, files, sources, roles, "documents")


@th.django_unit_test("Rendition paths: a file with no storage name keys its copies by its stored original")
def test_file_without_storage_name(opts):
    from mojo.apps.fileman.models import FileManager
    manager = FileManager.objects.get(pk=opts.fm_id)
    data = _pdf_bytes((120, 200, 40))
    f = _make_file(opts, manager, "rpath-nostore.pdf", "application/pdf", "document", data)
    # A file made before migration 0004 recorded storage names has none; its
    # original was still stored under a unique generated name.
    f.storage_filename = None
    f.save(update_fields=["storage_filename"])

    _fake_document_renderer()(f).create_rendition("document_pdf")

    row = _rows_by_role(f).get("document_pdf")
    assert_true(row is not None, "a file with no storage name must still get its renditions")
    stem = os.path.splitext(os.path.basename(f.storage_file_path))[0]
    expected = os.path.join(os.path.dirname(f.storage_file_path), stem + "_renditions",
                            "rpath-nostore_document_pdf.pdf")
    assert_eq(row.storage_path, expected,
              "with no storage name, copies are keyed by the original's stored name")
    assert_true(data in _stored_bytes(opts.tmpdir, row.storage_path),
                "the copy must hold the file's own content")


@th.django_unit_test("Rendition paths: two same-named audio files and videos keep their own copies")
def test_audio_and_video_keep_own_copies(opts):
    audio_cls = _fake_audio_renderer()
    sources = [b"rpath audio source A", b"rpath audio source B"]
    files, roles = _render_pair(opts, audio_cls, "rpath-song.mp3", "audio/mpeg", "audio", sources)
    _assert_own_copies(opts, files, sources, roles, "audio")

    video_cls = _fake_video_renderer()
    sources = [b"rpath video source A", b"rpath video source B"]
    files, roles = _render_pair(opts, video_cls, "rpath-clip.mp4", "video/mp4", "video", sources)
    _assert_own_copies(opts, files, sources, roles, "video")


@th.django_unit_test("Rendition paths: every renderer stores inside the file's own rendition folder")
def test_every_renderer_uses_own_folder(opts):
    import inspect
    from mojo.apps.fileman import renderer
    from mojo.apps.fileman.renderer import ImageRenderer, MeshRenderer, VectorRenderer

    for cls in (MeshRenderer, VectorRenderer):
        assert_true(cls.create_rendition is ImageRenderer.create_rendition,
                    "%s must inherit ImageRenderer's storage-name path" % cls.__name__)
    for cls in renderer.RENDERERS:
        if cls.create_rendition is ImageRenderer.create_rendition:
            continue
        source = inspect.getsource(cls.create_rendition)
        assert_true("self.rendition_storage_path(" in source,
                    "%s.create_rendition must store through rendition_storage_path()"
                    % cls.__name__)


@th.django_unit_test("Rendition paths: deleting one same-named document leaves the other's copies")
def test_delete_leaves_other_files_copies(opts):
    from mojo.apps.fileman.models import File
    renderer_cls = _fake_document_renderer()
    sources = [_pdf_bytes((200, 120, 30)), _pdf_bytes((30, 120, 200))]
    (gone, kept), _ = _render_pair(opts, renderer_cls, "rpath-delete.pdf", "application/pdf",
                                   "document", sources)
    gone_paths = [r.storage_path for r in _rows_by_role(gone).values()]
    kept_rows = _rows_by_role(kept)
    assert_true(kept_rows, "precondition: the kept file should have renditions")

    gone.on_rest_pre_delete()
    gone.delete()

    for role, row in kept_rows.items():
        path = _stored_path(opts.tmpdir, row.storage_path)
        assert_true(os.path.exists(path),
                    "deleting a same-named file must leave this file's %s copy (%s)"
                    % (role, row.storage_path))
        assert_true(sources[1] in _stored_bytes(opts.tmpdir, row.storage_path),
                    "the kept file's %s copy must still hold its own content" % role)
    for path in gone_paths:
        assert_true(not os.path.exists(_stored_path(opts.tmpdir, path)),
                    "the deleted file's own copy %s should be removed" % path)
    assert_true(File.objects.filter(pk=kept.pk).exists(), "the kept file row must remain")


@th.django_unit_test("Rendition paths: an edited display name with '/' or '..' stays in the own folder")
def test_display_name_cannot_leave_own_folder(opts):
    from mojo.apps.fileman.models import FileManager
    manager = FileManager.objects.get(pk=opts.fm_id)
    renderer_cls = _fake_document_renderer()
    for edited in ("/rpath-abs/escape.pdf", "../../rpath-up.pdf"):
        f = _make_file(opts, manager, "rpath-edited.pdf", "application/pdf", "document",
                       _pdf_bytes((220, 20, 20)))
        # Uploads strip folders from the name; an edit over REST stores it as given.
        f.filename = edited
        f.save()
        renderer = renderer_cls(f)
        renderer.create_all_renditions()
        rows = _rows_by_role(f)
        assert_true(rows, "%r: the renditions should have been made" % edited)
        stem = os.path.splitext(edited)[0]
        for role, row in rows.items():
            assert_true(row.filename.startswith(stem + "_"),
                        "%r: the row's filename keeps the display name, got %r"
                        % (edited, row.filename))
            assert_eq(row.storage_path,
                      os.path.join(_own_folder(f), os.path.basename(row.filename)),
                      "%r: the %s copy must be stored inside the file's own folder"
                      % (edited, role))
            assert_true(os.path.exists(_stored_path(opts.tmpdir, row.storage_path)),
                        "%r: the %s copy must be written where its row points" % (edited, role))

    # With no base name left, the copy is named after its role; a role that
    # cannot be a file name is refused rather than joined.
    for odd in ("rpath/", "rpath/.."):
        assert_eq(renderer.rendition_storage_path(odd, "document_pdf"),
                  os.path.join(_own_folder(f), "document_pdf"),
                  "a filename with no base name (%r) falls back to the role" % odd)
    for bad_role in ("../x", ".."):
        try:
            renderer.rendition_storage_path("rpath/", bad_role)
            refused = False
        except ValueError:
            refused = True
        assert_true(refused, "role %r must be refused, not joined into the key" % bad_role)


@th.django_unit_test("Rendition paths: a last segment over 255 bytes falls back to the role")
def test_long_name_falls_back_to_role(opts):
    from mojo.apps.fileman.models import File, FileManager
    max_name_bytes = 255  # the longest file name common filesystems take
    manager = FileManager.objects.get(pk=opts.fm_id)
    renderer_cls = _fake_document_renderer()
    f = _make_file(opts, manager, "rpath-long.pdf", "application/pdf", "document",
                   _pdf_bytes((220, 20, 20)))
    renderer = renderer_cls(f)
    suffix = "_document_pdf.pdf"
    kept = "a" * (max_name_bytes - len(suffix)) + suffix
    assert_eq(len(kept.encode("utf-8")), 255, "boundary name should be 255 bytes")
    assert_eq(renderer.rendition_storage_path(kept, "document_pdf"),
              os.path.join(_own_folder(f), kept), "a 255-byte last segment is kept")
    assert_eq(renderer.rendition_storage_path("a" + kept, "document_pdf"),
              os.path.join(_own_folder(f), "document_pdf.pdf"),
              "a 256-byte last segment falls back to <role><ext>")

    # A long name in three-byte characters: the display name then appears once
    # in the key (in the folder only), so the key stays close to the
    # original's own key instead of carrying the name twice.
    wide = File(filename="\u65e5" * 90 + ".pdf", content_type="application/pdf",
                category="document", file_size=0, file_manager=manager, user=opts.user,
                upload_status=File.COMPLETED)
    wide.generate_storage_filename()
    wide.save()
    filename = os.path.splitext(wide.filename)[0] + suffix
    key = renderer_cls(wide).rendition_storage_path(filename, "document_pdf")
    display_stem = os.path.splitext(wide.filename)[0]
    assert_eq(os.path.basename(key), "document_pdf.pdf",
              "a %d-byte name falls back to the role" % len(filename.encode("utf-8")))
    assert_eq(key.count(display_stem), 1,
              "the display name must appear once in the key, not twice: %r" % key)
    assert_true(len(key.encode("utf-8")) <= len(wide.storage_file_path.encode("utf-8")) + 40,
                "the key (%d bytes) must stay within 40 bytes of the original's key (%d bytes)"
                % (len(key.encode("utf-8")), len(wide.storage_file_path.encode("utf-8"))))


# ---------------------------------------------------------------------------
# Rows made before the fix: still served; a shared copy follows its last writer
# ---------------------------------------------------------------------------

def _legacy_row(f, role, storage_path, content_type="application/pdf"):
    from mojo.apps.fileman.models import FileRendition
    return FileRendition.objects.create(
        original_file=f, role=role, filename=os.path.basename(storage_path),
        storage_path=storage_path, content_type=content_type,
        category=f.category or "document", upload_status=FileRendition.COMPLETED)


def _legacy_pair(opts, name, managers, role="document_pdf", make_source=_pdf_bytes,
                 content_type="application/pdf", category="document", row_type=None):
    """Two same-named files whose `role` rows share one old-layout path, the
    later file's row newest. The object holds what the later file wrote."""
    colors = [(220, 20, 20), (20, 20, 220)]
    files = [_make_file(opts, manager, name, content_type, category, make_source(color))
             for manager, color in zip(managers, colors)]
    stem, ext = os.path.splitext(name)
    old_ext = ".jpg" if role.endswith("thumbnail") else ".pdf"
    # The old shape: <root>/<display name>_<role>.<ext>, shared by every file
    # of that name in the location.
    shared = os.path.join(managers[0].root_path, "%s_%s%s" % (stem, role, old_ext))
    rows = [_legacy_row(f, role, shared, content_type=row_type or content_type) for f in files]
    later_bytes = b"rpath shared copy written last by file %d" % files[1].pk
    with open(_stored_path(opts.tmpdir, shared), "wb") as fh:
        fh.write(later_bytes)
    return files, rows, shared, later_bytes


@th.django_unit_test("Rendition paths: deleting the earlier file keeps the later file's shared copy")
def test_legacy_delete_earlier_keeps_copy(opts):
    from mojo.apps.fileman.models import FileManager
    main = FileManager.objects.get(pk=opts.fm_id)
    clone = FileManager.objects.get(pk=opts.clone_fm_id)
    # A manager and its clone share storage, so one path names one object.
    (earlier, later), rows, shared, later_bytes = _legacy_pair(
        opts, "rpath-legacy-a.pdf", [main, clone])

    for row in rows:
        url = row.get_direct_download_url()
        assert_true(url and url.endswith(shared),
                    "an old rendition row must still be served from its stored path, got %r" % url)

    earlier.on_rest_pre_delete()
    earlier.delete()
    assert_true(os.path.exists(_stored_path(opts.tmpdir, shared)),
                "deleting the earlier file must keep the shared copy the later file wrote")
    assert_eq(_stored_bytes(opts.tmpdir, shared), later_bytes,
              "the later file's content in the shared copy must be intact")


@th.django_unit_test("Rendition paths: deleting the later file removes the shared copy it wrote")
def test_legacy_delete_later_removes_copy(opts):
    from mojo.apps.fileman.models import FileManager, FileRendition
    main = FileManager.objects.get(pk=opts.fm_id)
    (earlier, later), rows, shared, _ = _legacy_pair(opts, "rpath-legacy-b.pdf", [main, main])

    later.on_rest_pre_delete()
    later.delete()
    assert_true(not os.path.exists(_stored_path(opts.tmpdir, shared)),
                "deleting the file that wrote a shared copy last must remove it, even while "
                "the earlier file's row points at it: that copy is the deleted file's pages")
    assert_true(FileRendition.objects.filter(pk=rows[0].pk, storage_path=shared).exists(),
                "the earlier file's row is left as it was")


@th.django_unit_test("Rendition paths: a path that leaves the own folder through '..' gets the shared check")
def test_dotdot_path_is_not_own(opts):
    from mojo.apps.fileman.models import FileManager
    from mojo.apps.fileman.models.file import rendition_copies_to_keep
    main = FileManager.objects.get(pk=opts.fm_id)
    files = [_make_file(opts, main, "rpath-dotdot.pdf", "application/pdf", "document",
                        _pdf_bytes(color)) for color in [(220, 20, 20), (20, 20, 220)]]
    # Resolves to the old shared path, outside the first file's own folder.
    escaping = os.path.join(_own_folder(files[0]), "..", "rpath-dotdot_document_pdf.pdf")
    rows = [_legacy_row(f, "document_pdf", escaping) for f in files]
    kept = rendition_copies_to_keep(files[0], {escaping: rows[0].id})
    assert_true(escaping in kept,
                "a path that only looks inside the file's own folder must still keep a copy "
                "another file wrote later, got %r" % (kept,))


# ---------------------------------------------------------------------------
# Repair: regenerating moves a file onto its own copy
# ---------------------------------------------------------------------------

def _regenerate(f, roles):
    from mojo.apps.fileman import asyncjobs
    from mojo.apps.jobs.models import Job
    job = Job(func="mojo.apps.fileman.asyncjobs.regenerate_renditions",
              payload={"file_id": f.pk, "roles": roles}, channel="renditions")
    return asyncjobs.regenerate_renditions(job)


def _assert_repaired(opts, f, role, red_source, label):
    row = _rows_by_role(f).get(role)
    assert_true(row is not None, "%s: regenerate should leave a %s rendition" % (label, role))
    assert_true(row.storage_path.startswith(_own_folder(f) + "/"),
                "%s: a regenerated %s must point under the file's own storage name, got %r"
                % (label, role, row.storage_path))
    red, _, blue = _center_color(opts.tmpdir, row.storage_path)
    assert_true((red > blue) == red_source,
                "%s: the regenerated %s must show this file's content, center pixel %r"
                % (label, role, (red, blue)))


def _repair_both_ways(opts, name, content_type, category, make_source, role, label):
    """Regenerate the earlier file of one pair and the later file of another."""
    from mojo.apps.fileman.models import FileManager
    manager = FileManager.objects.get(pk=opts.fm_id)
    stem, ext = os.path.splitext(name)

    (earlier, later), _, shared, later_bytes = _legacy_pair(
        opts, "%s-a%s" % (stem, ext), [manager, manager], role=role, make_source=make_source,
        content_type=content_type, category=category, row_type="image/jpeg")
    _regenerate(earlier, [role])
    _assert_repaired(opts, earlier, role, True, label)
    assert_eq(_stored_bytes(opts.tmpdir, shared), later_bytes,
              "%s: regenerating the earlier file must keep the shared copy the later file "
              "wrote, intact" % label)

    (earlier, later), rows, shared, _ = _legacy_pair(
        opts, "%s-b%s" % (stem, ext), [manager, manager], role=role, make_source=make_source,
        content_type=content_type, category=category, row_type="image/jpeg")
    _regenerate(later, [role])
    _assert_repaired(opts, later, role, False, label)
    assert_true(not os.path.exists(_stored_path(opts.tmpdir, shared)),
                "%s: regenerating the later file must remove the shared copy it wrote, even "
                "while the earlier file's row points at it" % label)
    return earlier


@th.django_unit_test("Rendition paths: regenerating repairs an old shared copy (image renderer)")
def test_regenerate_repairs_shared_copy(opts):
    from mojo.apps.fileman.models import FileManager
    earlier = _repair_both_ways(opts, "rpath-repair.png", "image/png", "image", _png_bytes,
                                "thumbnail", "image")

    # A full regenerate (no roles list) applies the same rule.
    manager = FileManager.objects.get(pk=opts.fm_id)
    (_, later), _, shared, _ = _legacy_pair(
        opts, "rpath-repair-full.png", [manager, manager], role="thumbnail",
        make_source=_png_bytes, content_type="image/png", category="image",
        row_type="image/jpeg")
    _regenerate(later, None)
    _assert_repaired(opts, later, "thumbnail", False, "image, full regenerate")
    assert_true(not os.path.exists(_stored_path(opts.tmpdir, shared)),
                "a full regenerate of the later file must remove the shared copy it wrote")

    # A copy in the file's own folder whose role makes nothing on regenerate
    # is removed too: its row is gone, so nothing could serve or delete it.
    own_copy = os.path.join(_own_folder(earlier), "rpath-repair-b_document_pdf.pdf")
    _legacy_row(earlier, "document_pdf", own_copy)
    os.makedirs(os.path.dirname(_stored_path(opts.tmpdir, own_copy)), exist_ok=True)
    with open(_stored_path(opts.tmpdir, own_copy), "wb") as fh:
        fh.write(b"rpath unreplaced own copy")
    _regenerate(earlier, ["document_pdf"])
    assert_true(not os.path.exists(_stored_path(opts.tmpdir, own_copy)),
                "a copy in the file's own folder whose role made nothing must be removed, "
                "not left with no row pointing at it")


@th.django_unit_test("Rendition paths: a regenerate that rewrites the same path keeps the copy")
def test_regenerate_same_path_keeps_copy(opts):
    from mojo.apps.fileman.models import FileManager
    from mojo.apps.fileman.renderer.image import ImageRenderer
    manager = FileManager.objects.get(pk=opts.fm_id)
    f = _make_file(opts, manager, "rpath-same.png", "image/png", "image", _png_bytes((220, 20, 20)))
    ImageRenderer(f).create_rendition("thumbnail")
    before = _rows_by_role(f).get("thumbnail")
    assert_true(before is not None, "the thumbnail should have been made")
    _regenerate(f, ["thumbnail"])
    after = _rows_by_role(f).get("thumbnail")
    assert_true(after is not None and after.pk != before.pk,
                "regenerate should have made a new thumbnail row")
    assert_eq(after.storage_path, before.storage_path,
              "the image thumbnail is rewritten at the same path")
    assert_true(os.path.exists(_stored_path(opts.tmpdir, after.storage_path)),
                "a copy rewritten at the same path must not be removed as stale")


@th.django_unit_test("Rendition paths: a regenerate that makes nothing still follows the last writer")
def test_regenerate_with_no_copy_follows_last_writer(opts):
    from mojo.apps.fileman.models import FileManager, FileRendition
    manager = FileManager.objects.get(pk=opts.fm_id)
    # The image renderer makes no document_pdf, so regenerating that role
    # drops the file's row and makes nothing in its place.
    (earlier, later), rows, shared, _ = _legacy_pair(
        opts, "rpath-nocopy-a.png", [manager, manager], role="document_pdf",
        make_source=_png_bytes, content_type="image/png", category="image",
        row_type="application/pdf")
    _regenerate(later, ["document_pdf"])
    assert_true(not FileRendition.objects.filter(original_file=later, role="document_pdf")
                .exclude(storage_path="").exists(),
                "the regenerate should have made no document_pdf for an image")
    assert_true(not os.path.exists(_stored_path(opts.tmpdir, shared)),
                "regenerating the file that wrote a shared copy last must remove it even when "
                "the role made nothing: it holds that file's content")
    assert_true(FileRendition.objects.filter(pk=rows[0].pk, storage_path=shared).exists(),
                "the earlier file's row is left as it was, with no object behind it")

    (earlier, later), _, shared, later_bytes = _legacy_pair(
        opts, "rpath-nocopy-b.png", [manager, manager], role="document_pdf",
        make_source=_png_bytes, content_type="image/png", category="image",
        row_type="application/pdf")
    _regenerate(earlier, ["document_pdf"])
    assert_true(os.path.exists(_stored_path(opts.tmpdir, shared)),
                "regenerating the earlier file must keep the shared copy the later file wrote, "
                "even when the role made nothing")
    assert_eq(_stored_bytes(opts.tmpdir, shared), later_bytes,
              "the later file's content in the shared copy must be intact")


@th.django_unit_test("Rendition paths: regenerating repairs an old shared document thumbnail")
def test_regenerate_repairs_document_thumbnail(opts):
    if shutil.which("pdftoppm") is None:
        return  # no poppler here; the image case above covers the repair itself
    _repair_both_ways(opts, "rpath-repair-doc.pdf", "application/pdf", "document", _pdf_bytes,
                      "document_thumbnail", "document")


# ---------------------------------------------------------------------------
# The documented way to find affected files (renditions.md) works as written
# ---------------------------------------------------------------------------

RENDITIONS_DOC = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "docs", "django_developer", "fileman",
    "renditions.md"))


def _documented_finding_blocks():
    """The Python blocks of renditions.md's "Finding and repairing affected
    files" that find the candidates and the shared subset. The repair loop is
    left out: it queues regenerate jobs."""
    with open(RENDITIONS_DOC) as fh:
        text = fh.read()
    section = text.split("### Finding and repairing affected files", 1)[1]
    section = section.split("\n## ", 1)[0]
    blocks = [part.split("```", 1)[0] for part in section.split("```python\n")[1:]]
    return [block for block in blocks if "publish_regenerate_renditions" not in block]


@th.django_unit_test("Rendition paths: the documented query finds old rows under a root holding '_renditions/'")
def test_documented_finding_query(opts):
    from mojo.apps.fileman.models import FileManager, FileRendition
    archive = FileManager.objects.get(pk=opts.archive_fm_id)
    main = FileManager.objects.get(pk=opts.fm_id)

    # Old layout in a location whose root path contains "_renditions/".
    (first, second), _, shared_path, _ = _legacy_pair(
        opts, "rpath-archive.pdf", [archive, archive])
    assert_true("_renditions/" in shared_path,
                "the old-layout path must contain '_renditions/' for this case: %r" % shared_path)
    # One old-layout row in an ordinary location: a candidate, shared by nobody.
    lone = _make_file(opts, main, "rpath-lone.pdf", "application/pdf", "document",
                      _pdf_bytes((20, 160, 20)))
    lone_path = os.path.join(main.root_path, "rpath-lone_document_pdf.pdf")
    _legacy_row(lone, "document_pdf", lone_path)
    # New layout, made by the real renderer, in both locations.
    renderer_cls = _fake_document_renderer()
    new_files = []
    for manager, color in ((archive, (160, 20, 160)), (main, (20, 160, 160))):
        f = _make_file(opts, manager, "rpath-new.pdf", "application/pdf", "document",
                       _pdf_bytes(color))
        renderer_cls(f).create_all_renditions()
        new_files.append(f)
    new_paths = set(FileRendition.objects.filter(original_file__in=new_files)
                    .exclude(storage_path="").values_list("storage_path", flat=True))
    assert_true(new_paths, "the new-layout files must have rendition rows to classify")

    blocks = _documented_finding_blocks()
    assert_eq(len(blocks), 2,
              "renditions.md should hold two finding blocks (candidates, shared subset), "
              "found %d" % len(blocks))
    namespace = {}
    for block in blocks:
        exec(block, namespace)
    roles_by_file, shared = namespace["roles_by_file"], namespace["shared"]

    for f in (first, second):
        assert_eq(roles_by_file.get(f.pk), {"document_pdf"},
                  "an old-layout row under a root holding '_renditions/' must be found "
                  "(file %s, path %r)" % (f.pk, shared_path))
    assert_eq(roles_by_file.get(lone.pk), {"document_pdf"},
              "an old-layout row in an ordinary location must be found")
    for f in new_files:
        assert_true(f.pk not in roles_by_file,
                    "a file whose rows are all in its own rendition folder is not a candidate: "
                    "file %s, roles %r" % (f.pk, roles_by_file.get(f.pk)))
    assert_eq(shared.get(shared_path), {first.pk, second.pk},
              "the old path the two archive files share must be in the shared subset")
    assert_true(lone_path not in shared, "a path one file uses is not shared")
    assert_true(not (new_paths & set(shared)),
                "no new-layout path may be in the shared subset: %r" % (new_paths & set(shared)))
