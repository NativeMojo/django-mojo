"""#6365 regression: a group's metadata must stay an object.

Bug: a REST save stored a non-object (0, false, [], "", null, or a JSON string
that parses to one) as the group's whole `metadata`. The pre-save check read
`(self.metadata or {})`, so a falsy value passed it, and readers that expect a
dictionary (`Group.timezone`, `short_name`) then raised.

Fix: Group refuses a non-object metadata with a 400 before anything is stored,
and its own readers treat a stored non-object (an older bad row) as empty.

Every case is posted by a group-confined ApiKey holding manage_group, the
group-manager credential, onto a group without a protected subtree. Style
mirrors test_group_protected_metadata.py.
"""
import uuid as _uuid
from testit import helpers as th


ORIGINAL = {"timezone": "America/New_York", "short_name": "MT", "motto": "original"}
BAD_VALUES = [0, False, [], "", None, "[]", "0"]


def _key_auth(opts, token):
    opts.client.logout()
    opts.client.bearer = "apikey"
    opts.client.access_token = token
    opts.client.is_authenticated = True


def _stored(group_id):
    from mojo.apps.account.models import Group
    return Group.objects.filter(pk=group_id).values_list("metadata", flat=True).first()


def _reset(group_id):
    from mojo.apps.account.models import Group
    Group.objects.filter(pk=group_id).update(metadata=dict(ORIGINAL))


@th.django_unit_setup()
def setup_group_metadata_types(opts):
    from mojo.apps.account.models import Group, ApiKey

    ApiKey.objects.filter(name__startswith="grpmdtype_key_").delete()
    Group.objects.filter(name__startswith="grpmdtype_grp_").delete()

    tag = _uuid.uuid4().hex[:8]
    grp = Group.objects.create(
        name=f"grpmdtype_grp_{tag}", kind="organization", is_active=True,
        metadata=dict(ORIGINAL))
    opts.grp_id = grp.pk
    _, opts.token = ApiKey.create_for_group(
        group=grp, name=f"grpmdtype_key_{tag}", permissions={"manage_group": True})


@th.django_unit_test("#6365: each non-object metadata is refused with a 400 and nothing is stored")
def test_non_object_metadata_refused(opts):
    _key_auth(opts, opts.token)
    results = []
    try:
        for value in BAD_VALUES:
            _reset(opts.grp_id)
            before = _stored(opts.grp_id)
            resp = opts.client.post(f"/api/group/{opts.grp_id}", {"metadata": value})
            after = _stored(opts.grp_id)
            body = opts.client.last_response.body
            results.append((value, resp.status_code, str(body)[:160], after))
            print(f"    metadata={value!r}: status={resp.status_code} stored={after!r} body={str(body)[:160]}")
        for value, status, body, after in results:
            assert status == 400, f"metadata={value!r} must be refused with 400, got {status}: {body}"
            assert "metadata must be an object" in body, \
                f"metadata={value!r}: the error must name the field: {body}"
            assert after == ORIGINAL, f"metadata={value!r}: stored metadata changed to {after!r}"
    finally:
        opts.client.logout()
        _reset(opts.grp_id)


@th.django_unit_test("#6365: settings still read after a refused save")
def test_settings_after_refusal(opts):
    from mojo.apps.account.models import Group
    _key_auth(opts, opts.token)
    try:
        _reset(opts.grp_id)
        opts.client.post(f"/api/group/{opts.grp_id}", {"metadata": []})
        grp = Group.objects.get(pk=opts.grp_id)
        assert grp.timezone == "America/New_York", f"timezone after a refused save: {grp.timezone!r}"
        assert grp.get_metadata_value("short_name") == "MT", "get_metadata_value after a refused save"
    finally:
        opts.client.logout()
        _reset(opts.grp_id)


@th.django_unit_test("#6365: a valid object still merges with the existing keys")
def test_object_still_merges(opts):
    _key_auth(opts, opts.token)
    try:
        _reset(opts.grp_id)
        resp = opts.client.post(f"/api/group/{opts.grp_id}", {"metadata": {"new_key": 1}})
        assert resp.status_code == 200, f"a valid object must save: {resp.status_code} {opts.client.last_response.body}"
        stored = _stored(opts.grp_id)
        assert stored == dict(ORIGINAL, new_key=1), f"old and new keys must both be present: {stored!r}"
        resp = opts.client.post(f"/api/group/{opts.grp_id}", {"metadata": '{"from_string": 2}'})
        assert resp.status_code == 200, f"a JSON string object must still save: {resp.status_code}"
        assert _stored(opts.grp_id).get("from_string") == 2, "a JSON string object merges"
    finally:
        opts.client.logout()
        _reset(opts.grp_id)


@th.django_unit_test("#6365: a row already holding a non-object reads as empty and a valid save repairs it")
def test_existing_bad_row(opts):
    from mojo.apps.account.models import Group
    _key_auth(opts, opts.token)
    try:
        for bad in ([], 0, False, ""):
            Group.objects.filter(pk=opts.grp_id).update(metadata=bad)
            grp = Group.objects.get(pk=opts.grp_id)
            assert grp.timezone == "America/Los_Angeles", f"stored {bad!r}: timezone must fall back, got {grp.timezone!r}"
            assert grp.short_name == "", f"stored {bad!r}: short_name must fall back"
            assert grp.get_metadata_value("timezone") is None, f"stored {bad!r}: get_metadata_value"
        Group.objects.filter(pk=opts.grp_id).update(metadata=[])
        resp = opts.client.post(f"/api/group/{opts.grp_id}", {"metadata": {"timezone": "UTC"}})
        assert resp.status_code == 200, f"a valid save onto a bad row: {resp.status_code} {opts.client.last_response.body}"
        assert _stored(opts.grp_id) == {"timezone": "UTC"}, f"the row is repaired: {_stored(opts.grp_id)!r}"
    finally:
        opts.client.logout()
        _reset(opts.grp_id)
