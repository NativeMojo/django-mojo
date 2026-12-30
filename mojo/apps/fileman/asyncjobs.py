from datetime import timezone as dt_timezone
from mojo.helpers import logit
from mojo.apps.fileman.utils import parse_expires_at

logger = logit.get_logger("fileman", "fileman.log")


def process_file_renditions(job):
    """Create all default renditions for a completed File.

    Payload:
        file_id: int — the File primary key

    Idempotent: the renderer short-circuits roles that already exist.
    Raises RenditionBatchError when a required role was not made.
    """
    from mojo.apps.fileman.models import File
    from mojo.apps.fileman import renderer

    file_id = job.payload.get("file_id") if isinstance(job.payload, dict) else None
    if not file_id:
        logger.warning("process_file_renditions: missing file_id in payload")
        return "completed:skipped=no-file-id"

    try:
        f = File.objects.get(pk=file_id)
    except File.DoesNotExist:
        logger.info("process_file_renditions: file %s no longer exists", file_id)
        return "completed:skipped=file-missing"

    if not f.is_completed:
        logger.info("process_file_renditions: file %s not completed (status=%s)",
                    file_id, f.upload_status)
        return "completed:skipped=not-completed"

    rndr = renderer.get_renderer_for_file(f)
    if rndr is None:
        logger.warning("process_file_renditions: no renderer for file %s (category=%s)",
                       file_id, f.category)
        return "completed:skipped=no-renderer"

    rndr.create_all_renditions()
    result = _rendition_result(rndr)
    logger.info("process_file_renditions: file %s %s", file_id, result)
    return result


def _rendition_result(rndr):
    """The result string of a rendition job that did not fail."""
    skipped = "+".join(sorted(set(rndr.skipped.values())))
    if skipped and not rndr.created and not rndr.existing:
        return f"completed:skipped={skipped}"
    result = f"completed:created={len(rndr.created)},existing={len(rndr.existing)}"
    if skipped:
        result += f",skipped={skipped}"
    if rndr.fallbacks:
        result += ",fallback=" + "+".join(sorted(rndr.fallbacks))
    return result


def regenerate_renditions(job):
    """Regenerate specific or all renditions for a File.

    Payload:
        file_id: int — the File primary key
        roles: list[str] | None — specific roles to regenerate (None = all defaults)

    Raises RenditionBatchError when a requested role was not made. A role the
    renderer does not declare is a skip.
    """
    from mojo.apps.fileman.models import File, FileRendition
    from mojo.apps.fileman import renderer

    payload = job.payload if isinstance(job.payload, dict) else {}
    file_id = payload.get("file_id")
    roles = payload.get("roles")

    if not file_id:
        logger.warning("regenerate_renditions: missing file_id in payload")
        return "completed:skipped=no-file-id"

    try:
        f = File.objects.get(pk=file_id)
    except File.DoesNotExist:
        logger.info("regenerate_renditions: file %s no longer exists", file_id)
        return "completed:skipped=file-missing"

    rndr = renderer.get_renderer_for_file(f)
    if rndr is None:
        logger.warning("regenerate_renditions: no renderer for file %s (category=%s)",
                       file_id, f.category)
        return "completed:skipped=no-renderer"

    # The old rows, taken before they are deleted. Afterwards every old copy
    # no row of this file points at any more is removed, unless it is an
    # old shared copy another file wrote last; their ids decide that (this is
    # how a file whose copy was shared before maestro #12694 is repaired).
    replaced = FileRendition.objects.filter(original_file=f).exclude(storage_path="")
    if roles:
        replaced = replaced.filter(role__in=roles)
    replaced = list(replaced.values_list("role", "storage_path", "id"))

    try:
        if roles:
            # Delete only the requested roles, then recreate each.
            FileRendition.objects.filter(original_file=f, role__in=roles).delete()
            for role in roles:
                rndr.render_role(role)
            rndr.raise_for_failures()
        else:
            # Wipe all existing renditions and recreate defaults.
            rndr.cleanup_renditions()
            rndr.create_all_renditions()
    finally:
        _remove_replaced_copies(f, replaced)

    result = _rendition_result(rndr)
    logger.info("regenerate_renditions: file %s %s", file_id, result)
    return result


def _remove_replaced_copies(f, replaced):
    """Delete the stored copies a regenerate replaced.

    `replaced` is the (role, storage_path, id) of the rows before the
    regenerate. A copy that no row of this file points at any more is stale,
    whether or not its role made a new copy: the job already dropped the
    row, nothing in fileman serves a rendition without its row, and a later
    delete walks rows, so nothing else would ever remove it. (A public URL a
    client saved for the old copy stops working until a retry writes the
    path again.) A path a row of this file still points at (the same path
    rewritten) is kept, and an older shared copy another file wrote last
    stays (rendition_copies_to_keep). Failures are logged and never fail the
    job.
    """
    from mojo.apps.fileman.models import FileRendition
    from mojo.apps.fileman.models.file import rendition_copies_to_keep

    try:
        # Every path a row of this file still points at.
        in_use = set(FileRendition.objects.filter(original_file=f).exclude(storage_path="")
                     .values_list("storage_path", flat=True))
        stale = {}
        for role, path, row_id in replaced:
            if path not in in_use:
                stale[path] = max(row_id, stale.get(path, 0))
        stale = set(stale) - rendition_copies_to_keep(f, stale)
        backend = f.file_manager.backend
    except Exception as e:
        logger.warning("regenerate_renditions: file %s old copies not checked: %s", f.pk, str(e))
        return

    removed = []
    for path in sorted(stale):
        try:
            backend.delete(path)
            removed.append(path)
        except Exception as e:
            logger.warning("regenerate_renditions: file %s old copy %s not removed: %s",
                           f.pk, path, str(e))
    if removed:
        try:
            backend.invalidate(removed)
        except Exception as e:
            logger.warning("regenerate_renditions: file %s invalidate failed: %s", f.pk, str(e))


def cleanup_expired_files(job):
    """Delete files whose metadata.expires_at has passed.

    Works for any file with an expires_at in metadata — not just assistant exports.
    Deletes both the storage backend file and the database record.
    """
    from django.utils import timezone
    from mojo.apps.fileman.models import File

    now = timezone.now()

    # Find files that have an expires_at key in metadata.
    # We filter for the key in the DB, then parse and compare in Python
    # to handle format variations (Z vs +00:00, etc.) safely.
    candidates = File.objects.filter(
        metadata__has_key="expires_at",
        is_active=True,
    )

    deleted = 0
    failed = 0
    for f in candidates.iterator():
        # One file that cannot be handled must not end the run for the rest.
        try:
            raw = f.metadata.get("expires_at", "") if isinstance(f.metadata, dict) else ""
            expires_at = parse_expires_at(raw)
            if expires_at is None:
                continue
            # A value with no timezone (or a date alone) is read as UTC
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=dt_timezone.utc)
            if expires_at < now:
                f.on_rest_pre_delete()
                f.delete()
                deleted += 1
        except Exception as e:
            failed += 1
            logger.warning("cleanup_expired_files: failed on file %s: %s", f.pk, str(e))

    if deleted > 0:
        logger.info("cleanup_expired_files: deleted %d expired files", deleted)
    if failed > 0:
        logger.warning("cleanup_expired_files: %d files failed and were kept", failed)
        return f"completed:deleted={deleted},failed={failed}"
    return f"completed:deleted={deleted}"


def invalidate_cdn_paths(job):
    """Invalidate CDN copies of keys that changed in place (maestro #8250).

    Payload:
        bucket: the S3 bucket a CdnDistribution fronts
        paths: storage keys to invalidate
    Best-effort: a distribution that no longer exists or a denied call is
    logged and the job completes.
    """
    from mojo.apps.fileman.models import CdnDistribution
    from mojo.apps.fileman.services import cdn_provision

    payload = job.payload if isinstance(job.payload, dict) else {}
    bucket = payload.get("bucket")
    paths = [p for p in (payload.get("paths") or []) if p]
    distribution = CdnDistribution.objects.filter(bucket_name=bucket, is_enabled=True).first()
    if distribution is None or not paths:
        return "completed:skipped=no-distribution-or-paths"
    result = cdn_provision.invalidate_paths(distribution, paths)
    if result is None:
        logger.warning("invalidate_cdn_paths: invalidation for %s was not accepted", bucket)
        return "completed:failed"
    return f"completed:paths={len(paths)}"


def retire_cdn_signing_keys(job):
    """Remove signing keys whose retire window passed from the key group."""
    from mojo.apps.fileman.services import cdn_provision

    retired = cdn_provision.retire_due_keys()
    return f"completed:retired={len(retired)}"


def read_file(job, *, read_fn=None):
    """Read one file for its summary and suggested tags (maestro #12682).

    Payload:
        file_id: int — the File primary key
        tries: int — how many times this queueing was published again

    Only `reading.Retry` (a provider error) uses the engine's retries. Any
    other exception ends the file `failed: error`, so no file is left waiting
    because of an error. `read_fn` is a test seam for `reading.read`.
    """
    from mojo.apps.fileman.models import File
    from mojo.apps.fileman.services import describe, reading

    payload = job.payload if isinstance(job.payload, dict) else {}
    f = (File.objects.select_related("group", "file_manager")
         .filter(pk=payload.get("file_id")).first())
    if f is None:
        return "completed:skipped=file-missing"
    try:
        tries = int(payload.get("tries") or 0)
    except (TypeError, ValueError):
        tries = 2
    try:
        ending = (read_fn or reading.read)(
            f, tries=tries, last_attempt=job.attempt >= job.max_retries)
    except reading.Retry:
        raise
    except Exception as exc:
        logger.error("read_file: file %s failed: %s", f.pk, type(exc).__name__)
        try:
            describe.mark_failed(f, "error")
        except Exception as inner:
            logger.error("read_file: file %s state not written: %s",
                         f.pk, type(inner).__name__)
        return "completed:error"
    return f"completed:{ending}"


def sweep_reading(job):
    """Re-publish files left waiting for the reading job."""
    from mojo.apps.fileman.services import reading

    return f"completed:published={reading.sweep()}"


def render_media_project(job):
    """Export an immutable Media Project revision on the rendition worker."""
    from mojo.apps.fileman.services.media_renders import run_render

    return run_render(job)


def sweep_media_renders(job):
    """Remove reserved outputs from terminated render jobs."""
    from mojo.apps.fileman.services.media_renders import sweep_incomplete_outputs
    from mojo.apps.fileman.services.media_storage import expire_leases, purge_deleted_objects

    sweep_incomplete_outputs()
    expire_leases()
    return purge_deleted_objects()


def import_source(job):
    """Import an authorized remote file without logging its temporary URL."""
    from mojo.apps.fileman.services.url_import import run
    return "completed:" + run(job.payload)
