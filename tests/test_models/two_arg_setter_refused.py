"""#7478: a body key whose `set_<key>` setter needs two values is refused with 400.

`on_rest_save_field` calls `set_<key>(value)` with one value. Several models
define a two-argument method of that name (`Group.set_protected_metadata`,
`MojoSecrets.set_secret`, `PhoneConfig.set_twilio_credentials`, ...), so a body
carrying that key raised a TypeError and the request returned a 500, possibly
after earlier keys in the body were already applied. The save now checks every
setter's arity before anything is applied and refuses such a key with a 400
that names it.
"""
import json
import uuid as _uuid

from testit import helpers as th
from testit.helpers import assert_true, assert_eq

TESTIT_TIER = "core"

IP = "127.0.0.1"
PWORD = "tas##mojo99Setter"
PREFIX = "tas_"


def _login(opts):
    from mojo.decorators.limits import clear_rate_limits
    clear_rate_limits(ip=IP, key="login")
    assert_true(opts.client.login(opts.tas_username, PWORD), "the test superuser must log in")


def _assert_refused(resp, key, label):
    assert_eq(resp.status_code, 400, f"{label}: expected 400, got {resp.status_code}: {resp.response}")
    text = str(resp.response.get("error", ""))
    assert_true(f"'{key}'" in text, f"{label}: the error must name {key!r}: {resp.response}")


def _clear():
    from mojo.apps.account.models import User, Group
    from mojo.apps.phonehub.models import PhoneConfig
    from mojo.apps.dnsman.models import DnsCredential
    DnsCredential.objects.filter(name__startswith=PREFIX).delete()
    PhoneConfig.objects.filter(name__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    User.objects.filter(username__startswith=PREFIX).delete()


@th.django_unit_setup()
def setup_two_arg_setter_refused(opts):
    from mojo.apps.account.models import User, Group
    from mojo.apps.phonehub.models import PhoneConfig
    from mojo.apps.dnsman.models import DnsCredential
    _clear()
    tag = _uuid.uuid4().hex[:8]
    user = User(username=f"{PREFIX}root_{tag}", email=f"{PREFIX}root_{tag}@example.com")
    user.save()
    user.is_email_verified = True
    user.is_superuser = True
    user.save_password(PWORD)
    user.save()
    opts.tas_username = user.username
    opts.tas_user_id = user.pk
    group = Group.objects.create(name=f"{PREFIX}group_{tag}", kind="organization")
    opts.tas_group_id = group.pk
    opts.tas_group_name = group.name
    phone = PhoneConfig(name=f"{PREFIX}phone_{tag}", group=group)
    phone.save()
    opts.tas_phone_id = phone.pk
    cred = DnsCredential(name=f"{PREFIX}cred_{tag}", group=group, is_active=False, verified=False)
    cred.save()
    opts.tas_cred_id = cred.pk


@th.django_unit_test("a. Group protected_metadata is refused, and nothing earlier in the body applies")
def test_group_protected_metadata(opts):
    from mojo.apps.account.models import Group
    _login(opts)
    resp = opts.client.post(f"/api/group/{opts.tas_group_id}", {
        "name": f"{PREFIX}renamed", "protected_metadata": {"tier": "gold"}})
    _assert_refused(resp, "protected_metadata", "group protected_metadata")
    group = Group.objects.get(pk=opts.tas_group_id)
    assert_eq(group.name, opts.tas_group_name, "the name earlier in the body must not be saved")
    assert_true("tier" not in json.dumps(group.metadata or {}), "protected metadata must not be written")


@th.django_unit_test("b. Group secret is refused and stored secrets stay unchanged")
def test_group_secret(opts):
    from mojo.apps.account.models import Group
    before = Group.objects.filter(pk=opts.tas_group_id).values_list("mojo_secrets", flat=True).first()
    _login(opts)
    resp = opts.client.post(f"/api/group/{opts.tas_group_id}", {"secret": "tas-secret-value"})
    _assert_refused(resp, "secret", "group secret")
    after = Group.objects.filter(pk=opts.tas_group_id).values_list("mojo_secrets", flat=True).first()
    assert_eq(after, before, "stored secrets must be unchanged")
    assert_true("tas-secret-value" not in json.dumps(resp.response), "the value must not be echoed")


@th.django_unit_test("c. PhoneConfig twilio_credentials is refused; twilio_account_sid still saves")
def test_phone_config(opts):
    from mojo.apps.phonehub.models import PhoneConfig
    _login(opts)
    resp = opts.client.post(f"/api/phonehub/config/{opts.tas_phone_id}",
                            {"twilio_credentials": {"sid": "AC1", "token": "t"}})
    _assert_refused(resp, "twilio_credentials", "phone twilio_credentials")
    resp = opts.client.post(f"/api/phonehub/config/{opts.tas_phone_id}",
                            {"twilio_account_sid": "ACtas123"})
    assert_eq(resp.status_code, 200, f"a one-value setter must still save: {resp.response}")
    phone = PhoneConfig.objects.get(pk=opts.tas_phone_id)
    assert_eq(phone.get_twilio_account_sid(), "ACtas123", "the one-value setter must have stored the sid")


@th.django_unit_test("d. DnsCredential credentials is refused")
def test_dns_credential(opts):
    _login(opts)
    resp = opts.client.post(f"/api/dnsman/credential/{opts.tas_cred_id}",
                            {"credentials": {"api_key": "k", "api_secret": "s"}})
    _assert_refused(resp, "credentials", "dns credentials")


@th.django_unit_test("e. every model's two-value set_<key> is refused before anything applies")
def test_sweep_every_model(opts):
    import inspect
    from django.apps import apps
    from mojo import errors as me
    from mojo.models import MojoModel

    checked = 0
    for model in apps.get_models():
        if not issubclass(model, MojoModel) or model._meta.abstract:
            continue
        try:
            instance = model()
        except Exception:
            continue
        no_save = instance.get_no_save_fields()
        actions = instance.get_rest_meta_prop("POST_SAVE_ACTIONS", ["action"])
        for name in dir(model):
            if not name.startswith("set_"):
                continue
            setter = getattr(instance, name, None)
            if not callable(setter):
                continue
            try:
                signature = inspect.signature(setter)
            except (TypeError, ValueError):
                continue
            try:
                signature.bind("x")
                continue
            except TypeError:
                pass
            key = name[len("set_"):]
            if instance._rest_save_disposition(key, "x", no_save, actions) != "field":
                continue
            try:
                instance._rest_refuse_unsettable_keys({key: "x"}, no_save, actions)
            except me.ValueException as exc:
                assert_true(f"'{key}'" in str(exc.reason), f"{model.__name__}.{key}: the error must name the key")
            else:
                assert False, f"{model.__name__}.{name} needs two values and must be refused"
            checked += 1
    assert_true(checked >= 12, f"the sweep must reach the known two-value setters, reached {checked}")


@th.django_unit_test("f. File set_metadata (one value with a default) is not refused")
def test_file_metadata_still_allowed(opts):
    from mojo.apps.fileman.models import File
    instance = File()
    no_save = instance.get_no_save_fields()
    actions = instance.get_rest_meta_prop("POST_SAVE_ACTIONS", ["action"])
    instance._rest_refuse_unsettable_keys({"metadata": {"a": 1}}, no_save, actions)


@th.django_unit_test("g. a batch row with a two-value key gets an error naming the key")
def test_batch_row_error(opts):
    # Each batch row runs instance.update_from_dict(item) and reports str(e)
    # as its row error (on_rest_handle_batch). Call that row step directly:
    # enabling CAN_BATCH on a shared model would patch production state.
    from mojo import errors as me
    from mojo.apps.account.models import Group
    group = Group.objects.get(pk=opts.tas_group_id)
    try:
        group.update_from_dict({"secret": "x"})
    except me.ValueException as exc:
        assert_true("'secret' cannot be saved" in str(exc),
                    f"the row error must name the key, not a TypeError: {exc}")
    except TypeError as exc:
        assert False, f"a batch row must not fail with a TypeError: {exc}"
    else:
        assert False, "the row must be refused"


@th.django_unit_test("h. cleanup")
def test_cleanup(opts):
    _clear()
    from mojo.apps.account.models import Group
    assert_true(not Group.objects.filter(name__startswith=PREFIX).exists(), "test rows must be removed")
