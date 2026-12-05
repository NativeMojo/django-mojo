"""Per-group monthly AI caps inside the atomic permit (maestro #12678).

Test-owned data only: groups, cap rows written through the one writer
(set_group_caps), ledger rows and Redis keys named after this file's groups and
a per-test fingerprint. Nothing here patches or touches process-wide settings.
This file is the only one that writes the install-wide cap row, and its
package runs its files one after another.
"""
import datetime
import threading
import time
import uuid

from testit import helpers as th

TESTIT_TIER = "core"

PREFIX = "llmgcap_"
ADMIN = "llmgcap_admin"
PASSWORD = "Gcap##cap99"


def _limits(**overrides):
    value = {
        "requests_minute": 1000, "requests_hour": 10000, "requests_day": 100000,
        "tokens_minute": 1000000, "tokens_hour": 10000000, "tokens_day": 100000000,
        "concurrency": 50, "max_input_bytes": 4096, "max_output_tokens": 128,
        "timeout_seconds": 10, "max_loop_calls": 2,
    }
    value.update(overrides)
    return value


def _admin():
    from mojo.apps.account.models import User
    user = User.objects.filter(username=ADMIN).first()
    if user is None:
        user = User.objects.create_user(
            username=ADMIN, email=f"{ADMIN}@helpers.test", password=PASSWORD)
    user.is_active = True
    user.is_superuser = True
    user.save()
    return user


def _group(label, parent=None):
    from mojo.apps.account.models import Group
    return Group.objects.create(
        name=f"{PREFIX}{label}_{uuid.uuid4().hex[:8]}", kind="organization",
        is_active=True, parent=parent)


def _clear_group(redis, group_id):
    keys = list(redis.scan_iter(match=f"mojo:llm:group:{group_id}:*", count=1000))
    if keys:
        redis.delete(*keys)


def _clear_marker(redis, marker):
    keys = list(redis.scan_iter(match=f"mojo:llm:*:{marker}:*", count=1000))
    if keys:
        redis.delete(*keys)


def _next_month(now):
    moment = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc)
    start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (start + datetime.timedelta(days=32)).replace(day=1)


def _acquire(redis, feature, group_id, reserved, now, marker, provider="anthropic"):
    """A model-call permit for one group, built as _admit builds it."""
    from mojo.apps.account.services import llm_safety
    extra, seed = llm_safety._group_permit(redis, feature, group_id, reserved, now)
    return llm_safety.acquire_permit(
        redis, provider, marker, feature, _limits(), _limits(), reserved,
        now=now, extra=extra, seed=seed)


def _counters(redis, feature, group_id, now):
    """The live (requests, tokens) of a group's cap, or None for a missing key."""
    from mojo.apps.account.services import llm_safety
    extra, _seed = llm_safety._group_permit(redis, feature, group_id, 0, now)
    values = [redis.get(key) for key, _amount, _cap, _ttl in extra]
    return tuple(None if value is None else int(value) for value in values)


def _ledger(group_id, feature, status="succeeded", provider="anthropic", reserved=0,
            tokens=0, error_code="", operation="llmgcap"):
    from mojo.apps.account.models import LLMRequest
    return LLMRequest.objects.create(
        feature=feature, operation=operation, provider=provider, model="test-model",
        credential_fingerprint="llmgcap", policy_hash="llmgcap", status=status,
        reserved_tokens=reserved, input_tokens=tokens, error_code=error_code,
        group_id=group_id)


@th.django_unit_setup()
def setup_group_caps(opts):
    from mojo.apps.account.models import Group, LLMRequest, Setting, User
    # delete-before-create: tests run on long-lived databases.
    Group.objects.filter(name__startswith=PREFIX).delete()
    LLMRequest.objects.filter(feature__startswith="gcap").delete()
    Setting.objects.filter(key="LLM_GROUP_CAPS", group=None).delete()
    User.objects.filter(username=ADMIN).delete()
    opts.admin = _admin()


@th.django_unit_test("a group at its cap is refused; other groups and features pass")
def test_cap_reached_refuses_only_that_group(opts):
    from mojo.apps.account.services import llm_safety
    from mojo.helpers.redis import get_connection

    redis = get_connection()
    marker = uuid.uuid4().hex
    capped, other = _group("capped"), _group("other")
    now = int(time.time())
    llm_safety.set_group_caps(
        opts.admin, {"gcap_a": {"requests_month": 2}}, group_id=capped.pk)
    llm_safety.set_group_caps(
        opts.admin, {"gcap_a": {"requests_month": 2}}, group_id=other.pk)
    permits = []
    try:
        for _ in range(2):
            permits.append(_acquire(redis, "gcap_a", capped.pk, 5, now, marker))
        try:
            _acquire(redis, "gcap_a", capped.pk, 5, now, marker)
            assert False, "a third call in a month capped at two requests was admitted"
        except llm_safety.LLMSafetyError as err:
            assert err.code == "group_cap_reached", \
                f"a group at its cap must be refused as group_cap_reached, got {err.code}"
            expected = int(_next_month(now).timestamp()) - now
            assert err.retry_after == expected, \
                f"retry_after must be the seconds to the month's end ({expected}), " \
                f"got {err.retry_after}"
        assert _counters(redis, "gcap_a", capped.pk, now) == (2, 10), \
            "a refused call must not count: the counter must hold the two admitted calls"
        permits.append(_acquire(redis, "gcap_a", other.pk, 5, now, marker))
        permits.append(_acquire(redis, "gcap_b", capped.pk, 5, now, marker))
        assert len(permits[-1]["keys"]) == llm_safety.WINDOW_KEY_COUNT, \
            "a feature the cap does not name must carry no group counter"
    finally:
        for permit in permits:
            llm_safety.release_permit(redis, permit, actual_tokens=5)
        _clear_group(redis, capped.pk)
        _clear_group(redis, other.pk)
        _clear_marker(redis, marker)


@th.django_unit_test("two interleaved acquires cannot both take the last slot")
def test_last_slot_goes_to_one_worker(opts):
    from django.db import connection
    from mojo.apps.account.services import llm_safety
    from mojo.helpers.redis import get_connection

    redis = get_connection()
    marker = uuid.uuid4().hex
    group = _group("race")
    llm_safety.set_group_caps(
        opts.admin, {"gcap_race": {"requests_month": 3}}, group_id=group.pk)
    _ledger(group.pk, "gcap_race", tokens=1)
    _ledger(group.pk, "gcap_race", tokens=1)
    now = int(time.time())
    workers = 8
    barrier = threading.Barrier(workers)
    outcomes, permits, lock = [], [], threading.Lock()

    def worker():
        try:
            barrier.wait(timeout=10)
            permit = _acquire(redis, "gcap_race", group.pk, 1, now, marker)
            with lock:
                outcomes.append("ok")
                permits.append(permit)
        except llm_safety.LLMSafetyError as err:
            with lock:
                outcomes.append(err.code)
        except Exception as err:
            with lock:
                outcomes.append(f"error {type(err).__name__}")
        finally:
            connection.close()

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        # Two calls already in the ledger: the counter is rebuilt at 2 by
        # whichever worker seeds first, and exactly one more fits.
        assert outcomes.count("ok") == 1, \
            f"exactly one worker may take the last slot, got {sorted(outcomes)}"
        assert outcomes.count("group_cap_reached") == workers - 1, \
            f"every other worker must be refused at the cap, got {sorted(outcomes)}"
        assert _counters(redis, "gcap_race", group.pk, now)[0] == 3, \
            "the counter must hold the two ledger rows plus the one admitted call"
    finally:
        for permit in permits:
            llm_safety.release_permit(redis, permit, actual_tokens=1)
        _clear_group(redis, group.pk)
        _clear_marker(redis, marker)


@th.django_unit_test("a missing counter is refused, rebuilt from the ledger, retried")
def test_missing_counter_is_rebuilt_never_zero(opts):
    from mojo.apps.account.services import llm_safety
    from mojo.helpers.redis import get_connection

    redis = get_connection()
    marker = uuid.uuid4().hex
    group = _group("seed")
    llm_safety.set_group_caps(
        opts.admin, {"gcap_seed": {"requests_month": 100, "tokens_month": 10000}},
        group_id=group.pk)
    _ledger(group.pk, "gcap_seed", tokens=10)
    _ledger(group.pk, "gcap_seed", tokens=10)
    _ledger(group.pk, "gcap_seed", status="started", reserved=50)
    now = int(time.time())
    permits = []
    try:
        extra, _seed = llm_safety._group_permit(redis, "gcap_seed", group.pk, 5, now)
        keys = [f"mojo:llm:group:{group.pk}:leases", f"mojo:llm:group:{group.pk}:leases:x"]
        keys += [key for key, _amount, _cap, _ttl in extra]
        args = ["owner", str(now), str(now + 60), "10", "10"]
        args += llm_safety._counted_args(extra) + ["60", "3"]
        raw = redis.eval(llm_safety.ACQUIRE_LUA, len(keys), *(keys + args))
        code = raw[1].decode() if isinstance(raw[1], bytes) else raw[1]
        assert int(raw[0]) == 0 and code == "missing", \
            f"the script must refuse a missing required counter, got {raw}"
        assert not any(redis.exists(key) for key in keys), \
            "a refused missing counter must leave every key unwritten"

        permits.append(_acquire(redis, "gcap_seed", group.pk, 5, now, marker))
        assert _counters(redis, "gcap_seed", group.pk, now) == (4, 75), \
            "the counter must be rebuilt from the ledger (3 requests, 70 tokens) " \
            f"before counting the call, got {_counters(redis, 'gcap_seed', group.pk, now)}"
        ttl = redis.ttl(extra[0][0])
        expected = int(_next_month(now).timestamp()) - now + 2 * 86400
        assert expected - 5 <= ttl <= expected, \
            f"a group counter must live to the month's end plus two days, ttl {ttl}"

        # Only the tokens key lost: requests keep counting, tokens rebuild.
        redis.delete(extra[1][0])
        permits.append(_acquire(redis, "gcap_seed", group.pk, 5, now, marker))
        assert _counters(redis, "gcap_seed", group.pk, now) == (5, 75), \
            "a lost tokens counter must be rebuilt from the ledger while the " \
            f"requests counter keeps its count, got {_counters(redis, 'gcap_seed', group.pk, now)}"
    finally:
        for permit in permits:
            llm_safety.release_permit(redis, permit, actual_tokens=5)
        _clear_group(redis, group.pk)
        _clear_marker(redis, marker)


@th.django_unit_test("a counter that will not stay is permit_unavailable after two retries")
def test_seed_retries_are_bounded(opts):
    from mojo.apps.account.services import llm_safety
    from mojo.helpers.redis import get_connection

    redis = get_connection()
    marker = uuid.uuid4().hex
    group = _group("bounded")
    llm_safety.set_group_caps(
        opts.admin, {"gcap_bound": {"requests_month": 10}}, group_id=group.pk)
    now = int(time.time())
    extra, _seed = llm_safety._group_permit(redis, "gcap_bound", group.pk, 5, now)
    seeds = []
    try:
        try:
            llm_safety.acquire_permit(
                redis, "anthropic", marker, "gcap_bound", _limits(), _limits(), 5,
                now=now, extra=extra, seed=lambda: seeds.append(1))
            assert False, "a counter that is never rebuilt must not be counted from zero"
        except llm_safety.LLMSafetyError as err:
            assert err.code == "permit_unavailable", \
                f"a counter still missing after the retries must be permit_unavailable, " \
                f"got {err.code}"
        assert len(seeds) == 2, f"the rebuild must be tried twice, not {len(seeds)} times"
        assert not any(redis.exists(key) for key, _a, _c, _t in extra), \
            "no group counter may be created from zero"
    finally:
        _clear_group(redis, group.pk)
        _clear_marker(redis, marker)


@th.django_unit_test("releasing a permit never creates a key; tokens settle to actual")
def test_release_never_creates_keys(opts):
    from mojo.apps.account.services import llm_safety
    from mojo.helpers.redis import get_connection

    redis = get_connection()
    marker = uuid.uuid4().hex
    group = _group("release")
    llm_safety.set_group_caps(
        opts.admin, {"gcap_rel": {"tokens_month": 100000}}, group_id=group.pk)
    now = int(time.time())
    try:
        permit = _acquire(redis, "gcap_rel", group.pk, 100, now, marker)
        assert llm_safety.release_permit(redis, permit, actual_tokens=30) is True, \
            "the owner's release must settle the permit"
        assert _counters(redis, "gcap_rel", group.pk, now) == (1, 30), \
            "a release below the reservation must settle the group's tokens to actual"
        permit = _acquire(redis, "gcap_rel", group.pk, 100, now, marker)
        llm_safety.release_permit(redis, permit, actual_tokens=150)
        assert _counters(redis, "gcap_rel", group.pk, now) == (2, 180), \
            "usage above the reservation must be charged to the group's tokens"

        for actual in (10, 400):
            permit = _acquire(redis, "gcap_rel", group.pk, 100, now, marker)
            counted = permit["keys"][2:]
            redis.delete(*counted)
            llm_safety.release_permit(redis, permit, actual_tokens=actual)
            created = [key for key in counted if redis.exists(key)]
            assert not created, \
                f"a release at {actual} against missing counters created {created}"
    finally:
        _clear_group(redis, group.pk)
        _clear_marker(redis, marker)


@th.django_unit_test("a new month and a changed cap row count on new, rebuilt keys")
def test_month_and_cap_revision_use_new_keys(opts):
    from mojo.apps.account.services import llm_safety
    from mojo.helpers.redis import get_connection

    redis = get_connection()
    marker = uuid.uuid4().hex
    group = _group("rev")
    caps = {"gcap_rev": {"requests_month": 1000}}
    llm_safety.set_group_caps(opts.admin, caps, group_id=group.pk)
    _ledger(group.pk, "gcap_rev", tokens=7)
    now = int(time.time())
    later = int(_next_month(now).timestamp()) + 3600
    permits = []
    try:
        first, _ = llm_safety._group_permit(redis, "gcap_rev", group.pk, 1, now)
        permits.append(_acquire(redis, "gcap_rev", group.pk, 1, now, marker))
        assert _counters(redis, "gcap_rev", group.pk, now)[0] == 2, \
            "this month's counter must start from the one ledger row"

        nxt, _ = llm_safety._group_permit(redis, "gcap_rev", group.pk, 1, later)
        assert nxt[0][0] != first[0][0], "next month must use its own counter"
        permits.append(_acquire(redis, "gcap_rev", group.pk, 1, later, marker))
        assert _counters(redis, "gcap_rev", group.pk, later)[0] == 1, \
            "next month's counter must start from that month's ledger, which is empty"

        # Pretend the old counter went on counting while the cap was gone:
        # removing and restoring the cap must not meet it again.
        redis.set(first[0][0], 999, keepttl=True)
        llm_safety.set_group_caps(opts.admin, {}, group_id=group.pk)
        llm_safety.set_group_caps(opts.admin, caps, group_id=group.pk)
        restored, _ = llm_safety._group_permit(redis, "gcap_rev", group.pk, 1, now)
        assert restored[0][0] != first[0][0], \
            "a removed and restored cap must count on a new key, not the stale one"
        permits.append(_acquire(redis, "gcap_rev", group.pk, 1, now, marker))
        # These permits write no ledger row: the ledger holds the one row.
        assert _counters(redis, "gcap_rev", group.pk, now)[0] == 2, \
            "the new key must be rebuilt from the ledger's one row plus this call, " \
            f"never the stale 999: got {_counters(redis, 'gcap_rev', group.pk, now)}"
    finally:
        for permit in permits:
            llm_safety.release_permit(redis, permit, actual_tokens=1)
        _clear_group(redis, group.pk)
        _clear_marker(redis, marker)


@th.django_unit_test("clearing a group's own cap never brings back the install row's old counter")
def test_cleared_override_does_not_reuse_install_counter(opts):
    from mojo.apps.account.models import Setting
    from mojo.apps.account.services import llm_safety
    from mojo.helpers.redis import get_connection

    redis = get_connection()
    marker = uuid.uuid4().hex
    group = _group("override")
    now = int(time.time())
    permits = []
    llm_safety.set_group_caps(opts.admin, {"gcap_ovr": {"requests_month": 1000}})
    try:
        _ledger(group.pk, "gcap_ovr", tokens=7)
        before, _ = llm_safety._group_permit(redis, "gcap_ovr", group.pk, 1, now)
        permits.append(_acquire(redis, "gcap_ovr", group.pk, 1, now, marker))
        assert _counters(redis, "gcap_ovr", group.pk, now)[0] == 2, \
            "the install row's counter must start from the one ledger row"

        # The group gets its own row for a while and uses five calls under it.
        llm_safety.set_group_caps(
            opts.admin, {"gcap_ovr": {"requests_month": 500}}, group_id=group.pk)
        override, _ = llm_safety._group_permit(redis, "gcap_ovr", group.pk, 1, now)
        assert override[0][0] != before[0][0], "the group's own row must count on its own key"
        for _ in range(5):
            _ledger(group.pk, "gcap_ovr", tokens=7)

        # Clearing the group's row hands the feature back to the install row,
        # whose own row did not change. Its old counter missed those five.
        llm_safety.set_group_caps(opts.admin, {}, group_id=group.pk)
        after, _ = llm_safety._group_permit(redis, "gcap_ovr", group.pk, 1, now)
        assert after[0][0] != before[0][0], \
            "after an override is cleared the install row must count on a new key"
        permits.append(_acquire(redis, "gcap_ovr", group.pk, 1, now, marker))
        assert _counters(redis, "gcap_ovr", group.pk, now)[0] == 7, \
            "the counter must be rebuilt from all six ledger rows plus this call, never " \
            f"the install row's stale 2: got {_counters(redis, 'gcap_ovr', group.pk, now)}"
    finally:
        for permit in permits:
            llm_safety.release_permit(redis, permit, actual_tokens=1)
        _clear_group(redis, group.pk)
        _clear_marker(redis, marker)
        Setting.objects.filter(key="LLM_GROUP_CAPS", group=None).delete()


@th.django_unit_test("a malformed or duplicate cap refuses the call; it never reads as no cap")
def test_unreadable_cap_is_control_state_unknown(opts):
    from mojo.apps.account.models import Setting
    from mojo.apps.account.services import llm_safety
    from mojo.helpers.redis import get_connection

    redis = get_connection()
    group = _group("malformed")
    llm_safety.set_group_caps(
        opts.admin, {"gcap_bad": {"requests_month": 5}}, group_id=group.pk)
    bad_values = (
        "not json", "[]", '"text"', '{"gcap_bad": {"requests_month": true}}',
        '{"gcap_bad": {"requests_month": -1}}', '{"gcap_bad": {}}',
        '{"gcap_bad": {"requests_month": 1, "dollars": 5}}',
        '{"Gcap": {"requests_month": 1}}', '{"gcap_bad": 5}',
        '{"gcap_bad": {"tokens_month": "10"}}')
    try:
        for value in bad_values:
            Setting.objects.filter(key="LLM_GROUP_CAPS", group_id=group.pk).update(value=value)
            for read in (lambda: llm_safety._group_caps("gcap_bad", group.pk),
                         lambda: llm_safety._group_caps("gcap_other", group.pk),
                         lambda: llm_safety._group_permit(redis, "gcap_bad", group.pk, 1,
                                                          int(time.time()))):
                try:
                    read()
                    assert False, f"the malformed cap {value!r} read as a usable cap"
                except llm_safety.LLMSafetyError as err:
                    assert err.code == "control_state_unknown", \
                        f"the malformed cap {value!r} must be control_state_unknown, " \
                        f"got {err.code}"

        class Row:
            def __init__(self, pk, group_id, value):
                self.pk, self.group_id, self.value = pk, group_id, value
                self.modified = datetime.datetime.now(datetime.timezone.utc)

            def get_value(self):
                return self.value

        good = '{"gcap_bad": {"requests_month": 5}}'
        for rows, label in (
                ([Row(1, 7, good), Row(2, 7, good)], "two rows for the group"),
                ([Row(1, None, good), Row(2, None, good)], "two install rows"),
                ([Row(1, 7, good), Row(2, 8, good)], "a row of another group")):
            try:
                llm_safety._caps_from_rows(rows, "gcap_bad", 7)
                assert False, f"{label} read as a usable cap"
            except llm_safety.LLMSafetyError as err:
                assert err.code == "control_state_unknown", \
                    f"{label} must be control_state_unknown, got {err.code}"
    finally:
        Setting.objects.filter(key="LLM_GROUP_CAPS", group_id=group.pk).delete()


@th.django_unit_test("the group's own row wins, else the install row; parents are never read")
def test_group_row_then_install_row_no_parents(opts):
    from mojo.apps.account.models import Setting
    from mojo.apps.account.services import llm_safety

    parent = _group("parent")
    child = _group("child", parent=parent)
    own = _group("own")
    cleared = _group("cleared")
    llm_safety.set_group_caps(
        opts.admin, {"gcap_inst": {"requests_month": 50, "tokens_month": 900},
                     "gcap_only": {"tokens_month": 40}})
    llm_safety.set_group_caps(
        opts.admin, {"gcap_inst": {"requests_month": 0}}, group_id=parent.pk)
    llm_safety.set_group_caps(
        opts.admin, {"gcap_inst": {"requests_month": 3}}, group_id=own.pk)
    llm_safety.set_group_caps(opts.admin, {}, group_id=cleared.pk)
    try:
        caps = llm_safety._group_caps("gcap_inst", own.pk)
        assert (caps["requests"], caps["tokens"]) == (3, None), \
            f"the group's own row must decide its feature, got {caps}"
        caps = llm_safety._group_caps("gcap_only", own.pk)
        assert (caps["requests"], caps["tokens"]) == (None, 40), \
            f"a feature the group row does not name falls to the install row, got {caps}"
        caps = llm_safety._group_caps("gcap_inst", child.pk)
        assert (caps["requests"], caps["tokens"]) == (50, 900), \
            f"a sub-group must get the install row, never its parent's cap, got {caps}"
        caps = llm_safety._group_caps("gcap_inst", cleared.pk)
        assert caps["requests"] == 50, \
            f"a group whose own caps were cleared ({{}}) must get the install row, got {caps}"
        assert llm_safety._group_caps("gcap_none", own.pk) is None, \
            "a feature no row names must have no cap"
        install = Setting.objects.get(key="LLM_GROUP_CAPS", group=None)
        try:
            install.delete()
            assert False, "delete() removed the install-wide cap row"
        except Exception as err:
            assert "protected" in str(err), \
                f"delete() of the install cap row must be refused as protected, got {err}"
        assert Setting.objects.filter(key="LLM_GROUP_CAPS", group=None).exists(), \
            "the refused delete must leave the install cap row in place"
    finally:
        Setting.objects.filter(key="LLM_GROUP_CAPS", group=None).delete()


@th.django_unit_test("no group: no settings read and the script arguments of before, plus 0")
def test_no_group_leaves_the_permit_as_before(opts):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.account.services import llm_safety
    from mojo.helpers.redis import get_connection

    class Recorder:
        def __init__(self, inner):
            self.inner, self.calls = inner, []

        def eval(self, script, count, *args):
            self.calls.append((script, count, args))
            return self.inner.eval(script, count, *args)

    redis = get_connection()
    marker = uuid.uuid4().hex
    now = 1_800_000_000
    with CaptureQueriesContext(connection) as queries:
        extra, seed = llm_safety._group_permit(redis, "gcap_x", None, 5, now)
    assert (extra, seed) == (None, None), "a call with no group must carry no group counter"
    assert len(queries) == 0, f"a call with no group must read no setting: {queries.captured_queries}"

    shared, feature = _limits(), _limits(concurrency=3)
    recorder = Recorder(redis)
    try:
        permit = llm_safety.acquire_permit(
            recorder, "anthropic", marker, "gcap_x", shared, feature, 5,
            owner="same-as-before", now=now, extra=extra, seed=seed)
        # The argument list built exactly as the script took it before group
        # caps existed, plus the one new trailing "0".
        expected = ["same-as-before", str(now), str(now + 10 + 30), "50", "3"]
        for source in (shared, feature):
            for kind, amount in (("requests", 1), ("tokens", 5)):
                for window, ttl in (("minute", 60), ("hour", 3600), ("day", 86400)):
                    expected += [str(amount), str(source[f"{kind}_{window}"]),
                                 str(ttl - (now % ttl) + 30)]
        expected += [str(10 + 60), "0"]
        keys = llm_safety._permit_keys("anthropic", marker, "gcap_x", now)
        assert recorder.calls[0][0] == llm_safety.ACQUIRE_LUA, "acquire must run ACQUIRE_LUA"
        assert list(recorder.calls[0][2]) == keys + expected, \
            "with no group the permit must send the same keys and arguments as before, " \
            f"plus a trailing 0: {recorder.calls[0][2][len(keys):]}"
        assert permit["keys"] == keys, "the permit must hold only the window keys"
        llm_safety.release_permit(redis, permit, actual_tokens=5)
    finally:
        _clear_marker(redis, marker)


def _repair(pk, now):
    """Close one abandoned started row with repair_started, and only that row.

    The row is aged to two hours (never before this month began) and the
    cutoff set just after it, so no other package's fresh row is touched.
    """
    from django.utils import timezone
    from mojo.apps.account.models import LLMRequest
    from mojo.apps.account.services import llm_safety
    start = llm_safety._month_bounds(now)[0]
    created = max(start + datetime.timedelta(seconds=1),
                  timezone.now() - datetime.timedelta(hours=2))
    LLMRequest.objects.filter(pk=pk).update(created=created)
    # repair_started takes the oldest stale rows first, at most 100 a call; on
    # a long-lived database older abandoned rows can come ahead of this one.
    for _ in range(50):
        llm_safety.repair_started(
            max_age_seconds=int((timezone.now() - created).total_seconds()) - 1)
        row = LLMRequest.objects.get(pk=pk)
        if row.status != "started":
            return row
    return row


def _admission(redis, group_id, feature, reserved, provider, marker):
    """A dispatched call by hand: permit with the group's counters, started row."""
    from mojo.apps.account.models import LLMRequest
    now = int(time.time())
    permit = _acquire(redis, feature, group_id, reserved, now, marker, provider=provider)
    ledger = LLMRequest.objects.create(
        feature=feature, operation=f"llmgcap-{marker}"[:64], provider=provider,
        model="test-model", credential_fingerprint=marker, policy_hash="llmgcap",
        reserved_tokens=reserved, group_id=group_id)
    return {
        "provider": provider, "feature": feature, "fingerprint": marker,
        "circuit": marker, "generation": 0, "breaker_owner": "",
        "policy": {"breaker": {"auth_failures": 2, "rate_failures": 2,
                               "server_failures": 2, "open_seconds": 60}},
        "ledger": ledger, "redis": redis, "permit": permit,
        "reserved_tokens": reserved, "started": time.monotonic(),
        "resolved_model": "test-model",
    }


@th.django_unit_test("after every way a call ends, the rebuilt counter is never lower")
def test_rebuilt_counter_parity_for_every_ending(opts):
    from mojo.apps.account.models import LLMRequest
    from mojo.apps.account.services import llm_safety
    from mojo.helpers import embeddings
    from mojo.helpers.redis import get_connection

    class Abandoned(BaseException):
        """A worker that dies mid-call: nothing settles the permit or the row."""

    class FailingEmbedder(embeddings.MockProvider):
        def __init__(self, error):
            self.error = error

        def embed_counted(self, texts):
            raise self.error

    usage = {"input_tokens": 20, "output_tokens": 10, "cache_read_input_tokens": 3,
             "cache_creation_input_tokens": 2}
    zero = dict.fromkeys(usage, 0)

    def raises(run):
        try:
            run()
        except llm_safety.LLMSafetyError:
            return
        assert False, "this ending must raise its safe code"

    endings = {
        "gcap_p_ok": lambda a: llm_safety._settle_success(a, {"id": "r", "usage": usage}),
        "gcap_p_over": lambda a: llm_safety._settle_success(
            a, {"id": "r", "usage": dict(usage, output_tokens=500)}),
        "gcap_p_bfail": lambda a: raises(
            lambda: llm_safety._bedrock_failed(a, "provider_unavailable")),
        "gcap_p_busage": lambda a: raises(
            lambda: llm_safety._bedrock_failed(a, "provider_rejected", usage=usage)),
        "gcap_p_bzero": lambda a: raises(
            lambda: llm_safety._bedrock_failed(a, "provider_rejected", usage=zero)),
        "gcap_p_bunexp": lambda a: raises(lambda: llm_safety._bedrock_unexpected(a, "x")),
        "gcap_p_cancel": lambda a: llm_safety._bedrock_cancelled(a),
        "gcap_p_cusage": lambda a: llm_safety._bedrock_cancelled(a, usage=usage),
        "gcap_p_repair": None,
        "gcap_p_eok": "embed",
        "gcap_p_efail": RuntimeError("provider down"),
        "gcap_p_edie": Abandoned(),
    }
    redis = get_connection()
    marker = uuid.uuid4().hex
    group = _group("parity")
    llm_safety.set_group_caps(
        opts.admin, {feature: {"tokens_month": 10 ** 9} for feature in endings},
        group_id=group.pk)
    now = int(time.time())
    try:
        for feature, ending in endings.items():
            if ending == "embed":
                llm_safety.guarded_embed(
                    embeddings.MockProvider(), ["hello there", "general"], feature,
                    group.pk, redis=redis)
            elif isinstance(ending, BaseException):
                try:
                    llm_safety.guarded_embed(
                        FailingEmbedder(ending), ["hello there", "general"], feature,
                        group.pk, redis=redis)
                    assert False, f"{feature}: the failing provider must not return"
                except (llm_safety.LLMSafetyError, Abandoned):
                    pass
            else:
                admission = _admission(redis, group.pk, feature, 120, "bedrock", marker)
                if ending is None:
                    # Abandoned mid-call, then closed by repair_started.
                    row = _repair(admission["ledger"].pk, now)
                    assert row.status == "unknown", \
                        f"repair_started must close the abandoned row, got {row.status}"
                else:
                    ending(admission)
            if feature == "gcap_p_edie":
                abandoned = LLMRequest.objects.get(feature=feature, group_id=group.pk)
                assert abandoned.status == "started", \
                    "a worker that dies mid-call leaves its embeddings row started"
                row = _repair(abandoned.pk, now)
                assert row.status == "unknown", \
                    f"repair_started must close the abandoned embeddings row, got {row.status}"
            live_requests, live_tokens = _counters(redis, feature, group.pk, now)
            extra, seed = llm_safety._group_permit(redis, feature, group.pk, 0, now)
            redis.delete(*[key for key, _a, _c, _t in extra])
            seed()
            rebuilt_requests, rebuilt_tokens = _counters(redis, feature, group.pk, now)
            assert rebuilt_tokens >= live_tokens, \
                f"{feature}: the rebuilt tokens ({rebuilt_tokens}) fell below the live " \
                f"counter ({live_tokens})"
            assert rebuilt_requests >= live_requests, \
                f"{feature}: the rebuilt requests ({rebuilt_requests}) fell below the " \
                f"live counter ({live_requests})"
            usage_row = llm_safety.group_usage(feature, group.pk, now=now)
            assert usage_row["tokens"] == rebuilt_tokens, \
                f"{feature}: group_usage and the rebuild must use one rule"
    finally:
        _clear_group(redis, group.pk)
        _clear_marker(redis, marker)


class _RebuildAtRelease:
    """A Redis connection on which a group's token counter is lost and rebuilt
    from the ledger by "another worker" right before, or right after, a permit
    is released. Everything else goes to the real connection."""

    def __init__(self, inner, rebuild, after=False):
        self._inner = inner
        self._rebuild = rebuild
        self._after = after
        self.rebuilt = 0

    def eval(self, script, *args):
        from mojo.apps.account.services import llm_safety
        releasing = script == llm_safety.RELEASE_LUA
        if releasing and not self._after:
            self._rebuild()
            self.rebuilt += 1
        result = self._inner.eval(script, *args)
        if releasing and self._after:
            self._rebuild()
            self.rebuilt += 1
        return result

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _token_rebuild(redis, feature, group_id, now):
    """Drop only the group's token counter and rebuild it the ordinary way."""
    from mojo.apps.account.services import llm_safety
    extra, seed = llm_safety._group_permit(redis, feature, group_id, 0, now)

    def rebuild():
        redis.delete(extra[1][0])
        seed()
    return rebuild


@th.django_unit_test("a counter rebuilt while a call settles keeps what the call was charged")
def test_rebuild_during_settlement_never_refunds_twice(opts):
    from mojo.apps.account.services import llm_safety
    from mojo.helpers.redis import get_connection

    def raises(run):
        try:
            run()
        except llm_safety.LLMSafetyError:
            return
        assert False, "this ending must raise its safe code"

    usage = {"input_tokens": 15, "output_tokens": 5, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0}
    endings = {
        "gcap_s_bfail": lambda a: raises(
            lambda: llm_safety._bedrock_failed(a, "provider_rejected", usage=usage)),
        "gcap_s_cancel": lambda a: llm_safety._bedrock_cancelled(a, usage=usage),
        "gcap_s_ok": lambda a: llm_safety._settle_success(a, {"id": "r", "usage": usage}),
    }
    redis = get_connection()
    marker = uuid.uuid4().hex
    group = _group("settle")
    cases = [(f"{name}_{point}", ending, point == "after")
             for name, ending in endings.items() for point in ("before", "after")]
    llm_safety.set_group_caps(
        opts.admin, {feature: {"tokens_month": 100} for feature, _e, _a in cases},
        group_id=group.pk)
    now = int(time.time())
    try:
        for feature, ending, after in cases:
            # Cap 100, reserve 100; the provider reports 20.
            admission = _admission(redis, group.pk, feature, 100, "bedrock", marker)
            proxy = _RebuildAtRelease(
                redis, _token_rebuild(redis, feature, group.pk, now), after=after)
            admission["redis"] = proxy
            ending(admission)
            assert proxy.rebuilt == 1, f"{feature}: the ending must release its permit once"
            live = _counters(redis, feature, group.pk, now)[1]
            assert live >= 20, \
                f"{feature}: a counter rebuilt during settlement must keep the 20 tokens " \
                f"the call was charged, got {live}"
            try:
                _acquire(redis, feature, group.pk, 100, now, marker, provider="bedrock")
                assert False, \
                    f"{feature}: a 100-token call was admitted under a cap of 100 with " \
                    f"20 already charged"
            except llm_safety.LLMSafetyError as err:
                assert err.code == "group_cap_reached", \
                    f"{feature}: the next call must be group_cap_reached, got {err.code}"
    finally:
        _clear_group(redis, group.pk)
        _clear_marker(redis, marker)


@th.django_unit_test("a call that succeeds after repair marked it unknown is recorded at what it billed")
def test_late_success_after_repair_keeps_billed_usage(opts):
    from mojo.apps.account.models import LLMRequest
    from mojo.apps.account.services import llm_safety
    from mojo.helpers.redis import get_connection

    redis = get_connection()
    marker = uuid.uuid4().hex
    group = _group("late")
    feature = "gcap_late"
    llm_safety.set_group_caps(
        opts.admin, {feature: {"tokens_month": 300}, "gcap_late_cancel": {"tokens_month": 300}},
        group_id=group.pk)
    usage = {"input_tokens": 150, "output_tokens": 50, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0}
    now = int(time.time())
    try:
        admission = _admission(redis, group.pk, feature, 100, "bedrock", marker)
        row = _repair(admission["ledger"].pk, now)
        assert row.status == "unknown", f"repair_started must mark the row, got {row.status}"
        assert _counters(redis, feature, group.pk, now)[1] == 100, \
            "repair changes the ledger row only: the permit still holds the reservation"

        # The permit's lease outlives the call's timeout, so the late success
        # still settles it, once, at what the provider billed.
        response = llm_safety._settle_success(admission, {"id": "late", "usage": usage})
        assert response["model"] == "test-model", "a late success returns its response"
        row.refresh_from_db()
        billed = row.input_tokens + row.output_tokens + row.cache_read_input_tokens \
            + row.cache_creation_input_tokens
        assert (row.status, row.error_code, billed) == ("succeeded", "", 200), \
            f"the ledger must finish the row with the billed 200 tokens, got " \
            f"{row.status}/{row.error_code}/{billed}"
        assert _counters(redis, feature, group.pk, now)[1] == 200, \
            "the live counter must end at the billed usage, released exactly once"

        extra, seed = llm_safety._group_permit(redis, feature, group.pk, 0, now)
        redis.delete(*[key for key, _a, _c, _t in extra])
        seed()
        assert _counters(redis, feature, group.pk, now)[1] == 200, \
            "a counter rebuilt from the ledger must show the billed 200 tokens"
        assert llm_safety.group_usage(feature, group.pk, now=now)["tokens"] == 200, \
            "group_usage must show the billed 200 tokens"
        try:
            _acquire(redis, feature, group.pk, 200, now, marker, provider="bedrock")
            assert False, "a 200-token call was admitted with 200 of a 300 cap already billed"
        except llm_safety.LLMSafetyError as err:
            assert err.code == "group_cap_reached", \
                f"the next call must be group_cap_reached, got {err.code}"

        # A call with no group finishes the same way instead of failing.
        plain = _admission(redis, None, "gcap_late_plain", 100, "anthropic", marker)
        _repair(plain["ledger"].pk, now)
        llm_safety._settle_success(plain, {"id": "plain", "usage": usage})
        plain_row = LLMRequest.objects.get(pk=plain["ledger"].pk)
        assert (plain_row.status, plain_row.input_tokens) == ("succeeded", 150), \
            f"a late success with no group must be recorded too, got " \
            f"{plain_row.status}/{plain_row.input_tokens}"

        # A stream cancelled after repair keeps what it reported before the cancel.
        cancelled = _admission(redis, group.pk, "gcap_late_cancel", 100, "bedrock", marker)
        _repair(cancelled["ledger"].pk, now)
        llm_safety._bedrock_cancelled(cancelled, usage=usage)
        cancel_row = LLMRequest.objects.get(pk=cancelled["ledger"].pk)
        assert (cancel_row.status, cancel_row.error_code) == ("failed", "cancelled"), \
            f"a cancel after repair must finish the row, got " \
            f"{cancel_row.status}/{cancel_row.error_code}"
        cancel_usage = llm_safety.group_usage("gcap_late_cancel", group.pk, now=now)["tokens"]
        assert cancel_usage >= 200, \
            f"a rebuild must count the 200 tokens the cancelled stream reported, got " \
            f"{cancel_usage}"
    finally:
        _clear_group(redis, group.pk)
        _clear_marker(redis, marker)


@th.django_unit_test("a call billed above its reservation is never counted low by a rebuild while it settles")
def test_rebuild_during_overrun_settlement_never_counts_low(opts):
    from mojo.apps.account.services import llm_safety
    from mojo.helpers import embeddings
    from mojo.helpers.redis import get_connection

    def raises(run):
        try:
            run()
        except llm_safety.LLMSafetyError:
            return
        assert False, "this ending must raise its safe code"

    usage = {"input_tokens": 150, "output_tokens": 50, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0}
    endings = {
        "gcap_o_bfail": lambda a: raises(
            lambda: llm_safety._bedrock_failed(a, "provider_rejected", usage=usage)),
        "gcap_o_cancel": lambda a: llm_safety._bedrock_cancelled(a, usage=usage),
        "gcap_o_ok": lambda a: llm_safety._settle_success(a, {"id": "r", "usage": usage}),
    }
    redis = get_connection()
    marker = uuid.uuid4().hex
    group = _group("overrun")
    cases = [(f"{name}_{point}", ending, point == "after")
             for name, ending in endings.items() for point in ("before", "after")]
    embed_features = ["gcap_o_embed_before", "gcap_o_embed_after"]
    llm_safety.set_group_caps(
        opts.admin, {feature: {"tokens_month": 300}
                     for feature in [case[0] for case in cases] + embed_features},
        group_id=group.pk)
    now = int(time.time())
    try:
        for feature, ending, after in cases:
            # Cap 300, reserve 100; the provider reports 200.
            admission = _admission(redis, group.pk, feature, 100, "bedrock", marker)
            proxy = _RebuildAtRelease(
                redis, _token_rebuild(redis, feature, group.pk, now), after=after)
            admission["redis"] = proxy
            ending(admission)
            assert proxy.rebuilt == 1, f"{feature}: the ending must release its permit once"
            live = _counters(redis, feature, group.pk, now)[1]
            assert live >= 200, \
                f"{feature}: a counter rebuilt during settlement must keep the 200 tokens " \
                f"the provider billed, got {live}"
            try:
                _acquire(redis, feature, group.pk, 200, now, marker, provider="bedrock")
                assert False, \
                    f"{feature}: a 200-token call was admitted under a cap of 300 with " \
                    f"200 already billed"
            except llm_safety.LLMSafetyError as err:
                assert err.code == "group_cap_reached", \
                    f"{feature}: the next call must be group_cap_reached, got {err.code}"

        class Dense(embeddings.MockProvider):
            """Billed far above the length estimate, as dense scripts can be."""

            def embed_counted(self, texts):
                return self.embed(texts), 200

        for feature in embed_features:
            proxy = _RebuildAtRelease(
                redis, _token_rebuild(redis, feature, group.pk, now),
                after=feature.endswith("_after"))
            llm_safety.guarded_embed(
                Dense(), ["hello there", "general"], feature, group.pk, redis=proxy)
            assert proxy.rebuilt == 1, f"{feature}: the call must release its permit once"
            live = _counters(redis, feature, group.pk, now)[1]
            assert live >= 200, \
                f"{feature}: a counter rebuilt during settlement must keep the 200 tokens " \
                f"the provider counted, got {live}"
    finally:
        _clear_group(redis, group.pk)
        _clear_marker(redis, marker)
