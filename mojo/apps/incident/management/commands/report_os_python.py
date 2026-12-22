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
outcome was already reported. The record itself is never written here.

Run by post_deploy.sh after ``manage.py check``; a failure there only warns.
"""
import hashlib
import json
import socket

from django.core.management.base import BaseCommand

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
    return LEVELS.get(outcome, LEVELS["unknown"])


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


def report(path=DEFAULT_RECORD):
    """Report the record at ``path`` once. Returns a small result dict."""
    from mojo.apps.incident import reporter
    from mojo.apps.incident.models import Event

    record, problem = _read(path)
    if record is None and problem is None:
        return {"reported": False, "reason": "no record"}
    if record is None:
        record = {"schema": 1, "action": "report", "outcome": "unknown", "problems": [problem]}

    outcome = record.get("outcome")
    if outcome not in LEVELS:
        outcome = "unknown"
    level = level_for(outcome)
    server = socket.gethostname()
    digest = fingerprint(record, server)
    if Event.objects.filter(category=CATEGORY, metadata__os_python_hash=digest).exists():
        return {"reported": False, "reason": "already reported", "outcome": outcome, "level": level}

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
    common = dict(title=_title(outcome, record), category=CATEGORY, level=level, group=None, **metadata)
    if level < QUIET_BELOW:
        reporter.record_event(_details(outcome, record), **common)
    else:
        reporter.report_event(_details(outcome, record), scope=CATEGORY, **common)
    return {"reported": True, "outcome": outcome, "level": level}


class Command(BaseCommand):
    help = "Report the OS Python repair outcome record to the incident system (once per outcome)"

    def add_arguments(self, parser):
        parser.add_argument("--record", default=DEFAULT_RECORD,
                            help=f"outcome record to read (default {DEFAULT_RECORD})")

    def handle(self, *args, **options):
        result = report(options["record"])
        if result["reported"]:
            self.stdout.write(f"OS Python outcome reported: {result['outcome']} (level {result['level']})")
        else:
            self.stdout.write(f"OS Python outcome not reported: {result['reason']}")
