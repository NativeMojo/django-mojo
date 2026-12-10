"""Regression coverage for the storage reservations behind Media Projects."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from testit import helpers as th


TESTIT_TIER = "framework"
PREFIX = "media_lifecycle_"


def _request(user):
    return SimpleNamespace(user=user, DATA={}, group=None)


def _create_user(label):
    from mojo.apps.account.models import User
    from mojo.apps.fileman.models import FileManager

    name = PREFIX + label
    User.objects.filter(username=name).delete()
    user = User.objects.create(username=name, email=f"{name}@example.com")
    FileManager.objects.create(
        name=name, backend_type="file", backend_url="file://",
        user=user, is_default=True, is_public=False,
    )
    return user


def _png():
    import io
    from PIL import Image

    encoded = io.BytesIO()
    Image.new("RGB", (4, 4), "blue").save(encoded, format="PNG")
    encoded.seek(0)
    return encoded


def _age_leases(*keys):
    from datetime import timedelta

    from django.utils import timezone
    from mojo.apps.fileman.models import MediaBlobLease

    MediaBlobLease.objects.filter(pk__in=keys).update(expires=timezone.now() - timedelta(minutes=1))


@th.django_unit_test("Media lifecycle: publication rollback and interrupted writes retain recoverable blobs")
def test_interrupted_promotion(opts):
    from django.db import transaction
    from mojo.apps.fileman.models import MediaBlob, MediaBlobDeletion, MediaBlobLease
    from mojo.apps.fileman.services import media_storage

    blob = media_storage.reserve(MediaBlobLease.SOURCE, scope="test-rollback", size=256)
    copy = media_storage.reserve(MediaBlobLease.COPY, size=256)
    storage = media_storage.PrivateStorage()
    with TemporaryDirectory() as directory:
        path = Path(directory) / "input"
        path.write_bytes(b"private")
        for reservation in (blob, copy):
            media_storage.put_reserved(storage, reservation, path, "image/png")
    try:
        with transaction.atomic():
            media_storage.consume(blob)
            raise RuntimeError("simulate publication failure")
    except RuntimeError:
        pass
    assert MediaBlobLease.objects.filter(pk=blob.pk).exists(), "rolling back publication must restore its lease"
    assert MediaBlobLease.objects.filter(pk=copy.pk).exists(), "an abandoned copy must still have durable cleanup"
    media_storage.expire_leases()
    assert MediaBlob.objects.filter(pk=blob.pk).exists(), "an active lease must not be swept early"

    _age_leases(blob.pk, copy.pk)
    media_storage.expire_leases()
    assert MediaBlobDeletion.objects.filter(key__in=[blob.pk, copy.pk]).count() == 2, (
        "expired interrupted objects must transition to the deletion ledger"
    )
    media_storage.purge_deleted_objects()
    assert not MediaBlob.objects.filter(pk=blob.pk).exists(), "cleanup must erase the interrupted source"
    assert not MediaBlob.objects.filter(pk=copy.pk).exists(), "cleanup must erase the interrupted copy"


@th.django_unit_test("Media lifecycle: superseded and deleted renders fence late storage writes")
def test_render_delete_late_put(opts):
    from mojo.apps.fileman.models import MediaBlob, MediaBlobDeletion, MediaBlobLease, MediaRender
    from mojo.apps.fileman.services import media_projects, media_renders, media_storage
    from mojo.apps.jobs.models import Job

    user = _create_user("render")
    try:
        request = _request(user)
        project = media_projects.create_project(request, name="Render lease", kind="image")
        revision = media_projects.save_revision(request, project["id"], base_revision_id=None, manifest={
            "version": 1, "kind": "image", "width": 4, "height": 4,
        })
        render = media_renders.request_render(
            request, project["id"], revision_id=revision["id"], preset="image_png_v1",
        )
        job = Job.objects.get(pk=MediaRender.objects.get(pk=render["id"]).job_id)
        Job.objects.filter(pk=job.pk).update(status="running", attempt=1)
        job.refresh_from_db()
        stale_job = Job.objects.get(pk=job.pk)
        stale_row, stale = media_renders._claim(stale_job)
        Job.objects.filter(pk=job.pk).update(attempt=2)
        job.refresh_from_db()
        row, current = media_renders._claim(job)
        assert stale.pk != current.pk, "a retried job must use a new lease"
        assert MediaBlobLease.objects.filter(pk=stale.pk).exists(), "replacement must retain the old lease"
        assert not media_renders._end(stale_job, stale_row, stale, size=7), (
            "a superseded attempt cannot publish itself"
        )

        media_projects.delete_project(request, project["id"])
        assert not MediaBlobDeletion.objects.filter(key=current.pk).exists(), (
            "deleting a project must not schedule a live writer's object for early deletion"
        )
        storage = media_storage.PrivateStorage()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "output.png"
            path.write_bytes(b"private")
            media_storage.put_reserved(storage, current, path, "image/png")
            media_storage.put_reserved(storage, stale, path, "image/png")
        assert not media_renders._end(job, row, current, size=7), (
            "a deleted project cannot become ready when a write finishes"
        )
        _age_leases(current.pk, stale.pk)
        media_storage.expire_leases()
        media_storage.purge_deleted_objects()
        assert not MediaBlob.objects.filter(pk=current.pk).exists(), "cleanup must erase the late write"
        assert not MediaBlob.objects.filter(pk=stale.pk).exists(), "cleanup must erase the superseded write"
    finally:
        user.delete()


@th.django_unit_test("Media lifecycle: a full source, copy or export budget rejects before staging")
def test_quota_checks_before_external_work(opts):
    from datetime import timedelta

    from django.utils import timezone
    from mojo import errors
    from mojo.apps.fileman.models import MediaBlobLease, MediaRender
    from mojo.apps.fileman.services import media_projects, media_renders, media_storage
    from mojo.apps.jobs.models import Job

    class Unreadable:
        def read(self, size):
            raise AssertionError("a project with no quota must not read the input stream")

    user = _create_user("quota")
    keys = []
    try:
        request = _request(user)
        project = media_projects.create_project(request, name="Quarterly assets", kind="image")
        source = media_projects.import_source(request, project["id"], _png(), name="source.png", content_type="image/png")
        revision = media_projects.save_revision(request, project["id"], base_revision_id=None, manifest={
            "version": 1, "kind": "image", "width": 4, "height": 4,
            "layers": [{"type": "image", "source_id": source["id"], "x": 0, "y": 0, "width": 4, "height": 4}],
        })
        size = media_projects.MAX_SOURCE_BYTES
        reserved = media_storage.reserve(MediaBlobLease.SOURCE, scope=f"project:{project['id']}", size=size)
        keys.append(reserved.pk)
        try:
            media_projects.import_source(request, project["id"], Unreadable(), name="new.png", content_type="image/png")
        except errors.ValueException as exc:
            assert exc.status == 409, "known source quota must return 409 before reading"
        else:
            raise AssertionError("source quota was not enforced")

        slots = [
            MediaBlobLease(
                key=media_storage.object_key(), purpose=MediaBlobLease.COPY_SLOT, scope=f"user:{user.pk}",
                expires=timezone.now() + timedelta(hours=1),
            ) for _ in range(media_projects.MAX_PROJECTS - 1)
        ]
        MediaBlobLease.objects.bulk_create(slots)
        keys += [slot.pk for slot in slots]
        try:
            media_projects.copy_revision(request, project["id"], revision_id=revision["id"], name="Over limit")
        except errors.ValueException as exc:
            assert exc.status == 409, "copy must refuse a full destination after including pending copies"
        else:
            raise AssertionError("copy quota was not enforced")

        retained = MediaRender.objects.create(
            revision_id=revision["id"], preset="image_png_v1", state="ready",
            size=media_renders.MAX_EXPORT_BYTES,
        )
        next_revision = media_projects.save_revision(
            request, project["id"], base_revision_id=revision["id"], manifest=revision["manifest"],
        )
        render = media_renders.request_render(
            request, project["id"], revision_id=next_revision["id"], preset="image_png_v1",
        )
        row = MediaRender.objects.get(pk=render["id"])
        Job.objects.filter(pk=row.job_id).update(status="running", attempt=1)
        job = Job.objects.get(pk=row.job_id)
        assert media_renders._claim(job) is None, "worker must refuse to stage a render with no retained quota"
        row.refresh_from_db()
        assert row.problem == "quota_exceeded", "the job must report an exhausted export budget"
        retained.delete()
    finally:
        user.delete()
        MediaBlobLease.objects.filter(pk__in=keys).delete()
        media_storage.purge_deleted_objects()


@th.django_unit_test("Media lifecycle: account deletion removes personal projects while retaining group access")
def test_account_removes_only_personal_media(opts):
    from mojo.apps.account.models import Group
    from mojo.apps.fileman.models import File, FileManager, MediaBlobChunk, MediaBlobDeletion, MediaProject, MediaSource
    from mojo.apps.fileman.services import media_projects, media_storage

    user = _create_user("account")
    editor = _create_user("account_editor")
    Group.objects.filter(name=PREFIX + "group").delete()
    group = Group.objects.create(name=PREFIX + "group")
    group.add_member(user)
    group.add_member(editor)
    manager = FileManager.objects.create(
        name=PREFIX + "group", backend_type="file", backend_url="file://",
        group=group, is_default=True, is_public=False,
    )
    try:
        request = _request(user)
        personal = media_projects.create_project(request, name="Private file", kind="image")
        private_source = media_projects.import_source(
            request, personal["id"], _png(), name="item.png", content_type="image/png",
        )
        key = MediaSource.objects.get(pk=private_source["id"]).key
        shared = media_projects.create_project(request, name="Group file", kind="image", group_id=group.pk)
        shared_source = media_projects.import_source(
            request, shared["id"], _png(), name="group-item.png", content_type="image/png",
        )
        ordinary = File.objects.create(
            file_manager=manager, user=user, filename="ordinary.txt", content_type="text/plain",
        )
        from django.db import connection
        from mojo import errors
        old_user = type(user).objects.get(pk=user.pk)
        sql = []
        def record(execute, stmt, params, many, context):
            sql.append(stmt)
            return execute(stmt, params, many, context)
        with connection.execute_wrapper(record):
            user.delete()
        locks = [i for i, statement in enumerate(sql) if "FOR UPDATE" in statement and
                 type(user)._meta.db_table in statement]
        writes = [i for i, statement in enumerate(sql) if statement.startswith("DELETE") and
                  File._meta.db_table in statement]
        assert locks and writes and min(locks) < min(writes), (
            "account closure must acquire the same person lock as creation before deleting markers")
        try:
            media_projects.create_project(_request(old_user), name="Too late", kind="image")
        except errors.ValueException:
            pass
        else:
            raise AssertionError("a stale account cannot create a new project after closure")
        assert not MediaProject.objects.filter(pk=personal["id"]).exists(), "personal project must cascade"
        assert not File.objects.filter(pk=personal["file_id"]).exists(), "private project marker must cascade"
        assert MediaBlobDeletion.objects.filter(pk=key).exists(), "personal bytes must have durable cleanup"
        assert media_projects.get_project(_request(editor), shared["id"])["sources"][0]["id"] == shared_source["id"], (
            "other group members must retain project and source access after creator account deletion"
        )
        assert File.objects.filter(pk=ordinary.pk, user__isnull=True).exists(), (
            "normal FileMan uploader anonymization must keep working"
        )
        media_storage.purge_deleted_objects()
        assert not MediaBlobChunk.objects.filter(blob_id=key).exists(), "cleanup must delete the personal object chunks"
    finally:
        File.objects.filter(filename="ordinary.txt", file_manager=manager).delete()
        group.delete()
        editor.delete()
        media_storage.purge_deleted_objects()


@th.django_unit_test("Media lifecycle: only private buckets that never enabled retention are supported")
def test_s3_bucket_retention(opts):
    from botocore.exceptions import ClientError
    from mojo import errors
    from mojo.apps.fileman.services import media_storage

    class S3:
        def __init__(self, versioning=None, lock=None, block=True):
            self.versioning, self.lock, self.block = versioning, lock, block

        def get_public_access_block(self, *, Bucket):
            return {"PublicAccessBlockConfiguration": dict.fromkeys(media_storage.BLOCK_SETTINGS, self.block)}

        def get_bucket_versioning(self, *, Bucket):
            return {"Status": self.versioning} if self.versioning else {}

        def get_object_lock_configuration(self, *, Bucket):
            if self.lock is True:
                return {"ObjectLockConfiguration": {"ObjectLockEnabled": "Enabled"}}
            raise ClientError({"Error": {"Code": self.lock or "ObjectLockConfigurationNotFoundError"}},
                              "GetObjectLockConfiguration")

    media_storage.require_private_unversioned_bucket(S3(), "test-bucket")
    cases = {
        "versioned": S3(versioning="Enabled"), "suspended": S3(versioning="Suspended"),
        "object locked": S3(lock=True), "unreadable lock": S3(lock="AccessDenied"),
        "public": S3(block=False),
    }
    for label, client in cases.items():
        try:
            media_storage.require_private_unversioned_bucket(client, "test-bucket")
        except errors.ValueException as exc:
            assert exc.status == 503, f"{label} must make private storage unavailable"
        else:
            raise AssertionError(f"{label} was accepted as deletable private storage")


@th.django_unit_test("Media lifecycle: database and legacy filesystem keys keep their destinations")
def test_storage_key_routing(opts):
    from uuid import uuid4

    from django.db import IntegrityError

    from mojo.apps.fileman.services import media_storage

    legacy_key = uuid4().hex
    database_key = "g" + uuid4().hex[1:]
    with media_storage.fs_temp_directory() as directory:
        source = Path(directory) / "upload"
        source.write_bytes(b"media storage")
        writer = media_storage.PrivateStorage()
        reader = media_storage.PrivateStorage()
        reader.override = media_storage.ConfiguredStorage(None, Path(directory) / "private")

        try:
            reader.put(legacy_key, source, "image/png")
            writer.put(database_key, source, "image/png")
            try:
                writer.put(database_key, source, "image/png")
            except IntegrityError:
                pass
            else:
                raise AssertionError("database objects must refuse key reuse")
            for key in (legacy_key, database_key):
                with reader.open(key, 2, 5) as stream:
                    assert stream.read(4) == b"dia ", f"key {key[0]} must remain readable from its original store"
            assert not (reader.override.root / database_key).exists(), "a database key must never hit the legacy directory"
        finally:
            reader.remove(legacy_key)
            reader.remove(database_key)
        assert not (reader.override.root / legacy_key).exists(), "legacy deletion must use the original path"
