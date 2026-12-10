"""Media Projects retain private source bytes and serialize edits by revision."""

import io
import json
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from random import Random
from unittest import SkipTest

from testit import helpers as th
from testit.client import RestClient
from testit.helpers import assert_eq, assert_true


TESTIT_TIER = "framework"
PREFIX = "media_project_test_"
PASSWORD = "mediaProject-Test2026!"
API = "/api/fileman/media"
PROJECT = f"{API}/project"


def _png(color):
    from PIL import Image

    result = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(result, format="PNG")
    return result.getvalue()


def _manifest(source_id=None):
    recipe = {"version": 1, "kind": "image", "width": 16, "height": 16,
              "background": "#F08000"}
    if source_id is not None:
        recipe["layers"] = [
            {"type": "image", "source_id": source_id, "x": 0, "y": 0, "width": 16, "height": 16},
        ]
    return recipe


def _client(opts, suffix):
    client = RestClient(opts.client.host)
    assert_true(client.login(PREFIX + suffix, PASSWORD), f"{suffix} test user should log in")
    return client


def _data(response, expected=200):
    assert_eq(response.status_code, expected, f"unexpected status for Media Project response: {response.response}")
    return response.response.get("data")


def _remove_rows():
    from mojo.apps.account.models import Group, User
    from mojo.apps.fileman.models import File, FileManager
    from mojo.apps.jobs.models import Job

    Job.objects.filter(func="mojo.apps.fileman.asyncjobs.render_media_project",
                       idempotency_key__in=[
                           f"media-project-render:{pk}" for pk in
                           File.objects.filter(user__username__startswith=PREFIX).values_list(
                               "media_project__revisions__renders__pk", flat=True)
                       ]).delete()
    File.objects.filter(user__username__startswith=PREFIX).delete()
    FileManager.objects.filter(name__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    User.objects.filter(username__startswith=PREFIX).delete()


@th.django_unit_setup()
def setup_media_project(opts):
    from mojo.apps.account.models import Group, User
    from mojo.apps.fileman.models import FileManager

    _remove_rows()
    users = {}
    for suffix in ("owner", "editor", "guest", "outside"):
        username = PREFIX + suffix
        user = User.objects.create(username=username, email=f"{username}@example.com", is_email_verified=True)
        user.save_password(PASSWORD)
        user.save()
        users[suffix] = user
    opts.owner_id = users["owner"].pk
    opts.group = Group.objects.create(name=PREFIX + "group")
    opts.group.add_member(users["owner"])
    opts.group.add_member(users["editor"])
    opts.guest = opts.group.add_member(users["guest"])
    opts.guest.add_permission("guest")
    opts.guest.save()
    opts.folder = tempfile.TemporaryDirectory(prefix=PREFIX)
    manager = FileManager.objects.create(
        name=PREFIX + "owner", backend_type="file", backend_url="file://",
        user=users["owner"], is_default=True, is_public=False,
    )
    manager.set_setting("base_path", opts.folder.name)
    manager.save()
    opts.manager_id = manager.pk
    FileManager.objects.create(
        name=PREFIX + "group", backend_type="file", backend_url="file://",
        group=opts.group, is_default=True, is_public=False,
    )


@th.django_unit_test("Media Project: typed File, immutable pins, group copy, and live access")
def test_project_storage_and_access(opts):
    from PIL import Image

    from mojo.apps.fileman.models import File, MediaBlob, MediaBlobChunk, MediaBlobDeletion, MediaSource
    from mojo.apps.fileman.models.media_project import MediaProject
    from mojo.apps.fileman.services.media_database import BLOCK_BYTES
    from mojo.apps.fileman.services.media_storage import purge_deleted_objects

    owner = _client(opts, "owner")
    editor = _client(opts, "editor")
    guest = _client(opts, "guest")
    outsider = _client(opts, "outside")
    project = _data(owner.post(PROJECT, {"name": "Product design", "kind": "image"}))
    assert_eq(project.id, project.file_id, "File identity must be stable and open the project")
    path = f"{PROJECT}/{project.id}"
    marker = File.objects.get(pk=project.file_id)
    assert_eq(marker.category, MediaProject.FILE_CATEGORY, "project must be a typed File")
    assert_eq(marker.url, None, "typed File may not expose an ordinary download")
    assert_eq(owner.post(f"/api/fileman/file/{marker.pk}", {"filename": "wrong"}).status_code, 403,
              "generic File writers may not rename a project")
    assert_eq(owner._make_request("DELETE", f"/api/fileman/file/{marker.pk}").status_code, 403,
              "generic deletion must refuse before touching project data")

    original_path = Path(opts.folder.name) / "fixture.png"
    png = io.BytesIO()
    Image.frombytes("RGB", (1024, 420), Random(42).randbytes(1024 * 420 * 3)).save(png, format="PNG")
    expected = png.getvalue()
    original_path.write_bytes(expected)
    original = File.objects.create(
        file_manager_id=opts.manager_id, user_id=opts.owner_id, filename="fixture.png",
        storage_file_path=original_path.name, content_type="image/png", upload_status=File.COMPLETED,
    )
    media = _data(owner.post(path, {"add_source": {"file_id": original.pk}}))
    unused = _data(owner.post(path, data={"upload_source": "1"},
                              files={"file": ("untouched.png", _png((1, 2, 3)), "image/png")}))
    assert_true(unused.id != media.id, "multipart must pin a distinct source")
    assert_eq(owner.post(path, data={"upload_source": "1"},
                         files={"file": ("fake.png", b"<html>unsafe</html>", "image/png")}).status_code,
              400, "declared MIME cannot make arbitrary content acceptable")
    original_path.write_bytes(_png((200, 0, 0)))
    original.delete()

    start, end = BLOCK_BYTES - 3, BLOCK_BYTES + 3
    partial = owner.session.get(owner.host.rstrip("/") + media.content_url,
                                headers={**owner.get_headers(), "Range": f"bytes={start}-{end}"})
    assert_eq(partial.status_code, 206, "authorized media content must support a single byte range")
    assert_eq(partial.content, expected[start:end + 1], "the pin preserves exact bytes after replacement and deletion")
    assert_true("no-store" in partial.headers.get("Cache-Control", ""),
                "private binary responses must prohibit caching")
    assert_eq(outsider.get(media.content_url).status_code, 404, "unrelated users must not read private pixels")
    assert_eq(owner.get(media.content_url, headers={"Range": "bytes=1-2,4-6"}).status_code, 416,
              "multiple ranges are outside the bounded read contract")

    revision = _data(owner.post(path, {"save_revision": {"base_revision_id": None, "manifest": _manifest(media.id)}}))
    shared = _data(owner.post(path, {"copy_revision": {
        "revision_id": revision.id, "name": "Shared design", "group_id": opts.group.pk,
    }}))
    shared_path = f"{PROJECT}/{shared.id}"
    detail = _data(guest.get(shared_path))
    assert_eq(detail.can_write, False, "guests can read a project without edit permission")
    assert_eq(len(detail.sources), 1, "a group copy must exclude unrelated personal media")
    source = detail.sources[0]
    assert_eq(source.file_id, None, "shared copy must never reveal the personal File ID")
    assert_true(source.id != media.id, "a shared project receives its own pinned source identity")
    assert_eq(detail.head_revision.manifest.layers[0].source_id, source.id, "manifest references must remap")
    assert_eq(guest.get(source.content_url).status_code, 200, "guests may read explicitly shared pixels")
    assert_eq(guest.post(shared_path, {"rename": {"name": "guest change"}}).status_code, 404,
              "a guest cannot mutate a group's project")
    assert_eq(outsider.get(shared_path).status_code, 404, "unrelated actors cannot read a group's project")
    group_list = _data(editor.get(PROJECT, params={"scope": "group", "group_id": opts.group.pk}))
    assert_eq([item.id for item in group_list.projects], [shared.id], "group list must reveal only that scope")
    assert_eq(_data(editor.get(PROJECT)).projects, [], "personal list excludes group projects")

    def save_once(index):
        client = editor if index == 0 else owner
        return client.post(shared_path, {"save_revision": {
            "base_revision_id": detail.head_revision_id, "manifest": _manifest(source.id),
        }})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save_once, range(2)))
    assert_eq(sorted(result.status_code for result in results), [200, 409],
              "exactly one same-base edit must commit")
    winner = next(result.response.data for result in results if result.status_code == 200)
    conflict = next(result.response for result in results if result.status_code == 409)
    assert_eq(conflict.head_revision_id, winner.id, "the conflict must name the winning revision")
    old = _data(guest.get(f"{API}/revision/{detail.head_revision_id}"))
    assert_eq(old.number, 1, "a newer revision must preserve the old revision")
    assert_eq(_data(guest.get(f"{API}/revision", params={"project_id": shared.id})).revisions[0].id,
              winner.id, "the exact project history must sort by newest revision")
    opts.guest.is_active = False
    opts.guest.save()
    assert_eq(guest.get(source.content_url).status_code, 404, "revoked membership must remove media access")
    assert_eq(guest.get(f"{API}/revision/{winner.id}").status_code, 404, "revocation must cover revision history")

    assert_eq(_data(editor.get(shared_path)).can_delete, False, "group edit rights alone cannot delete the project")
    assert_eq(editor.post(shared_path, {"delete": True}).status_code, 404, "only a creator or group manager may delete")
    key = MediaSource.objects.get(pk=media.id).key
    assert_eq(list(MediaBlobChunk.objects.filter(blob_id=key).order_by("index").values_list("index", flat=True)),
              [0, 1], "API uploads should store bounded blocks in the shared database")
    original_path.write_bytes(expected)
    assert_true(_data(owner.post(path, {"delete": True})).deleted, "owner can delete a personal project")
    assert_eq(owner.get(media.content_url).status_code, 404, "deletion immediately revokes its binary paths")
    assert_eq(owner.get(f"{API}/revision/{revision.id}").status_code, 404, "deletion revokes its revisions")
    assert_true(MediaBlobDeletion.objects.filter(pk=key).exists(), "private bytes must have durable cleanup work")
    assert_eq(editor.get(source.content_url).status_code, 200, "the group copy must survive deleting the original")
    purge_deleted_objects()
    assert_true(not MediaBlob.objects.filter(pk=key).exists(), "cleanup removes the committed private object")
    assert_true(not MediaBlobChunk.objects.filter(blob_id=key).exists(), "cleanup removes all original chunks")
    assert_true(original_path.exists(), "project cleanup may not delete an ordinary File's original object")


@th.django_unit_test("Media Project: idempotent queued export serves real PNG")
def test_project_export(opts):
    from PIL import Image
    from mojo.apps.fileman.asyncjobs import render_media_project
    from mojo.apps.fileman.models import MediaRender
    from mojo.apps.jobs.models import Job

    owner = _client(opts, "owner")
    project = _data(owner.post(PROJECT, {"name": "PNG Test", "kind": "image"}))
    path = f"{PROJECT}/{project.id}"
    revision = _data(owner.post(path, {"save_revision": {"base_revision_id": None, "manifest": _manifest()}}))
    action = {"request_render": {"revision_id": revision.id, "preset": "image_png_v1"}}
    requested = _data(owner.post(path, action))
    duplicate = _data(owner.post(path, action))
    assert_eq(requested.id, duplicate.id, "same revision and preset must reuse the render")
    row = MediaRender.objects.get(pk=requested.id)
    job = Job.objects.get(pk=row.job_id)
    assert_eq(job.channel, "renditions", "export must use the bounded rendition worker channel")
    job.status, job.attempt = "running", 1
    job.save(update_fields=["status", "attempt"])
    render_media_project(job)
    render_media_project(job)
    ready = _data(owner.get(f"{API}/render/{row.pk}"))
    assert_eq(ready.status, "ready", "the authorized export must become ready")
    response = owner.session.get(owner.host.rstrip("/") + ready.content_url, headers=owner.get_headers())
    assert_eq(response.status_code, 200, "render bytes should be accessible to the project owner")
    with Image.open(io.BytesIO(response.content)) as image:
        assert_eq(image.getpixel((3, 3))[:3], (240, 128, 0), "export should have the authored canvas color")
    assert_eq(_client(opts, "outside").get(ready.content_url).status_code, 404,
              "download access must match the project audience")
    assert_eq(MediaRender.objects.filter(revision_id=revision.id).count(), 1, "worker redelivery may not add rows")



@th.django_unit_test("Media Project: queued video returns a playable MP4")
def test_project_video(opts):
    from mojo.apps.fileman.asyncjobs import render_media_project
    from mojo.apps.fileman.models import MediaRender
    from mojo.apps.fileman.services.media_storage import purge_deleted_objects
    from mojo.apps.jobs.models import Job

    try:
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise SkipTest("local video export requires FFmpeg and ffprobe")
        owner = _client(opts, "owner")
        project = _data(owner.post(PROJECT, {"name": "Video Test", "kind": "video"}))
        path = f"{PROJECT}/{project.id}"
        source = _data(owner.post(
            path, data={"upload_source": "1"},
            files={"file": ("image.png", _png((44, 88, 132)), "image/png")},
        ))
        recipe = {
            "version": 1, "kind": "video", "width": 64, "height": 64,
            "segments": [{"type": "image", "source_id": source.id, "duration_ms": 500}],
        }
        revision = _data(owner.post(path, {"save_revision": {"base_revision_id": None, "manifest": recipe}}))
        render = _data(owner.post(path, {"request_render": {"revision_id": revision.id, "preset": "video_mp4_v1"}}))
        row = MediaRender.objects.get(pk=render.id)
        job = Job.objects.get(pk=row.job_id)
        job.status, job.attempt = "running", 1
        job.save(update_fields=["status", "attempt"])
        render_media_project(job)
        ready = _data(owner.get(f"{API}/render/{row.pk}"))
        response = owner.session.get(owner.host.rstrip("/") + ready.content_url, headers=owner.get_headers())
        assert_eq(response.headers.get("Content-Type"), "video/mp4", "queued video type must be MP4")
        output = Path(opts.folder.name) / "verified.mp4"
        output.write_bytes(response.content)
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(output)],
            capture_output=True, check=True, timeout=10,
        )
        media = json.loads(probe.stdout)
        assert_eq([stream["codec_name"] for stream in media["streams"]], ["h264", "aac"],
                  "queued MP4 must contain browser-compatible streams")
        assert_true(abs(float(media["format"]["duration"]) - 0.5) <= 1 / 30,
                    "queued MP4 must match its saved timeline")
    finally:
        _remove_rows()
        purge_deleted_objects()
        opts.folder.cleanup()
