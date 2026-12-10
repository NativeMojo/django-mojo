"""FileMan Media Project scope, snapshots and revision operations."""

import io
from contextlib import nullcontext
from pathlib import Path

from django.db import transaction
from django.db.models import Count, Sum
from django.utils.module_loading import import_string

from mojo import errors
from mojo.apps import jobs
from mojo.apps.account.models import Group
from mojo.helpers.request import API_ROOT, is_request_user, restricted_identity
from mojo.helpers.settings import settings
from ..models import File, FileManager, MediaBlobLease, MediaProject, MediaRevision, MediaSource
from ..renderer.media_composition import remap_source_ids, source_ids, validate_manifest
from . import media_storage


API_PATH = f"{API_ROOT}/fileman/media"
MAX_PROJECTS = 50
MAX_SOURCES = 24
MAX_SOURCE_BYTES = 512 * 1024 * 1024
MAX_REVISIONS = 32
MAX_ID = (1 << 53) - 1


class RevisionConflict(Exception):
    """The submitted expected revision no longer matches the project head."""

    def __init__(self, head_revision_id):
        super().__init__("Media Project revision conflict")
        self.head_revision_id = head_revision_id


def unavailable():
    return errors.ValueException("Media Project resource unavailable", 404, 404)


def actor(request):
    if (not is_request_user(request) or restricted_identity(request) is not None
            or not request.user.is_active):
        raise errors.PermissionDeniedException("An active user session is required")
    return request.user


def integer(value, *, label, minimum=1, maximum=MAX_ID, query=False):
    if query and isinstance(value, str) and value.isascii() and value.isdigit() and len(value) < 20:
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise errors.ValueException(f"Invalid {label}")
    return value


def _name(value):
    if not isinstance(value, str):
        raise errors.ValueException("A media name is required")
    clean = value.strip()
    if not clean or len(clean) > 255 or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        raise errors.ValueException("Invalid media name")
    try:
        clean.encode("utf-8")
    except UnicodeEncodeError:
        raise errors.ValueException("Invalid media name") from None
    return clean


def _label(value):
    return _name(_name(value).replace("\\", "/").rsplit("/", 1)[-1])


def _policy(key):
    path = settings.get_static(key)
    return import_string(path) if path else None


def _group_allowed(request, group, *, write):
    user = actor(request)
    if group is None or not group.is_effectively_active():
        return False
    authorize = _policy("FILEMAN_MEDIA_GROUP_AUTHORIZER")
    if authorize is not None:
        return authorize(request, group, write) is True
    member = group.get_member_for_user(user)
    return member is not None and (not write or member.has_permission("full_member"))


def require_group(request, group, *, write):
    if not _group_allowed(request, group, write=write):
        raise unavailable()


def _load_group(request, group_id, *, write):
    group = Group.objects.filter(pk=integer(group_id, label="group ID")).first()
    require_group(request, group, write=write)
    return group


def require_file_scope(request, file, *, write=False):
    """Require the current audience of a project marker File."""
    user = actor(request)
    if not file.is_active:
        raise unavailable()
    if file.group_id is not None:
        require_group(request, file.group, write=write)
    elif file.user_id != user.pk:
        raise unavailable()


def _lookup(request, project_id, *, write=False, lock=False):
    queryset = MediaProject.objects.select_related("file", "file__group", "head")
    if lock:
        queryset = queryset.select_for_update(of=("self", "file"))
    project = queryset.filter(pk=integer(project_id, label="project ID")).first()
    if project is None:
        raise unavailable()
    require_file_scope(request, project.file, write=write)
    return project


def _group_manager(request, group):
    authorize = _policy("FILEMAN_MEDIA_GROUP_DELETE_AUTHORIZER")
    if authorize is not None:
        return authorize(request, group) is True
    member = group.get_member_for_user(request.user)
    return member is not None and member.has_permission(["manage_files", "manage_groups"])


def _can_delete(request, project, can_write):
    return can_write and (
        project.file.user_id == request.user.pk
        or (project.file.group_id is not None and _group_manager(request, project.file.group))
    )


def project_data(project, *, can_write=True, can_delete=True):
    return {
        "id": project.pk, "file_id": project.file_id, "name": project.file.filename,
        "kind": project.kind, "group_id": project.file.group_id, "head_revision_id": project.head_id,
        "can_write": can_write, "can_delete": can_delete,
    }


def revision_data(revision):
    return {
        "id": revision.pk, "project_id": revision.project_id, "number": revision.number,
        "manifest": revision.manifest, "created": revision.created.isoformat(),
    }


def source_data(source):
    return {
        "id": source.pk, "file_id": source.file_id, "name": source.name,
        "content_type": source.content_type, "size": source.size,
        "content_url": f"{API_PATH}/source-content/{source.pk}",
    }


def _page(queryset, request, serialize, key):
    offset = integer(request.DATA.get("offset", 0), label="offset", minimum=0, maximum=10000, query=True)
    limit = integer(request.DATA.get("limit", 25), label="limit", maximum=50, query=True)
    rows = list(queryset[offset:offset + limit + 1])
    return {key: [serialize(row) for row in rows[:limit]],
            "next_offset": offset + limit if len(rows) > limit else None}


def list_projects(request):
    user = actor(request)
    scope = request.DATA.get("scope", "personal")
    queryset = MediaProject.objects.select_related("file").filter(file__is_active=True)
    can_write = True
    group_manager = False
    if scope == "group":
        group_id = integer(request.DATA.get("group_id"), label="group ID", query=True)
        group = _load_group(request, group_id, write=False)
        queryset = queryset.filter(file__group=group)
        can_write = _group_allowed(request, group, write=True)
        group_manager = can_write and _group_manager(request, group)
    elif scope == "personal" and "group_id" not in request.DATA:
        queryset = queryset.filter(file__group__isnull=True, file__user=user)
    else:
        raise errors.ValueException("Invalid Media Project scope")
    query = request.DATA.get("q", "")
    if not isinstance(query, str) or len(query) > 120:
        raise errors.ValueException("Invalid Media Project search")
    if query.strip():
        queryset = queryset.filter(file__filename__icontains=query.strip())
    return _page(
        queryset.order_by("-modified", "-pk"), request,
        lambda project: project_data(
            project, can_write=can_write,
            can_delete=can_write and (group_manager or project.file.user_id == user.pk),
        ), "projects",
    )


def get_project(request, project_id):
    from .media_renders import render_list
    from .media_walkthrough import can_draft

    project = _lookup(request, project_id)
    can_write = project.file.group_id is None or _group_allowed(request, project.file.group, write=True)
    return {
        **project_data(project, can_write=can_write, can_delete=_can_delete(request, project, can_write)),
        "can_draft_walkthrough": can_draft(request, project, can_write=can_write),
        "head_revision": revision_data(project.head) if project.head_id else None,
        "sources": [source_data(source) for source in project.sources.order_by("pk")],
        "renders": render_list(project),
    }


def list_revisions(request):
    project_id = integer(request.DATA.get("project_id"), label="project ID", query=True)
    project = _lookup(request, project_id)
    return _page(project.revisions.order_by("-number"), request, revision_data, "revisions")


def get_revision(request, revision_id):
    revision = MediaRevision.objects.select_related("project__file__group").filter(
        pk=integer(revision_id, label="revision ID"),
    ).first()
    if revision is None:
        raise unavailable()
    require_file_scope(request, revision.project.file)
    return revision_data(revision)


def _lock_scope(request, group):
    user = actor(request)
    if group is not None:
        group = Group.objects.select_for_update().filter(pk=group.pk).first()
        require_group(request, group, write=True)
        return group, {"file__group": group}, f"group:{group.pk}"
    if not type(user).objects.select_for_update().filter(pk=user.pk, is_active=True).exists():
        raise unavailable()
    return None, {"file__user": user, "file__group__isnull": True}, f"user:{user.pk}"


def _check_scope_quota(filters, scope, *, copy_slot=None):
    pending = media_storage.active_leases(MediaBlobLease.COPY_SLOT, scope)
    if copy_slot is not None:
        pending = pending.exclude(pk=copy_slot.pk)
    if MediaProject.objects.filter(**filters).count() + pending.count() >= MAX_PROJECTS:
        raise errors.ValueException("Media Project limit reached for this scope", 409, 409)


def _create(request, group, name, kind, *, copy_slot=None):
    user = actor(request)
    if kind not in (MediaProject.IMAGE, MediaProject.VIDEO):
        raise errors.ValueException("Media Project kind must be image or video")
    group, filters, scope = _lock_scope(request, group)
    _check_scope_quota(filters, scope, copy_slot=copy_slot)
    manager = FileManager._existing_for_group(group) if group else FileManager._existing_for_user(user)
    # The File row is an identity only. Its file manager never stores the
    # project document or its private objects.
    manager = manager or FileManager._system_default()
    if manager is None:
        raise errors.ValueException("FileMan needs a storage manager for the project identity", 503, 503)
    file = File.objects.create(
        filename=_name(name), user=user, group=group, file_manager=manager,
        content_type=MediaProject.FILE_MIME, category=MediaProject.FILE_CATEGORY,
        upload_status=File.COMPLETED, is_public=False,
    )
    return MediaProject.objects.create(file=file, kind=kind)


def create_project(request, *, name, kind, group_id=None):
    """Create an editable project and return its public summary."""
    group = _load_group(request, group_id, write=True) if group_id is not None else None
    with transaction.atomic():
        return project_data(_create(request, group, name, kind))


def rename_project(request, project_id, *, name):
    with transaction.atomic():
        project = _lookup(request, project_id, write=True, lock=True)
        project.file.filename = _name(name)
        project.file.save(update_fields=["filename", "modified"])
        project.save(update_fields=["modified"])
        return project_data(project, can_delete=_can_delete(request, project, True))


def delete_project(request, project_id):
    """Revoke the project immediately and enqueue durable deletion of its private bytes."""
    with transaction.atomic():
        project = _lookup(request, project_id, write=True, lock=True)
        if not _can_delete(request, project, True):
            raise unavailable()
        project.file.delete()
        jobs.publish(
            "mojo.apps.fileman.asyncjobs.sweep_media_renders", {}, channel="cleanup",
            idempotency_key=f"media-project-delete:{project_id}", max_retries=1,
        )
    return {"id": project_id, "deleted": True}


def _attach(project, *, key, size, sha256, name, content_type, file=None):
    usage = project.sources.aggregate(count=Count("pk"), size=Sum("size"))
    if usage["count"] >= MAX_SOURCES or (usage["size"] or 0) + size > MAX_SOURCE_BYTES:
        raise errors.ValueException("Media Project source limit reached", 409, 409)
    source = project.sources.create(
        key=key, size=size, sha256=sha256, name=name, content_type=content_type, file=file,
    )
    project.save(update_fields=["modified"])
    return source_data(source)


def _reserve_source(request, project_id, size_hint):
    with transaction.atomic(durable=True):
        project = _lookup(request, project_id, write=True, lock=True)
        scope = f"project:{project.pk}"
        current = project.sources.aggregate(count=Count("pk"), size=Sum("size"))
        pending = media_storage.active_leases(MediaBlobLease.SOURCE, scope).aggregate(
            count=Count("pk"), size=Sum("reserved_bytes"),
        )
        remaining = MAX_SOURCE_BYTES - (current["size"] or 0) - (pending["size"] or 0)
        if (current["count"] + pending["count"] >= MAX_SOURCES or remaining <= 0
                or (size_hint and size_hint > remaining)):
            raise errors.ValueException("Media Project source limit reached", 409, 409)
        size = min(remaining, media_storage.MAX_OBJECT_BYTES)
        if size_hint is not None:
            if size_hint > media_storage.MAX_OBJECT_BYTES:
                raise errors.ValueException("Media exceeds the allowed size", 413, 413)
            size = min(size, size_hint)
        return media_storage.reserve(MediaBlobLease.SOURCE, scope=scope, size=size)


def _pin(request, project_id, open_source, *, name, content_type, file=None, size_hint=None):
    if type(size_hint) is not int or size_hint <= 0:
        size_hint = None
    name = _label(name)
    reservation = _reserve_source(request, project_id, size_hint)
    upload_started = False
    try:
        storage = media_storage.PrivateStorage()
        with media_storage.fs_temp_directory() as directory:
            path = Path(directory) / "source"
            with open_source() as stream, path.open("wb") as destination:
                size, sha256 = media_storage.transfer(
                    stream, destination, byte_limit=reservation.reserved_bytes,
                )
            detected_type = media_storage.identify(path, content_type)
            upload_started = True
            media_storage.put_reserved(storage, reservation, path, detected_type)
    except Exception:
        if not upload_started:
            MediaBlobLease.objects.filter(pk=reservation.pk).delete()
        raise
    with transaction.atomic():
        project = _lookup(request, project_id, write=True, lock=True)
        if file is not None:
            # Read fresh metadata and recheck the source audience, policy
            # and storage location after the captured bytes were fetched.
            previous = (file.file_manager_id, file.storage_file_path)
            file = _get_file_source(request, project, file.pk)
            if (file.file_manager_id, file.storage_file_path) != previous:
                raise errors.ValueException("The source file changed during import", 409, 409)
        media_storage.consume(reservation)
        return _attach(project, key=reservation.pk, size=size, sha256=sha256, name=name,
                       content_type=detected_type, file=file)


def import_source(request, project_id, stream, *, name, content_type):
    """Pin an already authorized stream outside any caller database transaction."""
    return _pin(request, project_id, lambda: nullcontext(stream), name=name,
                content_type=content_type, size_hint=getattr(stream, "size", None))


def _get_file_source(request, project, file_id):
    from mojo.models.rest import _GRAPH_UNSET, _restore_request_graph

    file = File.objects.select_related("file_manager").filter(
        pk=integer(file_id, label="file ID"), is_active=True, upload_status=File.COMPLETED,
        file_manager__is_active=True,
    ).exclude(category=MediaProject.FILE_CATEGORY).first()
    if file is None or not file.storage_file_path or file.group_id != project.file.group_id:
        raise unavailable()
    if file.group_id is None and file.user_id != request.user.pk:
        raise unavailable()
    if file.file_size is not None and file.file_size > media_storage.MAX_OBJECT_BYTES:
        raise errors.ValueException("Media exceeds the allowed size", 413, 413)
    if file.file_manager.group_id not in (None, file.group_id):
        raise unavailable()
    if file.file_manager.user_id not in (None, request.user.pk):
        raise unavailable()

    original_group = getattr(request, "group", None)
    original_graph = getattr(request, "DATA", {}).get("graph", _GRAPH_UNSET)
    try:
        allowed = File.rest_check_permission(request, "VIEW_PERMS", file)
    finally:
        request.group = original_group
        _restore_request_graph(request, original_graph)
    authorize = _policy("FILEMAN_MEDIA_FILE_AUTHORIZER")
    if not allowed or (authorize is not None and authorize(request, file, project) is not True):
        raise unavailable()
    return file


def add_file_source(request, project_id, *, file_id):
    project = _lookup(request, project_id, write=True)
    file = _get_file_source(request, project, file_id)

    def open_source():
        try:
            return file.file_manager.backend.open(file.storage_file_path)
        except Exception:
            raise unavailable() from None

    return _pin(request, project_id, open_source, name=file.filename,
                content_type=file.content_type, file=file, size_hint=file.file_size)


def save_revision(request, project_id, *, base_revision_id, manifest):
    """Append an immutable manifest if the supplied base is still current."""
    if base_revision_id is not None:
        integer(base_revision_id, label="base revision ID")
    with transaction.atomic():
        project = _lookup(request, project_id, write=True, lock=True)
        if project.head_id != base_revision_id:
            raise RevisionConflict(project.head_id)
        try:
            manifest = validate_manifest(manifest, project.kind)
        except ValueError as exc:
            raise errors.ValueException(str(exc)) from None
        refs = source_ids(manifest)
        if refs and project.sources.filter(pk__in=refs).count() != len(refs):
            raise unavailable()
        number = project.head.number + 1 if project.head_id else 1
        if number > MAX_REVISIONS:
            raise errors.ValueException("Media Project revision limit reached", 409, 409)
        revision = project.revisions.create(number=number, manifest=manifest)
        project.head = revision
        project.save(update_fields=["head", "modified"])
        return revision_data(revision)


def copy_revision(request, project_id, *, revision_id, name, group_id=None):
    original = _lookup(request, project_id)
    target_group = _load_group(request, group_id, write=True) if group_id is not None else None
    if original.file.group_id is not None and original.file.group_id != group_id:
        raise unavailable()
    revision = original.revisions.filter(pk=integer(revision_id, label="revision ID")).first()
    if revision is None:
        raise unavailable()
    refs = source_ids(revision.manifest)
    sources = list(original.sources.filter(pk__in=refs).order_by("pk"))
    if len(sources) != len(refs):
        raise unavailable()
    if len(sources) > MAX_SOURCES or sum(source.size for source in sources) > MAX_SOURCE_BYTES:
        raise errors.ValueException("Media Project source limit reached", 409, 409)
    name = _name(name)
    with transaction.atomic(durable=True):
        target_group, filters, scope = _lock_scope(request, target_group)
        _check_scope_quota(filters, scope)
        slot = media_storage.reserve(MediaBlobLease.COPY_SLOT, scope=scope)
        copies = [(source, media_storage.reserve(MediaBlobLease.COPY, size=source.size))
                  for source in sources]
    try:
        storage = media_storage.PrivateStorage()
        with media_storage.fs_temp_directory() as directory:
            path = Path(directory) / "source"
            for source, reservation in copies:
                with storage.open(source.key) as stream, path.open("wb") as target:
                    size, sha256 = media_storage.transfer(stream, target, byte_limit=source.size)
                if (size, sha256) != (source.size, source.sha256):
                    raise unavailable()
                media_storage.put_reserved(storage, reservation, path, source.content_type)
        with transaction.atomic():
            original = _lookup(request, project_id, lock=True)
            if original.file.group_id is not None and original.file.group_id != group_id:
                raise unavailable()
            copy = _create(request, target_group, name, original.kind, copy_slot=slot)
            media_storage.consume(slot)
            mapping = {}
            for source, reservation in copies:
                media_storage.consume(reservation)
                mapping[source.pk] = _attach(
                    copy, key=reservation.pk, size=source.size, sha256=source.sha256,
                    name=source.name, content_type=source.content_type,
                )["id"]
            manifest = remap_source_ids(revision.manifest, mapping)
            copy.head = copy.revisions.create(number=1, manifest=manifest)
            copy.save(update_fields=["head", "modified"])
            return project_data(copy)
    except Exception:
        MediaBlobLease.objects.filter(pk=slot.pk).delete()
        raise


def _visible_source(request, source_id, *, project_id=None):
    source = MediaSource.objects.select_related("project__file__group").filter(
        pk=integer(source_id, label="source ID"),
    ).first()
    if source is None or (project_id is not None and source.project_id != project_id):
        raise unavailable()
    require_file_scope(request, source.project.file)
    return source


def read_source_bytes(request, project_id, source_id, *, max_bytes):
    """Return a checked, size-limited source to an already authorized host operation."""
    project_id = integer(project_id, label="project ID")
    limit = integer(max_bytes, label="source byte limit", maximum=media_storage.MAX_OBJECT_BYTES)
    source = _visible_source(request, source_id, project_id=project_id)
    if source.content_type not in media_storage.MEDIA_TYPES:
        raise unavailable()
    if source.size > limit:
        raise errors.ValueException("Media exceeds the allowed size", 413, 413)
    output = io.BytesIO()
    with media_storage.PrivateStorage().open(source.key) as stream:
        size, sha256 = media_storage.transfer(stream, output, byte_limit=limit)
    if (size, sha256) != (source.size, source.sha256):
        raise unavailable()
    _lookup(request, project_id)
    return source.content_type, output.getvalue()


def source_content(request, source_id):
    source = _visible_source(request, source_id)
    return media_storage.response(
        request, key=source.key, size=source.size,
        name=source.name, content_type=source.content_type,
    )



def remove_personal_projects(sender, instance, using, **kwargs):
    """Preserve ordinary File retention and projects shared to an active group."""
    # Collector runs pre_delete inside its transaction. Serialize with all
    # personal creators before discovering the markers to remove.
    sender.objects.using(using).select_for_update().filter(pk=instance.pk).exists()
    File.objects.using(using).filter(
        category=MediaProject.FILE_CATEGORY, user_id=instance.pk, group__isnull=True,
    ).delete()
