"""Bad input may fail, but its incident must be kept, and it must not leave a
row nobody can read.

PostgreSQL refuses a NUL character, half a surrogate pair and an infinite number.
An incident copies the request body, so its own save failed on them too and the
error was never seen. JSON nested hundreds of levels deep did save, and then
every read or list with that row failed.
"""
import json
import uuid as _uuid

from testit import helpers as th
from testit.helpers import assert_true, assert_eq

PWORD = "ust##mojo99Input"
PREFIX = "ust_"


def _nested(depth):
    return '{"a": ' * depth + "1" + "}" * depth


@th.django_unit_setup()
def setup_unstorable_input(opts):
    from mojo.apps.account.models import User, Group
    Group.objects.filter(name__startswith=PREFIX).delete()
    User.objects.filter(username__startswith=PREFIX).delete()
    tag = _uuid.uuid4().hex[:8]
    user = User(username=f"{PREFIX}{tag}", email=f"{PREFIX}{tag}@example.com")
    user.save()
    user.is_email_verified = True
    user.is_superuser = True
    user.save_password(PWORD)
    user.save()
    opts.ust_username = user.username
    opts.ust_group_id = Group.objects.create(name=f"{PREFIX}{tag}", kind="organization").pk


@th.django_unit_test("an incident is saved whatever the request body holds")
def test_incident_saved(opts):
    from mojo.apps.incident import reporter
    from mojo.apps.incident.models import Event
    for label, body in (("NUL", {"name": "a\u0000b"}), ("surrogate", {"name": "a\ud800b"}),
                        ("infinite", {"n": float("inf"), "m": [float("nan")]})):
        category = f"{PREFIX}{_uuid.uuid4().hex[:12]}"
        reporter.record_event(f"bad {label}", category=category, group=None, request_data=body)
        try:
            event = Event.objects.filter(category=category).first()
            assert_true(event is not None, f"{label}: the incident must be saved")
            if "name" in body:
                assert_eq(event.metadata["request_data"], {"name": "ab"}, f"{label}: only the bad character goes")
        finally:
            Event.objects.filter(category=category).delete()


@th.django_unit_test("JSON nested too deeply to read back is refused, sent as JSON or as text")
def test_deep_json_refused(opts):
    from mojo.apps.account.models import Group
    from mojo.decorators.limits import clear_rate_limits
    clear_rate_limits(ip="127.0.0.1", key="login")
    assert_true(opts.client.login(opts.ust_username, PWORD), "the test superuser must log in")
    url = f"/api/group/{opts.ust_group_id}"
    headers = {"Content-Type": "application/json"}
    for depth in (201, 900):
        for value in (_nested(depth), json.dumps(_nested(depth))):
            resp = opts.client.post(url, data='{"metadata": %s}' % value, headers=headers)
            assert_true(resp.status_code >= 400, f"{depth} levels, {value[:3]}: must be refused, got {resp.status_code}")
    assert_eq(dict(Group.objects.get(pk=opts.ust_group_id).metadata), {}, "nothing refused may be saved")
    resp = opts.client.post(url, data='{"metadata": %s}' % json.dumps(_nested(200)), headers=headers)
    assert_eq(resp.status_code, 200, f"200 levels must save: {str(resp.response)[:200]}")
    assert_eq(opts.client.get(url).status_code, 200, "and must read back")
