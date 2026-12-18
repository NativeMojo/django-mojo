"""A job key must fit the column it is stored in (maestro #7480).

`publish(broadcast=True, idempotency_key=key)` gives each live runner its own
job keyed `key:runner_id`. Both halves can be 64 characters, so that text could
overflow the 64-character `Job.idempotency_key` column, fail the insert part-way
through the fan-out and leave the runners later in the list with nothing.

The per-runner key now keeps its exact form when it fits and otherwise becomes
the SHA-256 digest of the same text (the rule #7270 uses for webhook fan-out),
and a caller key that could never be stored is refused before any write.

No patches here: the helper is pure, and the refusal happens before the
roster, the channel gate or the database are touched.
"""

from testit import helpers as th


# Test-owned and box-direct ('-engine'), so no success path could ever publish
# to the shared 'default' queue another module asserts on (#5957).
CH = "t7480-limit-engine"


@th.django_unit_test("runner key: exact when it fits, SHA-256 digest when it does not")
def test_runner_idempotency_key_rule(opts):
    import hashlib
    from mojo.apps.jobs import runner_idempotency_key, IDEMPOTENCY_KEY_MAX_LEN

    short = runner_idempotency_key("k7480", "t7480a-engine")
    assert short == "k7480:t7480a-engine", (
        f"a key that fits must keep today's exact form, got {short!r}")

    # Exactly at the limit still keeps the exact form.
    runner = "r" * (IDEMPOTENCY_KEY_MAX_LEN - len("k:"))
    at_limit = runner_idempotency_key("k", runner)
    assert at_limit == f"k:{runner}" and len(at_limit) == IDEMPOTENCY_KEY_MAX_LEN, (
        f"a {IDEMPOTENCY_KEY_MAX_LEN}-character key must stay exact, got "
        f"{len(at_limit)} characters: {at_limit!r}")

    long_runner = "t7480z" + "x" * 51 + "-engine"
    text = f"k7480-broadcast:{long_runner}"
    assert len(text) > IDEMPOTENCY_KEY_MAX_LEN, "fixture must overflow"
    digest = runner_idempotency_key("k7480-broadcast", long_runner)
    assert digest == hashlib.sha256(text.encode("utf-8")).hexdigest(), (
        f"an overlong key must be the SHA-256 hex digest of the same text, "
        f"got {digest!r}")
    assert len(digest) == IDEMPOTENCY_KEY_MAX_LEN, (
        f"the digest must fit the column exactly, got {len(digest)} characters")
    assert ":" not in digest, (
        "a digest must never look like an exact key, or the two forms could collide")

    again = runner_idempotency_key("k7480-broadcast", long_runner)
    assert again == digest, (
        "the per-runner key must be deterministic, or a retry would not de-duplicate")


@th.django_unit_test("the key limit matches the Job.idempotency_key column")
def test_key_limit_matches_column(opts):
    from mojo.apps.jobs import IDEMPOTENCY_KEY_MAX_LEN
    from mojo.apps.jobs.models import Job

    width = Job._meta.get_field("idempotency_key").max_length
    assert IDEMPOTENCY_KEY_MAX_LEN == width, (
        f"IDEMPOTENCY_KEY_MAX_LEN is {IDEMPOTENCY_KEY_MAX_LEN} but the column "
        f"holds {width}; the two must move together")


@th.django_unit_test("an overlong caller key is refused before any write")
def test_overlong_key_refused(opts):
    from mojo.apps import jobs
    from mojo.apps.jobs.models import Job

    key = "k" * (jobs.IDEMPOTENCY_KEY_MAX_LEN + 1)
    Job.objects.filter(idempotency_key=key).delete()
    before = Job.objects.filter(channel=CH).count()

    raised = None
    try:
        jobs.publish("mojo.apps.jobs.examples.sample_jobs.send_email",
                     {"n": 1}, channel=CH, idempotency_key=key)
    except ValueError as err:
        raised = err
    finally:
        created = Job.objects.filter(channel=CH).count() - before
        Job.objects.filter(channel=CH).delete()

    assert raised is not None, (
        "a key longer than the column must raise ValueError up front instead "
        "of failing the insert")
    assert str(jobs.IDEMPOTENCY_KEY_MAX_LEN) in str(raised), (
        f"the error should state the limit, got {raised!r}")
    assert created == 0, f"a refused publish wrote {created} job row(s)"
    assert not Job.objects.filter(idempotency_key=key).exists(), (
        "no row may carry the refused key")


@th.django_unit_test("an overlong caller key is refused on the broadcast path too")
def test_overlong_key_refused_on_broadcast(opts):
    from mojo.apps import jobs
    from mojo.apps.jobs.models import Job

    key = "b" * (jobs.IDEMPOTENCY_KEY_MAX_LEN + 1)
    Job.objects.filter(idempotency_key=key).delete()
    Job.objects.filter(channel=CH).delete()

    raised = None
    try:
        jobs.publish("mojo.apps.jobs.examples.sample_jobs.send_email",
                     {"n": 2}, channel=CH, broadcast=True,
                     idempotency_key=key)
    except Exception as err:
        raised = err
    finally:
        created = Job.objects.filter(channel=CH).count()
        Job.objects.filter(channel=CH).delete()

    assert isinstance(raised, ValueError), (
        f"a broadcast with an overlong key must raise ValueError before the "
        f"fan-out, got {type(raised).__name__ if raised else 'no error'}: {raised!r}")
    assert not Job.objects.filter(idempotency_key=key).exists(), (
        "no row may carry the refused key")
    assert not Job.objects.filter(idempotency_key__startswith=key).exists(), (
        "the fan-out must not have started: a per-runner row exists")
    assert created == 0, f"a refused broadcast wrote {created} job row(s)"
