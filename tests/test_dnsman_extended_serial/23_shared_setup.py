"""Split out of tests/test_dnsman/23_shared_setup.py (maestro #13081).

These two tests prove "nothing was written" by counting every AcmeAccount,
AcmeDelegation, Certificate (and Job) row in the installation. Other suites
legitimately create and delete those rows while the parallel pool runs, so the
counts only mean something when no other test is running. The assertions are
unchanged; see the source module's docstring.
"""
TESTIT_TIER = "extended"

from testit import helpers as th

from tests.test_dnsman._shared_setup_fakes import caught, fixture


@th.django_unit_test("plan and failed preflight preserve all local state and do no writes")
def test_plan_is_readonly(opts):
    from mojo.apps.dnsman.models import AcmeAccount, AcmeDelegation, Certificate
    from mojo.apps.jobs.models import Job
    from mojo.apps.dnsman.services import delegation_setup as setup
    env = fixture()
    try:
        counts = lambda: [m.objects.count() for m in (AcmeAccount, AcmeDelegation, Certificate, Job)]
        before = counts()
        group_uuid = env.group.uuid
        result = setup.plan(env.target, client=env.hub)
        env.group.refresh_from_db()
        assert counts() == before and env.group.uuid == group_uuid, "plan must not create rows or lazily assign a tenant UUID"
        assert result["connection"] is None and result["connection_request"] is None, "unprepared plan must not invent a client ref"
        assert all(call[0] in ("capabilities", "lookup") for call in env.hub.calls), "readiness must use read-only own-consumer I/O"
        for status, expected in ((404, "hub_unsupported"), (403, "hub_unauthorized"), (503, "hub_unavailable")):
            env.hub.problem = status
            error = caught(expected, lambda: setup.connect(env.target, env.hub.target, client=env.hub))
            assert error.status == 503 and counts() == before, "failed preflight must leave the direct route unchanged"
    finally:
        env.domain.delete()


@th.django_unit_test("REST returns exact readiness and normal safe prerequisite envelopes without writes")
def test_rest_readiness_and_prerequisite_envelope(opts):
    from mojo.apps.dnsman.models import AcmeAccount, AcmeDelegation, Certificate
    from tests.test_dnsman._helpers import make_group_member, login
    env = fixture()
    user = None
    try:
        user, email, password, _group = make_group_member(["manage_dns"], group=env.group)
        login(opts, email, password)
        before = [model.objects.count() for model in (AcmeAccount, AcmeDelegation, Certificate)]
        result = opts.client.get(f"/api/dnsman/delegation/plan?domain={env.domain.pk}")
        assert result.status_code == 200 and result.response.data.version == 1, "authorized REST plan must expose the shared versioned serializer"
        assert result.response.data.hub.state == "unconfigured", "a test deployment without static hub access must report unconfigured"
        connect = opts.client.post("/api/dnsman/delegation/connect", dict(domain=env.domain.pk, allocation_ref=env.hub.target))
        assert connect.status_code == 503 and connect.response.error_code == "hub_unconfigured" and connect.response.data.version == 1, "explicit action prerequisite failure must use normal false envelope with Readiness"
        forged = opts.client.post("/api/dnsman/delegation/request", dict(delegation=1, force=True, api_key="fake-do-not-echo"))
        assert forged.status_code == 400 and "fake-do-not-echo" not in str(forged.response), "forged mutation inputs must fail shape validation without credential reflection"
        giant_id = opts.client.get("/api/dnsman/delegation/plan?domain=" + "9" * 5000)
        giant_size = opts.client.get("/api/dnsman/delegation/group-choice?size=" + "9" * 5000)
        assert giant_id.status_code == giant_size.status_code == 400, "oversized integer shapes must be bounded 400 errors before conversion or remote I/O"
        assert [model.objects.count() for model in (AcmeAccount, AcmeDelegation, Certificate)] == before, "read/configuration refusal must leave all local account/connection/certificate counts unchanged"
    finally:
        if user is not None:
            user.delete()
        env.domain.delete()
