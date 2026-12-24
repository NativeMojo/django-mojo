"""What the project's two settings still have to name before it takes live money."""
from testit import helpers as th


@th.django_unit_test("live money: what each of the two settings still has to name")
def test_missing(opts):
    from mojo.apps.billing.services import live
    five = {name: "sys.manage_users" for name in (
        "view_billing", "manage_billing", "record_payments", "refund_payments", "approve_money")}
    managers = {name: "sys.manage_users" for name in ("groups", "manage_groups", "users", "manage_users")}
    nine = {**five, **managers}
    members = f"MEMBER_PERMS_PROTECTION must name {', '.join(five)}"
    keys = f"APIKEY_PERMS_PROTECTION must name {', '.join(nine)}"

    def without(names, left_out):
        return {name: rule for name, rule in names.items() if name != left_out}
    cases = [
        ("nothing is set", ({}, {}), [members, keys]),
        ("only the one for members", (five, {}), [keys]),
        ("only the one for keys", ({}, nine), [members]),
        ("one that cannot be read", (five, None), [keys]),
        ("keys name only the five", (five, five), [f"APIKEY_PERMS_PROTECTION must name {', '.join(managers)}"]),
        ("both are complete", (five, nine), []),
        ("the project chose another rule", ({**five, "view_billing": ["manage_group"]}, nine), [])]
    cases += [(f"keys leave out {name}", (five, without(nine, name)), [f"APIKEY_PERMS_PROTECTION must name {name}"])
              for name in nine]
    cases += [(f"members leave out {name}", (without(five, name), nine), [f"MEMBER_PERMS_PROTECTION must name {name}"])
              for name in five]
    for why, maps, expected in cases:
        assert live.missing(*maps) == expected, f"{why}: {live.missing(*maps)}"


@th.django_unit_test("live money: it is on, unless the settings file says no")
def test_off_switch(opts):
    from mojo.apps.billing.services import live
    from mojo.helpers.settings.helper import SettingsHelper
    assert live.is_on(SettingsHelper({})) is True, "a project does nothing to turn it on"
    for value, expected in ((True, True), ("true", True), ("1", True), (1, True), (False, False), ("false", False),
                            ("off", False), ("0", False), (0, False), ("", False), (None, False), ("Flase", False)):
        found = live.is_on(SettingsHelper({"BILLING_LIVE_ENABLED": value}))
        assert found is expected, f"{value!r} is {found}: what cannot be read as yes must not charge anyone"


@th.django_unit_test("live money: every staff permission of a customer's records is one of them")
def test_names(opts):
    from django.apps import apps
    from mojo.apps.billing.services import live
    used = set()
    for model in apps.get_app_config("billing").get_models():
        meta = getattr(model, "RestMeta", None)
        for name in dir(meta) if meta else ():
            if name.endswith("_PERMS"):
                used.update(getattr(meta, name) or ())
    # Only a global permission reaches the records of the business itself.
    assert used - {"configure_billing"} == set(live.GUARDED), f"in RestMeta: {sorted(used)}"
