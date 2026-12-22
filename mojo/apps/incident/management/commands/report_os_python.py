"""Report the OS Python repair outcome (#14764) through the incident channel (#14766).

Reads the root-owned outcome record that ``mojo.deploy.os_python`` writes and
files one incident Event for it:

* ``ok``, ``not_applicable``, ``undone`` and ``repaired`` are recorded only
  (``record_event``: no rules engine, so no incident, ticket or Maestro item).
  A level-1 event published through the rules engine would match the global
  catch-all RuleSet and open a permanent incident on every deploy.
* ``failed``, ``refused``, ``unknown`` and anything unrecognised are level 5 or
  higher and published with ``scope=CATEGORY``. With the opt-in
  ``RuleSet.ensure_os_python_rules()`` that becomes a ticket pushed to Maestro
  (``maestro=1``); without it, or without ``MAESTRO_API_KEY``, it stays local.

Each distinct outcome is reported once: its fingerprint (outcome, action,
items, problems and this server's hostname, never the timestamp) is kept in the
event's metadata, and an existing event with the same fingerprint means the
outcome was already reported. A Postgres session-level advisory lock keyed on
the fingerprint (namespace ``advisory_locks.OS_PYTHON_REPORT``) is held from the
check until the event is published, so two overlapping reports of one outcome
file one event. The check and the insert commit first; the rules engine runs
after that commit, still under the lock.

A problem event is saved with ``os_python_published: false`` in its metadata
and set to true after ``publish()`` returns. If publishing failed (the next
report finds the event with the flag false and no incident), that same event
is published again: no new row. An event that already has an incident is never
published again; its ticket and Maestro push belong to the rules engine and
maestro_sync. The record itself is never written here.

The record keeps the records it replaced in ``history`` (#14764, newest
first). They are reported oldest first, then the current record, each once, so
a first-boot failure survives the activation repair that replaced it. Any
entry, current or historical, with ``history_dropped`` adds one level-6
``unknown`` event saying earlier outcomes were lost, keyed on that entry's
``at`` so it is reported once.

Run by post_deploy.sh after ``manage.py check``; a failure there only warns.
"""
import contextlib
import hashlib
import json
import socket

from django.core.management.base import BaseCommand
from django.db import connections, router, transaction

from mojo.helpers import advisory_locks

# Event category and RuleSet category (matched through the event's scope).
# Deliberately outside system:health: so it can never satisfy the incident
# cronjob's health-defaults bootstrap guard.
CATEGORY = "deploy:os_python"
RULESET_NAME = "Deploy - OS Python Repair"
DEFAULT_RECORD = "/var/lib/mojo/os_python.json"
RECORD_LIMIT = 256 * 1024
# Most entries of a record list shown or kept on the event (kept_aside).
LIST_LIMIT = 20

LEVELS = {
    "ok": 1,
    "not_applicable": 1,
    "undone": 1,
    "repaired": 2,
    "refused": 6,
    "unknown": 6,
    "failed": 7,
}
QUIET_BELOW = 5


def level_for(outcome):
    """Level for an outcome; anything the repair never records is unknown (6)."""
    return LEVELS[_outcome(outcome)]


def _outcome(value):
    """The recorded outcome when it is one the repair writes, else unknown.
    A non-string (a list, an object, a number) is unknown, never an error."""
    return value if isinstance(value, str) and value in LEVELS else "unknown"


def _read(path):
    """(record or None, problem or None). None, None when there is no record."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(RECORD_LIMIT + 1)
    except FileNotFoundError:
        return None, None
    except OSError as err:
        return None, f"outcome record unreadable: {err.strerror or err}"
    if len(raw) > RECORD_LIMIT:
        return None, "outcome record is too large"
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "outcome record is not valid JSON"
    if not isinstance(value, dict):
        return None, "outcome record is not an object"
    return value, None


def fingerprint(record, server):
    basis = {key: record.get(key) for key in ("schema", "action", "outcome", "items", "problems", "context", "kept_aside")}
    basis["server"] = server
    return hashlib.sha256(json.dumps(basis, sort_keys=True, default=str).encode()).hexdigest()


def _title(outcome, record):
    action = record.get("action") or "repair"
    return f"OS Python {action}: {outcome}"


def _details(outcome, record):
    lines = [f"OS Python {record.get('action') or 'repair'} outcome: {outcome}"]
    os_name = (record.get("context") or {}).get("os") if isinstance(record.get("context"), dict) else None
    if os_name:
        lines.append(f"OS: {os_name}")
    items = record.get("items") if isinstance(record.get("items"), dict) else {}
    for tool, item in sorted(items.items()):
        item = item if isinstance(item, dict) else {}
        detail = f" - {item['detail']}" if item.get("detail") else ""
        lines.append(f"- {tool}: {item.get('status')}{detail}")
    for problem in record.get("problems") or []:
        lines.append(f"problem: {problem}")
    aside = _kept_aside(record)
    for path in aside[:LIST_LIMIT]:
        lines.append(f"kept aside by undo (restore or remove it): {path}")
    if len(aside) > LIST_LIMIT:
        lines.append(f"kept aside: {len(aside) - LIST_LIMIT} more")
    if level_for(outcome) >= QUIET_BELOW:
        lines.append("Check the node with: sudo python3 -m mojo.deploy.os_python check")
    return "\n".join(lines)


def _kept_aside(record):
    """Names an undo left aside (#14764), as strings; [] when absent."""
    value = record.get("kept_aside")
    return [str(v) for v in value] if isinstance(value, list) else []


def _lost(entry):
    """The level-6 event for an entry that dropped the records before it.
    Keyed (through its problem text) on that entry's ``at``, so each loss is
    reported once however many later records carry the entry in history."""
    return {"schema": 1, "action": entry.get("action"), "outcome": "unknown",
            "problems": ["earlier OS Python outcome records were lost: the record written "
                         f"at {entry.get('at')} replaced one that could not be read"]}


def _entries(record):
    """The records to report, oldest first: the history (#14764 keeps it newest
    first, capped), then the current record. Each entry marked
    ``history_dropped`` is preceded by its lost-history event. A history entry
    that is not an object is skipped."""
    history = record.get("history") if isinstance(record.get("history"), list) else []
    entries = []
    for entry in [e for e in reversed(history) if isinstance(e, dict)] + [record]:
        if entry.get("history_dropped") is True:
            entries.append(_lost(entry))
        entries.append(entry)
    return entries


def _lock_id(digest):
    """A signed 32-bit key from the fingerprint, for the two-key advisory lock."""
    return int.from_bytes(bytes.fromhex(digest[:8]), "big", signed=True)


def report(path=DEFAULT_RECORD):
    """Report the record at ``path`` (and the history it keeps), each distinct
    outcome once. Returns a small result dict for the current record, plus
    ``reported_history``: how many earlier records were reported now."""
    record, problem = _read(path)
    if record is None and problem is None:
        return {"reported": False, "reason": "no record"}
    if record is None:
        record = {"schema": 1, "action": "report", "outcome": "unknown", "problems": [problem]}

    server = socket.gethostname()
    entries = _entries(record)
    earlier = sum(_report_one(entry, server) for entry in entries[:-1])
    outcome = _outcome(record.get("outcome"))
    level = level_for(outcome)
    if not _report_one(record, server):
        return {"reported": earlier > 0, "reason": "already reported", "outcome": outcome,
                "level": level, "reported_history": earlier}
    return {"reported": True, "outcome": outcome, "level": level, "reported_history": earlier}


@contextlib.contextmanager
def _session_lock(alias, digest):
    """Hold the fingerprint's advisory lock on this connection until the block
    ends, across the insert's commit and the publish (Postgres only)."""
    connection = connections[alias]
    if connection.vendor != "postgresql":
        yield
        return
    key = [advisory_locks.OS_PYTHON_REPORT, _lock_id(digest)]
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s, %s)", key)
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s, %s)", key)


def _report_one(record, server):
    """File one event for ``record`` unless its fingerprint is already
    recorded, or publish again an earlier event whose publish failed. True
    when an event was filed or published now."""
    from mojo.apps.incident import reporter
    from mojo.apps.incident.models import Event

    outcome = _outcome(record.get("outcome"))
    level = level_for(outcome)
    digest = fingerprint(record, server)
    alias = router.db_for_write(Event)
    with _session_lock(alias, digest):
        with transaction.atomic(using=alias):
            existing = (Event.objects.using(alias)
                        .filter(category=CATEGORY, metadata__os_python_hash=digest)
                        .order_by("id").first())
            if existing is None:
                event = _insert(reporter, outcome, level, digest, record)
            elif ((existing.metadata or {}).get("os_python_published") is False
                    and existing.incident_id is None):
                event = existing  # its publish failed before any incident: retry it
            else:
                return False
        if level >= QUIET_BELOW:
            # Published after the commit: the rules engine (ticket, Maestro
            # push) never runs for an event that could still roll back.
            event.publish()
            _mark_published(alias, event.pk)
    return True


def _mark_published(alias, pk):
    """Set ``os_python_published`` once publish() has returned."""
    from mojo.apps.incident.models import Event
    with transaction.atomic(using=alias):
        event = Event.objects.using(alias).select_for_update().get(pk=pk)
        metadata = dict(event.metadata or {})
        metadata["os_python_published"] = True
        Event.objects.using(alias).filter(pk=pk).update(metadata=metadata)


def _insert(reporter, outcome, level, digest, record):
    """Save the event (no rules engine yet) with the fingerprint in its metadata."""
    metadata = {
        "os_python_hash": digest,
        "outcome": outcome,
        "recorded_outcome": record.get("outcome"),
        "action": record.get("action"),
        "items": record.get("items") or {},
        "problems": record.get("problems") or [],
        "record_at": record.get("at"),
    }
    if _kept_aside(record):
        metadata["kept_aside"] = _kept_aside(record)[:LIST_LIMIT]
    if level >= QUIET_BELOW:
        metadata["os_python_published"] = False
    common = dict(title=_title(outcome, record), category=CATEGORY, level=level, group=None, **metadata)
    if level < QUIET_BELOW:
        return reporter.record_event(_details(outcome, record), **common)
    # Saved here and published by the caller after the commit; the scope is
    # what the opt-in RuleSet matches.
    return reporter.record_event(_details(outcome, record), scope=CATEGORY, **common)


class Command(BaseCommand):
    help = "Report the OS Python repair outcome record to the incident system (once per outcome)"

    def add_arguments(self, parser):
        parser.add_argument("--record", default=DEFAULT_RECORD,
                            help=f"outcome record to read (default {DEFAULT_RECORD})")

    def handle(self, *args, **options):
        result = report(options["record"])
        if result.get("reported_history"):
            self.stdout.write(f"OS Python earlier outcomes reported: {result['reported_history']}")
        if result["reported"] and "reason" not in result:
            self.stdout.write(f"OS Python outcome reported: {result['outcome']} (level {result['level']})")
        else:
            self.stdout.write(f"OS Python outcome not reported: {result['reason']}")
