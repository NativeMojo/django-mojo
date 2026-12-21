"""#13087 — a group deleted while one of its queued events is being written.

`reporter.write_queued_event` reads the event's group and inserts the event.
Django nulls and cascades references in Python and PostgreSQL checks the
deferred foreign keys at commit, so without a lock a concurrent
`Group.delete()` either failed (the writer committed between the delete's SET
NULL and its DELETE) or made the writer fail and lose the event (the writer
committed after the DELETE).

The fix: the writer reads the group FOR KEY SHARE in the transaction of its
insert, and `Group.delete()` locks the group and its whole subtree FOR UPDATE
first. Each case below drives the two sides on their own connections and uses
`pg_blocking_pids` to prove which side waited, so no result rests on a sleep.
PostgreSQL only: the lock modes under test do not exist elsewhere.
"""
import json
import threading
import time
import uuid as _uuid

from testit import helpers as th

TESTIT_TIER = "bug"

PREFIX = "TESTIT_qegd_"
CATEGORY = "TESTIT_queued_group_delete"
WAIT_TIMEOUT = 10.0
JOIN_TIMEOUT = 20.0


class _FakePipeline:
    def __init__(self, store):
        self.store = store
        self.ops = []

    def get(self, key):
        self.ops.append(("get", key))

    def delete(self, key):
        self.ops.append(("delete", key))

    def execute(self):
        out = []
        for op, key in self.ops:
            if op == "get":
                out.append(self.store.get(key))
            else:
                out.append(1 if self.store.pop(key, None) is not None else 0)
        return out


class _FakeRedis:
    """Dict-backed stand-in for the get+delete pipeline _claim_queued uses."""

    def __init__(self):
        self.store = {}

    def pipeline(self, transaction=True):
        return _FakePipeline(self.store)


def _queue(group, label, source_ip=None):
    """Store one event's facts the way _queue_event does; return the payload."""
    from mojo.apps.incident import reporter
    data = reporter._create_event_dict(
        f"{PREFIX}{label}", category=CATEGORY, level=1, group=group,
        source_ip=source_ip, testit_label=label)
    data.pop("group", None)
    data["group_id"] = group.pk
    fake = _FakeRedis()
    key = f"{PREFIX}{_uuid.uuid4().hex}"
    fake.store[key] = json.dumps(data)
    return {"key": key, "category": CATEGORY, "uid": None}, fake


def _clear():
    from mojo.apps.account.models import Group
    from mojo.apps.incident.models import Event, Incident
    Event.objects.filter(category=CATEGORY).delete()
    Incident.objects.filter(category=CATEGORY).delete()
    for group in Group.objects.filter(name__startswith=PREFIX, parent__isnull=True):
        group.delete()
    Group.objects.filter(name__startswith=PREFIX).delete()


def _postgres_only(opts):
    if not opts.pg:
        raise th.TestitSkip("row lock modes are PostgreSQL-only")


def _backend_pid():
    from django.db import connection
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        return cursor.fetchone()[0]


def _blocked_by(waiter_pid, holder_pid):
    from django.db import connection
    with connection.cursor() as cursor:
        cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [holder_pid, waiter_pid])
        return bool(cursor.fetchone()[0])


def _wait_blocked(pids, waiter, holder, thread):
    """True once `waiter` is seen waiting on `holder`; False if the waiter's
    thread finished (or the deadline passed) without ever waiting."""
    deadline = time.monotonic() + WAIT_TIMEOUT
    while time.monotonic() < deadline:
        if waiter in pids and holder in pids and _blocked_by(pids[waiter], pids[holder]):
            return True
        if not thread.is_alive():
            return False
        time.sleep(0.02)
    return False


def _hold_writer(payload, fake, pids, outcome, started, release):
    """Run the queued write inside an outer transaction held open until release."""
    from django.db import connection, transaction
    from mojo.apps.incident import reporter
    try:
        with transaction.atomic():
            pids["writer"] = _backend_pid()
            outcome["writer"] = reporter.write_queued_event(payload, redis=fake)
            started.set()
            release.wait(JOIN_TIMEOUT)
    except Exception as exc:
        outcome["writer"] = exc
    finally:
        started.set()
        connection.close()


def _run_writer(payload, fake, pids, outcome, ready):
    from django.db import connection
    from mojo.apps.incident import reporter
    try:
        pids["writer"] = _backend_pid()
        ready.set()
        outcome["writer"] = reporter.write_queued_event(payload, redis=fake)
    except Exception as exc:
        outcome["writer"] = exc
    finally:
        ready.set()
        connection.close()


def _run_delete(group_id, pids, outcome, ready):
    from django.db import connection
    from mojo.apps.account.models import Group
    try:
        pids["delete"] = _backend_pid()
        ready.set()
        Group.objects.get(pk=group_id).delete()
        outcome["delete"] = "ok"
    except Exception as exc:
        outcome["delete"] = exc
    finally:
        ready.set()
        connection.close()


class _Rollback(Exception):
    pass


def _hold_delete(group_id, pids, outcome, started, release, commit):
    from django.db import connection, transaction
    from mojo.apps.account.models import Group
    try:
        with transaction.atomic():
            pids["delete"] = _backend_pid()
            Group.objects.get(pk=group_id).delete()
            started.set()
            release.wait(JOIN_TIMEOUT)
            if not commit:
                raise _Rollback()
        outcome["delete"] = "ok"
    except _Rollback:
        outcome["delete"] = "rolled back"
    except Exception as exc:
        outcome["delete"] = exc
    finally:
        started.set()
        connection.close()


def _event_for(label):
    from mojo.apps.incident.models import Event
    return Event.objects.filter(category=CATEGORY, details=f"{PREFIX}{label}").first()


def _writer_holds_then_delete(opts, target_id, delete_id, label):
    """Timing A: the writer's lock and insert are open when the delete starts."""
    from mojo.apps.account.models import Group
    payload, fake = _queue(Group.objects.get(pk=target_id), label)
    pids, outcome = {}, {}
    started, release, ready = threading.Event(), threading.Event(), threading.Event()
    writer = threading.Thread(
        target=_hold_writer, args=(payload, fake, pids, outcome, started, release))
    writer.start()
    try:
        assert started.wait(WAIT_TIMEOUT), "the writer never got its insert in"
        assert not isinstance(outcome.get("writer"), Exception), \
            f"the held write must succeed: {outcome.get('writer')!r}"
        deleter = threading.Thread(target=_run_delete, args=(delete_id, pids, outcome, ready))
        deleter.start()
        ready.wait(WAIT_TIMEOUT)
        waited = _wait_blocked(pids, "delete", "writer", deleter)
    finally:
        release.set()
        writer.join(JOIN_TIMEOUT)
    deleter.join(JOIN_TIMEOUT)
    return waited, outcome


@th.django_unit_setup()
def setup_queued_event_group_delete(opts):
    from django.db import connection
    opts.pg = connection.vendor == "postgresql"
    if opts.pg:
        _clear()


def _make_group(suffix, parent=None):
    from mojo.apps.account.models import Group
    group = Group(name=f"{PREFIX}{suffix}_{_uuid.uuid4().hex[:6]}", parent=parent)
    group.save()
    return group


@th.django_unit_test("#13087 (a): a delete waits for a writer that locked the group first, then succeeds")
def test_delete_waits_for_open_writer(opts):
    _postgres_only(opts)
    from mojo.apps.account.models import Group
    group = _make_group("a")
    waited, outcome = _writer_holds_then_delete(opts, group.pk, group.pk, "a")
    assert waited, "the delete must wait for the writer that holds the group"
    assert outcome.get("delete") == "ok", f"the delete must succeed: {outcome.get('delete')!r}"
    assert not Group.objects.filter(pk=group.pk).exists(), "the group must be gone"
    event = _event_for("a")
    assert event is not None, "the event must be stored"
    assert event.group_id is None, "the delete must have nulled the event's group"


@th.django_unit_test("#13087 (b): a writer waits for an open delete, then saves the event with group None")
def test_writer_waits_for_open_delete(opts):
    _postgres_only(opts)
    from mojo.apps.account.models import Group
    group = _make_group("b")
    group_id, group_name = group.pk, group.name
    payload, fake = _queue(group, "b")
    pids, outcome = {}, {}
    started, release, ready = threading.Event(), threading.Event(), threading.Event()
    holder = threading.Thread(
        target=_hold_delete, args=(group_id, pids, outcome, started, release, True))
    holder.start()
    try:
        assert started.wait(WAIT_TIMEOUT), "the delete never ran"
        writer = threading.Thread(target=_run_writer, args=(payload, fake, pids, outcome, ready))
        writer.start()
        ready.wait(WAIT_TIMEOUT)
        waited = _wait_blocked(pids, "writer", "delete", writer)
    finally:
        release.set()
        holder.join(JOIN_TIMEOUT)
    writer.join(JOIN_TIMEOUT)
    assert outcome.get("delete") == "ok", f"the delete must commit: {outcome.get('delete')!r}"
    assert not isinstance(outcome.get("writer"), Exception), \
        f"the write must not fail: {outcome.get('writer')!r}"
    assert waited, "the writer must wait for the delete that holds the group"
    assert not Group.objects.filter(pk=group_id).exists(), "the group must be gone"
    event = _event_for("b")
    assert event is not None, "the event must not be lost"
    assert event.group_id is None, "a deleted group is saved as None"
    assert event.metadata.get("group_id") == group_id, "metadata must still name the group id"
    assert event.metadata.get("group_name") == group_name, "metadata must still name the group"


@th.django_unit_test("#13087 (c): a writer waiting on a delete that rolls back keeps its group")
def test_writer_keeps_group_when_delete_rolls_back(opts):
    _postgres_only(opts)
    from mojo.apps.account.models import Group
    group = _make_group("c")
    payload, fake = _queue(group, "c")
    pids, outcome = {}, {}
    started, release, ready = threading.Event(), threading.Event(), threading.Event()
    holder = threading.Thread(
        target=_hold_delete, args=(group.pk, pids, outcome, started, release, False))
    holder.start()
    try:
        assert started.wait(WAIT_TIMEOUT), "the delete never ran"
        writer = threading.Thread(target=_run_writer, args=(payload, fake, pids, outcome, ready))
        writer.start()
        ready.wait(WAIT_TIMEOUT)
        waited = _wait_blocked(pids, "writer", "delete", writer)
    finally:
        release.set()
        holder.join(JOIN_TIMEOUT)
    writer.join(JOIN_TIMEOUT)
    assert outcome.get("delete") == "rolled back", f"the delete must roll back: {outcome.get('delete')!r}"
    assert not isinstance(outcome.get("writer"), Exception), \
        f"the write must not fail: {outcome.get('writer')!r}"
    assert waited, "the writer must wait for the delete that holds the group"
    assert Group.objects.filter(pk=group.pk).exists(), "the group must still exist"
    event = _event_for("c")
    assert event is not None, "the event must be stored"
    assert event.group_id == group.pk, "the event must keep its live group"


@th.django_unit_test("#13087 (d): normal writes keep a live group and drop a deleted one")
def test_normal_writes(opts):
    _postgres_only(opts)
    from mojo.apps.account.models import Group
    from mojo.apps.incident import reporter
    live = _make_group("d_live")
    payload, fake = _queue(live, "d_live")
    event = reporter.write_queued_event(payload, redis=fake)
    assert event is not None and event.group_id == live.pk, "a live group must be kept"

    gone = _make_group("d_gone")
    gone_id = gone.pk
    payload, fake = _queue(gone, "d_gone")
    Group.objects.get(pk=gone_id).delete()
    event = reporter.write_queued_event(payload, redis=fake)
    assert event is not None, "an event for a deleted group must still be written"
    assert event.group_id is None, "a group already gone is saved as None"
    assert event.metadata.get("group_id") == gone_id, "metadata must still name the group"


@th.django_unit_test("#13087 (e): deleting a root waits for a writer holding a child group")
def test_delete_waits_for_writer_on_descendant(opts):
    _postgres_only(opts)
    from mojo.apps.account.models import Group
    root = _make_group("e_root")
    child = _make_group("e_child", parent=root)
    waited, outcome = _writer_holds_then_delete(opts, child.pk, root.pk, "e")
    assert waited, "the root's delete must wait for the writer that holds its child"
    assert outcome.get("delete") == "ok", f"the delete must succeed: {outcome.get('delete')!r}"
    assert not Group.objects.filter(pk__in=[root.pk, child.pk]).exists(), \
        "the root and its child must be gone"
    event = _event_for("e")
    assert event is not None, "the event must be stored"
    assert event.group_id is None, "the cascade must have nulled the event's group"


@th.django_unit_test("#13087: the subtree lock fails closed past the depth cap")
def test_subtree_lock_depth_cap(opts):
    _postgres_only(opts)
    from django.db import transaction
    from mojo import errors as merrors
    from mojo.apps.account.services import group_hierarchy
    root = _make_group("cap_root")
    parent = root
    for i in range(3):
        parent = _make_group(f"cap_{i}", parent=parent)
    with transaction.atomic():
        locked = group_hierarchy.lock_subtree_for_delete(root)
    assert len(locked) == 4 and locked[0] == root.pk, f"root first, whole chain locked: {locked}"
    raised = False
    with transaction.atomic():
        try:
            group_hierarchy.lock_subtree_for_delete(root, max_depth=2)
        except merrors.ValueException:
            raised = True
    assert raised, "a subtree deeper than the cap must fail closed"


def _fresh_test_ip():
    """A benchmark-range (198.18.0.0/15) address with no GeoLocatedIP row for
    the exact address or its subnet, so the writer's lookup has to create one.
    `subnet` is nullable, so the exact address is checked too."""
    import random
    from mojo.apps.account.models import GeoLocatedIP
    for _ in range(50):
        ip = f"198.{random.randint(18, 19)}.{random.randint(0, 255)}.{random.randint(1, 254)}"
        subnet = ip[:ip.rfind('.')]
        if GeoLocatedIP.objects.filter(subnet=subnet).exists():
            continue
        if GeoLocatedIP.objects.filter(ip_address=ip).exists():
            continue
        return ip
    raise AssertionError("no free test subnet in 198.18.0.0/15")


def _create_ip_elsewhere(create, ip, outcome):
    """Commit the same GeoLocatedIP row on another connection, through the
    unpatched manager `create`."""
    from django.db import connection
    try:
        row = create(
            ip_address=ip, subnet=ip[:ip.rfind('.')], provider="internal")
        outcome["rival_pk"] = row.pk
        outcome["rival"] = "ok"
    except Exception as exc:
        outcome["rival"] = exc
    finally:
        connection.close()


@th.django_unit_test("#13087 (f): a rival connection creating the same IP row does not lose the queued event")
def test_ip_lookup_race_keeps_event(opts):
    _postgres_only(opts)
    from mojo.apps.account.models import GeoLocatedIP
    from mojo.apps.incident import reporter
    from mojo.apps.incident.models import Event
    group = _make_group("f")
    ip = _fresh_test_ip()
    payload, fake = _queue(group, "f", source_ip=ip)
    manager = GeoLocatedIP.objects
    original_create = manager.create
    outcome = {}

    def racing_create(*args, **kwargs):
        # Just before the writer's own insert, another connection commits the
        # same IP, so the writer's insert hits the unique constraint.
        if kwargs.get("ip_address") == ip and "rival" not in outcome:
            outcome["rival"] = "pending"
            rival = threading.Thread(
                target=_create_ip_elsewhere, args=(original_create, ip, outcome))
            rival.start()
            rival.join(JOIN_TIMEOUT)
        return original_create(*args, **kwargs)

    manager.create = racing_create
    try:
        try:
            event = reporter.write_queued_event(payload, redis=fake)
        except Exception as exc:
            event = exc
    finally:
        del manager.create
        # Remove only the row the rival committed, by its own key.
        if outcome.get("rival_pk") is not None:
            GeoLocatedIP.objects.filter(pk=outcome["rival_pk"]).delete()
    assert outcome.get("rival") == "ok", f"the rival insert must commit: {outcome.get('rival')!r}"
    assert not isinstance(event, Exception), f"the write must not fail: {event!r}"
    stored = list(Event.objects.filter(category=CATEGORY, details=f"{PREFIX}f"))
    assert len(stored) == 1, f"exactly one event must be stored, got {len(stored)}"
    assert stored[0].group_id == group.pk, "the event must keep its live group"
    assert stored[0].metadata.get("group_id") == group.pk, "metadata must name the group"
    assert stored[0].source_ip == ip, "the event must keep its source IP"
    assert reporter.write_queued_event(payload, redis=fake) is None, \
        "a replay of the same job must write nothing"
    assert Event.objects.filter(category=CATEGORY, details=f"{PREFIX}f").count() == 1, \
        "a replay must not duplicate the event"
