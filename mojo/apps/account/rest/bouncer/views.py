"""
Django-rendered page views for the bouncer gate.

Login page (BOUNCER_LOGIN_PATH, default 'access'):
  1. Check current signatures and risk → offer review for restricted requests
  2. Check the session-bound pass → render the real form when allowed
  3. Otherwise → render the Continue check with a reachable recovery path

Decoy pages (common bot paths: /login, /signin):
  Always serve the honeypot login — looks identical to the real thing but
  POSTs to a dead endpoint that logs and returns a plausible error.
"""
import secrets
import unicodedata
from urllib.parse import urlencode

from django.shortcuts import render

from mojo import decorators as md
from mojo.helpers import logit
from mojo.helpers.settings import settings
from mojo.helpers.response import JsonResponse
from mojo.apps import metrics
from mojo.apps.account.utils import tokens
from mojo.apps.account.rest.bouncer.assess import (
    _geolocate, _report_bouncer_event, verify_pass_cookie,
)

logger = logit.get_logger('bouncer', 'bouncer.log')

DISABLE_LOGIN = settings.get_static('DISABLE_LOGIN', False)

# BOUNCER_CHALLENGE_LOGO_URL / BOUNCER_CHALLENGE_BRAND apply only when they
# are explicitly set (deployment or group). The empty default means "not set",
# and the challenge then falls back exactly as the sign-in page does: no logo,
# and the sign-in page's default name (#9132).
_DEFAULT_CHALLENGE_LOGO = ''
_DEFAULT_CHALLENGE_BRAND = ''
# The challenge page's ready heading and sentence (#11759). A product sets its
# own with BOUNCER_CHALLENGE_HEADING / BOUNCER_CHALLENGE_TEXT; anything unusable
# falls back to this copy, field by field.
_DEFAULT_CHALLENGE_HEADING = 'One quick check'
_DEFAULT_CHALLENGE_TEXT = 'Select Continue to proceed securely.'
_CHALLENGE_HEADING_MAX = 80
_CHALLENGE_TEXT_MAX = 240


def _usable_copy(key, value, default, limit):
    """`value` as one line of page copy, or `default` when it is unusable."""
    if value is None or value == '':
        return default
    if isinstance(value, str):
        text = ' '.join(value.split())
        if (text and len(text) <= limit
                and not any(unicodedata.category(ch) == 'Cc' for ch in text)):
            return text
    logger.warning(f"{key} is not usable challenge copy; using the default")
    return default


def _challenge_copy(group):
    """The challenge page's ready heading and sentence for this product."""
    return (
        _usable_copy('BOUNCER_CHALLENGE_HEADING',
                     settings.get('BOUNCER_CHALLENGE_HEADING', '', group=group),
                     _DEFAULT_CHALLENGE_HEADING, _CHALLENGE_HEADING_MAX),
        _usable_copy('BOUNCER_CHALLENGE_TEXT',
                     settings.get('BOUNCER_CHALLENGE_TEXT', '', group=group),
                     _DEFAULT_CHALLENGE_TEXT, _CHALLENGE_TEXT_MAX),
    )


# Unusable theme URLs already logged, so a stored one warns once, not per view.
_DROPPED_URLS_LOGGED = set()
_DROPPED_URLS_LOGGED_MAX = 1000


def _theme_url(key, theme, normalize):
    """`theme[key]` in the form the page may use, or '' when it is unusable.

    Writes are validated, but a value stored before that, or written by server
    code, can still have a shape the page must not load or link to (#11281).
    """
    value = theme.get(key)
    if not value:
        return ''
    usable = normalize(value)
    if not usable:
        seen = (key, repr(value)[:200])
        if seen not in _DROPPED_URLS_LOGGED and len(_DROPPED_URLS_LOGGED) < _DROPPED_URLS_LOGGED_MAX:
            _DROPPED_URLS_LOGGED.add(seen)
            logger.warning(f"auth_config.theme.{key} is not usable; ignoring {seen[1]}")
    return usable


def _resolve_group(request):
    """Detect the operator group from the request for white-label branding.

    Detection order:
    1. Hostname → Group.auth_domain lookup (trusted signal, cached in Redis)
    2. ?group_uuid=<uuid> query param (fallback for platforms without custom domains)

    The framework dispatcher reserves `?group=` for integer ID lookup and
    400s on any non-integer value before this view runs, so the UUID path
    must use `?group_uuid=` to be reachable.

    Returns Group instance or None.
    """
    from mojo.apps.account.models import Group

    # 1. Hostname lookup
    try:
        hostname = request.get_host().split(':')[0]  # strip port
        group = Group.resolve_by_auth_domain(hostname)
        if group:
            return group
    except Exception:
        pass

    # 2. Query param fallback. Effective activeness (DM-048): a group under a
    # deactivated ancestor must not brand the page either — matches the
    # hostname path above (resolve_by_auth_domain verifies the chain).
    group_uuid = getattr(request, 'DATA', {}).get('group_uuid', '')
    if group_uuid:
        try:
            group = Group.objects.filter(uuid=group_uuid, is_active=True).first()
            if group is not None and group.is_effectively_active():
                return group
        except Exception:
            pass

    return None
_LOGIN_PATH = settings.get_static('BOUNCER_LOGIN_PATH', 'auth')
# Absolute path (leading /) so it registers at the root, not under /api/
_ABS_LOGIN_PATH = f'/{_LOGIN_PATH}'
_ABS_LOGIN_PATH2 = f'/{_LOGIN_PATH}/'

# ---------------------------------------------------------------------------
# Real login page (gated)
# ---------------------------------------------------------------------------

@md.GET(_ABS_LOGIN_PATH)
@md.GET(_ABS_LOGIN_PATH2)
@md.public_endpoint("Bouncer-gated login page")
def on_login_page(request):
    """
    Server-side bot gate. Serves challenge page, full login, or decoy based
    on pre-screen results and pass cookie.

    Ahead of all of that: an `ev:`/`ec:`/`dv:` token arriving here belongs to a
    confirmation landing, not to a login form (#3257). Those links are already
    in inboxes, and a deployment may still build `/auth?flow=…&token=…` URLs.
    The hand-off has to happen SERVER-side and before any bouncer work — the
    challenge page stashes only `pr:` tokens, so a cold visitor's token would
    otherwise be destroyed before any client-side handler could see it.
    """
    from mojo.apps.account.services import token_landing

    if DISABLE_LOGIN:
        from django.http import Http404
        raise Http404("Page not found")

    landing = token_landing.landing_redirect(request)
    if landing is not None:
        return landing

    return _hosted_page(request, 'login')


# ---------------------------------------------------------------------------
# Registration page (gated) — same bouncer flow, different page mode
# ---------------------------------------------------------------------------

_REGISTER_PATH = settings.get_static('BOUNCER_REGISTER_PATH', 'register')
_ABS_REGISTER_PATH = f'/{_REGISTER_PATH}'


@md.GET(_ABS_REGISTER_PATH)
@md.public_endpoint("Bouncer-gated registration page")
def on_register_page(request):
    """Same bouncer gate as login — serves challenge, full page, or decoy."""

    if DISABLE_LOGIN:
        from django.http import Http404
        raise Http404("Page not found")

    return _hosted_page(request, 'registration')


# ---------------------------------------------------------------------------
# Passkey enrollment page — reusable post-auth page
# ---------------------------------------------------------------------------

_PASSKEY_PATH = settings.get_static('BOUNCER_PASSKEY_PATH', 'passkey')
_ABS_PASSKEY_PATH = f'/{_PASSKEY_PATH}'


@md.GET(_ABS_PASSKEY_PATH)
@md.public_endpoint("Passkey enrollment page (post-registration / account settings)")
def on_passkey_enroll_page(request):
    """Reusable passkey enrollment page.

    Not bouncer-gated — the visitor is already authenticated (the page reads
    the access token from localStorage and runs the WebAuthn registration
    round-trip). Themed by the request's resolved auth config. The hosted
    register page redirects here after signup when `passkey_prompt != off`;
    it is also linkable standalone from account settings.
    """
    if DISABLE_LOGIN:
        from django.http import Http404
        raise Http404("Page not found")

    group = _resolve_group(request)
    ctx = _auth_context(request, group=group)
    ctx['page_mode'] = 'passkey'
    ctx['page_title'] = 'Secure Your Account'
    ctx['subtitle'] = 'Add a passkey'
    # The visitor already holds a session — suppress auth_base's session-check
    # auto-redirect so they land on the enrollment step instead of being
    # bounced straight to success_redirect.
    ctx['skip_session_check'] = True
    return _render_with_csp(request, 'account/passkey_enroll.html', ctx)


def _render_with_csp(request, template, ctx, frame_ancestors="'none'"):
    """Render a hosted auth page and stamp its Content-Security-Policy.

    Header and markup read the same `ctx['csp_nonce']`, so they can never
    disagree. `frame_ancestors` is per-page: `'none'` on the token-holding
    pages, `""` (drop the directive) on /contact, which is documented as
    iframe-embeddable from an external marketing site. See
    `mojo.apps.account.services.csp`.
    """
    from mojo.apps.account.services import csp

    response = render(request, template, ctx)
    if ctx.get('hosted_bouncer'):
        response['Cache-Control'] = 'no-store'
        response['Referrer-Policy'] = 'no-referrer'
    return csp.apply(response, ctx.get('csp_nonce', ''),
                     api_base=ctx.get('api_base', ''),
                     frame_ancestors=frame_ancestors)


def _auth_context(request, group=None, include_registration_extras=False):
    """Build the shared template context for auth pages from the group's
    resolved auth config.

    Theme, registration, and login config all come from
    `auth_config.resolve_auth_config(group)` — code defaults, overlaid
    by the AUTH_CONFIG setting, overlaid by `group.metadata["auth_config"]`
    down the parent chain. Single-tenant deployments (group=None) get the
    deployment default. `include_registration_extras` is enabled only by the
    hosted login/register renderer; contact, passkey, and OAuth consent keep
    their destinations free of registration attribution.
    """
    from mojo.apps.account.services import register_schema
    from mojo.apps.account.services import auth_config

    cfg = auth_config.resolve_auth_config(group=group, request=request)
    theme = cfg.theme
    login_methods = list(cfg.login.methods or [])
    registration_methods = list(cfg.registration.methods or [])
    registration_enabled = bool(cfg.registration.enabled)
    register_providers = [
        p for p in ('google', 'apple', 'github', 'microsoft')
        if p in registration_methods and p in login_methods
    ] if registration_enabled else []
    request_data = request.DATA if hasattr(request, 'DATA') else request.GET
    configured_layout = auth_config.normalize_layout(theme.layout or 'minimal')
    configured_appearance = auth_config.normalize_appearance(
        theme.appearance or 'system')
    requested_layout = request_data.get('auth_theme') or ''
    requested_appearance = request_data.get('auth_appearance') or ''
    auth_layout = auth_config.normalize_layout(requested_layout, configured_layout)
    auth_appearance = auth_config.normalize_appearance(
        requested_appearance, configured_appearance)

    login_path = settings.get_static('BOUNCER_LOGIN_PATH', 'auth')
    register_path = settings.get_static('BOUNCER_REGISTER_PATH', 'register')
    passkey_path = settings.get_static('BOUNCER_PASSKEY_PATH', 'passkey')
    group_uuid = group.uuid if group else ''
    # Preserve ?group_uuid= plus the post-auth forwarding params on the
    # switcher links so a user who lands at /auth?redirect=/x and clicks
    # "Create one" carries the redirect onto /register. Auth/register page
    # callers may also include schema-declared, sanitized registration extras.
    # OAuth callback (`code`, `state`), magic-link `token`, reset tokens, and
    # undeclared query params must NOT bleed across the switch.
    fwd_params = {}
    if group_uuid:
        fwd_params['group_uuid'] = group_uuid
    for key in ('redirect', 'next', 'returnTo', 'back', 'force_reauth'):
        val = request_data.get(key)
        if val:
            fwd_params[key] = val
    if requested_layout and auth_config.normalize_layout(requested_layout, ''):
        fwd_params['auth_theme'] = auth_layout
    if requested_appearance and auth_config.normalize_appearance(requested_appearance, ''):
        fwd_params['auth_appearance'] = auth_appearance

    # Schema-driven register form. The same schema drives the server-side
    # validator, so what the form collects matches what the API will accept.
    register_fields = register_schema.resolve_fields(group=group, request=request)
    # Per-group extra (non-canonical) fields — promo/ref/tracking/etc. Default
    # empty: no extra inputs, no behavior change. Rendered after the canonical
    # fields; the template's JS captures a matching URL query param silently or
    # asks for the value as a plain text input.
    register_extra_fields = register_schema.resolve_extra_fields(
        group=group, request=request)
    register_extra_values = {}
    switcher_params = dict(fwd_params)
    if include_registration_extras:
        register_extra_values = register_schema.extract_extra_values(
            request_data, register_schema.extra_field_names(register_extra_fields))
        for key, value in register_extra_values.items():
            switcher_params.setdefault(key, value)
    switcher_qs = f'?{urlencode(switcher_params)}' if switcher_params else ''
    passkey_qs = f'?{urlencode(fwd_params)}' if fwd_params else ''
    try:
        identity_field = register_schema.resolve_identity_field(register_fields, group=group)
    except Exception:
        identity_field = 'email'
    register_fields = register_schema.signup_form_fields(register_fields, identity_field, registration_methods)
    register_form_enabled = registration_enabled and bool(register_fields)
    registration_open = register_form_enabled or bool(register_providers)
    register_field_rows = register_schema.field_rows(register_fields)
    # When phone is the identity, the forgot-password subview must collect
    # phone (not email) and use the SMS channel.
    forgot_channel = 'sms' if identity_field == 'phone' else 'email'

    # Stepped flow partitioning. When phone has verify="sms" the template
    # renders three .mat-view step containers (identity → SMS code → profile).
    # Otherwise step2_active is False and the template falls back to the
    # single-pane register_field_rows render path.
    step1_fields, step2_active, step3_field_rows = register_schema.partition_for_stepped_flow(
        register_fields)

    context = {
        # Per-request CSP nonce. Every inline <script> in a template extending
        # account/auth_base.html carries it; _render_with_csp puts the same
        # value in the header. See mojo.apps.account.services.csp.
        'csp_nonce': secrets.token_hex(16),
        'api_base': _theme_url('api_base', theme, auth_config.normalize_api_base),
        'success_redirect': theme.success_redirect or '/',
        'logo_url': theme.logo_url or '',
        'favicon_url': theme.favicon_url or '',
        'brand_name': theme.app_title or 'DJANGO MOJO',
        'hero_image_url': theme.hero_image_url or '',
        'hero_image_url_light': theme.hero_image_url_light or theme.hero_image_url or '',
        'hero_image_url_dark': theme.hero_image_url_dark or theme.hero_image_url or '',
        'hero_headline': theme.hero_headline or 'Welcome back',
        'hero_subheadline': theme.hero_subheadline or 'Admin Portal',
        'hero_image_position': (
            theme.hero_image_position
            if theme.hero_image_position in auth_config.HERO_IMAGE_POSITIONS
            else 'center'),
        'back_to_website_url': auth_config.normalize_navigation_url(
            theme.back_to_website_url),
        'back_to_website_label': theme.back_to_website_label or 'Back to website',
        'login_heading': cfg.login.heading or 'Sign In',
        'login_supporting_copy': cfg.login.supporting_copy or '',
        'login_methods': login_methods,
        # Which view the login page opens on: the SMS phone-entry form when
        # there is no password method (passwordless), else the sign-in form.
        'login_primary': (
            'sms' if ('password' not in login_methods and 'sms' in login_methods)
            else 'signin'),
        'registration_methods': registration_methods,
        'registration_enabled': registration_enabled,
        'register_form_enabled': register_form_enabled,
        'register_providers': register_providers,
        # Something to sign up with here; the login page shows its register
        # links only then.
        'registration_open': registration_open,
        'passkey_prompt': cfg.registration.passkey_prompt or 'off',
        'auth_url': f'/{login_path}{switcher_qs}',
        'register_url': f'/{register_path}{switcher_qs}',
        'passkey_url': f'/{passkey_path}{passkey_qs}',
        'auth_layout': auth_layout,
        'auth_appearance': auth_appearance,
        'accent_color': auth_config.normalize_accent_color(theme.accent_color),
        'terms_url': _theme_url('terms_url', theme, auth_config.normalize_navigation_url),
        'custom_css_url': _theme_url(
            'custom_css_url', theme, auth_config.normalize_stylesheet_url),
        'custom_css': theme.custom_css or '',
        'group_uuid': group_uuid,
        'register_fields': register_fields,
        'register_field_rows': register_field_rows,
        'register_extra_fields': register_extra_fields,
        'register_extra_values': register_extra_values,
        'register_extra_value_max_length': register_schema.EXTRA_VALUE_MAX_LENGTH,
        'register_step1_fields': step1_fields,
        'register_step2_active': step2_active,
        'register_step3_field_rows': step3_field_rows,
        'identity_field': identity_field,
        'forgot_channel': forgot_channel,
        # How many digits the SMS sign-in and sign-up codes have
        # (SMS_OTP_LENGTH, 6 to 10): the pages' wording follows it.
        'sms_code_length': tokens.sms_otp_length(),
        # The code BOX takes the longest code the setting allows, not the
        # current length. A code sent before the setting changed stays valid
        # at its own length, and a page opened before a change is not
        # redrawn, so a box sized from the setting could refuse a good code.
        'sms_code_max_length': tokens.SMS_OTP_LENGTH_MAX,
    }
    # Step-up links from the Admin portal must show the credential form even
    # when a refresh token exists: refresh preserves auth_time and would loop
    # straight back into another 440 response.
    context['skip_session_check'] = str(
        request_data.get('force_reauth', '')).lower() in ('1', 'true', 'yes')
    # An app on its own host sends its signed-out visitor here with
    # ?signed_out=1 (#9568). The page's stored tokens live on this host, so
    # the app's own sign-out cannot clear them: auth_base.html clears them
    # before the session check, which is skipped, and shows the form.
    context['signed_out'] = str(
        request_data.get('signed_out', '')).lower() in ('1', 'true', 'yes')
    if context['signed_out']:
        context['skip_session_check'] = True
    # Back from a sign-in provider (?code=&state=): auth_base.html renders the
    # "Signing you in" view and hides the form in the first byte of HTML, so
    # the form never flashes while the completion runs (#8579). The page
    # script reads the same query, so the two cannot disagree.
    context['oauth_callback'] = bool(
        request_data.get('code') and request_data.get('state'))
    # Only same-origin hosted sign-in returning to this installation's Admin
    # participates in the source-cookie generation protocol.
    from urllib.parse import urlsplit
    from mojo.apps.account.services.admin_portal import ADMIN_PATH
    destination = (request_data.get('redirect') or request_data.get('next')
                   or request_data.get('returnTo') or context.get('success_redirect') or '')
    try:
        target = urlsplit(request.build_absolute_uri(destination))
        origin = urlsplit(request.build_absolute_uri('/'))
        root = f'/{ADMIN_PATH}/'
        context['admin_source_session'] = (
            (target.scheme, target.netloc) == (origin.scheme, origin.netloc)
            and (target.path == root.rstrip('/') or target.path.startswith(root)))
    except (TypeError, ValueError):
        context['admin_source_session'] = False
    return context


def _serve_login(request, page_mode='login', group=None, hosted_config=None):
    if hosted_config:
        request._sensitive_body_label = 'hosted_bouncer_page'
    ctx = _auth_context(
        request, group=group, include_registration_extras=True)
    ctx['hosted_bouncer'] = hosted_config
    ctx['page_mode'] = page_mode
    if page_mode == 'register':
        ctx['page_title'] = 'Create Account'
        ctx['subtitle'] = 'Create your account'
        return _render_with_csp(request, 'account/register.html', ctx)
    ctx['page_title'] = ctx['login_heading']
    ctx['subtitle'] = ctx['login_supporting_copy']
    return _render_with_csp(request, 'account/login.html', ctx)


def _serve_challenge(request, challenge_tier=1, page_type='login', group=None, hosted_config=None):
    request._sensitive_body_label = 'hosted_bouncer_page'
    from mojo.apps.account.services import auth_config
    from mojo.apps.account.services import register_schema

    render_ctx = {
        'css_nonce': secrets.token_hex(6),
        'hp_field': secrets.token_hex(6),
        'btn_seed': secrets.token_hex(6),
        'challenge_tier': challenge_tier,
    }
    api_base = ''
    # Hosted recovery always verifies cookies on the page's own origin.
    # After challenge, redirect back to the page that sent them here
    if page_type == 'registration':
        redirect_path = settings.get_static('BOUNCER_REGISTER_PATH', 'register')
    elif page_type == 'public_message':
        redirect_path = settings.get_static('BOUNCER_CONTACT_PATH', 'contact')
    else:
        redirect_path = settings.get_static('BOUNCER_LOGIN_PATH', 'auth')
    # Preserve group, redirect, and back params through the challenge redirect.
    # Use `group_uuid` (not `group`) because the framework dispatcher reserves
    # `?group=` for integer IDs and rejects UUID values with 400.
    group_uuid = group.uuid if group else ''
    fwd_params = {}
    if group_uuid:
        fwd_params['group_uuid'] = group_uuid
    request_data = request.DATA if hasattr(request, 'DATA') else request.GET
    redirect_val = request_data.get('redirect') or request_data.get('next') or request_data.get('returnTo') or ''
    if redirect_val:
        fwd_params['redirect'] = redirect_val
    if str(request_data.get('force_reauth', '')).lower() in ('1', 'true', 'yes'):
        fwd_params['force_reauth'] = '1'
    if str(request_data.get('signed_out', '')).lower() in ('1', 'true', 'yes'):
        fwd_params['signed_out'] = '1'
    back_val = request_data.get('back') or ''
    if back_val:
        fwd_params['back'] = back_val
    # An OAuth return that still lands on the challenge keeps its code/state,
    # so passing the check completes the sign-in instead of restarting it.
    if request_data.get('code') and request_data.get('state'):
        fwd_params['code'] = request_data.get('code')
        fwd_params['state'] = request_data.get('state')
    requested_layout = request_data.get('auth_theme') or ''
    requested_appearance = request_data.get('auth_appearance') or ''
    if auth_config.normalize_layout(requested_layout, ''):
        fwd_params['auth_theme'] = auth_config.normalize_layout(requested_layout)
    if auth_config.normalize_appearance(requested_appearance, ''):
        fwd_params['auth_appearance'] = requested_appearance
    if page_type in ('login', 'registration'):
        extra_fields = register_schema.resolve_extra_fields(
            group=group, request=request)
        extra_values = register_schema.extract_extra_values(
            request_data, register_schema.extra_field_names(extra_fields))
        for key, value in extra_values.items():
            fwd_params.setdefault(key, value)
    if page_type == 'public_message':
        from mojo.apps.account.services import public_message
        kind = request_data.get('kind', '')
        if public_message.get_kind(kind) is not None:
            fwd_params['kind'] = kind
    group_qs = f'?{urlencode(fwd_params)}' if fwd_params else ''
    # Challenge branding follows the hosted sign-in theme. A configured theme
    # value wins; an explicitly set BOUNCER_CHALLENGE_* setting fills a gap;
    # else the sign-in page's own value. resolve_auth_config deep-merges the
    # code defaults, so app_title is never empty: a title equal to the
    # DEFAULT_AUTH_CONFIG default counts as "not configured". The default
    # logo_url is empty, so a plain truthiness check is enough there.
    cfg = auth_config.resolve_auth_config(group=group, request=request)
    theme = cfg.theme
    logo_url = theme.logo_url or settings.get(
        'BOUNCER_CHALLENGE_LOGO_URL', _DEFAULT_CHALLENGE_LOGO, group=group) or ''
    default_title = auth_config.DEFAULT_AUTH_CONFIG['theme']['app_title']
    challenge_brand = settings.get(
        'BOUNCER_CHALLENGE_BRAND', _DEFAULT_CHALLENGE_BRAND, group=group)
    if theme.app_title and theme.app_title != default_title:
        brand_name = theme.app_title
    elif challenge_brand:
        brand_name = challenge_brand
    else:
        brand_name = theme.app_title or 'DJANGO MOJO'
    challenge_heading, challenge_text = _challenge_copy(group)
    # Appearance is resolved exactly as _auth_context does, so the check uses
    # the light/dark/system look the sign-in page would use.
    auth_appearance = auth_config.normalize_appearance(
        requested_appearance,
        auth_config.normalize_appearance(theme.appearance or 'system'))
    if hosted_config is None:
        from mojo.apps.account.services.bouncer.hosted_gate import descriptor
        hosted_config = descriptor(request, page_type, group)
    if not hosted_config.get('reference'):
        from mojo.apps.account.services.bouncer.hosted_gate import _diagnostic
        hosted_config = {**hosted_config, **_diagnostic(request, page_type, hosted_config['next_action'], hosted_config.get('reason', 'operator'))}
    hosted_config = {**hosted_config, 'redirect_url': f'/{redirect_path}{group_qs}',
                     'page_type': page_type}
    ctx = {
        'render_ctx': render_ctx,
        'csp_nonce': secrets.token_urlsafe(24),
        'hosted_bouncer': hosted_config,
        'api_base': api_base,
        'login_url': f'/{redirect_path}{group_qs}',
        'recovery_support_url': auth_config.normalize_navigation_url(settings.get_static('BOUNCER_RECOVERY_SUPPORT_URL', '')),
        'page_type': page_type,
        'logo_url': logo_url,
        'brand_name': brand_name,
        'challenge_heading': challenge_heading,
        'challenge_text': challenge_text,
        'auth_provider_name': theme.auth_provider_name or 'DJANGO MOJO',
        'accent_color': auth_config.normalize_accent_color(theme.accent_color),
        'auth_appearance': auth_appearance,
        # The tenant's own admin-set stylesheet, loaded as auth_base.html does.
        'custom_css_url': _theme_url(
            'custom_css_url', theme, auth_config.normalize_stylesheet_url),
        'custom_css': theme.custom_css or '',
        'group_uuid': group_uuid,
    }
    return _render_with_csp(request, 'account/bouncer_challenge.html', ctx,
                            frame_ancestors="" if page_type == 'public_message' else "'none'")


def _serve_decoy(request, *, selected=False, group=None):
    ctx = _auth_context(request, group=group)
    ctx['selected_decoy'] = selected
    return _render_with_csp(request, 'account/bouncer_decoy.html', ctx)


def _hosted_page(request, purpose):
    from mojo.apps.account.services.bouncer import hosted_gate

    group = _resolve_group(request)
    action, config = hosted_gate.page_check(request, purpose, group)
    if action == 'allow':
        if purpose == 'public_message':
            return _serve_contact(request, kind=request.DATA.get('kind', ''),
                                  group=group, hosted_config=config)
        return _serve_login(request, page_mode='register' if purpose == 'registration' else 'login',
                            group=group, hosted_config=config)
    return _serve_challenge(request, page_type=purpose, group=group, hosted_config=config)


# ---------------------------------------------------------------------------
# Contact / Support page (gated) — reuses bouncer challenge + token flow
# ---------------------------------------------------------------------------

_CONTACT_PATH = settings.get_static('BOUNCER_CONTACT_PATH', 'contact')
_ABS_CONTACT_PATH = f'/{_CONTACT_PATH}'


@md.GET(_ABS_CONTACT_PATH)
@md.public_endpoint("Bouncer-gated public message (contact/support) page")
def on_contact_page(request):
    """Same bouncer gate as login/register — serves challenge, full page, or decoy."""

    if DISABLE_LOGIN:
        from django.http import Http404
        raise Http404("Page not found")

    return _hosted_page(request, 'public_message')


def _serve_contact(request, kind='', group=None, hosted_config=None):
    if hosted_config:
        request._sensitive_body_label = 'hosted_bouncer_page'
    from mojo.apps.account.services import public_message as svc

    ctx = _auth_context(request, group=group)
    ctx['hosted_bouncer'] = hosted_config
    kind_ctx = svc.render_context_for_kind(kind)
    ctx.update(kind_ctx)
    ctx['page_title'] = kind_ctx['kind_title']
    ctx['subtitle'] = kind_ctx['kind_subtitle']
    ctx['contact_submit_url'] = 'account/bouncer/message'
    # A form, not a sign-in: a stored session must neither continue here nor
    # send the visitor away (#11282).
    ctx['skip_session_check'] = True
    # frame_ancestors="" drops the directive: embedding /contact?kind=<kind> in
    # an iframe is the documented integration for an external marketing site
    # (docs/web_developer/account/public_messages.md).
    return _render_with_csp(request, 'account/contact.html', ctx, frame_ancestors="")


# ---------------------------------------------------------------------------
# Decoy honeypot pages — registered at common bot-scanned paths
# ---------------------------------------------------------------------------

@md.GET('/login')
@md.GET('/signin')
@md.GET('/signup')
@md.public_endpoint("Bouncer honeypot decoy page at common bot-scanned paths")
def on_decoy_page(request):
    if DISABLE_LOGIN:
        from django.http import Http404
        raise Http404("Page not found")

    return _serve_decoy(request)


# ---------------------------------------------------------------------------
# Decoy dead endpoint — receives form POSTs from the honeypot page.
# Registered at the same paths the bot scanned to find the page.
# Always returns a plausible-looking failure with a realistic delay.
# ---------------------------------------------------------------------------

@md.POST('/login')
@md.POST('/signin')
@md.POST('/signup')
@md.public_endpoint("Bouncer honeypot dead endpoint — logs credential attempts")
def on_decoy_post(request):
    if DISABLE_LOGIN:
        from django.http import Http404
        raise Http404("Page not found")

    import time
    muid = request.muid or ''
    duid = request.DATA.get('duid') or request.duid or ''
    username = request.DATA.get('username', '')

    try:
        metrics.record("bouncer:honeypot_catches", category="bouncer")
    except Exception:
        pass
    _report_bouncer_event(
        'security:bouncer:honeypot_post',
        f"Honeypot POST received: username={username} muid={muid} ip={request.ip}",
        level=9, request=request,
        muid=muid, duid=duid, username=username,
    )

    time.sleep(0.3)
    return JsonResponse({'status': False, 'error': 'Invalid credentials'}, status=401)
