"""LLM_GROUP_CAPS has one writer (maestro #12678).

The per-group monthly AI cap is a protected setting: only a live system
administrator, through llm_safety.set_group_caps, may write it, in either
scope. A group member holding manage_settings in their own group must not be
able to lift their own cap through Setting.set, save() or delete() (the REST
refusal is in tests/test_account_admin_extended_serial, because a REST write
to /api/settings is held to the opt-in packages).

Test-owned groups and group-scoped rows only: the install-wide row is never
written here.
"""
import json
import uuid

from testit import helpers as th

PREFIX = "lgcs_"
PASSWORD = "Lgcs##cap99"
KEY = "LLM_GROUP_CAPS"


def _user(name, **attrs):
    from mojo.apps.account.models import User
    email = f"{PREFIX}{name}@account.test"
    user = User.objects.create_user(username=email, email=email, password=PASSWORD)
    user.is_active = True
    for field, value in attrs.items():
        setattr(user, field, value)
    user.save()
    return user


def _group(label):
    from mojo.apps.account.models import Group
    return Group.objects.create(
        name=f"{PREFIX}{label}_{uuid.uuid4().hex[:8]}", kind="organization",
        is_active=True)


@th.django_unit_setup()
def setup_llm_group_caps_setting(opts):
    from mojo.apps.account.models import Group, GroupMember, Setting, User

    groups = Group.objects.filter(name__startswith=PREFIX)
    # Queryset deletes skip the model guard on purpose: these rows are
    # test-owned, and save()/delete() refusing them is what is under test.
    Setting.objects.filter(key=KEY, group__in=groups).delete()
    groups.delete()
    User.objects.filter(email__startswith=PREFIX).delete()
    opts.admin = _user("admin", is_superuser=True)
    opts.manager = _user("manager")
    opts.group = _group("own")
    opts.group.add_member(opts.manager)
    member = GroupMember.objects.get(group=opts.group, user=opts.manager)
    member.add_permission("manage_settings")
    opts.manager.add_permission("manage_settings")


@th.django_unit_test("LLM_GROUP_CAPS is registered protected, with its one writer")
def test_group_caps_key_is_protected(opts):
    from mojo.apps.account.services import admin_settings, llm_safety, system_settings

    assert llm_safety.GROUP_CAPS_KEY == KEY, "the cap key must be LLM_GROUP_CAPS"
    assert system_settings.is_protected_setting(KEY), \
        "LLM_GROUP_CAPS must be a registered protected setting"
    assert KEY in admin_settings.PROTECTED_WRITER_KEYS, \
        "the dedicated writer must be allowed to pass the protected guard"


@th.django_unit_test("only a system administrator writes a group's caps")
def test_set_group_caps_requires_system_admin(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import Setting, User
    from mojo.apps.account.services import llm_safety

    caps = {"lgcs_chat": {"requests_month": 10}}
    for actor in (opts.manager, None, User(username="unsaved")):
        try:
            llm_safety.set_group_caps(actor, caps, group_id=opts.group.pk)
            assert False, f"set_group_caps let {actor!r} write a group's cap"
        except merrors.PermissionDeniedException:
            pass
    assert not Setting.objects.filter(key=KEY, group=opts.group).exists(), \
        "a refused writer must not create the cap row"

    clean = llm_safety.set_group_caps(opts.admin, caps, group_id=opts.group.pk)
    assert clean == caps, f"the writer must return the clean value, got {clean}"
    row = Setting.objects.get(key=KEY, group=opts.group)
    assert json.loads(row.value) == caps, f"the row must hold the caps, got {row.value!r}"
    llm_safety.set_group_caps(opts.admin, {}, group_id=opts.group.pk)
    row = Setting.objects.get(key=KEY, group=opts.group)
    assert json.loads(row.value) == {}, \
        f"clearing a group's caps writes {{}} to the same row, got {row.value!r}"
    assert Setting.objects.filter(key=KEY, group=opts.group).count() == 1, \
        "the writer must update the group's one row, never add a second"


@th.django_unit_test("set_group_caps refuses a malformed cap or an unknown group")
def test_set_group_caps_validates(opts):
    from mojo import errors as merrors
    from mojo.apps.account.services import llm_safety

    target = _group("validate")
    bad_caps = (
        "not json", [], {"lgcs_chat": {"requests_month": True}},
        {"lgcs_chat": {"requests_month": -1}}, {"lgcs_chat": {}},
        {"lgcs_chat": {"dollars_month": 5}}, {"Lgcs": {"requests_month": 1}},
        {"lgcs_chat": {"tokens_month": 2 ** 53}}, {"lgcs_chat": 5})
    for caps in bad_caps:
        try:
            llm_safety.set_group_caps(opts.admin, caps, group_id=target.pk)
            assert False, f"set_group_caps accepted the malformed cap {caps!r}"
        except merrors.ValueException:
            pass
    for group_id in (True, "5", 0, -1, 2 ** 62):
        try:
            llm_safety.set_group_caps(
                opts.admin, {"lgcs_chat": {"requests_month": 1}}, group_id=group_id)
            assert False, f"set_group_caps accepted group_id={group_id!r}"
        except merrors.ValueException:
            pass
    clean = llm_safety.set_group_caps(
        opts.admin, json.dumps({"lgcs_chat": {"tokens_month": 0}}), group_id=target.pk)
    assert clean == {"lgcs_chat": {"tokens_month": 0}}, \
        f"a JSON string must be accepted and a zero cap is valid, got {clean}"


@th.django_unit_test("a group manager cannot write their own group's cap through the model")
def test_generic_writers_refuse_group_caps(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import Setting
    from mojo.apps.account.services import llm_safety

    fresh = _group("fresh")
    lifted = json.dumps({"lgcs_chat": {"requests_month": 999999}})
    for write in (
            lambda: Setting.set(KEY, lifted, group=fresh),
            lambda: Setting(key=KEY, value=lifted, group=fresh).save()):
        try:
            write()
            assert False, "a generic writer created a group's cap row"
        except merrors.PermissionDeniedException:
            pass
    assert not Setting.objects.filter(key=KEY, group=fresh).exists(), \
        "a refused create must leave no row"

    llm_safety.set_group_caps(
        opts.admin, {"lgcs_chat": {"requests_month": 3}}, group_id=opts.group.pk)
    row = Setting.objects.get(key=KEY, group=opts.group)
    row.value = lifted
    attempts = (
        ("save()", row.save),
        ("delete()", row.delete),
        ("Setting.set", lambda: Setting.set(KEY, lifted, group=opts.group)),
        ("Setting.remove", lambda: Setting.remove(KEY, group=opts.group)),
    )
    for label, write in attempts:
        try:
            write()
            assert False, f"{label} changed a group's cap row"
        except merrors.PermissionDeniedException:
            pass
    stored = Setting.objects.get(key=KEY, group=opts.group)
    assert json.loads(stored.value) == {"lgcs_chat": {"requests_month": 3}}, \
        f"every refused write must leave the cap as the admin set it, got {stored.value!r}"

    other = Setting(key="LGCS_PLAIN", value="1", group=opts.group)
    other.save()
    other.key = KEY
    try:
        other.save()
        assert False, "renaming a group's row into LLM_GROUP_CAPS was allowed"
    except merrors.PermissionDeniedException:
        pass
    assert Setting.objects.get(pk=other.pk).key == "LGCS_PLAIN", \
        "a refused rename must leave the row's key alone"
    Setting.objects.filter(pk=other.pk, key="LGCS_PLAIN").delete()


@th.django_unit_test("the install-wide cap row refuses the generic writers too")
def test_install_row_refuses_generic_writers(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import Setting

    lifted = json.dumps({"lgcs_chat": {"requests_month": 999999}})
    # Refused before anything is written; the install row is never touched.
    for label, write in (
            ("Setting.set", lambda: Setting.set(KEY, lifted)),
            ("save()", lambda: Setting(key=KEY, value=lifted).save()),
            ("delete()", lambda: Setting(key=KEY, value=lifted).delete())):
        try:
            write()
            assert False, f"{label} was allowed on the install-wide cap row"
        except merrors.PermissionDeniedException:
            pass
