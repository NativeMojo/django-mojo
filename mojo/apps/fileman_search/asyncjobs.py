"""
Async job handlers for fileman search (maestro #12683).

Handlers are plain functions taking a Job model instance (mojo.apps.jobs
convention — addressed by dotted path, no registration). All run on the
`reading` channel.
"""
from mojo.helpers import logit

logger = logit.get_logger("fileman_search", "fileman_search.log")


def refresh_file(job):
    """Judge one file and make its fingerprint. Payload: {"file_id": N}."""
    from mojo.apps.fileman_search.services import fingerprints

    file_id = (job.payload or {}).get("file_id")
    if not file_id:
        logger.error(f"refresh_file job {job.pk} missing file_id")
        return None
    return fingerprints.refresh(file_id)


def mark_tag(job):
    """Mark fingerprints a tag change touched stale.
    Payload: {"tag_id", "group_id", "action"}."""
    from mojo.apps.fileman_search.services import fingerprints

    payload = job.payload or {}
    return fingerprints.mark_tag(
        payload.get("tag_id"), payload.get("group_id"), payload.get("action"))


def sweep(job):
    """The periodic sweep. No payload."""
    from mojo.apps.fileman_search.services import fingerprints

    result = fingerprints.sweep()
    logger.info(f"fileman search sweep job {job.pk} {result}")
    return result
