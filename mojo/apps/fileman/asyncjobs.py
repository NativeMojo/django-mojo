from datetime import timezone as dt_timezone
from mojo.helpers import logit
from mojo.apps.fileman.utils import parse_expires_at

logger = logit.get_logger("fileman", "fileman.log")


def process_file_renditions(job):
    """Create all default renditions for a completed File.

    Payload:
        file_id: int — the File primary key

    Idempotent: the renderer short-circuits roles that already exist.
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

    created = renderer.create_all_renditions(f)
    logger.info("process_file_renditions: file %s created %d renditions", file_id, len(created))
    return f"completed:created={len(created)}"


def regenerate_renditions(job):
    """Regenerate specific or all renditions for a File.

    Payload:
        file_id: int — the File primary key
        roles: list[str] | None — specific roles to regenerate (None = all defaults)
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

    # The old rows, taken before they are deleted: once a role has its new
    # copy, an old one stored elsewhere is removed (this is how a file whose
    # copy was shared before maestro #12694 is repaired). Their ids decide
    # whether a shared old copy holds this file's content.
    replaced = FileRendition.objects.filter(original_file=f).exclude(storage_path="")
    if roles:
        replaced = replaced.filter(role__in=roles)
    replaced = list(replaced.values_list("role", "storage_path", "id"))

    created = []
    try:
        if roles:
            # Delete only the requested roles, then recreate each.
            FileRendition.objects.filter(original_file=f, role__in=roles).delete()
            for role in roles:
                try:
                    r = rndr.create_rendition(role)
                    if r:
                        created.append(r)
                except Exception as e:
                    logger.exception("regenerate_renditions: role=%s failed: %s", role, str(e))
            rndr.raise_for_failures()
        else:
            # Wipe all existing renditions and recreate defaults.
            rndr.cleanup_renditions()
            created = rndr.create_all_renditions()
    finally:
        _remove_replaced_copies(f, replaced)

    logger.info("regenerate_renditions: file %s recreated %d renditions", file_id, len(created))
    return f"completed:created={len(created)}"


def _remove_replaced_copies(f, replaced):
    """Delete the stored copies a regenerate replaced.

    `replaced` is the (role, storage_path, id) of the rows before the
    regenerate. No row of this file may still point at a copy that is
    deleted, and an older shared copy another file wrote last stays
    (rendition_copies_to_keep). A copy in the file's own rendition folder is
    deleted only when its role now has a completed rendition. A copy
    outside it (the layout before maestro #12694) is deleted even when the
    role made nothing: the job already dropped this file's row, so the file
    has nothing left to lose, and the copy holds this file's content for the
    others still showing it. Failures are logged and never fail the job.
    """
    from mojo.apps.fileman.models import FileRendition
    from mojo.apps.fileman.models.file import in_rendition_folder, rendition_copies_to_keep

    try:
        replaced_roles = set()  # roles that now have a completed copy
        in_use = set()  # every path any row of this file still points at
        for role, path, status in (FileRendition.objects
                                   .filter(original_file=f).exclude(storage_path="")
                                   .values_list("role", "storage_path", "upload_status")):
            in_use.add(path)
            if status == FileRendition.COMPLETED:
                replaced_roles.add(role)
        stale = {}
        for role, path, row_id in replaced:
            if path in in_use:
                continue
            if role in replaced_roles or not in_rendition_folder(f, path):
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
