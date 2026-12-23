"""Which staff permissions the project still has to name before it takes live money."""
from testit import helpers as th


@th.django_unit_test("live money: both settings must name each staff permission")
def test_missing(opts):
    from mojo.apps.billing.services import live
    everything = {name: "sys.manage_users" for name in live.GUARDED}
    fewer = {name: rule for name, rule in everything.items() if name != "record_payments"}
    for why, maps, expected in (
            ("nothing is set", ({}, {}), list(live.GUARDED)),
            ("only the one for members", (everything, {}), list(live.GUARDED)),
            ("only the one for keys", ({}, everything), list(live.GUARDED)),
            ("one that cannot be read", (everything, None), list(live.GUARDED)),
            ("one permission is left out", (everything, fewer), ["record_payments"]),
            ("each is in both", (everything, everything), []),
            ("the project chose another rule", ({**everything, "view_billing": ["manage_group"]}, everything), [])):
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
