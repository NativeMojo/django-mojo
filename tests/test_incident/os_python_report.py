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
