"""Durable, idempotent exports for immutable Media Project revisions."""

import hashlib
from datetime import timedelta
from pathlib import Path

from django.db import transaction
from django.db.models import Exists, OuterRef, Sum
from django.utils import timezone

from mojo import errors
from mojo.apps import jobs
from mojo.apps.jobs.models import Job
from mojo.helpers.settings import settings
from ..models import MediaBlobLease, MediaProject, MediaRender
from ..renderer import media_composition
from . import media_projects, media_storage


PRESETS = {
    "image_png_v1": ("image", "image/png", ".png"),
    "video_mp4_v1": ("video", "video/mp4", ".mp4"),
}
MAX_EXPORT_BYTES = 512 * 1024 * 1024
MAX_RENDERS = 32
FAILURES = {
    "quota_exceeded", "source_unavailable", "project_unavailable",
    "output_too_large", "render_failed", "queue_unavailable", "render_expired",
}


def _state(render, job_status):
    if render.state in ("ready", "failed"):
        return render.state, render.problem
    if job_status is None or job_status == "canceled":
        return "failed", "queue_unavailable"
    if job_status == "expired":
        return "failed", "render_expired"
    if job_status in ("failed", "completed"):
        return "failed", "render_failed"
    return ("rendering" if job_status == "running" else "queued"), ""


def _data(render, job_status):
    status, problem = _state(render, job_status)
    mime = PRESETS[render.preset][1]
    return {
        "id": render.pk, "project_id": render.revision.project_id,
        "revision_id": render.revision_id, "preset": render.preset,
        "status": status, "error": problem if problem in FAILURES else None,
        "content_type": mime,
        "size": render.size if status == "ready" else None,
        "content_url": f"{media_projects.API_PATH}/render-content/{render.pk}" if status == "ready" else None,
    }


def render_list(project):
    rows = list(MediaRender.objects.filter(revision__project=project)
                .select_related("revision").order_by("-pk"))
    statuses = dict(Job.objects.filter(pk__in=[row.job_id for row in rows])
                    .values_list("pk", "status"))
    return [_data(row, statuses.get(row.job_id)) for row in rows]


def _get(request, render_id):
    render = MediaRender.objects.select_related("revision__project__file__group").filter(
        pk=media_projects.integer(render_id, label="render ID"),
    ).first()
    if render is None:
        raise media_projects.unavailable()
    media_projects.require_file_scope(request, render.revision.project.file)
    return render


def get_render(request, render_id):
    render = _get(request, render_id)
    status = Job.objects.filter(pk=render.job_id).values_list("status", flat=True).first()
    return _data(render, status)


def _queue(render, channel):
    return jobs.publish(
        "mojo.apps.fileman.asyncjobs.render_media_project", {"render_id": render.pk},
        channel=channel, idempotency_key=f"media-project-render:{render.pk}",
        max_retries=1, max_exec_seconds=900, expires_in=86400,
    )


def request_render(request, project_id, *, revision_id, preset):
    if not isinstance(preset, str) or preset not in PRESETS:
        raise errors.ValueException("Unsupported Media Project render preset")
    with transaction.atomic():
        project = media_projects._lookup(request, project_id, write=True, lock=True)
        revision = project.revisions.filter(
            pk=media_projects.integer(revision_id, label="revision ID"),
        ).first()
        if revision is None:
            raise media_projects.unavailable()
        if project.kind != PRESETS[preset][0]:
            raise errors.ValueException("Render preset does not match the Media Project kind")
        current = MediaRender.objects.filter(revision=revision, preset=preset).first()
        if current is not None:
            job = Job.objects.filter(pk=current.job_id).only("status", "last_error", "channel").first()
            if (job and job.status == "pending"
                    and job.last_error == jobs.UNCONFIRMED_PUBLISH_ERROR):
                _queue(current, job.channel)
            return _data(current, job.status if job else None)
        if MediaRender.objects.filter(revision__project=project).count() >= MAX_RENDERS:
            raise errors.ValueException("Media Project render limit reached", 409, 409)
        render = MediaRender.objects.create(revision=revision, preset=preset)
        render.job_id = _queue(
            render, settings.get_static("FILEMAN_MEDIA_RENDER_CHANNEL", "renditions"),
        )
        render.save(update_fields=["job_id", "modified"])
        return _data(render, "pending")


def _ready_export(request, render_id, *, project_id=None):
    row = _get(request, render_id)
    if ((project_id is not None and row.revision.project_id != project_id)
            or row.state != "ready" or not row.key):
        raise media_projects.unavailable()
    _, mime, suffix = PRESETS[row.preset]
    return row, f"{row.revision.project.file.filename}{suffix}", mime


def open_render_export(request, project_id, render_id):
    """Return (name, content_type, size, stream) for explicit host file placement."""
    row, name, mime = _ready_export(
        request, render_id, project_id=media_projects.integer(project_id, label="project ID"),
    )
    return name, mime, row.size, media_storage.PrivateStorage().open(row.key)


def render_content(request, render_id):
    row, name, mime = _ready_export(request, render_id)
    return media_storage.response(
        request, key=row.key, size=row.size, name=name,
        content_type=mime, attachment=request.DATA.get("download") == "1",
    )


def _still_running(job):
    return Job.objects.select_for_update().filter(
        pk=job.pk, status="running", attempt=job.attempt,
    ).exists()


def _retained_export_bytes(project):
    return MediaRender.objects.filter(revision__project=project, state="ready").aggregate(
        size=Sum("size"),
    )["size"] or 0


def _claim(job):
    render_id = job.payload.get("render_id")
    project_id = MediaRender.objects.filter(pk=render_id, job_id=job.pk).values_list(
        "revision__project_id", flat=True,
    ).first()
    if project_id is None:
        return None
    with transaction.atomic(durable=True):
        project = MediaProject.objects.select_for_update(of=("self",)).select_related(
            "file", "file__group",
        ).filter(pk=project_id).first()
        row = MediaRender.objects.select_for_update(of=("self",)).select_related(
            "revision__project__file__group",
        ).filter(pk=render_id, job_id=job.pk).first()
        if (project is None or row is None or row.state in ("failed", "ready")
                or row.attempt >= job.attempt or not _still_running(job)):
            return None

        scope = f"project:{project.pk}"
        pending = media_storage.active_leases(MediaBlobLease.EXPORT, scope).exclude(pk=row.key).aggregate(
            size=Sum("reserved_bytes"),
        )["size"] or 0
        remaining = MAX_EXPORT_BYTES - _retained_export_bytes(project) - pending
        if remaining <= 0 or not _allowed_project(project):
            problem = "quota_exceeded" if remaining <= 0 else "project_unavailable"
            media_storage.queue_deletion(row.key)
            row.state, row.problem, row.key = "failed", problem, None
            row.save(update_fields=["state", "problem", "key", "modified"])
            return None

        # Never delete the previous attempt's object here. Its independent
        # lease still fences any in-flight writer after this attempt takes over.
        media_storage.queue_deletion(row.key)
        reservation = media_storage.reserve(
            MediaBlobLease.EXPORT, scope=scope, size=min(media_storage.MAX_OBJECT_BYTES, remaining),
        )
        row.state, row.attempt, row.key = "rendering", job.attempt, reservation.pk
        row.save(update_fields=["state", "attempt", "key", "modified"])
        return row, reservation


def _allowed_project(project):
    return project.file.is_active and (
        project.file.group_id is None or project.file.group.is_effectively_active()
    )


def _end(job, row, reservation, *, problem="", size=0, sha256=""):
    with transaction.atomic():
        # The same project lock guards every successful output against the
        # retained bytes quota even if several different revisions finish together.
        project = MediaProject.objects.select_for_update(of=("self",)).select_related(
            "file", "file__group",
        ).filter(pk=row.revision.project_id).first()
        if project is None:
            return False
        active = MediaRender.objects.select_for_update().filter(
            pk=row.pk, job_id=job.pk, attempt=job.attempt, state="rendering", key=row.key,
        ).first()
        if active is None or not _still_running(job):
            return False
        if not problem and not _allowed_project(project):
            problem = "project_unavailable"
        if not problem and _retained_export_bytes(project) + size > MAX_EXPORT_BYTES:
            problem = "quota_exceeded"
        if problem:
            size, sha256 = 0, ""
        else:
            media_storage.consume(reservation)
        active.state = "failed" if problem else "ready"
        active.problem = problem
        active.key = None if problem else reservation.pk
        active.size = size
        active.sha256 = sha256
        active.save(update_fields=["state", "problem", "key", "size", "sha256", "modified"])
        return not problem


def _inputs(storage, row, directory):
    refs = media_composition.source_ids(row.revision.manifest)
    sources = list(row.revision.project.sources.filter(pk__in=refs))
    if sum(source.size for source in sources) > media_composition.MAX_INPUT_BYTES:
        raise errors.ValueException("Render sources exceed the staging limit", 413, 413)
    result = {}
    for source in sources:
        path = directory / f"source-{source.pk}"
        with storage.open(source.key) as stream, path.open("wb") as target:
            size, digest = media_storage.transfer(stream, target, byte_limit=source.size)
        if (size, digest) != (source.size, source.sha256):
            raise media_projects.unavailable()
        result[source.pk] = path
    if result.keys() != refs:
        raise media_projects.unavailable()
    return result


def run_render(job):
    claim = _claim(job)
    if claim is None:
        return
    row, reservation = claim
    try:
        storage = media_storage.PrivateStorage()
        _, mime, suffix = PRESETS[row.preset]
        with media_storage.fs_temp_directory() as folder:
            directory = Path(folder)
            try:
                inputs = _inputs(storage, row, directory)
            except errors.MojoException:
                _end(job, row, reservation, problem="source_unavailable")
                return
            output = directory / f"export{suffix}"
            media_composition.render(row.revision.manifest, inputs, output)
            size = output.stat().st_size
            if size > media_storage.MAX_OBJECT_BYTES:
                _end(job, row, reservation, problem="output_too_large")
                return
            if size > reservation.reserved_bytes:
                _end(job, row, reservation, problem="quota_exceeded")
                return
            if not size:
                raise ValueError("Empty media render")
            with output.open("rb") as stream:
                digest = hashlib.sha256()
                while chunk := stream.read(media_storage.CHUNK_BYTES):
                    digest.update(chunk)
                sha256 = digest.hexdigest()
            media_storage.put_reserved(storage, reservation, output, mime)
        _end(job, row, reservation, size=size, sha256=sha256)
    except Exception:
        # A write with an uncertain outcome keeps its independent lease.
        # The jobs lifecycle controls retry; conversion details are private.
        raise RuntimeError("Media Project render failed") from None


def sweep_incomplete_outputs():
    """Remove reserved objects of abandoned jobs without touching live jobs."""
    running = Job.objects.filter(pk=OuterRef("job_id"), status__in=("pending", "running"))
    cutoff = timezone.now() - timedelta(hours=2)
    stale = MediaRender.objects.filter(
        ~Exists(running), state="rendering", key__isnull=False, modified__lt=cutoff,
    )
    candidates = list(stale.order_by("modified").values_list("pk", flat=True)[:100])
    if not candidates:
        return
    for pk in candidates:
        with transaction.atomic():
            row = stale.select_for_update().filter(pk=pk).first()
            if row is None:
                continue
            media_storage.queue_deletion(row.key)
            row.key = None
            row.save(update_fields=["key", "modified"])
