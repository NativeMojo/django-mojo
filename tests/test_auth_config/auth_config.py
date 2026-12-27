"""
Tests for the auth config — resolution precedence, validation, the Group
save-time guard, and the public GET /api/auth/config endpoint.

Contracts enforced:
  - resolve_auth_config: defaults <- AUTH_CONFIG <- group <- parent chain
  - deep-merge: dicts merge key-by-key, lists replace wholesale
  - validate_auth_config rejects bad method tokens / enums / custom_css
  - Group.on_rest_pre_save rejects an invalid metadata.auth_config at write time
  - GET /api/auth/config returns the resolved public config
"""
from testit import helpers as th
from testit.helpers import assert_true, assert_eq

TESTIT_TIER = "extended"


AC_GROUP_NAME = 'test-auth-config-group'
AC_GROUP_UUID = 'ac01234567890abcdef01234567890ab'
AC_PARENT_NAME = 'test-auth-config-parent'
AC_PARENT_UUID = 'ac99234567890abcdef01234567890ab'
AC_ADMIN_USER = 'ac_admin'
AC_ADMIN_PWORD = 'ac##admin99'

# The methods a site gets with nothing configured. Microsoft is a valid
# method but stays off until an admin switches it on (#9105).
DEFAULT_LOGIN_METHODS = ["password", "sms", "passkey", "magic", "google", "apple", "github"]
DEFAULT_REGISTRATION_METHODS = ["password", "google", "apple", "github"]


@th.django_unit_setup()
def setup_auth_config(opts):
    from mojo.apps.account.models import User, Group
    from mojo.decorators.limits import clear_rate_limits
    clear_rate_limits(ip='127.0.0.1')

    # Setup cleans up before creating — tests run on long-lived databases.
    User.objects.filter(username=AC_ADMIN_USER).delete()
    Group.objects.filter(uuid__in=[AC_GROUP_UUID, AC_PARENT_UUID]).delete()

    admin = User(username=AC_ADMIN_USER, email=f'{AC_ADMIN_USER}@test.com')
    admin.is_staff = True
    admin.is_superuser = True
    admin.is_email_verified = True
    admin.save()
    admin.save_password(AC_ADMIN_PWORD)
    admin.add_permission(['manage_groups', 'view_groups'])
    opts.admin = admin

    parent = Group.objects.create(
        name=AC_PARENT_NAME, uuid=AC_PARENT_UUID, is_active=True, kind='platform')
    group = Group.objects.create(
        name=AC_GROUP_NAME, uuid=AC_GROUP_UUID, is_active=True,
        kind='operator', parent=parent)
    opts.parent = parent
    opts.group = group

    opts.client.login(AC_ADMIN_USER, AC_ADMIN_PWORD)
    assert opts.client.is_authenticated, "admin login failed during setup"


def _reset_metadata(*groups):
    for g in groups:
        g.metadata = {}
        g.save(update_fields=["metadata"])


# ---------------------------------------------------------------------------
# resolve_auth_config — precedence and merge semantics
# ---------------------------------------------------------------------------

@th.django_unit_test("resolve_auth_config returns code defaults when nothing is set")
def test_resolve_defaults(opts):
    from mojo.apps.account.services import auth_config as ac
    cfg = ac.resolve_auth_config(group=None)
    assert_eq(cfg.theme.app_title, "DJANGO MOJO",
              f"default app_title must be 'DJANGO MOJO', got {cfg.theme.app_title!r}")
    assert_eq(cfg.registration.passkey_prompt, "off",
              f"default passkey_prompt must be 'off', got {cfg.registration.passkey_prompt!r}")
    assert cfg.registration.enabled is True, \
        "registration must be enabled by default"
    assert_eq(sorted(cfg.login.methods), sorted(DEFAULT_LOGIN_METHODS),
              f"default login.methods must be the DEFAULT_LOGIN_METHODS list, got {cfg.login.methods}")
    assert_eq(sorted(cfg.registration.methods), sorted(DEFAULT_REGISTRATION_METHODS),
              f"default registration.methods must be the DEFAULT_REGISTRATION_METHODS list, "
              f"got {cfg.registration.methods}")
    assert "microsoft" not in cfg.login.methods, \
        "microsoft must not be on by default (a site switches it on in Sign-in settings)"
    assert_eq(cfg.theme.layout, "minimal",
              f"the framework default must be the quiet minimal layout, got {cfg.theme.layout!r}")
    assert_eq(cfg.theme.appearance, "system",
              f"the framework default must follow system appearance, got {cfg.theme.appearance!r}")


@th.django_unit_test("resolve_auth_config: group metadata.auth_config overrides defaults")
def test_resolve_group_override(opts):
    from mojo.apps.account.services import auth_config as ac
    opts.group.metadata = {"auth_config": {
        "theme": {"app_title": "Acme"},
        "login": {"methods": ["passkey", "sms"]},
    }}
    opts.group.save(update_fields=["metadata"])
    try:
        cfg = ac.resolve_auth_config(group=opts.group)
        assert_eq(cfg.theme.app_title, "Acme",
                  f"group app_title override must win, got {cfg.theme.app_title!r}")
        assert_eq(list(cfg.login.methods), ["passkey", "sms"],
                  f"login.methods list must replace wholesale, got {cfg.login.methods}")
        # dict-merge: theme keys not overridden keep their defaults
        assert_eq(cfg.theme.layout, "minimal",
                  f"un-overridden theme keys keep defaults (dict merge), got {cfg.theme.layout!r}")
    finally:
        _reset_metadata(opts.group)


@th.django_unit_test("resolve_auth_config: parent auth config is inherited by the child")
def test_resolve_parent_chain(opts):
    from mojo.apps.account.services import auth_config as ac
    opts.parent.metadata = {"auth_config": {"theme": {
        "app_title": "Parent Brand", "hero_headline": "From Parent"}}}
    opts.parent.save(update_fields=["metadata"])
    opts.group.metadata = {"auth_config": {"theme": {"app_title": "Child Brand"}}}
    opts.group.save(update_fields=["metadata"])
    try:
        cfg = ac.resolve_auth_config(group=opts.group)
        assert_eq(cfg.theme.app_title, "Child Brand",
                  f"child theme must override the parent, got {cfg.theme.app_title!r}")
        assert_eq(cfg.theme.hero_headline, "From Parent",
                  f"child must inherit the parent's hero_headline, got {cfg.theme.hero_headline!r}")
    finally:
        _reset_metadata(opts.parent, opts.group)


# ---------------------------------------------------------------------------
# validate_auth_config
# ---------------------------------------------------------------------------

@th.django_unit_test("validate_auth_config rejects an unknown login method token")
def test_validate_bad_method(opts):
    from mojo.apps.account.services import auth_config as ac
    from mojo import errors as merrors
    try:
        ac.validate_auth_config({"login": {"methods": ["password", "telepathy"]}})
        assert False, "validator must reject an unknown login method"
    except merrors.ValueException as e:
        assert "telepathy" in str(e), \
            f"error must name the offending method, got: {e}"


@th.django_unit_test("validate_auth_config rejects an empty login.methods")
def test_validate_empty_methods(opts):
    from mojo.apps.account.services import auth_config as ac
    from mojo import errors as merrors
    try:
        ac.validate_auth_config({"login": {"methods": []}})
        assert False, "validator must reject an empty login.methods (locks everyone out)"
    except merrors.ValueException:
        pass


@th.django_unit_test("validate_auth_config rejects a bad passkey_prompt enum value")
def test_validate_bad_prompt(opts):
    from mojo.apps.account.services import auth_config as ac
    from mojo import errors as merrors
    try:
        ac.validate_auth_config({"registration": {"passkey_prompt": "maybe"}})
        assert False, "validator must reject an unknown passkey_prompt value"
    except merrors.ValueException:
        pass


@th.tier("framework")
@th.django_unit_test("validate_auth_config rejects custom_css containing '<' (XSS breakout)")
def test_validate_css_angle_bracket(opts):
    from mojo.apps.account.services import auth_config as ac
    from mojo import errors as merrors
    try:
        ac.validate_auth_config({"theme": {
            "custom_css": "x{}</style><script>alert(1)</script>"}})
        assert False, "validator must reject custom_css that can break out of <style>"
    except merrors.ValueException:
        pass


@th.tier("framework")
@th.django_unit_test("validate_auth_config rejects custom_css with an external URL")
def test_validate_css_external_url(opts):
    from mojo.apps.account.services import auth_config as ac
    from mojo import errors as merrors
    try:
        ac.validate_auth_config({"theme": {
            "custom_css": "body{background:url('http://evil.example.com/leak')}"}})
        assert False, "validator must reject custom_css that loads external resources"
    except merrors.ValueException:
        pass


@th.django_unit_test("validate_auth_config accepts microsoft as a login and registration method")
def test_validate_microsoft_method(opts):
    from mojo.apps.account.services import auth_config as ac
    assert "microsoft" in ac.LOGIN_METHODS, "microsoft must be a toggleable login method"
    assert "microsoft" in ac.REGISTRATION_METHODS, "microsoft must be a toggleable registration method"
    assert "microsoft" not in ac.DEFAULT_LOGIN_METHODS, "microsoft must not be a default login method"
    assert "microsoft" not in ac.DEFAULT_REGISTRATION_METHODS, \
        "microsoft must not be a default registration method"
    # Must not raise.
    ac.validate_auth_config({
        "login": {"methods": ["password", "microsoft"]},
        "registration": {"methods": ["password", "microsoft"]},
    })


@th.django_unit_test("validate_auth_config accepts a fully valid config")
def test_validate_ok(opts):
    from mojo.apps.account.services import auth_config as ac
    # Must not raise.
    ac.validate_auth_config({
        "theme": {
            "custom_css": "body{color:#222}",
            "layout": "editorial",
            "appearance": "system",
            "accent_color": "#315efb",
            "hero_image_position": "center",
        },
        "login": {"methods": ["passkey", "sms"]},
        "registration": {
            "passkey_prompt": "required",
            "methods": ["password"],
            "fields": [
                {"name": "email", "required": True},
                {"name": "password", "required": True},
            ],
        },
    })


@th.django_unit_test("validate_auth_config rejects unknown theme appearance and unsafe accent values")
def test_validate_theme_tokens(opts):
    from mojo.apps.account.services import auth_config as ac
    from mojo import errors as merrors
    for theme in ({"appearance": "sepia"}, {"accent_color": "red;display:none"}):
        try:
            ac.validate_auth_config({"theme": theme})
            assert False, f"validator must reject unsafe theme config {theme!r}"
        except merrors.ValueException:
            pass


@th.django_unit_test("validate_auth_config enforces destination-copy string contracts")
def test_validate_destination_copy(opts):
    from mojo.apps.account.services import auth_config as ac
    from mojo import errors as merrors
    invalid = (
        {"theme": {"back_to_website_label": "  "}},
        {"theme": {"auth_provider_name": 12}},
        {"login": {"heading": ""}},
        {"login": {"supporting_copy": ["not", "text"]}},
    )
    for config in invalid:
        try:
            ac.validate_auth_config(config)
            assert False, f"validator must reject invalid destination copy {config!r}"
        except merrors.ValueException:
            pass
    ac.validate_auth_config({"login": {"supporting_copy": ""}})


@th.tier("framework")
@th.django_unit_test("auth back URL rejects script schemes and keeps web/relative destinations")
def test_back_url_scheme_guard(opts):
    from mojo.apps.account.services import auth_config as ac
    from mojo import errors as merrors
    for unsafe in ("javascript:alert(1)", "data:text/html,boom", "https:\\evil.test"):
        assert_eq(ac.normalize_navigation_url(unsafe), "",
                  f"unsafe navigation URL must normalize to empty: {unsafe!r}")
        try:
            ac.validate_auth_config({"theme": {"back_to_website_url": unsafe}})
            assert False, f"validator must reject unsafe back URL {unsafe!r}"
        except merrors.ValueException:
            pass
    for safe in ("/", "/private/site?tab=one", "https://example.com/site"):
        assert_eq(ac.normalize_navigation_url(safe), safe,
                  f"safe navigation URL must survive normalization: {safe!r}")


@th.django_unit_test("public auth config exposes only whitelisted theme keys")
def test_public_theme_is_whitelisted(opts):
    from mojo.apps.account.services import auth_config as ac
    cfg = ac.resolve_auth_config(group=None)
    cfg.theme["private_note"] = "must-never-leak"
    public = ac.public_auth_config(cfg)
    assert_true("private_note" not in public.theme,
                "public_auth_config must use an explicit theme whitelist")
    assert_eq(public.theme.layout, "minimal",
              f"the public theme must retain safe keys, got {public.theme!r}")


# ---------------------------------------------------------------------------
# Group save-time guard (on_rest_pre_save)
# ---------------------------------------------------------------------------

@th.django_unit_test("Group REST rejects an invalid metadata.auth_config on save")
def test_group_rest_rejects_bad_config(opts):
    resp = opts.client.post(f'/api/group/{opts.group.pk}', {
        "metadata": {"auth_config": {"login": {"methods": ["not-a-method"]}}},
    })
    assert resp.status_code in (400, 422), \
        f"saving an invalid auth config must be rejected, got {resp.status_code}: " \
        f"{opts.client.last_response.body}"


@th.django_unit_test("Group REST accepts a valid metadata.auth_config on save")
def test_group_rest_accepts_good_config(opts):
    resp = opts.client.post(f'/api/group/{opts.group.pk}', {
        "metadata": {"auth_config": {"login": {"methods": ["passkey", "sms"]}}},
    })
    assert resp.status_code == 200, \
        f"a valid auth config must save, got {resp.status_code}: " \
        f"{opts.client.last_response.body}"
    _reset_metadata(opts.group)


# ---------------------------------------------------------------------------
# GET /api/auth/config
# ---------------------------------------------------------------------------

@th.django_unit_test("GET /api/auth/config returns the resolved public config for a group")
def test_public_config_endpoint(opts):
    opts.group.metadata = {"auth_config": {
        "theme": {"app_title": "Acme App"},
        "login": {"methods": ["passkey"]},
    }}
    opts.group.save(update_fields=["metadata"])
    try:
        resp = opts.client.get(f'/api/auth/config?group_uuid={AC_GROUP_UUID}')
        assert_eq(resp.status_code, 200,
                  f"config endpoint must return 200, got {resp.status_code}")
        data = resp.response.data
        assert_eq(data.theme.app_title, "Acme App",
                  f"theme must reflect the group config, got {data.theme.app_title!r}")
        assert_eq(list(data.login.methods), ["passkey"],
                  f"login.methods must reflect the group config, got {data.login.methods}")
    finally:
        _reset_metadata(opts.group)


@th.django_unit_test("GET /api/auth/config returns deployment defaults when no group is given")
def test_public_config_endpoint_default(opts):
    resp = opts.client.get('/api/auth/config')
    assert_eq(resp.status_code, 200,
              f"config endpoint must return 200 with no group, got {resp.status_code}")
    data = resp.response.data
    assert_eq(sorted(data.login.methods), sorted(DEFAULT_LOGIN_METHODS),
              f"default config must offer the default login methods, got {data.login.methods}")


# ---------------------------------------------------------------------------
# theme.favicon_url rendering on the hosted auth pages
#
# `/auth` is bouncer-gated — a cold test client is served the challenge page,
# not the login page — so these render the templates in-process through the
# same context builder the views use. Same pattern as
# tests/test_auth/bouncer_forms.py.
# ---------------------------------------------------------------------------

FAVICON_URL = 'https://cdn.example.com/tenant-favicon.png'

# Every template that extends account/auth_base.html, i.e. every page that
# carries the favicon markup: /auth, /register, /passkey, /contact.
HOSTED_TEMPLATES = ('account/login.html', 'account/register.html',
                    'account/passkey_enroll.html', 'account/contact.html')

# The deployment's own icons, served when no tenant favicon is configured.
DEFAULT_FAVICON_PATHS = (
    '/favicon/apple-touch-icon.png',
    '/favicon/favicon-32x32.png',
    '/favicon/favicon-16x16.png',
    '/favicon/site.webmanifest',
    '/favicon/favicon.ico',
)


def _render_auth_page(template_name, group=None):
    """Render a hosted auth template through the bouncer's context builder."""
    from django.test import RequestFactory
    from django.shortcuts import render
    from mojo.apps.account.rest.bouncer.views import _auth_context

    factory = RequestFactory()
    request = factory.get('/auth')
    ctx = _auth_context(request, group=group)
    ctx['page_mode'] = 'login'
    ctx['page_title'] = 'Sign In'
    return render(request, template_name, ctx).content.decode('utf-8')


@th.django_unit_test("theme.favicon_url renders as the only icon on every hosted auth page")
def test_favicon_url_renders_on_hosted_pages(opts):
    opts.group.metadata = {"auth_config": {"theme": {"favicon_url": FAVICON_URL}}}
    opts.group.save(update_fields=["metadata"])
    try:
        for template_name in HOSTED_TEMPLATES:
            html = _render_auth_page(template_name, group=opts.group)
            assert_true(
                f'<link rel="icon" href="{FAVICON_URL}">' in html,
                f"{template_name} must render the group's theme.favicon_url as "
                f"<link rel=\"icon\" href=\"{FAVICON_URL}\">. The key reaches the "
                f"template context but no favicon link was emitted for it."
            )
            assert_true(
                '/favicon/' not in html,
                f"{template_name} must not also serve the deployment's own "
                f"/favicon/* icons when a tenant favicon is set — the browser "
                f"would choose between candidates and can pick the host's."
            )
    finally:
        _reset_metadata(opts.group)


@th.django_unit_test("no theme.favicon_url keeps the deployment's own favicon links")
def test_favicon_url_unset_keeps_deployment_icons(opts):
    html = _render_auth_page('account/login.html', group=None)
    for path in DEFAULT_FAVICON_PATHS:
        assert_true(
            path in html,
            f"with no theme.favicon_url set, the deployment's own {path} link "
            f"must still render — an existing deployment's head must not change."
        )
    assert_true(
        '<link rel="icon" href="">' not in html,
        "an unset theme.favicon_url must not emit an empty favicon link"
    )


@th.django_unit_test("theme.favicon_url is HTML-escaped in the favicon href")
def test_favicon_url_is_html_escaped(opts):
    breakout = 'https://cdn.example.com/i.png"><script>alert(1)</script>'
    opts.group.metadata = {"auth_config": {"theme": {"favicon_url": breakout}}}
    opts.group.save(update_fields=["metadata"])
    try:
        html = _render_auth_page('account/login.html', group=opts.group)
        assert_true(
            '<script>alert(1)</script>' not in html,
            "theme.favicon_url must be autoescaped in the href — a value "
            "containing a quote must not break out of the attribute and inject "
            "markup. Do not render this key through |safe."
        )
        assert_true(
            '&quot;' in html,
            "the quote in theme.favicon_url must be escaped to &quot;, "
            "proving the value went through Django's autoescaping"
        )
    finally:
        _reset_metadata(opts.group)


@th.django_unit_test("no template comment markup leaks into a rendered auth page")
def test_auth_pages_leak_no_template_comments(opts):
    # Django's `{# ... #}` comment syntax is SINGLE-LINE ONLY — the lexer's
    # tag regex is `{#.*?#}` with no DOTALL, so a comment spanning lines is
    # never tokenized and renders as literal text. In <head> the HTML parser
    # then hoists that text into <body>, where it is visible on the page.
    # Multi-line commentary must use {% comment %}/{% endcomment %}.
    opts.group.metadata = {"auth_config": {"theme": {"favicon_url": FAVICON_URL}}}
    opts.group.save(update_fields=["metadata"])
    try:
        for template_name in HOSTED_TEMPLATES:
            for group in (opts.group, None):
                html = _render_auth_page(template_name, group=group)
                for marker in ('{#', '#}', '{%', '%}', '{{', '}}'):
                    assert_true(
                        marker not in html,
                        f"{template_name} (favicon "
                        f"{'set' if group else 'unset'}) leaked the literal "
                        f"template marker {marker!r} into its rendered output. "
                        f"Django only strips `{{# #}}` comments that fit on ONE "
                        f"line; a multi-line one renders as visible page text."
                    )
    finally:
        _reset_metadata(opts.group)


# ---------------------------------------------------------------------------
# Addresses the hosted pages load or link to (#11281)
# ---------------------------------------------------------------------------

BAD_API_BASES = (
    "http://x.example", "//x.example", "https://u:p@x.example", "https://x.example/path",
    "https://x.example?q=1", "https://x.example?", "https://x.example#f", "https://x.example#",
    "https:\\\\x.example", "https://x.example\\", "javascript:alert(1)", "https://",
    "https://x.example:99999", "https://x.example:port", "https://x.exa mple",
    "https://x.exa\tmple", "https://x.example;script-src", "https://x.example'", "x.example",
    "/api", ["https://x.example"], {"a": 1}, 7, True,
    "https://[v1.a:b;script-src]", "https://[v1.a:b]", "https://[fe80::1%;x]",
    "https://[fe80::1%eth0]", "https://\u4f8b.example", "https://\u4f8b.example:8443",
)
GOOD_API_BASES = (
    ("https://api.example.com", "https://api.example.com"),
    ("https://api.example.com:8443", "https://api.example.com:8443"),
    ("https://API.example.com/", "https://api.example.com"),
    ("HTTPS://api.example.com", "https://api.example.com"),
    (" https://api.example.com ", "https://api.example.com"),
    ("https://[2001:db8::1]:8443", "https://[2001:db8::1]:8443"),
    ("https://xn--fsq.example", "https://xn--fsq.example"),
)
BAD_TERMS_URLS = ("javascript:alert(1)", "JaVaScRiPt:alert(1)", "java\nscript:alert(1)",
                  "\x01javascript:alert(1)", "data:text/html,boom", "https:\\evil.test",
                  "mailto:legal@example.com", 7)


def _theme_is_refused(theme, stored=None):
    from mojo import errors as merrors
    from mojo.apps.account.services import auth_config as ac
    try:
        ac.validate_auth_config({"theme": theme}, stored=stored)
    except merrors.ValueException:
        return True
    return False


def _store_theme(group, **theme):
    """Straight into the table, as a value saved before the checks existed."""
    from mojo.apps.account.models import Group
    Group.objects.filter(pk=group.pk).update(metadata={"auth_config": {"theme": theme}})
    group.refresh_from_db()


@th.django_unit_test("theme.api_base: only an https origin is accepted")
def test_api_base_shapes(opts):
    from mojo.apps.account.services import auth_config as ac
    for bad in BAD_API_BASES:
        assert_eq(ac.normalize_api_base(bad), "", f"{bad!r} must normalize to empty")
        assert_true(_theme_is_refused({"api_base": bad}), f"the validator must refuse api_base {bad!r}")
    for value, expected in GOOD_API_BASES:
        assert_eq(ac.normalize_api_base(value), expected, f"{value!r} must normalize to {expected!r}")
        assert_true(not _theme_is_refused({"api_base": value}), f"the validator must accept api_base {value!r}")
    for unset in ("", None):
        assert_eq(ac.normalize_api_base(unset), "", f"{unset!r} means the page's own origin")
        assert_true(not _theme_is_refused({"api_base": unset}), f"clearing api_base with {unset!r} must pass")


@th.django_unit_test("theme.terms_url: only a web or relative link is accepted")
def test_terms_url_shapes(opts):
    from mojo.apps.account.services import auth_config as ac
    for bad in BAD_TERMS_URLS:
        assert_eq(ac.normalize_navigation_url(bad), "", f"{bad!r} must normalize to empty")
        assert_true(_theme_is_refused({"terms_url": bad}), f"the validator must refuse terms_url {bad!r}")
    for good in ("https://example.com/terms", "http://example.com/terms", "/terms", "", None):
        assert_true(not _theme_is_refused({"terms_url": good}), f"the validator must accept terms_url {good!r}")


@th.django_unit_test("theme.custom_css_url: the page uses only an absolute https address")
def test_stylesheet_url_shapes(opts):
    from mojo.apps.account.services import auth_config as ac
    for bad in ("http://x.example/a.css", "//x.example/a.css", "/a.css", "https://", "javascript:1",
                "https://x.example/a b.css", "https://x.example\\a.css", None, 7):
        assert_eq(ac.normalize_stylesheet_url(bad), "", f"{bad!r} must normalize to empty")
    good = "https://cdn.example.com/Brand.css?v=2"
    assert_eq(ac.normalize_stylesheet_url(good), good, "a clean https stylesheet must be unchanged")


@th.django_unit_test("a stored unusable value does not block saving something else")
def test_stored_values_are_grandfathered(opts):
    url = f'/api/group/{opts.group.pk}'
    legacy = {"terms_url": "mailto:legal@example.com", "api_base": "https://x.example/prefix"}
    try:
        _store_theme(opts.group, **legacy)
        resp = opts.client.post(url, {"metadata": {"auth_config": {"theme": {"app_title": "Edited"}}}})
        assert_eq(resp.status_code, 200,
                  f"an unrelated edit beside a legacy value must save: {opts.client.last_response.body}")
        opts.group.refresh_from_db()
        assert_eq(opts.group.metadata["auth_config"]["theme"], {**legacy, "app_title": "Edited"},
                  "the edit must land and the stored values must be left alone")
        for key, value in (("terms_url", "javascript:alert(1)"), ("api_base", "https://x.example/other")):
            resp = opts.client.post(url, {"metadata": {"auth_config": {"theme": {key: value}}}})
            assert_eq(resp.status_code, 400,
                      f"changing {key} to {value!r} must be refused: {opts.client.last_response.body}")
    finally:
        _reset_metadata(opts.group)


@th.django_unit_test("a stored javascript: terms link renders as '#'")
def test_unsafe_terms_url_is_not_rendered(opts):
    try:
        for register in ("javascript:alert(1)", "JAVASCRIPT:alert(1)"):
            _store_theme(opts.group, terms_url=register)
            html = _render_auth_page('account/register.html', group=opts.group)
            assert_true(register not in html, f"SECURITY: the register page links to {register!r}")
            assert_true('I agree to the <a href="#"' in html, "the terms link must fall back to '#'")
        _store_theme(opts.group, terms_url="https://example.com/terms")
        html = _render_auth_page('account/register.html', group=opts.group)
        assert_true('<a href="https://example.com/terms"' in html, "a clean terms link must still render")
    finally:
        _reset_metadata(opts.group)


@th.django_unit_test("a stored api_base with an unusable shape falls back to the page's own origin")
def test_unusable_api_base_is_not_rendered(opts):
    try:
        for value in ("//evil.example", "http://evil.example", "https://evil.example/x"):
            _store_theme(opts.group, api_base=value)
            for template_name in HOSTED_TEMPLATES + ('account/bouncer_decoy.html',):
                html = _render_auth_page(template_name, group=opts.group)
                assert_true('evil.example' not in html,
                            f"SECURITY: {template_name} still uses the stored api_base {value!r}")
            html = _render_auth_page('account/login.html', group=opts.group)
            assert_true('src="/api/account/static/mojo-auth.js' in html,
                        "the page must load its script from its own origin")
        _store_theme(opts.group, api_base="https://api.example.com")
        html = _render_auth_page('account/login.html', group=opts.group)
        assert_true('src="https://api.example.com/api/account/static/mojo-auth.js' in html,
                    "a clean api_base must keep working")
    finally:
        _reset_metadata(opts.group)


@th.django_unit_test("a stored http stylesheet is not linked on the sign-in page or the bot check")
def test_unusable_stylesheet_is_not_rendered(opts):
    from django.test import RequestFactory
    from objict import objict
    from mojo.apps.account.rest.bouncer.views import _serve_challenge

    def challenge():
        request = RequestFactory().get('/auth')
        request.DATA = objict()
        request.ip = '127.0.0.1'
        return _serve_challenge(request, group=opts.group, hosted_config={
            'reference': 'test', 'next_action': 'challenge'}).content.decode('utf-8')

    try:
        _store_theme(opts.group, custom_css_url="http://evil.example/x.css")
        for page, html in (("sign-in", _render_auth_page('account/login.html', group=opts.group)),
                           ("bot check", challenge())):
            assert_true('evil.example' not in html, f"SECURITY: the {page} page links the http stylesheet")
        _store_theme(opts.group, custom_css_url="https://cdn.example.com/x.css")
        for page, html in (("sign-in", _render_auth_page('account/login.html', group=opts.group)),
                           ("bot check", challenge())):
            assert_true('href="https://cdn.example.com/x.css"' in html,
                        f"the {page} page must still link a clean stylesheet")
    finally:
        _reset_metadata(opts.group)
