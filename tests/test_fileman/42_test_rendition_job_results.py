"""A rendition job's status tells the truth about its previews (maestro #4767).

Almost every fault here is a real one (corrupt bytes, a missing original, a
blocked output path). Only Ghostscript and MOJO_TEMP_DIR are replaced, for the
calling thread alone (`_ghostscript`). `_run` calls the job handler the way the
engine does: a return value is a completed job, an exception is a failed one.
"""

TESTIT_TIER = "bug"
import contextlib
import io
import logging
import os
import shutil
import tempfile
import threading
from unittest import mock

from testit import helpers as th
from testit.helpers import assert_eq, assert_true

IMAGE_ROLES = ["square_sm", "thumbnail", "thumbnail_lg", "thumbnail_md", "thumbnail_sm"]
MANAGER = "rendition_job_results_fm"


def _png():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(200, 50, 50)).save(buf, format="PNG")
    return buf.getvalue()


def _make_file(opts, filename, content_type, category, data):
    """A completed File; with data=None its original is missing from storage."""
    from mojo.apps.fileman.models import File
    f = File(filename=filename, content_type=content_type, category=category,
             file_size=len(data or b""), file_manager_id=opts.fm_id,
             upload_status=File.COMPLETED)
    f.generate_storage_filename()
    f.save()
    if data is not None:
        path = _stored_path(opts, f.storage_file_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
    return f


def _stored_path(opts, storage_path):
    return os.path.join(opts.tmpdir, storage_path.lstrip("/"))


def _block_role(opts, f, role):
    """Put a directory where the role's PNG goes, so storing it fails."""
    stem = os.path.splitext(f.storage_filename)[0]
    path = _stored_path(opts, os.path.join(
        os.path.dirname(f.storage_file_path), stem + "_renditions", role + ".png"))
    os.makedirs(path)
    return path


def _run(f, roles=None, regenerate=False):
    """(result, error) of the job; exactly one is None."""
    from mojo.apps.fileman import asyncjobs
    from mojo.apps.fileman.renderer.base import RenditionBatchError
    from mojo.apps.jobs.models import Job
    handler = asyncjobs.regenerate_renditions if regenerate else asyncjobs.process_file_renditions
    try:
        return handler(Job(payload={"file_id": f.pk, "roles": roles}, channel="renditions")), None
    except RenditionBatchError as exc:
        return None, str(exc)


def _batch_error(renderer):
    """The error of a renderer's automatic batch, or None."""
    from mojo.apps.fileman.renderer.base import RenditionBatchError
    try:
        renderer.create_all_renditions()
    except RenditionBatchError as exc:
        return str(exc)
    return None


@contextlib.contextmanager
def _ghostscript(opts, outcome, configured=True):
    """Stand in for Ghostscript, with MOJO_TEMP_DIR set when `configured`.

    `outcome`: "fails" (leaves half a file), "shrinks" or "empty". Other
    threads keep the real converter and setting.
    """
    from mojo.apps.fileman.renderer import base, document
    from mojo.apps.fileman.renderer.process import RendererProcessFailed
    me = threading.get_ident()
    real_run, real_settings = document.run_process, base.settings

    def run(command, **kwargs):
        if threading.get_ident() != me or command[0] != "gs" or "--version" in command:
            return real_run(command, **kwargs)
        output = [arg for arg in command if arg.startswith("-sOutputFile=")][0].split("=", 1)[1]
        with open(output, "wb") as fh:
            fh.write({"fails": b"half", "shrinks": b"small", "empty": b""}[outcome])
        if outcome == "fails":
            raise RendererProcessFailed("gs failed with exit status 1")

    class Settings:
        def __getattr__(self, name):
            if name == "MOJO_TEMP_DIR" and configured and threading.get_ident() == me:
                return os.path.join(opts.tmpdir, "work")
            return getattr(real_settings, name)

    with mock.patch.object(document, "run_process", run), \
            mock.patch.object(base, "settings", Settings()):
        yield


def _pdf_preview(opts, name, outcome, configured=True):
    """(job outcome, stored bytes, original bytes) of one PDF preview."""
    data = b"%PDF-1.4 the original " + name.encode()
    f = _make_file(opts, name, "application/pdf", "pdf", data)
    with _ghostscript(opts, outcome, configured):
        outcome = _run(f, ["document_preview"], regenerate=True)
    row = _rows(f, "completed").get("document_preview")
    if row is None:
        return outcome, None, data
    with open(_stored_path(opts, row.storage_path), "rb") as fh:
        return outcome, fh.read(), data


def _while_file_is_locked(f, status, action):
    """Run `action` while another transaction holds the file's lock and has
    written, but not committed, a `status` thumbnail row. True if it waited."""
    from django.db import connection, transaction
    from mojo.apps.account.services.group_hierarchy import lock_rows
    from mojo.apps.fileman.models import File, FileRendition
    held, release, errors = threading.Event(), threading.Event(), []

    def hold():
        try:
            with transaction.atomic():
                lock_rows(File.objects.filter(pk=f.pk)).first()
                FileRendition.objects.create(
                    original_file=f, role="thumbnail", filename="t.png", storage_path="t.png",
                    content_type="image/png", category="image", upload_status=status)
                held.set()
                release.wait(20)
        except Exception as exc:
            errors.append(exc)
        finally:
            held.set()
            connection.close()

    def act():
        try:
            action()
        except Exception as exc:
            errors.append(exc)
        finally:
            connection.close()

    holder, actor = threading.Thread(target=hold), threading.Thread(target=act)
    holder.start()
    try:
        assert_true(held.wait(20), "the other transaction must start")
        actor.start()
        actor.join(0.5)
        waited = actor.is_alive()
    finally:
        release.set()
        holder.join(20)
        if actor.ident:
            actor.join(20)
    assert_eq(errors, [], "neither side may raise")
    return waited


def _rows(f, status):
    from mojo.apps.fileman.models import FileRendition
    return {row.role: row for row in FileRendition.objects.filter(
        original_file=f, upload_status=status)}


@th.django_unit_setup()
def setup_job_results(opts):
    from mojo.apps.fileman.models import File, FileManager
    File.objects.filter(file_manager__name=MANAGER).delete()
    FileManager.objects.filter(name=MANAGER).delete()
    opts.tmpdir = tempfile.mkdtemp(prefix="rendition-results-")
    manager = FileManager(name=MANAGER, backend_type="file", backend_url="file://", is_active=True)
    manager.save()
    manager.set_setting("base_path", opts.tmpdir)
    manager.save()
    opts.fm_id = manager.pk


@th.django_unit_test("Rendition results: a corrupt image fails the job and records every role")
def test_corrupt_image_fails(opts):
    f = _make_file(opts, "corrupt.png", "image/png", "image", b"\x89PNG\r\n\x1a\nnot really")
    result, error = _run(f)
    assert_true(error is not None, f"a corrupt image must fail its job, got {result}")
    failed = _rows(f, "failed")
    assert_eq(sorted(failed), IMAGE_ROLES, "each required role needs a failed row")
    for role, row in failed.items():
        assert_true(role in error, f"the job error must name {role}: {error}")
        assert_true(row.error_message, f"{role}'s failed row must say why")
        assert_true(opts.tmpdir not in row.error_message, "a failed row must not expose a path")


@th.django_unit_test("Rendition results: a missing original fails the job")
def test_missing_original_fails(opts):
    f = _make_file(opts, "missing.png", "image/png", "image", None)
    result, error = _run(f)
    assert_true(error is not None, f"an original that can't be read must fail the job, got {result}")
    assert_eq(sorted(_rows(f, "failed")), IMAGE_ROLES, "each required role needs a failed row")


@th.django_unit_test("Rendition results: a partial batch fails, keeps what was made and redoes only the rest")
def test_partial_then_repeat(opts):
    f = _make_file(opts, "partial.png", "image/png", "image", _png())
    blocked = _block_role(opts, f, "thumbnail_md")
    result, error = _run(f)
    assert_true(error is not None, f"a partly made set must fail its job, got {result}")
    assert_true("thumbnail_md" in error and "square_sm" not in error,
                f"the error must name only the role that failed: {error}")
    made = {role: row.pk for role, row in _rows(f, "completed").items()}
    assert_eq(sorted(made), [r for r in IMAGE_ROLES if r != "thumbnail_md"],
              "the roles that were made must stay completed")
    assert_eq(sorted(_rows(f, "failed")), ["thumbnail_md"], "only the missing role has a failed row")

    os.rmdir(blocked)
    result, error = _run(f)
    assert_eq((result, error), ("completed:created=1,existing=4", None),
              "a repeat must make only the missing role")
    after = {role: row.pk for role, row in _rows(f, "completed").items()}
    assert_eq(sorted(after), IMAGE_ROLES, "every required role is completed after the repeat")
    assert_eq({role: after[role] for role in made}, made, "roles already made keep their rows")
    assert_eq(_rows(f, "failed"), {}, "the failed row is replaced")


@th.django_unit_test("Rendition results: success counts new and existing roles apart")
def test_success_then_repeat(opts):
    f = _make_file(opts, "good.png", "image/png", "image", _png())
    assert_eq(_run(f), ("completed:created=5,existing=0", None), "five roles are made")
    before = {role: row.pk for role, row in _rows(f, "completed").items()}
    assert_eq(_run(f), ("completed:created=0,existing=5", None), "a repeat makes nothing")
    assert_eq({role: row.pk for role, row in _rows(f, "completed").items()}, before,
              "a repeat must leave the rows alone")


@th.django_unit_test("Rendition results: an unsupported type is a named skip")
def test_no_renderer_is_a_skip(opts):
    f = _make_file(opts, "data.bin", "application/octet-stream", "other", b"\x00\x01")
    assert_eq(_run(f), ("completed:skipped=no-renderer", None), "no renderer is a skip")


@th.django_unit_test("Rendition results: a named-role regenerate that fails says so")
def test_regenerate_failure(opts):
    f = _make_file(opts, "regen.png", "image/png", "image", _png())
    _run(f)
    os.unlink(_stored_path(opts, f.storage_file_path))
    result, error = _run(f, ["thumbnail"], regenerate=True)
    assert_true(error is not None and "thumbnail" in error,
                f"a regenerate that makes nothing must fail its job, got {result} / {error}")
    assert_eq(sorted(_rows(f, "failed")), ["thumbnail"], "the role needs a failed row")
    assert_eq(len(_rows(f, "completed")), 4, "roles that were not named are left alone")


@th.django_unit_test("Rendition results: a role the renderer doesn't declare is a skip")
def test_regenerate_undeclared_role(opts):
    f = _make_file(opts, "undeclared.png", "image/png", "image", _png())
    assert_eq(_run(f, ["document_pdf"], regenerate=True),
              ("completed:skipped=undeclared-role", None), "nothing to make is a skip")
    assert_eq(_run(f, ["thumbnail", "document_pdf"], regenerate=True),
              ("completed:created=1,existing=0,skipped=undeclared-role", None),
              "a skip beside a made role is named too")
    assert_eq(_rows(f, "failed"), {}, "a skip writes no row")


@th.django_unit_test("Rendition results: a failed Ghostscript shrink falls back to the original PDF")
def test_pdf_shrink_fallback(opts):
    # Ghostscript rejects these bytes; where it isn't installed it fails too.
    data = b"not a pdf at all"
    f = _make_file(opts, "shrink.pdf", "application/pdf", "pdf", data)
    assert_eq(_run(f, ["document_preview"], regenerate=True),
              ("completed:created=1,existing=0,fallback=document_preview", None),
              "the optional shrink must not fail the role")
    row = _rows(f, "completed")["document_preview"]
    with open(_stored_path(opts, row.storage_path), "rb") as fh:
        assert_eq(fh.read(), data, "the fallback stores the original PDF")


@th.django_unit_test("Rendition results: with MOJO_TEMP_DIR set, a failed shrink stores the original PDF")
def test_pdf_shrink_fails_in_configured_directory(opts):
    outcome, stored, original = _pdf_preview(opts, "dirfail.pdf", "fails")
    assert_eq(outcome, ("completed:created=1,existing=0,fallback=document_preview", None),
              "cleaning up a failed shrink must not remove its input")
    assert_eq(stored, original, "the fallback stores the original PDF")


@th.django_unit_test("Rendition results: with MOJO_TEMP_DIR set, a working shrink is stored and is no fallback")
def test_pdf_shrink_works_in_configured_directory(opts):
    outcome, stored, _ = _pdf_preview(opts, "dirgood.pdf", "shrinks")
    assert_eq(outcome, ("completed:created=1,existing=0", None), "a shrink that worked is no fallback")
    assert_eq(stored, b"small", "the shrunk PDF is stored")


@th.django_unit_test("Rendition results: an empty shrunk PDF falls back to the original")
def test_pdf_shrink_writes_nothing(opts):
    for name, configured in (("empty.pdf", False), ("dirempty.pdf", True)):
        outcome, stored, original = _pdf_preview(opts, name, "empty", configured)
        assert_eq(outcome, ("completed:created=1,existing=0,fallback=document_preview", None),
                  f"{name}: an empty output is a fallback")
        assert_eq(stored, original, f"{name}: the fallback stores the original PDF")


@th.django_unit_test("Rendition results: a late failure keeps the preview another job made")
def test_late_failure_keeps_completed_row(opts):
    from mojo.apps.fileman.renderer import get_renderer_for_file
    f = _make_file(opts, "overlap.png", "image/png", "image", _png())
    # The automatic job has read the file's rows and is about to download.
    automatic = get_renderer_for_file(f)
    assert_eq(_run(f, ["thumbnail"], regenerate=True), ("completed:created=1,existing=0", None),
              "the named job makes the thumbnail meanwhile")
    before = _rows(f, "completed")["thumbnail"]
    original = _stored_path(opts, f.storage_file_path)
    os.rename(original, original + ".away")

    error = _batch_error(automatic)
    others = [role for role in IMAGE_ROLES if role != "thumbnail"]
    assert_eq(sorted(automatic.failures), others, "only the roles nobody made have failed")
    assert_true(error is not None and "thumbnail:" not in error,
                f"the error must not name the role the other job made: {error}")
    assert_eq(sorted(_rows(f, "failed")), others, "the finished role gets no failed row")
    after = _rows(f, "completed").get("thumbnail")
    assert_true(after is not None, "the finished thumbnail must stay completed")
    assert_eq((after.pk, after.file_size, after.storage_path),
              (before.pk, before.file_size, before.storage_path), "its row is unchanged")
    assert_true(os.path.getsize(_stored_path(opts, after.storage_path)) == before.file_size,
                "its stored copy is unchanged")

    os.rename(original + ".away", original)
    assert_eq(_run(f), ("completed:created=4,existing=1", None), "the next run reuses it")


@th.django_unit_test("Rendition results: a success after another job's failure replaces the failed row")
def test_late_success_replaces_failed_row(opts):
    from mojo.apps.fileman.models import FileRendition
    from mojo.apps.fileman.renderer import get_renderer_for_file
    f = _make_file(opts, "overlap2.png", "image/png", "image", _png())
    slow, failing = get_renderer_for_file(f), get_renderer_for_file(f)
    failing.record_failure("thumbnail", "download failed")
    assert_eq(sorted(_rows(f, "failed")), ["thumbnail"], "the failure is recorded first")
    assert_true(slow.render_role("thumbnail") is not None, "the other job makes the role")
    rows = list(FileRendition.objects.filter(original_file=f).values_list("role", "upload_status"))
    assert_eq(rows, [("thumbnail", "completed")], "one completed row is left")


@th.django_unit_test("Rendition results: checking and writing a role's row is one step")
def test_role_rows_are_written_under_the_file_lock(opts):
    from mojo.apps.fileman.models import FileRendition
    from mojo.apps.fileman.renderer import get_renderer_for_file

    f = _make_file(opts, "lockfail.png", "image/png", "image", _png())
    renderer = get_renderer_for_file(f)
    waited = _while_file_is_locked(
        f, "completed", lambda: renderer.record_failure("thumbnail", "download failed"))
    assert_true(waited, "a failure must wait for a job that is writing the role")
    rows = list(FileRendition.objects.filter(original_file=f).values_list("role", "upload_status"))
    assert_eq(rows, [("thumbnail", "completed")], "the failure must see the finished row")

    f = _make_file(opts, "lockgood.png", "image/png", "image", _png())
    renderer = get_renderer_for_file(f)
    waited = _while_file_is_locked(f, "failed", lambda: renderer.render_role("thumbnail"))
    assert_true(waited, "a success must wait for a job that is recording a failure")
    rows = list(FileRendition.objects.filter(original_file=f).values_list("role", "upload_status"))
    assert_eq(rows, [("thumbnail", "completed")], "the success must replace that failed row")


@th.django_unit_test("Rendition results: a staged SVG or 3D file that disappears is a failure")
def test_missing_staged_file_fails(opts):
    from mojo.apps.fileman.renderer import get_renderer_for_file

    class VanishingBackend:
        def download(self, source, target):
            """Reports success, but the local copy is gone."""

    for name, content_type, category in (
        ("vanish.svg", "image/svg+xml", "image"),
        ("vanish.stl", "model/stl", "other"),
    ):
        f = _make_file(opts, name, content_type, category, b"content")
        f.file_manager._backend = VanishingBackend()
        renderer = get_renderer_for_file(f)
        error = _batch_error(renderer)
        assert_true(error is not None, f"{name}: a missing copy is not refused content: {renderer.skipped}")
        assert_eq(sorted(_rows(f, "failed")), IMAGE_ROLES, f"{name}: each role needs a failed row")


@th.django_unit_test("Rendition results: a document format that can't be converted is a skip")
def test_unsupported_document_format(opts):
    f = _make_file(opts, "notes.xyz", "application/x-xyz", "document", b"hello")
    assert_eq(_run(f), ("completed:skipped=unsupported-format", None), "nothing converts this format")
    assert_eq(_rows(f, "failed"), {}, "a skip writes no row")


@th.django_unit_test("Rendition results: refused SVG and mesh content is a skip with no rows")
def test_refused_content_is_a_skip(opts):
    from mojo.apps.fileman.models import FileRendition
    bomb = (b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY a "b">]>'
            b'<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9"><text>&a;</text></svg>')
    for name, content_type, category, data in (
        ("bomb.svg", "image/svg+xml", "image", bomb),
        ("html.svg", "image/svg+xml", "image", b"<html><body>no</body></html>"),
        ("broken.stl", "model/stl", "other", b"\x00\x01garbage"),
    ):
        f = _make_file(opts, name, content_type, category, data)
        assert_eq(_run(f), ("completed:skipped=refused", None), f"{name} must be a named skip")
        assert_eq(FileRendition.objects.filter(original_file=f).count(), 0, f"{name} must leave no rows")


@th.django_unit_test("Rendition results: an SVG that can't be read is a failure, not a skip")
def test_unreadable_svg_fails(opts):
    f = _make_file(opts, "gone.svg", "image/svg+xml", "image", None)
    result, error = _run(f)
    assert_true(error is not None, f"a storage failure must not pass as a refusal, got {result}")
    assert_eq(sorted(_rows(f, "failed")), IMAGE_ROLES, "each required role needs a failed row")


@th.django_unit_test("Rendition results: a file name at the column's limit still gets its failed rows")
def test_long_name_failure(opts):
    from mojo.apps.fileman.models import File
    f = _make_file(opts, "long.png", "image/png", "image", b"not an image")
    File.objects.filter(pk=f.pk).update(filename="n" * 251 + ".png")
    f.refresh_from_db()
    result, error = _run(f)
    assert_true(error is not None, f"the job must fail with the batch error, got {result}")
    assert_eq(sorted(_rows(f, "failed")), IMAGE_ROLES, "each required role needs a failed row")


@th.django_unit_test("Rendition results: an unexpected renderer error is recorded by class only")
def test_unexpected_error_is_bounded(opts):
    from mojo.apps.fileman.renderer.base import BaseRenderer

    class BrokenRenderer(BaseRenderer):
        default_renditions = {"boom": {}, "nothing": {}}

        def create_rendition(self, role, options=None):
            if role == "boom":
                raise OSError("/secret/path is not readable")
            return None

    f = _make_file(opts, "broken.png", "image/png", "image", _png())
    renderer = BrokenRenderer(f)
    logged = []
    handler = logging.Handler()
    handler.emit = lambda record: logged.append(record.getMessage())
    log = logging.getLogger("mojo.apps.fileman.renderer.base")
    log.addHandler(handler)
    try:
        error = _batch_error(renderer)
    finally:
        log.removeHandler(handler)
    mine = [line for line in logged if f"file {f.pk}:" in line]
    assert_true(any("boom" in line and "OSError" in line for line in mine),
                f"the log names the role and the exception class: {mine}")
    assert_true(not any("secret" in line for line in mine), f"the log must not hold the message: {mine}")
    assert_true(error is not None and "secret" not in error, f"unexpected job error: {error}")
    failed = {role: row.error_message for role, row in _rows(f, "failed").items()}
    assert_eq(failed, {"boom": "OSError", "nothing": "renderer produced no output"},
              "each role records why it is missing")


@th.django_unit_setup()
def cleanup_job_results(opts):
    from mojo.apps.fileman.models import File, FileManager
    File.objects.filter(file_manager_id=opts.fm_id).delete()
    FileManager.objects.filter(pk=opts.fm_id).delete()
    shutil.rmtree(opts.tmpdir, ignore_errors=True)
