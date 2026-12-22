"""#14766: report the OS Python repair outcome (#14764) through the incident channel.

`ok`, `not_applicable`, `undone` and `repaired` are recorded as events only:
no rules engine, so no incident, ticket or Maestro item. `failed`, `refused`,
`unknown` (and anything unrecognised) are level 5 or higher and published, so
the opt-in `ensure_os_python_rules()` RuleSet turns them into a ticket pushed to
Maestro. Each distinct outcome is reported once. maestro_sync is faked: no
network.
"""
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from testit import helpers as th

ROOT = Path(__file__).resolve().parents[2]
POST_DEPLOY = ROOT / "mojo/deploy/project_scripts/post_deploy.sh"
HANDLERS = "incident_handlers"


def _record(outcome, **extra):
    value = {"schema": 1, "action": "repair", "outcome": outcome,
             "exit": {"ok": 0, "repaired": 0, "not_applicable": 0, "undone": 0,
                      "refused": 3, "unknown": 3, "failed": 1}.get(outcome, 3),
             "context": {"os": "amzn 2023"},
             "items": {"cloud-init": {"status": "applied"}},
             "problems": [], "at": "2026-12-21T00:00:00+00:00"}
    value.update(extra)
    return value


def _write(opts, value):
    path = os.path.join(opts.tmp, "os_python.json")
    with open(path, "w") as fh:
        fh.write(value if isinstance(value, str) else json.dumps(value))
    return path


def _report(opts, value):
    from mojo.apps.incident.management.commands import report_os_python
    return report_os_python.report(_write(opts, value))


def _events():
    from mojo.apps.incident.management.commands.report_os_python import CATEGORY
    from mojo.apps.incident.models import Event
    return list(Event.objects.filter(category=CATEGORY).order_by("id"))


def _incidents():
    from mojo.apps.incident.management.commands.report_os_python import CATEGORY
    from mojo.apps.incident.models import Incident
    return list(Incident.objects.filter(category=CATEGORY))


def _clean():
    from mojo.apps.incident.management.commands.report_os_python import CATEGORY
    from mojo.apps.incident.models import Event, Incident, RuleSet
    Incident.objects.filter(category=CATEGORY).delete()
    Event.objects.filter(category=CATEGORY).delete()
    RuleSet.objects.filter(category=CATEGORY).delete()
    th.clear_jobs(channel=HANDLERS)


@th.django_unit_setup()
def setup_os_python_report(opts):
    _clean()
    opts.tmp = tempfile.mkdtemp(prefix="os-python-report-")


@th.django_unit_test("#14766: every outcome maps to its level; only problems reach level 5")
def test_level_mapping(opts):
    from mojo.apps.incident.management.commands import report_os_python as rep
    expected = {"ok": 1, "not_applicable": 1, "undone": 1, "repaired": 2,
                "failed": 7, "refused": 6, "unknown": 6}
    for outcome, level in expected.items():
        assert rep.level_for(outcome) == level, f"{outcome}: level {rep.level_for(outcome)}, want {level}"
    assert rep.level_for("mismatch") >= 5, "an outcome a repair never records is an unknown problem"
    assert rep.level_for(None) >= 5, "a record without an outcome is an unknown problem"


@th.django_unit_test("#14766: ok, not_applicable, undone and repaired are recorded, never ticketed")
def test_quiet_outcomes_record_only(opts):
    from mojo.apps.incident.models import RuleSet
    _clean()
    RuleSet.ensure_os_python_rules()
    with mock.patch("mojo.apps.incident.services.maestro_sync.enqueue_push") as push:
        for outcome in ("ok", "not_applicable", "undone", "repaired"):
            result = _report(opts, _record(outcome, problems=[outcome]))
            assert result["reported"], f"{outcome}: must be recorded, got {result}"
        th.run_pending_jobs(channel=HANDLERS)
    events = _events()
    assert [e.metadata.get("outcome") for e in events] == ["ok", "not_applicable", "undone", "repaired"], \
        f"one event per outcome, got {[(e.level, e.metadata.get('outcome')) for e in events]}"
    assert all(e.level <= 2 for e in events), f"quiet outcomes stay below 5: {[e.level for e in events]}"
    assert _incidents() == [], "a healthy or repaired node must open no incident"
    assert push.call_count == 0, f"no Maestro push for a healthy node, got {push.call_args_list}"


@th.django_unit_test("#14766: refused and unknown, with the opt-in rule, enqueue one Maestro push each")
def test_problems_reach_maestro_with_rule(opts):
    from mojo.apps.incident.models import RuleSet
    _clean()
    ruleset, created = RuleSet.ensure_os_python_rules()
    assert created, "first call creates the RuleSet"
    with mock.patch("mojo.apps.incident.services.maestro_sync.get_config",
                    return_value=("https://maestro.example", "key")), \
            mock.patch("mojo.apps.incident.services.maestro_sync.enqueue_push") as push:
        _report(opts, _record("refused", problems=["vendor ExecStart= changed"]))
        _report(opts, _record("unknown", problems=["cloud-init failed differently"]))
        th.run_pending_jobs(channel=HANDLERS)
        th.run_pending_jobs(channel=HANDLERS)
    events = _events()
    assert [e.level for e in events] == [6, 6], f"two problem events at level 6, got {[e.level for e in events]}"
    assert all(e.scope == ruleset.category for e in events), "the RuleSet is matched through scope"
    kinds = [c.args[0] for c in push.call_args_list]
    assert kinds == ["ticket", "ticket"], f"one ticket push per distinct problem, got {push.call_args_list}"


@th.django_unit_test("#14766: an outcome already reported is not reported again")
def test_reported_once(opts):
    from mojo.apps.incident.models import RuleSet
    _clean()
    RuleSet.ensure_os_python_rules()
    with mock.patch("mojo.apps.incident.services.maestro_sync.get_config",
                    return_value=("https://maestro.example", "key")), \
            mock.patch("mojo.apps.incident.services.maestro_sync.enqueue_push") as push:
        first = _report(opts, _record("failed", problems=["verification failed"]))
        # The same outcome on the next deploy, only its timestamp moved.
        again = _report(opts, _record("failed", problems=["verification failed"],
                                      at="2026-12-22T00:00:00+00:00"))
        th.run_pending_jobs(channel=HANDLERS)
        assert first["reported"] and not again["reported"], f"second is a repeat: {first} {again}"
        assert again["reason"] == "already reported", again
        # A different problem is a new outcome.
        other = _report(opts, _record("failed", problems=["dnf still on 3.9"]))
        th.run_pending_jobs(channel=HANDLERS)
        assert other["reported"], other
        # A quiet outcome repeated is also recorded once.
        _report(opts, _record("ok"))
        quiet_again = _report(opts, _record("ok", at="2026-12-23T00:00:00+00:00"))
        assert not quiet_again["reported"], quiet_again
    assert len(_events()) == 3, f"failed, the new failure and ok: {[e.metadata.get('outcome') for e in _events()]}"
    assert push.call_count == 2, f"one push per distinct failure, got {push.call_count}"


@th.django_unit_test("#14766: without MAESTRO_API_KEY the problem is still recorded locally")
def test_without_maestro_key(opts):
    from mojo.apps.incident.models import RuleSet
    _clean()
    RuleSet.ensure_os_python_rules()
    with mock.patch("mojo.apps.incident.services.maestro_sync.get_config",
                    side_effect=Exception("MAESTRO_API_KEY is not configured")), \
            mock.patch("mojo.apps.incident.services.maestro_sync.enqueue_push") as push:
        result = _report(opts, _record("refused", problems=["no python3.9"]))
        th.run_pending_jobs(channel=HANDLERS)
    assert result["reported"], result
    events = _events()
    assert len(events) == 1 and events[0].level == 6, f"the event is recorded: {events}"
    assert len(_incidents()) == 1, "the incident and ticket still exist locally"
    assert push.call_count == 0, "nothing is pushed without a key"


@th.django_unit_test("#14766: without the opt-in rule a problem stays local (no Maestro push)")
def test_without_rule_no_push(opts):
    _clean()
    with mock.patch("mojo.apps.incident.services.maestro_sync.get_config",
                    return_value=("https://maestro.example", "key")), \
            mock.patch("mojo.apps.incident.services.maestro_sync.enqueue_push") as push:
        _report(opts, _record("unknown", problems=["something new"]))
        th.run_pending_jobs(channel=HANDLERS)
    assert len(_events()) == 1, "the problem is recorded"
    assert push.call_count == 0, "the Maestro step is opt-in per deployment"


@th.django_unit_test("#14766: a missing record reports nothing; an unreadable one is an unknown problem")
def test_missing_and_corrupt_record(opts):
    from mojo.apps.incident.management.commands import report_os_python as rep
    _clean()
    result = rep.report(os.path.join(opts.tmp, "absent.json"))
    assert not result["reported"] and result["reason"] == "no record", result
    assert _events() == [], "no record, no event"
    result = _report(opts, "{not json")
    assert result["reported"], result
    events = _events()
    assert len(events) == 1 and events[0].level >= 5, "a corrupt record is an unknown problem"
    assert events[0].metadata.get("outcome") == "unknown", events[0].metadata


@th.django_unit_test("#14766: ensure_os_python_rules is opt-in, idempotent and gated at level 5")
def test_rules(opts):
    from mojo.apps.incident.management.commands.report_os_python import CATEGORY
    from mojo.apps.incident.models import RuleSet
    _clean()
    RuleSet.ensure_default_rules()
    assert not RuleSet.objects.filter(category=CATEGORY).exists(), \
        "ensure_default_rules must not create the opt-in RuleSet"
    first, created = RuleSet.ensure_os_python_rules()
    second, again = RuleSet.ensure_os_python_rules()
    assert created and not again and first.pk == second.pk, "idempotent"
    assert not CATEGORY.startswith("system:health:"), "outside the health-defaults namespace"
    assert "ticket://" in first.handler and "maestro=1" in first.handler, first.handler
    rules = [(r.field_name, r.comparator, r.value) for r in first.rules.all()]
    assert rules == [("level", ">=", "5")], rules


@th.django_unit_test("#14766: post_deploy reports after manage.py check, warn-only")
def test_post_deploy_call(opts):
    text = POST_DEPLOY.read_text()
    start = text.index("activate_api() {")
    body = text[start:text.index("\n}\n", start)]
    check = body.index("python3 bin/manage.py check")
    call = body.find("bin/manage.py report_os_python")
    assert call > check, "the report runs after manage.py check, where Django is known to load"
    line = body[call:body.index("\n", call)]
    assert "|| log" in line and "WARNING" in line, f"a reporting failure only warns: {line!r}"


@th.django_unit_test("#14766 Lead 315549: files an undo left aside are shown, capped")
def test_kept_aside_shown(opts):
    from mojo.apps.incident.management.commands import report_os_python as rep
    _clean()
    aside = [f"/usr/local/bin/.os-python-undo-dnf-{n}-abc" for n in range(rep.LIST_LIMIT + 5)]
    items = {"dnf": {"status": "failed", "reason": "stranded_from_earlier_undo"}}
    result = _report(opts, _record("failed", action="undo", items=items, kept_aside=aside))
    assert result["reported"], result
    event = _events()[-1]
    assert event.metadata.get("kept_aside") == aside[:rep.LIST_LIMIT], event.metadata.get("kept_aside")
    assert aside[0] in event.details, event.details
    assert aside[rep.LIST_LIMIT] not in event.details, "the list is capped"
    assert "5 more" in event.details, event.details
    # A record without the field reports as before.
    _clean()
    _report(opts, _record("failed", problems=["x"]))
    event = _events()[-1]
    assert "kept_aside" not in event.metadata and "kept aside" not in event.details, event.details


# ── Lead decisions 315564 (Brenda's review of 0a833790): the real #14764 writer, history, overlap ──

def _maestro():
    """Patch maestro_sync as configured; yields the enqueue_push mock."""
    import contextlib

    @contextlib.contextmanager
    def patched():
        with mock.patch("mojo.apps.incident.services.maestro_sync.get_config",
                        return_value=("https://maestro.example", "key")), \
                mock.patch("mojo.apps.incident.services.maestro_sync.enqueue_push") as push:
            yield push
    return patched()


def _node_record(root):
    from mojo.deploy import os_python as op
    return root + op.RECORD


def _outcomes():
    return [e.metadata.get("outcome") for e in _events()]


@th.django_unit_test("#14766 315564: a boot failure followed by an ok activation is reported once, with the ok")
def test_history_boot_failure_then_ok(opts):
    import shutil
    from test_deploy import os_python as t
    from mojo.apps.incident.management.commands import report_os_python as rep
    from mojo.apps.incident.models import RuleSet
    _clean()
    RuleSet.ensure_os_python_rules()
    root = t._node()
    try:
        boot = t._repair(root, t._broken_runner([("/usr/local/bin/dnf --version", (1, "", "error"))]),
                         reload=False)
        assert boot["outcome"] == "failed", boot
        activation = t._repair(root, t._broken_runner())
        assert activation["outcome"] == "ok", activation
        with _maestro() as push:
            first = rep.report(_node_record(root))
            again = rep.report(_node_record(root))
            th.run_pending_jobs(channel=HANDLERS)
            th.run_pending_jobs(channel=HANDLERS)
        assert first["reported"], first
        assert _outcomes() == ["failed", "ok"], f"oldest first, then the current record: {_outcomes()}"
        assert not again["reported"] and again["reason"] == "already reported", again
        assert push.call_count == 1, f"the boot failure reaches Maestro once, got {push.call_count}"
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14766 315564: a stranded undo followed by a repair still reports the kept_aside path")
def test_history_stranded_undo_then_repair(opts):
    import shutil
    from test_deploy import os_python as t
    from mojo.apps.incident.management.commands import report_os_python as rep
    from mojo.deploy import os_python as op
    _clean()
    root = t._node()
    try:
        t._repair(root, t._broken_runner())
        stranded = t._Faults(op, "/usr/local/bin/dnf", link_fails=True).undo(root, t.FakeRunner())
        aside = stranded["kept_aside"]
        assert stranded["outcome"] == "failed" and aside, stranded
        t._repair(root, t._broken_runner())
        rep.report(_node_record(root))
        undo_events = [e for e in _events() if e.metadata.get("action") == "undo"]
        assert len(undo_events) == 1, _outcomes()
        event = undo_events[0]
        assert event.metadata.get("kept_aside") == aside, event.metadata
        assert aside[0] in event.details, event.details
        assert event.level == 7, event.level
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14766 315564: a missing OS identity is reported as an unknown, level-6 event")
def test_missing_identity_reported_unknown(opts):
    import shutil
    from test_deploy import os_python as t
    from mojo.apps.incident.management.commands import report_os_python as rep
    _clean()
    root = t._node()
    try:
        os.unlink(root + "/etc/os-release")
        result = t._repair(root, t._broken_runner())
        assert result["outcome"] == "unknown", result
        reported = rep.report(_node_record(root))
        assert reported["reported"], reported
        events = _events()
        assert len(events) == 1 and events[0].level == 6, [(e.level, e.metadata) for e in events]
        assert events[0].metadata.get("outcome") == "unknown", events[0].metadata
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14766 315564: history_dropped gives one level-6 unknown event saying earlier outcomes were lost")
def test_history_dropped_reported(opts):
    from mojo.apps.incident.management.commands import report_os_python as rep
    _clean()
    path = _write(opts, _record("ok", history=[], history_dropped=True))
    rep.report(path)
    rep.report(path)
    events = _events()
    lost = [e for e in events if e.level == 6]
    assert len(lost) == 1, [(e.level, e.metadata) for e in events]
    assert lost[0].metadata.get("outcome") == "unknown", lost[0].metadata
    assert "lost" in lost[0].details, lost[0].details
    assert _outcomes().count("ok") == 1, _outcomes()


@th.django_unit_test("#14766 315564: two overlapping reports of one outcome give one event and one push")
def test_overlapping_reports_once(opts):
    import threading
    import time
    from django.db import connections
    from mojo.apps.incident import reporter
    from mojo.apps.incident.management.commands import report_os_python as rep
    from mojo.apps.incident.models import RuleSet
    _clean()
    RuleSet.ensure_os_python_rules()
    path = _write(opts, _record("failed", problems=["verification failed"]))
    results = {}

    def second():
        try:
            results["second"] = rep.report(path)
        finally:
            connections.close_all()

    state = {"thread": None}

    def pausing(real):
        def paused(*args, **kwargs):
            # The first report has looked and found nothing; a second report
            # starts now, from its own connection, before the first inserts.
            if state["thread"] is None:
                state["thread"] = threading.Thread(target=second)
                state["thread"].start()
                time.sleep(1.0)
            return real(*args, **kwargs)
        return paused

    with _maestro() as push:
        with mock.patch.object(reporter, "record_event", pausing(reporter.record_event)), \
                mock.patch.object(reporter, "report_event", pausing(reporter.report_event)):
            results["first"] = rep.report(path)
        assert state["thread"] is not None, "the first report inserted"
        state["thread"].join(30)
        assert not state["thread"].is_alive(), "the second report finished"
        th.run_pending_jobs(channel=HANDLERS)
        th.run_pending_jobs(channel=HANDLERS)
    assert len(_events()) == 1, f"one event for one outcome, got {_outcomes()} {results}"
    assert push.call_count == 1, f"one Maestro push, got {push.call_count}"
    assert [results["first"]["reported"], results["second"]["reported"]].count(True) == 1, results


@th.django_unit_test("#14766 315564: an outcome that is not a string is unknown")
def test_non_string_outcome(opts):
    from mojo.apps.incident.management.commands import report_os_python as rep
    _clean()
    for bad in ([], {"x": 1}, 7, None):
        result = rep.report(_write(opts, {"schema": 1, "action": "repair", "outcome": bad,
                                          "problems": [f"case {bad!r}"]}))
        assert result["reported"] and result["outcome"] == "unknown", (bad, result)
    assert [e.level for e in _events()] == [6, 6, 6, 6], [e.level for e in _events()]


# ── Lead decisions 315634 A and B (Brenda's 315631): a failed publish is retried; a loss in history is reported ──

class _FailOnce:
    """Raise once from the patched call, then behave normally."""

    def __init__(self, real, message="injected fault"):
        self.real, self.message, self.calls = real, message, 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError(self.message)
        return self.real(*args, **kwargs)


@th.django_unit_test("#14766 315634 A: a fault before the rules run, then a retry: one event, one incident, one push")
def test_publish_fault_before_rules_retried(opts):
    from mojo.apps.incident.management.commands import report_os_python as rep
    from mojo.apps.incident.models import Event, RuleSet
    _clean()
    RuleSet.ensure_os_python_rules()
    path = _write(opts, _record("failed", problems=["verification failed"]))
    with _maestro() as push:
        fault = _FailOnce(Event.record_event_metrics)
        with mock.patch.object(Event, "record_event_metrics", lambda self: fault(self)):
            try:
                first = rep.report(path)
            except RuntimeError as err:
                raise AssertionError(f"a publish fault is counted, not raised (315697 B): {err!r}")
        assert first.get("failed") == 1, first
        th.run_pending_jobs(channel=HANDLERS)
        assert len(_events()) == 1 and _incidents() == [], (_outcomes(), _incidents())
        assert _events()[0].metadata.get("os_python_published") is False, _events()[0].metadata
        retry = rep.report(path)
        th.run_pending_jobs(channel=HANDLERS)
        th.run_pending_jobs(channel=HANDLERS)
        again = rep.report(path)
        th.run_pending_jobs(channel=HANDLERS)
    assert retry["reported"], f"the unpublished event is published on retry: {retry}"
    assert not again["reported"] and again["reason"] == "already reported", again
    events = _events()
    assert len(events) == 1, f"the same event, no new row: {_outcomes()}"
    assert events[0].metadata.get("os_python_published") is True, events[0].metadata
    assert len(_incidents()) == 1, _incidents()
    assert push.call_count == 1, f"one Maestro push, got {push.call_count}"


@th.django_unit_test("#14766 315758: a first-try publish stores one attempt")
def test_publish_attempt_stored_first_try(opts):
    from mojo.apps.incident.management.commands import report_os_python as rep
    from mojo.apps.incident.models import RuleSet
    _clean()
    RuleSet.ensure_os_python_rules()
    path = _write(opts, _record("failed", problems=["verification failed"]))
    with _maestro():
        result = rep.report(path)
        th.run_pending_jobs(channel=HANDLERS)
    assert result["reported"], result
    events = _events()
    assert len(events) == 1 and len(_incidents()) == 1, (_outcomes(), _incidents())
    stored = events[0].metadata
    assert stored.get("os_python_published") is True, stored
    assert stored.get("os_python_publish_attempts") == 1, f"one attempt stored: {stored}"


@th.django_unit_test("#14766 315758: one failed publish then a success stores two attempts")
def test_publish_attempts_stored_after_retry(opts):
    from mojo.apps.incident.management.commands import report_os_python as rep
    from mojo.apps.incident.models import Event, RuleSet
    _clean()
    RuleSet.ensure_os_python_rules()
    path = _write(opts, _record("failed", problems=["verification failed"]))
    with _maestro():
        fault = _FailOnce(Event.record_event_metrics)
        with mock.patch.object(Event, "record_event_metrics", lambda self: fault(self)):
            first = rep.report(path)
        assert first.get("failed") == 1, first
        assert _events()[0].metadata.get("os_python_publish_attempts") == 1, _events()[0].metadata
        retry = rep.report(path)
        th.run_pending_jobs(channel=HANDLERS)
    assert retry["reported"], retry
    events = _events()
    assert len(events) == 1 and len(_incidents()) == 1, (_outcomes(), _incidents())
    stored = events[0].metadata
    assert stored.get("os_python_published") is True, stored
    assert stored.get("os_python_publish_attempts") == 2, f"two attempts stored: {stored}"


@th.django_unit_test("#14766 315634 A: a fault after the incident is attached, then a retry: no second incident or push")
def test_publish_fault_after_incident_not_republished(opts):
    from mojo.apps.incident.management.commands import report_os_python as rep
    from mojo.apps.incident.models import RuleSet
    _clean()
    RuleSet.ensure_os_python_rules()
    path = _write(opts, _record("failed", problems=["verification failed"]))
    with _maestro() as push:
        fault = _FailOnce(rep._mark_published) if hasattr(rep, "_mark_published") else None
        assert fault is not None, "the published flag is set after publish() returns"
        with mock.patch.object(rep, "_mark_published", fault):
            try:
                first = rep.report(path)
            except RuntimeError as err:
                raise AssertionError(f"a publish fault is counted, not raised (315697 B): {err!r}")
        assert first.get("failed") == 1, first
        th.run_pending_jobs(channel=HANDLERS)
        th.run_pending_jobs(channel=HANDLERS)
        assert _events()[0].incident_id is not None, "the incident was attached before the fault"
        retry = rep.report(path)
        th.run_pending_jobs(channel=HANDLERS)
        th.run_pending_jobs(channel=HANDLERS)
    assert not retry["reported"], f"an event with an incident is never re-published: {retry}"
    assert len(_events()) == 1 and len(_incidents()) == 1, (_outcomes(), _incidents())
    assert push.call_count == 1, f"no second push, got {push.call_count}"


@th.django_unit_test("#14766 315634 A: without the opt-in rule, one publish, then quiet")
def test_publish_once_without_rule(opts):
    from mojo.apps.incident.management.commands import report_os_python as rep
    from mojo.apps.incident.models import Event
    _clean()
    path = _write(opts, _record("unknown", problems=["something new"]))
    real = Event.publish
    calls = []

    def counting(self, *args, **kwargs):
        calls.append(self.pk)
        return real(self, *args, **kwargs)

    with _maestro() as push, mock.patch.object(Event, "publish", counting):
        first = rep.report(path)
        again = rep.report(path)
        th.run_pending_jobs(channel=HANDLERS)
    assert first["reported"] and not again["reported"], (first, again)
    assert len(calls) == 1, f"published once, got {calls}"
    assert _events()[0].metadata.get("os_python_published") is True, _events()[0].metadata
    assert push.call_count == 0, "no Maestro push without the opt-in rule"


@th.django_unit_test("#14766 315634 B: a history loss at boot is reported once, from history (Brenda's sequence)")
def test_history_loss_from_history_reported_once(opts):
    import shutil
    from test_deploy import os_python as t
    from mojo.apps.incident.management.commands import report_os_python as rep
    from mojo.deploy import os_python as op
    _clean()
    root = t._node()
    try:
        os.makedirs(root + op.RECORD_DIR, mode=0o700, exist_ok=True)
        os.chmod(root + op.RECORD_DIR, 0o700)
        with open(root + op.RECORD, "w") as fh:
            fh.write("bad json")
        os.chmod(root + op.RECORD, 0o644)
        boot = t._repair(root, t._broken_runner(), reload=False)
        assert boot["outcome"] == "repaired", boot
        activation = t._repair(root, t._broken_runner())
        assert activation["outcome"] == "ok", activation
        rep.report(_node_record(root))
        rep.report(_node_record(root))
        lost = [e for e in _events() if "lost" in e.details]
        assert len(lost) == 1, f"exactly one lost-history alert, got {_outcomes()}"
        assert lost[0].level == 6 and lost[0].metadata.get("outcome") == "unknown", lost[0].metadata
        assert _outcomes().count("repaired") == 1 and _outcomes().count("ok") == 1, _outcomes()
    finally:
        shutil.rmtree(root)


# ── Lead decisions 315697 A and B (Brenda's 315694): a stable identity for cut lists; a bounded publish retry ──

@th.django_unit_test("#14766 315697 A: an undo with 100 paths, reported before and after a repair, is one event and one push")
def test_long_list_reported_once_across_history(opts):
    import shutil
    from test_deploy import os_python as t
    from mojo.apps.incident.management.commands import report_os_python as rep
    from mojo.apps.incident.models import RuleSet
    from mojo.deploy import os_python as op
    _clean()
    RuleSet.ensure_os_python_rules()
    root = t._node()
    try:
        t._repair(root, t._broken_runner())
        for i in range(100):
            open(os.path.join(root + "/usr/local/bin", ".os-python-undo-dnf-1234567-%012x" % i), "w").close()
        undone = op.undo(root=root, run=t.FakeRunner(), owner_uid=os.geteuid(), reload=False)
        assert undone["outcome"] == "failed" and len(undone["kept_aside"]) == 100, undone["outcome"]
        with _maestro() as push:
            rep.report(_node_record(root))
            th.run_pending_jobs(channel=HANDLERS)
            t._repair(root, t._broken_runner())
            rep.report(_node_record(root))
            th.run_pending_jobs(channel=HANDLERS)
            th.run_pending_jobs(channel=HANDLERS)
        undo_events = [e for e in _events() if e.metadata.get("action") == "undo"]
        assert len(undo_events) == 1, f"one event for one undo, got {_outcomes()}"
        assert push.call_count == 1, f"one Maestro push, got {push.call_count}"
        assert "80 more" in undo_events[0].details, undo_events[0].details
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14766 315697 A: two undos sharing their first 20 paths but differing later are two events")
def test_shared_prefix_lists_distinct(opts):
    from mojo.apps.incident.management.commands import report_os_python as rep
    _clean()
    prefix = [f"/usr/local/bin/.os-python-undo-dnf-1-{n:04d}" for n in range(20)]
    items = {"dnf": {"status": "failed", "reason": "stranded_from_earlier_undo"}}
    for digest in ("a" * 64, "b" * 64):
        rep.report(_write(opts, _record("failed", action="undo", items=items, kept_aside=prefix,
                                        kept_aside_more=5, kept_aside_sha256=digest)))
    assert len(_events()) == 2, f"two distinct undos, got {_outcomes()}"


@th.django_unit_test("#14766 315697 B: a history entry whose publish always fails is tried twice and never blocks the current ok")
def test_publish_failing_every_time(opts):
    from django.core.management import call_command
    from django.core.management.base import CommandError
    from mojo.apps.incident.management.commands import report_os_python as rep
    from mojo.apps.incident.models import Event, RuleSet
    _clean()
    RuleSet.ensure_os_python_rules()
    failed = _record("failed", problems=["boot failure"], at="2026-12-21T00:00:00+00:00")
    failed.pop("context")
    path = _write(opts, _record("ok", at="2026-12-21T01:00:00+00:00", history=[failed]))
    real = Event.publish
    calls = []

    def always_fails(self, *args, **kwargs):
        calls.append(self.pk)
        raise RuntimeError("publish fault before the rules run")

    exits = []
    with _maestro() as push, mock.patch.object(Event, "publish", always_fails):
        for run in range(3):
            try:
                call_command("report_os_python", record=path)
                exits.append(0)
            except CommandError:
                exits.append(1)
            except RuntimeError as err:
                raise AssertionError(f"run {run}: one entry's failure stopped the report: {err!r}")
            if run == 0:
                assert "ok" in _outcomes(), f"the current ok is recorded on the first run: {_outcomes()}"
    assert len(calls) == 2, f"exactly two publish attempts across three runs, got {len(calls)}"
    assert exits == [1, 1, 0], f"non-zero only when an entry failed in that run: {exits}"
    event = [e for e in _events() if e.metadata.get("outcome") == "failed"][0]
    assert event.metadata.get("os_python_publish_attempts") == 2, event.metadata
    assert event.metadata.get("os_python_publish_failed") is True, event.metadata
    assert len(_events()) == 2 and push.call_count == 0, (_outcomes(), push.call_count)
    del real
