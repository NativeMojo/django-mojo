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
