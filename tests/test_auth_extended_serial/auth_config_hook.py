"""AUTH_CONFIG_RESOLVED_HOOK — a deployment's own pins on the auth config (#11281).

The setting is file-only, so these tests set it on django.conf.settings in this
process and restore it. The live server never sees it.
"""
from testit import helpers as th
from testit.helpers import assert_true, assert_eq

_SENTINEL = object()
_HERE = "tests.test_auth_extended_serial.auth_config_hook"
GROUP_NAME = "ach-hook-group"
GROUP_THEME = {"app_title": "Hooked", "api_base": "https://group.example",
               "custom_css_url": "https://group.example/x.css",
               "terms_url": "https://group.example/terms"}

CALLS = []


def _calls():
    """The list the hook writes to. The runner loads this file under another
    module name than the dotted path the setting names."""
    import importlib
    return importlib.import_module(_HERE).CALLS


def hook_pins(*, config, group, request):
    CALLS.append((config, group, request))
    return {"theme": {"api_base": "", "custom_css_url": ""}}


def hook_mutates_only(*, config, group, request):
    config["theme"]["api_base"] = "https://mutated.example"
    return None


def hook_raises(*, config, group, request):
    raise RuntimeError("boom")


def hook_returns_text(*, config, group, request):
    return "https://nope.example"


def hook_breaks_theme(*, config, group, request):
    return {"theme": None}


class _hook:
    """Point the setting at `path` (None: unset) for one block."""

    def __init__(self, path):
        self.path = path

    def _put(self, value):
        from django.conf import settings as dj_settings
        if value is _SENTINEL:
            if hasattr(dj_settings, "AUTH_CONFIG_RESOLVED_HOOK"):
                delattr(dj_settings, "AUTH_CONFIG_RESOLVED_HOOK")
        else:
            dj_settings.AUTH_CONFIG_RESOLVED_HOOK = value

    def __enter__(self):
        from django.conf import settings as dj_settings
        from mojo.apps.account.services import auth_config as ac
        self.orig = getattr(dj_settings, "AUTH_CONFIG_RESOLVED_HOOK", _SENTINEL)
        ac._HOOK_CACHE.clear()
        ac._HOOK_FAILURES_LOGGED.clear()
        _calls().clear()
        self._put(_SENTINEL if self.path is None else self.path)

    def __exit__(self, *exc):
        from mojo.apps.account.services import auth_config as ac
        self._put(self.orig)
        ac._HOOK_CACHE.clear()
        ac._HOOK_FAILURES_LOGGED.clear()


@th.django_unit_setup()
def setup_auth_config_hook(opts):
    from mojo.apps.account.models import Group
    Group.objects.filter(name=GROUP_NAME).delete()
    opts.group = Group.objects.create(
        name=GROUP_NAME, uuid="ach0hook0group", kind="operator", is_active=True,
        metadata={"auth_config": {"theme": dict(GROUP_THEME)}})


def _context(group):
    from django.test import RequestFactory
    from mojo.apps.account.rest.bouncer.views import _auth_context
    return _auth_context(RequestFactory().get("/auth"), group=group)


@th.django_unit_test("the hook's values win in the config, the public config and the page")
def test_hook_pins_win(opts):
    from mojo.apps.account.services import auth_config as ac
    with _hook(f"{_HERE}.hook_pins"):
        cfg = ac.resolve_auth_config(group=opts.group)
        public = ac.public_auth_config(cfg)
        page = _context(opts.group)
        for key in ("api_base", "custom_css_url"):
            assert_eq(cfg.theme[key], "", f"the resolved {key} must be the pinned value")
            assert_eq(public.theme[key], "", f"the public {key} must be the pinned value")
            assert_eq(page[key], "", f"the page's {key} must be the pinned value")
        assert_eq(cfg.theme.app_title, "Hooked", "a value the hook did not name must be left alone")


@th.django_unit_test("the hook gets a copy of the config, the group and the request")
def test_hook_arguments(opts):
    from mojo.apps.account.services import auth_config as ac
    with _hook(f"{_HERE}.hook_pins"):
        from django.test import RequestFactory
        request = RequestFactory().get("/auth")
        ac.resolve_auth_config(group=opts.group, request=request)
        config, group, seen_request = _calls()[-1]
        assert_eq(config["theme"]["api_base"], GROUP_THEME["api_base"], "the hook must see the resolved config")
        assert_true(group is opts.group and seen_request is request, "the hook must get the group and the request")
        ac.resolve_auth_config()
        assert_true(_calls()[-1][1] is None and _calls()[-1][2] is None, "group and request may be None")
    with _hook(f"{_HERE}.hook_mutates_only"):
        cfg = ac.resolve_auth_config(group=opts.group)
        assert_eq(cfg.theme.api_base, GROUP_THEME["api_base"],
                  "None means no change, and editing the copy must not reach the config")


@th.django_unit_test("a broken hook drops the group's addresses, logs once and still renders")
def test_broken_hook_is_safe(opts):
    from unittest import mock
    from mojo.apps.account.services import auth_config as ac
    # The deployment's own AUTH_CONFIG, wherever this database keeps one.
    own = {"theme": {"api_base": "https://own.example", "terms_url": "/own-terms"}}
    for name in ("no_such_hook", "hook_raises", "hook_returns_text", "hook_breaks_theme", "GROUP_NAME"):
        with _hook(f"{_HERE}.{name}"), mock.patch.object(ac, "_global_config", return_value=own), \
                mock.patch.object(ac.logit, "error") as logged:
            for _ in range(2):
                theme = ac.resolve_auth_config(group=opts.group).theme
                assert_eq((theme.api_base, theme.custom_css_url, theme.terms_url),
                          ("https://own.example", "", "/own-terms"),
                          f"SECURITY: with {name}, a group's address is still live")
                assert_eq(theme.app_title, "Hooked", f"with {name}, other branding must stay")
            assert_eq(logged.call_count, 1, f"{name} must be logged once, got {logged.call_args_list}")
            page = _context(opts.group)
            assert_eq(page["api_base"], "https://own.example", f"with {name}, the page must still build")


@th.django_unit_test("with no hook set, the config resolves as before")
def test_unset_hook_changes_nothing(opts):
    from mojo.apps.account.services import auth_config as ac
    for path in (None, ""):
        with _hook(path):
            theme = ac.resolve_auth_config(group=opts.group).theme
            for key, value in GROUP_THEME.items():
                assert_eq(theme[key], value, f"with the hook {path!r}, {key} must be the group's own")


@th.django_unit_test("a deployment's stored legacy address does not block editing its sign-in page")
def test_deployment_config_is_grandfathered(opts):
    from unittest import mock
    from mojo import errors as merrors
    from mojo.apps.account.services import admin_settings, system_settings
    current = {"theme": {"terms_url": "mailto:legal@example.com"}}
    with mock.patch.object(admin_settings, "require_catalog_writer"), \
            mock.patch.object(system_settings, "get_value", return_value=current), \
            mock.patch.object(system_settings, "_store", side_effect=lambda key, value: value) as store:
        system_settings.set_auth_safe_fields(None, {"theme.app_title": "Edited"})
        assert_eq(store.call_count, 1, "an unrelated edit beside a legacy terms link must be stored")
        refused = False
        try:
            system_settings.set_auth_safe_fields(None, {"theme.terms_url": "javascript:alert(1)"})
        except merrors.ValueException:
            refused = True
        assert_true(refused and store.call_count == 1, "a new javascript: terms link must be refused")
