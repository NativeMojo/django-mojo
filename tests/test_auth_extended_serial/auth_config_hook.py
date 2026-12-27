"""AUTH_CONFIG_RESOLVED_HOOK — a deployment's own pins on the auth config (#11281).

The setting is file-only, so these tests set it on django.conf.settings in this
process and restore it. The live server never sees it.
"""
import threading

from testit import helpers as th
from testit.helpers import assert_true, assert_eq

_SENTINEL = object()
_HERE = "tests.test_auth_extended_serial.auth_config_hook"
GROUP_NAME = "ach-hook-group"
GROUP_THEME = {"app_title": "Hooked", "api_base": "https://group.example",
               "custom_css_url": "https://group.example/x.css",
               "terms_url": "https://group.example/terms"}

CALLS = []
ANSWER = None


def _module():
    """This file as the hook sees it. The runner loads it under another module
    name than the dotted path the setting names."""
    import importlib
    return importlib.import_module(_HERE)


def _calls():
    return _module().CALLS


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


def hook_returns_answer(*, config, group, request):
    """Whatever the test put in ANSWER, or a function of the config it got."""
    answer = _module().ANSWER
    return answer(config) if callable(answer) else answer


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


def _page(group, template):
    from django.test import RequestFactory
    from mojo.apps.account.rest.bouncer.views import _auth_context, _render_with_csp
    request = RequestFactory().get("/auth")
    context = _auth_context(request, group=group, include_registration_extras=True)
    return _render_with_csp(request, template, context).content.decode()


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


@th.django_unit_test("a hook answer the pages cannot use is dropped whole, and both pages still render")
def test_unusable_hook_answer_is_safe(opts):
    from unittest import mock
    from mojo.apps.account.services import auth_config as ac
    own = {"theme": {"api_base": "https://own.example", "terms_url": "/own-terms"}}
    answers = (
        {"login": {"methods": True}}, {"login": {"methods": []}}, {"login": {"heading": 7}},
        {"theme": {"layout": ["split"]}}, {"theme": {"api_base": "http://pinned.example"}},
        {"registration": {"identity_field": 7}}, {"registration": {"fields": True}},
        {"registration": {"methods": "password"}}, {"registration": {"extra_fields": 7}},
        {"login": {"methods": None}}, {"registration": {"methods": None}},
        {"theme": {"logo_url": threading.Lock()}},  # cannot be copied into the config
    )
    for answer in answers:
        # A good pin beside the bad value: the answer is dropped as a whole.
        answer = {**answer, "theme": {"app_title": "Pinned", **answer.get("theme", {})}}
        with _hook(f"{_HERE}.hook_returns_answer"), mock.patch.object(_module(), "ANSWER", answer), \
                mock.patch.object(ac, "_global_config", return_value=own), \
                mock.patch.object(ac.logit, "error") as logged:
            theme = ac.resolve_auth_config(group=opts.group).theme
            assert_eq((theme.api_base, theme.custom_css_url, theme.terms_url),
                      ("https://own.example", "", "/own-terms"),
                      f"SECURITY: with the answer {answer}, a group's address is still live")
            assert_eq(theme.app_title, "Hooked", f"nothing of {answer} may be used")
            for template in ("account/login.html", "account/register.html"):
                html = _page(opts.group, template)
                assert_true("https://own.example/api/account/static/mojo-auth.js" in html
                            and "group.example" not in html,
                            f"{template} must load from the deployment's address with {answer}")
                if template == "account/login.html":
                    assert_true('id="form-signin"' in html, f"with {answer}, nobody can sign in")
            assert_eq(logged.call_count, 1, f"{answer} must be logged once, got {logged.call_args_list}")


@th.django_unit_test("a hook may close every sign-up method with an empty list")
def test_hook_may_empty_registration_methods(opts):
    from unittest import mock
    from mojo.apps.account.services import auth_config as ac
    answer = {"registration": {"methods": []}}
    with _hook(f"{_HERE}.hook_returns_answer"), mock.patch.object(_module(), "ANSWER", answer), \
            mock.patch.object(ac.logit, "error") as logged:
        cfg = ac.resolve_auth_config(group=opts.group)
        assert_eq(list(cfg.registration.methods), [], "the empty list must be used")
        assert_eq(logged.call_count, 0, f"an empty list is valid here, got {logged.call_args_list}")


@th.django_unit_test("a hook may hand back the whole config beside an old stored value")
def test_hook_whole_config_keeps_its_pins(opts):
    from unittest import mock
    from mojo.apps.account.models import Group
    from mojo.apps.account.services import auth_config as ac

    def answer(config):
        config["theme"]["api_base"] = "https://pinned.example"
        return config
    legacy = {"theme": {**GROUP_THEME, "terms_url": "mailto:legal@example.com"},
              "login": {"methods": ["password", "retired"]}}
    try:
        Group.objects.filter(pk=opts.group.pk).update(metadata={"auth_config": legacy})
        group = Group.objects.get(pk=opts.group.pk)
        with _hook(f"{_HERE}.hook_returns_answer"), mock.patch.object(_module(), "ANSWER", answer), \
                mock.patch.object(ac.logit, "error") as logged:
            cfg = ac.resolve_auth_config(group=group)
            assert_eq(cfg.theme.api_base, "https://pinned.example",
                      "an old stored value the hook left alone must not cancel its pin")
            assert_eq(logged.call_count, 0, f"nothing failed, got {logged.call_args_list}")
    finally:
        Group.objects.filter(pk=opts.group.pk).update(
            metadata={"auth_config": {"theme": dict(GROUP_THEME)}})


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
