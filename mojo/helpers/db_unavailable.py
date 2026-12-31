"""One answer for a database that has no free connection: 503 + Retry-After.

A full connection pool is a "try again", not a fault, but it used to reach the
client as a bare 500 (maestro #8776). The auth middleware and the REST
dispatcher ask ``is_database_unavailable(err)`` and answer with ``response``.
Every other database error (a query or lock timeout, a serialization failure,
a constraint) must stay the error it is.
"""
import threading
import time

from mojo.helpers import error_pages, logit
from mojo.helpers.settings import settings

logger = logit.get_logger("error", "error.log")

RETRY_AFTER_DEFAULT = 3
RETRY_AFTER_MAX = 60
LOG_EVERY_SECONDS = 60

# too_many_connections, cannot_connect_now
_BUSY_SQLSTATES = ("53300", "57P03")
_MAX_CHAIN = 5

_gate = {"next": 0.0, "suppressed": 0}
_gate_lock = threading.Lock()


def _busy_error(exc):
    """The error in ``exc``'s chain that says the database is busy, or None."""
    try:
        import psycopg
    except ImportError:
        return None
    try:
        from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests
        pool_errors = (PoolTimeout, TooManyRequests, PoolClosed)
    except ImportError:
        pool_errors = ()
    level = [exc]
    for _ in range(_MAX_CHAIN):
        for err in level:
            if isinstance(err, pool_errors):
                return err
            if isinstance(err, psycopg.Error) and err.sqlstate in _BUSY_SQLSTATES:
                return err
        level = {id(link): link for err in level
                 for link in (err.__cause__, err.__context__) if link is not None}.values()
    return None


def is_database_unavailable(exc):
    """True only when ``exc`` comes from having no free database connection."""
    return _busy_error(exc) is not None


def retry_after():
    """Seconds a client is asked to wait (``MOJO_DB_BUSY_RETRY_AFTER``).

    Static on purpose: a setting stored in the database cannot be read while
    the pool is full.
    """
    try:
        seconds = int(settings.get_static("MOJO_DB_BUSY_RETRY_AFTER", RETRY_AFTER_DEFAULT))
    except (TypeError, ValueError, OverflowError):
        seconds = RETRY_AFTER_DEFAULT
    return min(max(seconds, 1), RETRY_AFTER_MAX)


def note(exc):
    """Count a busy answer, and log at most one line a minute per process.

    No incident: that is one more database write per request while the
    database is full.
    """
    try:
        if settings.get("API_METRICS", False):
            from mojo.apps import metrics
            metrics.record(
                "api_db_unavailable", category="mojo_api",
                min_granularity=settings.get("API_METRICS_GRANULARITY", "days"))
    except Exception:
        pass
    now = time.monotonic()
    with _gate_lock:
        if now < _gate["next"]:
            _gate["suppressed"] += 1
            return
        suppressed = _gate["suppressed"]
        _gate.update(next=now + LOG_EVERY_SECONDS, suppressed=0)
    logger.error(
        f"database unavailable: {type(_busy_error(exc) or exc).__name__}, "
        f"answered 503; {suppressed} more since the last line")


def response(request):
    """The 503, shaped like the 429. Never folded to 200, same as the 429."""
    wait = retry_after()
    resp = error_pages.error_response(
        request,
        {"error": "Service is busy, retry shortly", "code": 503, "status": False,
         "retry_after": wait},
        503)
    resp["Retry-After"] = str(wait)
    return resp
