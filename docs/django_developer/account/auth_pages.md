# Auth Pages — Django Developer Reference

Django-served login and registration pages with bouncer bot detection,
OAuth (Google, Apple, GitHub), passkeys, SMS login, password reset, and magic
link support. All branding and feature configuration is controlled through the
[auth config](auth_config.md).

---

## Overview

The framework serves fully-featured auth pages directly from Django — no
separate frontend app required. Pages use the hosted bouncer risk/recovery gate
before exposing the real form, and all branding is configured via the structured
auth config object (group-owned, deep-merged from the parent chain).

```
/auth       → bouncer gate → login page
/register   → bouncer gate → registration page
/contact    → bouncer gate → contact/support page
/passkey    → passkey enrollment page (authenticated, not bouncer-gated)
/login      → honeypot decoy (traps bots)
/signin     → honeypot decoy
/signup     → honeypot decoy
```

---

## Setup

### 1. Settings

```python
# settings.py

# ---- Bouncer gate paths (file-backed, no runtime override) ----
BOUNCER_LOGIN_PATH    = 'auth'      # real login page path (default: 'auth')
BOUNCER_REGISTER_PATH = 'register'  # real registration page path
BOUNCER_PASSKEY_PATH  = 'passkey'   # passkey enrollment page path
BOUNCER_RECOVERY_SUPPORT_URL = 'https://support.example.com/help'  # reachable without Bouncer

# ---- Deployment-wide auth config default ----
AUTH_CONFIG = {
    "theme": {
        "app_title": "My App",
        "logo_url": "https://cdn.example.com/logo.svg",
        "layout": "editorial",
        "appearance": "system",
        "success_redirect": "/",
    },
    "login": {
        "methods": ["password", "google", "passkey"],
    },
    "registration": {
        "methods": ["password", "google"],
        "passkey_prompt": "optional",
    },
}
```

`AUTH_CONFIG` replaces all retired flat `AUTH_*` / `AUTH_REGISTER_*` settings.
See [Auth Config](auth_config.md) for the full schema and migration table.

### 2. Nginx — Static Assets & Favicon

The auth pages load CSS and JS from API endpoints (no Django static files):

```
GET /api/account/static/mojo-auth-theme.css   → responsive layout + appearance presets
GET /api/account/static/mojo-auth.js          → MojoAuth library
GET /api/account/static/mojo-hosted-bouncer.js → hosted recovery and form-token provider
GET /api/account/static/mojo-auth.css         → legacy light theme (if needed)
```

These are served by Django with `Cache-Control` headers. In production, nginx
can intercept and serve directly for better performance:

```nginx
server {
    listen 443 ssl;
    server_name app.yourproject.com;

    location = /favicon.ico {
        alias /var/www/yourproject/static/favicon.ico;
    }
    location = /apple-touch-icon.png {
        alias /var/www/yourproject/static/apple-touch-icon.png;
    }

    location /api/account/static/ {
        auth_request off;
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_cache_valid 200 1d;
        add_header X-Cache $upstream_cache_status;
    }

    # Public review intake must work without a pass. Django still authorizes
    # GET queue reads and POST /resolve using global security permissions.
    location ^~ /api/auth/bouncer/recovery {
        auth_request off;
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Set `theme.favicon_url` in `AUTH_CONFIG` to your favicon path — the template
includes `<link rel="icon" href="...">` when this key is non-empty. It
**replaces** the deployment's default icons rather than joining them: the five
`/favicon/*` links above (including `site.webmanifest`) are suppressed, so the
browser has exactly one candidate and cannot fall back to the host's icon. The
trade is that those pages then declare no web manifest and no
`apple-touch-icon`, so PWA install metadata, `theme-color`, and the iOS
home-screen icon are absent on the auth pages for that tenant. Leave the key
empty to keep the deployment's own set.

### 3. OAuth Setup

Enable Google/Apple/GitHub by configuring their provider credentials. The
login methods must also be included in `AUTH_CONFIG.login.methods` (or the
group's `metadata.auth_config.login.methods`) — all three are included by
default when no explicit list is set:

```python
# Google OAuth
GOOGLE_CLIENT_ID     = 'your-client-id'
GOOGLE_CLIENT_SECRET = 'your-client-secret'

# Apple OAuth
APPLE_CLIENT_ID = 'your-service-id'
APPLE_TEAM_ID   = 'your-team-id'
APPLE_KEY_ID    = 'your-key-id'
# Place your .p8 key in var/keys/

# GitHub OAuth
GITHUB_CLIENT_ID     = 'your-client-id'
GITHUB_CLIENT_SECRET = 'your-client-secret'
GITHUB_SCOPES        = 'read:user user:email'  # default
```

```python
# AUTH_CONFIG must include the provider in login.methods:
AUTH_CONFIG = {
    "login": {"methods": ["password", "google", "apple", "github"]},
    ...
}
```

A provider button renders whenever its method token is enabled — configure the
credentials before enabling a provider, or its button dead-ends on the
provider's error page.

The OAuth callback URL is the auth page itself (`/auth?code=xxx&state=yyy`).
That landing renders a branded "Signing you in" view instead of the sign-in
form while the completion runs — see
[OAuth callback pending view](#oauth-callback-pending-view).
The `mbp` pass and `mbs` hosted-session cookies use `SameSite=Lax` so they are included on the OAuth
redirect back from the provider.

---

## Templates

All templates live in `account/templates/account/` and can be overridden by
placing a file with the same path in your project's `TEMPLATES` directories.

| Template | Purpose |
|----------|---------|
| `auth_base.html` | Base layout: overlay, OAuth callback pending view, card, hero include, script setup |
| `auth_hero.html` | Left panel partial — override to swap imagery/messaging |
| `login.html` | Login page — extends base; all views + methods from auth config |
| `register.html` | Registration page — extends base; redirects to `/passkey` when `passkey_prompt != off` |
| `passkey_enroll.html` | Standalone passkey enrollment page |
| `oauth_consent.html` | OAuth 2.1 consent screen — extends base; see [oauth_server.md](oauth_server.md) |
| `bouncer_challenge.html` | Hosted Continue/recovery page ("One quick check"), themed by the hosted sign-in theme and the tenant's branding and custom CSS |
| `bouncer_decoy.html` | Explicit scanner honeypot |
| `bouncer_review_result.html` | No-JavaScript review receipt/error page |

### Template blocks (in `auth_base.html`)

| Block | Purpose |
|-------|---------|
| `page_title` | HTML `<title>` |
| `extra_css` | Additional `<link>` or `<style>` tags |
| `title` | Card heading (h1) |
| `subtitle_block` | Text below heading (login/register switcher link) |
| `content` | Main form content (views, inputs, buttons) |
| `switcher` | Bottom link (e.g., "Don't have an account? Create one") |
| `page_script` | Page-specific JavaScript |

### Content Security Policy — nonce your inline scripts

The hosted pages (`/auth`, `/register`, `/passkey`, `/contact`), including their
challenge shells, **can** be
served with a nonce-based `Content-Security-Policy`, where `script-src` carries a
fresh per-request nonce and **no `'unsafe-inline'`**, so any `<script>` without
that nonce will not execute.

**The header is opt-in and off by default** — `AUTH_CSP_ENABLED` ships `False`,
so nothing below binds until a deployment sets it `True`. The
`nonce="{{ csp_nonce }}"` attributes are stamped into the shipped templates
regardless; a nonce with no CSP is inert.

Stamp the nonce anyway when you override one of the templates above, or add
JavaScript through `{% block page_script %}` / `{% block extra_css %}` — it costs
nothing today and is what lets the deployment turn the header on later:

```html
{% block page_script %}
<script nonce="{{ csp_nonce }}">
  // your page script
</script>
{% endblock %}
```

`csp_nonce` is always present in the context of these pages. Leave
`{{ x|json_script:"id" }}` tags alone — Django emits them as
`type="application/json"` data blocks, which CSP never checks. Style attributes
and `<style>` tags need nothing: `style-src` keeps `'unsafe-inline'` so the
tenant `custom_css` override keeps working.

To enable it, set `AUTH_CSP_ENABLED = True` — together with
`AUTH_CSP_REPORT_ONLY = True` first if you already ship template overrides, so
violations are reported instead of enforced. Full policy, rationale, rollout and
settings: [Content Security Policy](../security/csp.md).

### Interpolating context into inline JS — always `|escapejs`

Any context value you put inside a JS **string literal** must carry `|escapejs`,
and it must come *after* any `default:` filter:

```html
<script nonce="{{ csp_nonce }}">
    var PASSKEY_URL = "{{ passkey_url|default:'/passkey'|escapejs }}";
</script>
```

Autoescaping alone is not enough here and gets it actively wrong. `<script>` is
a raw-text element, so the HTML parser never decodes entities inside it: the `&`
joining two query params is autoescaped to `&amp;` and the literal reaches the
browser holding that verbatim, so a URL like `/passkey?group_uuid=…&redirect=…`
arrives with an `amp;redirect=` param and the real one silently missing.
`escapejs` emits `\uXXXX` escapes the JS engine decodes at parse time, and
returns a `SafeString` so autoescaping never runs twice.

Two things not to do:

- **Do not add `|escapejs` in an attribute** (`href`, `src`). The parser *does*
  decode entities there, so plain autoescaping is already correct; `escapejs`
  would put a literal backslash-`u` escape in the link.
- **Do not reach for `|safe`** in a script literal. It fixes the ampersand by
  reopening the string-literal breakout that autoescaping currently closes.

This rule is codebase-wide, not a property of one file. Every shipped template
that interpolates a value into a `<script>` string literal carries `|escapejs`
(`auth_base.html`, `contact.html`, `login.html`); `bouncer_challenge.html`
interpolates nothing into a script — its config travels in a `json_script`
data block;
`auth_base.html` also keeps the same note as a `{% comment %}` beside its block.

A `<style>` block is raw-text too — and there is no `escapecss` filter. So a
`{{ }}` interpolated into a `<style>` element cannot be made safe by any filter:
it must instead be a value that is provably **not attacker-influenced** (admin-set
config, a per-render hex nonce, a conf-file-only setting). The three that ship
this way — `auth_base.html`'s `custom_css|safe`, `bouncer_challenge.html`'s
`custom_css|safe` (the same tenant stylesheet, loaded the same way), and
`bouncer_decoy.html`'s `accent_color` — are enumerated in a reviewed allowlist;
adding another is a security decision, not a formatting one. The challenge's
own page `<style>` interpolates nothing: the tenant accent is an autoescaped
`style` attribute on `<body>`.

Both rules are enforced by a standing audit:
`test_shipped_templates_raw_text_interpolations_are_safe`
(`tests/test_auth/bouncer_forms.py`) walks **every** shipped template and fails
the build when a `<script>` string-literal interpolation is missing `|escapejs`,
or a `<style>` interpolation is not in the reviewed allowlist. There is no
per-file list to maintain — a new template is covered the moment it ships.

### Overriding the hero panel

Create `templates/account/auth_hero.html` in your project:

```html
<div class="mat-hero">
    <div class="mat-hero-picture" aria-hidden="true">
        <img class="mat-hero-image mat-hero-image-light"
             src="/static/hero-light.jpg" alt="">
        <img class="mat-hero-image mat-hero-image-dark"
             src="/static/hero-dark.jpg" alt="">
    </div>
    <div class="mat-hero-shade"></div>
    <div class="mat-hero-top">
        <img class="mat-hero-logo" src="/static/logo-white.svg" alt="My App" />
        <a class="mat-hero-back" href="https://myapp.com">Back to website &rarr;</a>
    </div>
    <div class="mat-hero-bottom">
        <div class="mat-hero-headline">Your headline here</div>
        <div class="mat-hero-sub">Supporting text</div>
    </div>
</div>
```

Or set the appropriate keys in `AUTH_CONFIG.theme` and the default template
handles it. The common `hero_image_url` supplies both appearances unless
`hero_image_url_light` and/or `hero_image_url_dark` override it. Hero artwork
is rendered only by the `branded-panel` and `editorial` layouts.

---

## CSS Theme

The hosted theme in `mojo-auth-theme.css` separates layout from appearance.
`light`, `dark`, and `system` swap design tokens while every layout shares the
same semantic form markup:

```css
:root {
    --mat-page-bg: #f2efe8;
    --mat-card-bg: #fffdf9;
    --mat-accent: #6384ff;
    --mat-input-bg: #f7f4ee;
    --mat-border: #d9d4ca;
    --mat-text: #171923;
    --mat-muted: #696b73;
    /* OAuth callback pending view */
    --mat-track: #e3ded4;          /* dark: #1c2534 */
    --mat-danger-text: #c62828;    /* dark: #ef9a9a */
    --mat-success-strong: #2e7d32;
    --mat-pending-shadow: …;       /* disc shadow, per appearance */
    /* bouncer challenge failure ring */
    --mat-warn: #d9952b;           /* dark: #e0a43a */
    --mat-warn-text: #8a5a12;      /* dark: #f0c27a */
}
```

The tenant accent (`theme.accent_color`) is set inline on `<body>`
(`style="--mat-accent:…"`), so any token **derived** from the accent is declared
on `body` or a descendant, never on `:root` — a `:root` `color-mix()` resolves
against the default accent and ignores the tenant's. `--mat-accent-hover` lives
on `body` for that reason; the pending view's darker accent shade
(`--mat-pending-strong`) lives on `.mat-pending`, and the bouncer challenge's
(`--mbg-strong`) on `.mbg`. Browsers without `color-mix()` (Safari/WebView before
16.2) fall back to the plain accent for both through an
`@supports not (color: color-mix(…))` block, so the primary button never turns
transparent behind its white text. Because `body` declares its
own `--mat-accent-hover`, custom CSS that overrides it must target `body` too —
a `:root { --mat-accent-hover: … }` value is shadowed by the `body` rule.

The stylesheet is served with a day-long public cache, so `auth_base.html` and
`bouncer_challenge.html` load it as `mojo-auth-theme.css?v=<first 10 hex of its
SHA-256>`, the same rule as `mojo-auth.js` and `mojo-hosted-bouncer.js`. A `?v=`
that does not match the served file is answered `no-store`. Change the CSS and the version together —
`tests/test_auth/hosted_script_version.py` fails with the value to set.

### Custom CSS — runtime overrides

Set via `AUTH_CONFIG.theme.custom_css` (inline `<style>` block) or
`AUTH_CONFIG.theme.custom_css_url` (external `<link>`):

```python
AUTH_CONFIG = {
    "theme": {
        "custom_css": ":root { --mat-accent: #e74c3c; --mat-page-bg: #1a1a2e; }",
        # OR:
        "custom_css_url": "https://cdn.yourapp.com/auth-overrides.css",
    }
}
```

`custom_css` must not contain `<`, `@import`, or external URL references
(`://`). `custom_css_url` must be an `https://` URL. These are enforced at save
time on Group REST writes and recommended to enforce on `AUTH_CONFIG` too
(the validator is public: `auth_config.validate_auth_config`).

### Layouts

| `theme.layout` | Behavior |
|----------------|----------|
| `minimal` (default) | Quiet centered form with no hero artwork |
| `compact` | Roomier centered panel for more login methods |
| `branded-panel` | Split card with a contained brand/art panel |
| `editorial` | Wide art-directed split treatment for premium site branding |

`card` and `fullscreen` remain accepted aliases for `compact` and
`branded-panel`. `theme.appearance` is independently `light`, `dark`, or
`system`; `system` uses `prefers-color-scheme` without JavaScript.

For QA and previews, `?auth_theme=<preset>&auth_appearance=<mode>` may override
those two enum values for the current auth journey. Unknown values fall back to
configuration, and the override is propagated across hosted auth pages.

The bouncer challenge resolves the same group theme and loads the same
stylesheet. It uses `app_title` and `logo_url` for the destination identity
(an explicitly set `BOUNCER_CHALLENGE_LOGO_URL` fills in an empty `logo_url`, and
an explicitly set `BOUNCER_CHALLENGE_BRAND` replaces an `app_title` that is still
the code default; a configured tenant title wins; otherwise the sign-in page's
own values: no logo, "DJANGO MOJO"),
`accent_color` for its ring and buttons, `appearance` (and the
`?auth_appearance=` override) for light/dark/system, the tenant's
`custom_css_url` / `custom_css`, and `auth_provider_name` in the "Secure
sign-in via …" footer.

---

## URL Routes

| Path | Method | View | Description |
|------|--------|------|-------------|
| `/{BOUNCER_LOGIN_PATH}` | GET | `on_login_page` | Bouncer-gated login page. An `ev:`/`ec:`/`dv:` `?token=` is 302'd to its confirmation landing **before** any bouncer work — see below |
| `/{BOUNCER_REGISTER_PATH}` | GET | `on_register_page` | Bouncer-gated registration page |
| `/{BOUNCER_PASSKEY_PATH}` | GET | `on_passkey_enroll_page` | Passkey enrollment (authenticated) |
| `/{OAUTH_SERVER_PATH}/authorize` | GET | `on_authorize` | OAuth 2.1 consent screen — not bouncer-gated; redirects to `/{BOUNCER_LOGIN_PATH}?redirect=` when there is no session. `X-Frame-Options: DENY` unconditionally |
| `/{BOUNCER_CONTACT_PATH}` | GET | `on_contact_page` | Bouncer-gated contact/support page |
| `/login` | GET | `on_decoy_page` | Honeypot decoy |
| `/login` | POST | `on_decoy_post` | Dead endpoint — logs, returns fake error |
| `/signin` | GET/POST | (same) | Honeypot decoy |
| `/signup` | GET/POST | (same) | Honeypot decoy |
| `/api/auth/config` | GET | `on_auth_config` | Public auth config for custom front-ends |
| `/api/account/bouncer/assess` | POST | `on_bouncer_assess` | Public legacy signal assessment or render-descriptor hosted check/submit/confirm/token operation; see [Bouncer](bouncer.md#hosted-descriptor-protocol) |
| `/api/auth/bouncer/recovery` | POST | `on_review_request` | Public signed-ticket review intake; no pass/cookies required; [request/response](bouncer.md#recovery-and-review-intake) |
| `/api/auth/bouncer/recovery` | GET | `on_review_queue` | Global `view_security` / `manage_security` / `security`; bounded queue or exact reference lookup |
| `/api/auth/bouncer/recovery/resolve` | POST | `on_review_resolve` | Global `manage_security` / `security`; records resolution, does not clear restrictions |
| `/api/account/bouncer/event` | POST | `on_bouncer_event` | Client event reporting |
| `/api/account/static/mojo-auth-theme.css` | GET | Static | Responsive layout and appearance presets |
| `/api/account/static/mojo-auth.js` | GET | Static | MojoAuth JS library |
| `/api/account/static/mojo-hosted-bouncer.js` | GET | Static | Public hosted recovery controls and scoped form-token provider |
| `/api/account/static/mojo-auth.css` | GET | Static | Legacy light theme CSS |
| `/api/auth/verify/email/confirm` | GET | `on_email_verify_confirm` | Email-verification confirmation landing (`ev:`) — renders only |
| `/api/auth/email/change/confirm` | GET | `on_email_change_confirm_get` | Email-change confirmation landing (`ec:`) — renders only |
| `/api/account/deactivate/confirm` | GET | `on_account_deactivate_confirm_get` | Deactivation confirmation landing (`dv:`) — renders only |

All root-level paths (`/auth`, `/register`, `/passkey`, etc.) are registered
as absolute URLs and bypass the `/api/` prefix.

### Confirmation landings, and the `/auth` compatibility redirect

The three landing GETs above are **presentation only**: they read the token out
of `request.DATA`, hand it back to the page as an inert `json_script` data
block, name no account, and change nothing. Only the button — an explicit
`fetch` POST with `credentials: "omit"` — acts. They are standalone pages: they
do NOT extend `auth_base.html`, carry no CSP nonce, and load nothing from
another origin. Each has its own 10/IP/hour bucket, separate from the POST
budget, so previews and reloads cannot eat someone's confirmation attempts.

The button's POST target is **not** always the landing's own path. `dv:` posts
to `POST /api/account/deactivate/confirm`, which issues nothing anyway; `ev:`
posts to `POST /api/auth/email/verify/confirm` and `ec:` to
`POST /api/auth/email/change/apply` — confirm-only siblings that commit the
change and hand back no session. The endpoints sharing those two landings'
paths end in `jwt_login` and remain the SPA contract they always were: a
landing pointed at one would deliver an access+refresh pair, `last_login` and a
`UserLoginEvent` into whatever browser opened the emailed link. The map lives
in `token_landing.CONFIRM_ROUTES`.

Emailed `ev:`/`ec:`/`dv:` links point at these paths directly (see
`mojo/apps/account/utils/webapp_url.py`). Links **already in inboxes** use the
old `/auth?flow=…&token=…` shape, so `on_login_page` calls
`token_landing.landing_redirect(request)` immediately after the `DISABLE_LOGIN`
check and 302s them to the right landing. That has to happen server-side and
before the bouncer: the challenge page stashes only `pr:` and `iv:` tokens, so a cold
visitor's `ev:`/`ec:`/`dv:` token would otherwise be destroyed. Routing keys on
the **token prefix**, never on `flow=` — `flow` is read nowhere in the
framework and is attacker-supplied. `ml:`, `pr:`, `iv:` and token-less requests
fall through unchanged.

---

## Auth Page Features

### Login page (`/auth`)

Methods rendered are those listed in the resolved auth config's
`login.methods`. Available tokens: `password`, `sms`, `passkey`, `magic`,
`google`, `apple`, `github`.

- `password` — email/password sign in
- `sms` — phone number + SMS code sign in (6 digits unless `SMS_OTP_LENGTH` says more; the wording follows the setting and the code box always takes up to 10)
- `google` — Google OAuth redirect flow
- `apple` — Apple OAuth redirect flow
- `github` — GitHub OAuth redirect flow
- `passkey` — WebAuthn discoverable credential flow
- `magic` — send a one-click sign-in email
- Forgot password (code or link method; auto-routes via SMS when identity is phone)
- Reset code entry / set new password (from `?token=pr:...`)
- Accept an invitation: choose a password (from `?token=iv:...`)
- Two-step verification: when a sign-in answers with an MFA challenge
  (`mfa_required`), the page shows an authenticator-code step (with a
  recovery-code option), then any required permanent-password step, before it
  stores a session. The step is built in `auth_base.html`, so `/auth` and
  `/register` both have it. A submitted code spends the challenge, so a wrong or
  uncertain answer asks the person to sign in again. Client behaviour, helpers
  and the abort `signal` option are in the
  [web developer reference](../../web_developer/account/auth_pages.md#two-step-verification).
  OAuth logins keep skipping MFA by default ([oauth.md](oauth.md#mfa-behaviour)).

#### Magic-link request confirmation

The hosted magic-link view permits one pending request at a time. A successful
API response replaces the email form with a **Check your inbox** state showing
the submitted address as plain text. **Resend Login Link** remains disabled
for 60 seconds, then becomes available; **Use a different email** restores the
form. Request errors restore the controls and show the usual error message.

The last submitted address and resend deadline are stored in `sessionStorage`
under `mat_magic_sent:<group_uuid>` (`default` for unscoped pages), so a reload
in the same tab retains an unexpired wait. Storage failures leave the current
page functional, but the wait then lasts only for that page load. No login
token is stored by this flow. The countdown is a convenience, not a security
limit: server-side send limits still apply, and the generic API response does
not prove account existence or inbox delivery. See
[Magic Login Links](../../web_developer/account/magic_login.md).

#### A reset link survives a cold bouncer challenge

A `pr:` reset or `iv:` invite link handed to somebody with **no session** does not land on `/auth`
first — it lands on the bouncer challenge page, which then redirects to
`/auth` **without** the `token` query parameter. The server's forwarding
allowlist does not carry `token`, deliberately: adding it would put a live
credential into a redirect target the bouncer constructs.

So the token makes the hop through `sessionStorage` instead, which survives a
same-origin, same-tab navigation — which is exactly what that redirect is:

1. The hosted challenge client reads `token` from `window.location.search`, and
   if it starts with `pr:` or `iv:`, stashes it as `sessionStorage["mat_reset_token"]`
   **before** its redirect.
2. `login.html`, at its token-detection point, falls back to that key when the
   URL carries no token: the guarded `readResetToken()` helper
   → open the set-password view.

If sessionStorage refuses the write, the hosted client first confirms the pass
cookie, then performs one reload of the original reset-link URL. That URL
already contains the token; it is never appended to another destination.
`login.html` keeps the URL token in page memory before attempting storage and
strips it from the address bar. Stash reads, writes, and deletes are guarded,
so refused storage does not prevent the set-password form from opening or submitting. An arriving or stashed reset link takes precedence over an older code-reset email saved in the tab.

Both paths are template/JS only. There is **no** auth route change, no new
forwarding allowlist entry, and no token added to any query string the server
emits.

**This fixed a live bug, not just a new-feature gap.** Before it, the printed
or emailed link failed its *first* click for every recipient without a session
cookie — they landed on a sign-in form holding a perfectly valid token nothing
ever looked at — and it worked only if they happened to click the link a
second time. The admin portal's existing "Send reset link" action was broken
by the same mechanism, and is fixed by the same two template changes.

**The stash is single use, like the token in it.** `login.html` removes
`mat_reset_token` as soon as a redemption ATTEMPT resolves — success *and*
failure. A stash left behind after a failed attempt (weak password, expired,
already used) is replayed by the next token-less visit to `/auth`, which greets
the visitor with "already used" instead of a login form; that was observed
live. The token stays in a page-closure variable for the rest of that page
load, so the weak-password retry — which the server deliberately does not burn
the token on — still works.

**An invite link uses the same view.** An `iv:` token, from the URL or the
stash, opens the set-password view titled "Accept your invitation". Submitting
it calls `POST /api/auth/password/reset/token`, which sets the password, marks
the email verified and signs the person in. When that call refuses the link,
the page says so and lands on sign-in: `Expired token` → "This invitation link
has expired…", `Token already used` → "This invitation has already been
used…", and `Invalid token…` or `Account is disabled` → "This invitation link
isn't valid…". A weak password keeps the form and the token for a retry, as it
does for `pr:`. A dead link is reported when the person presses the button, not
when the page opens. The endpoint refuses a disabled account before writing
anything, for `pr:` and `iv:` alike, so the link stays unused.

Template overrides must retain the hosted client's handoff, confirmed-cookie
fallback, and login page's guarded token handling for first-click reset links.

**Anti-enumeration UX (SMS view).** `on_sms_login` is deliberately generic — it
returns the same success response whether or not the phone number has an account,
and only actually sends a code to a real account. `login.html` reflects this
honestly: the SMS view states up front that a code arrives only if the number is
already linked to an account, shows a non-committal post-submit message (no false
"we sent a code" certainty), and surfaces a "Create an account" link so a person
with no account has a clear path out. A snooping third party still learns nothing.
Do not change `on_sms_login` to branch on account existence — the privacy
guarantee depends on the uniform response.

**This invariant is now actually enforced for the no-phone case.** It used to
leak: `_send_otp` raises `ValueException("No phone number on file for this
account")`, and `on_sms_login` called it unguarded — so a real account with no
phone number answered 400 while an unknown identifier answered 200, which is
the enumeration oracle the paragraph above forbids. `on_sms_login` now handles
the no-phone case at the call site, returning the same generic body and filing
a `sms:login_no_phone` incident so the operator still gets the signal.
`_send_otp` keeps its raise for its other, authenticated callers
(`/auth/sms/send`), which are entitled to a real error. Send failures are
absorbed the same way — the response is identical whatever the transport did.

The page leads with the **primary credential**: when `password` is in
`login.methods` the sign-in form is the landing view and every other method
(SMS, passkey, Google, Apple, GitHub) is a button below an "or continue with"
divider.
When `password` is **not** a method but `sms` is (a passwordless config), the
page opens directly on the SMS phone-entry form, with passkey/OAuth as
secondary buttons — so SMS login is never buried.

**Passkey failure UX.** WebAuthn collapses "no passkey on this device", "user
cancelled", and "timed out" into a single `NotAllowedError` (a privacy
guarantee), and the browser's raw `DOMException` message carries a W3C spec
URL. `mojo-auth.js` maps every passkey rejection to one plain-language message
before it reaches the page (the real error is still `console.error`-logged for
QA), so a spec link or stack-trace string never renders. As defense in depth,
`auth_base.html`'s `showMessage` helper runs `MojoAuth.sanitizeMessage()` on
every **error**-type message at the render layer — so any page extending the
base (login, register, contact, passkey enrollment) strips a stray URL even if
an upstream error path was missed. On the hosted login page a passkey failure
also offers an inline **"Sign in with a text code instead"** recovery action
that switches to the SMS view — shown only when the group offers SMS login and
the SMS view isn't already active. See
[web_developer/account/auth_pages.md](../../web_developer/account/auth_pages.md)
for the exact rejection contract consumed by custom front-ends.

**Decline messages.** All hosted forms use `MojoAuth.getError()` to show
plain-language geofence restrictions and guidance for VPN/proxy/Tor or location
lookup failures. Other refusals use the response's `message` or `detail`,
including the first nested error, before a readable `error`. Machine codes
without an explanation receive a retry/support fallback. The original error
object remains available for diagnostics; enforcement and API responses are
unchanged. Deploy `mojo-auth.js` together with `auth_base.html`, whose version
query follows the script's SHA-256 so browsers fetch the updated formatter. The
theme stylesheet `mojo-auth-theme.css` is versioned by the same rule.

- Session check on load (asks "Continue as …?" before continuing a stored session)
- OAuth callback handling (`?code=...&state=...`) — see the pending view below
- Magic link token handling (`?token=ml:...`)

### Stored session: "Continue as …?"

The login and register pages never continue a session already stored in the
browser on their own: someone else may have planted it with their own sign-in
link. `auth_base.html` refreshes the stored session, reads the account from
`GET /api/user/me` with the new access token, and shows "Continue as
<display name>?" with a masked email (`j***@example.com`, the
`oauth_pending.mask_email` rule) or, without an email, "phone ending 42". The
full email and phone number are never written to the page, storage or URL. A
display name that contains the email, or the last 7 digits of the phone number in
any format, is replaced by the masked form.

- **Continue** goes to the redirect target, but only while the stored session is
  still the one the prompt named. The page compares the `Authorization` value it
  used for the lookup on the click and again right before the redirect. If
  another tab replaced the session, the page asks again about the new one; if
  the session is gone (or is now group-scoped), it shows the form. Neither case
  logs anything out.
- **Use another account** calls `MojoAuth.logout()` and shows the form. It
  clears this browser only; nothing is revoked on the server.
- If the account can't be named, the page still asks, with generic wording.

There is no prompt on a `?token=` or `?code=&state=` landing, with
`force_reauth=1` or `signed_out=1`, for a group-scoped session, for the Admin
source session, or on any page whose context sets `skip_session_check`
(passkey enrollment, consent, device and `/contact`). `/contact` is a form, not
a sign-in, so it never checks the stored session.

A deployment that replaces `auth_base.html` doesn't get the prompt and must add
its own.

### Signed-out landing (`?signed_out=1`)

An app on its own host signs people in through the hosted `/auth` page, which
stores its access and refresh tokens in the **auth host's** `localStorage`. The
app's sign-out clears only the app's storage, so without help the next "Sign in"
refreshes the hosted page's tokens and offers to continue as the same person,
which on a shared machine is the previous person.

`/auth?signed_out=1` handles this. `_auth_context` sets `signed_out = True` and
forces `skip_session_check`, and `auth_base.html` calls `MojoAuth.logout()`
**before** the session check, then shows "You're signed out." above the normal
form with the same `redirect`. The page never navigates by itself. The bot
challenge forwards `signed_out` with the other params, so the landing survives a
cold challenge.

Split-host apps should send signed-out visitors to
`/auth?redirect=<app url>&signed_out=1&force_reauth=1`; `force_reauth=1` keeps an
older django-mojo, which ignores `signed_out`, showing the form. Same-origin apps
(the packaged Admin) do not need it: their sign-out already clears the same
storage. The landing does not revoke tokens server-side; `POST /api/auth/sessions/revoke`
ends every session of the account.

### OAuth callback pending view

When a page built on `auth_base.html` loads with `?code=` **and** `?state=`
(the return from Google, Apple or GitHub), `_auth_context` sets
`oauth_callback = True` and the template renders, in the first byte of HTML:

- `mat-oauth-pending` on `<body>` — the render-blocking theme stylesheet hides
  `.mat-page` and shows `#mat-pending` full screen, so the sign-in form never
  paints, even if no script runs;
- `#mat-pending` with `data-state="pending"`: the tenant brand (logo or
  `brand_name`), an animated glyph, a `role="status" aria-live="polite"` status
  line, and a "Secure sign-in" footer;
- `inert aria-hidden="true"` on `#mat-page` and `aria-hidden="true"` on the idle
  `#mat-overlay`, so the hidden form is out of the keyboard and screen-reader
  order.

The page script makes the **one** `completeOAuthLogin` call (the single-fire
contract from #315), then immediately removes `code`/`state` from the URL with
`history.replaceState`, so a reload never re-posts a spent code. The call drives
`data-state`:

| `data-state` | When | Shows |
|---|---|---|
| `pending` | On landing | Spinner, "Signing you in…", "Confirming your account with <Provider>" |
| `slow` | Still pending after 15 s | "Still signing you in…" and a **Start over** link; the spinner keeps going and a late result still succeeds or fails normally |
| `success` | Completion succeeded | "Welcome back, <first name>" ("Welcome, <first name>" when `is_new_user`) with initials from `user.display_name`; no name → plain check and "You're signed in" (`data-named="0"`) |
| `redirect` | 0.9 s later | "Taking you to <destination>…" (the brand name for a same-origin destination, the host otherwise) with a progress bar while `_mat.redirect()` and any cross-origin handoff run |
| `failure` | Completion refused or threw | "We couldn't finish signing in", the sanitized server message, **Try again with <Provider>**, and **Use a different sign-in method** |

- **Try again** calls `MojoAuth.startOAuthLogin(provider)` — a fresh provider
  redirect, never the old code. It is hidden for a 429 and for a geofence
  refusal (retrying cannot help), and when the provider is unknown (blocked
  `sessionStorage`, unless exactly one OAuth method is enabled).
- **Use a different sign-in method** ends the view in place: the form returns,
  the failure message stays in `#mat-message`, and focus moves to the first
  control of the active view.
- **Start over** is a plain link to a fresh `/auth` (or `/register`) carrying
  `group_uuid`/`redirect`/`next`/`returnTo`/`back`/`force_reauth`/theme params,
  never `code`/`state`. A late result after it is clicked is ignored; tokens
  already saved still sign the person in on the fresh page. If the page script
  never ran, CSS alone reveals it 15 s after load
  (`.mat-pending[data-state="pending"] .mat-pending-slow-actions`) —
  `PENDING_SLOW_MS` in `auth_base.html` must equal that delay.
- A temporary-password result, a refused destination, or a refused handoff
  code ends the view through `_mat.hideOverlay()` and shows the normal page:
  the password-change view for a temporary password, the error message for a
  refusal.
- Restored from the back/forward cache while the view has not ended, the page
  reloads (no code in the URL any more) instead of showing a frozen spinner.
- `prefers-reduced-motion`: no ripples, flash or pulsing, a slower spinner,
  instant entrances; the 15 s reveal is unchanged.

Only the OAuth callback uses this view. Password, passkey, SMS, magic-link and
reset sign-ins keep the `.mat-overlay` "Signed in!" overlay. A consumer
override of `auth_base.html` keeps its own behavior: an older copy is
unchanged, and a copy that has the new script but no `#mat-pending` falls back
to the inline "Completing sign-in…" message.

### Registration page (`/register`)

- Fields and identity field driven by `registration.fields` / `registration.identity_field`
- The default email/password form requires `password` in `registration.methods`.
  A phone identity with `verify: "sms"` also enables a form when the methods list is empty.
- OAuth sign-up buttons appear independently for providers in both
  `registration.methods` and `login.methods`. The supported providers are
  Google, Apple, GitHub and Microsoft.
- With registration closed, or with no available form or provider, the page
  says "Sign-up isn't available here."
- Terms & conditions checkbox (when `theme.terms_url` is set)
- When `registration.passkey_prompt` is `"optional"` or `"required"`, redirects
  to `/passkey` after signup
- Phone-first flow when `phone` field has `verify: "sms"` in the schema
  (3-step state machine: phone → SMS code → profile)
- **Passwordless registration** — the form omits the password input when
  the schema omits that field, or when a verified-phone identity permits SMS
  sign-up with the password method disabled. The server ignores a submitted
  password in either case. [Passwordless registration](auth_config.md#passwordless-registration).
- **Existing-phone login via register** — when the schema marks `phone` with
  `verify: "sms"` and the submitted phone already belongs to an account, the
  SMS-verified token proves phone ownership and the requester is signed into
  the existing account instead of receiving a duplicate error. The submitted
  profile fields are ignored; the existing account is unmodified. Without
  `verify: "sms"` on the phone field, an existing phone is still a hard
  duplicate error.
  - If `group_uuid` is supplied and the existing account is not yet a member
    of that group, a `GroupMember` is created and `USER_REGISTERED_HANDLER`
    fires for that group (per-group setup runs). If the account is already a
    member, it is a pure login and `USER_REGISTERED_HANDLER` does not fire.
  - The hosted form reads the `account_exists` flag from
    `/auth/phone/register/verify` and skips the profile step (step 3)
    entirely, submitting the register call immediately with only
    `phone` + `verified_phone_token`.

### SMS code autofill

Every OTP text — the SMS-code login (`_send_otp`) and the registration
phone-verify (`/auth/phone/register/start`) — is a **plain single line**:

```
Your verification code is: 123456
```

There is no `@host #code` binding line. `_otp_sms_body()`
(`mojo/apps/account/rest/sms.py`) does not append one, and
`tests/test_auth/sms_otp_autofill.py` asserts it never does: the WebOTP path
was dropped because the binding line suppressed Chrome's own native
one-time-code chip.

Autofill therefore comes from the platform, not from page JavaScript. Android
Chrome and iOS both offer the code from a message in this shape when the input
carries `autocomplete="one-time-code"`, which the hosted login (SMS view) and
registration (stepped verify) pages both set.

### Passkey enrollment page (`/passkey`)

Not bouncer-gated. Themed by the resolved auth config. Reads the JWT from
localStorage and runs the WebAuthn registration round-trip client-side. Used
post-registration (when `passkey_prompt != off`) and standalone from account
settings.

Enrollment rejections are mapped just like sign-in, but with
enrollment-flavored copy (e.g. `InvalidStateError` → "This device may already
have a passkey for this account.", cancel/timeout → "Passkey setup was
cancelled or timed out. You can try again.") — the raw `DOMException` from
`navigator.credentials.create()` never renders here either.

### When methods are disabled

Methods absent from `login.methods` / `registration.methods` are excluded from
the rendered HTML server-side. When all OAuth providers and passkeys are
absent, the "or continue with" divider is excluded entirely.

The hosted login page offers registration links when registration is enabled
and a password form, verified SMS form or provider is available. Otherwise it
omits the main switcher and the SMS view's "Create an account" link.

The hosted pages pass their group to OAuth `begin` too, so the same switch
closes sign-up through Google, Apple, GitHub and Microsoft: a new account is
refused, while an existing or invited one still signs in. A provider left out
of `registration.methods` is refused for new accounts the same way.

---

## Configurable Registration Form

`registration.fields` drives both the bouncer-rendered register form and the
server-side validator. See [Auth Config — registration](auth_config.md)
for the schema and `register_schema.py` for the field resolution logic.

```python
# Phone-as-identity example via AUTH_CONFIG
AUTH_CONFIG = {
    "registration": {
        "fields": [
            {"name": "first_name", "required": True},
            {"name": "last_name",  "required": True},
            {"name": "phone",      "required": True, "verify": "sms"},
            {"name": "dob",        "required": True},
            {"name": "password",   "required": True},
        ],
        "identity_field": "phone",
        "min_age": 13,
    }
}
```

Omitting `password` from the field list makes registration **passwordless** — the account is created with an unusable password and the user signs in via SMS code. The schema must include a `phone` field with `verify: "sms"` for a passwordless config to be valid (enforced at config-write time and defensively on every registration request):

```python
# Passwordless registration — no password field
AUTH_CONFIG = {
    "registration": {
        "fields": [
            {"name": "first_name", "required": True},
            {"name": "last_name",  "required": True},
            {"name": "phone",      "required": True, "verify": "sms"},
        ],
        "identity_field": "phone",
    }
}
```

**Dev-mode SMS bypass:**

```python
AUTH_PHONE_VERIFY_DEV_BYPASS_CODE = "000000"   # DO NOT SET IN PROD
```

> **File-only setting.** This key is read with `settings.get_static`, so it can
> only be armed from process-static config (env or the Django settings file) —
> a `Setting` row in the DB/Redis plane is ignored. That is deliberate: it
> accepts a fixed code in place of the real SMS code, so a DB-settable version
> would let anyone able to write a global setting arm an authentication bypass
> at runtime. It also keeps the startup warning in `AppConfig.ready` honest —
> the warning and the enforcement read the same source.

Two endpoints back the phone-verify flow:

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/api/auth/phone/register/start` | Body `{phone}` → `{session_token, expires_in}`. Accepts phones that already have accounts (the register flow handles the login). |
| POST | `/api/auth/phone/register/verify` | Body `{session_token, code}` → `{verified_phone_token, expires_in, account_exists}`. `account_exists` is `true` when the verified phone already belongs to an account — the hosted form uses this to skip the profile step. A wrong code returns 400 but does **not** consume the session — the caller may retry the correct code on the same `session_token` within the TTL. Only a successful match consumes the session. The returned `verified_phone_token` is single-use. |

### Extra (non-canonical) fields

`registration.fields` is a **closed** set of canonical `User` columns
(`first_name`, `last_name`, `email`, `phone`, `dob`, `password`). For
consumer-specific data — promo codes, referral/tracking tokens — declare
`registration.extra_fields` instead. Default is empty (no extra fields, no
behavior change for other tenants):

```python
AUTH_CONFIG = {
    "registration": {
        "extra_fields": [
            {
                "name": "promo",
                "label": "Promo code",
                "help_text": "Use the code from your invitation.",
            },
            {"name": "ref", "capture_only": True},
        ],
    }
}
```

Each entry may use legacy string shorthand (`"ref"`) or object form:
`{"name", "label"?, "required"?, "capture_only"?, "help_text"?}`. The two
new presentation properties are strict: `capture_only` is a boolean and
`help_text` is a string. Runtime normalization defaults `required` and
`capture_only` to `false`, `help_text` to empty, and a missing label to the
title-cased name. Config validation rejects a capture-only field marked
required. If unvalidated deployment or legacy persisted config contains that
contradiction, the runtime fails safe by treating it as optional. Names that
collide with canonical/identity fields (`first_name`, `last_name`, `email`,
`phone`, `dob`, `password`, `username`, `phone_number`); tenancy, navigation,
or display controls (`group`, `group_uuid`, `redirect`, `next`, `returnTo`,
`back`, `webapp_base_url`, `redirect_uri`, `force_reauth`, `auth_theme`,
`auth_appearance`); credential/device controls (`token`, `code`, `state`,
`auth_code`, `bouncer_token`, `verified_phone_token`, `session_token`,
`mfa_token`, `access_token`, `refresh_token`, `recovery_code`,
`current_password`, `new_password`, `duid`, `muid`, `fp`); or OAuth/passkey
controls (`client_id`, `response_type`, `scope`, `code_challenge`,
`code_challenge_method`, `code_verifier`, `grant_type`, `resource`,
`challenge_id`, `credential`) are rejected at config-write time and normalized
away from unvalidated config. Like `registration.fields`, this resolves
per-group down the parent chain.

**Render behavior** (hosted register page): a visible field renders an explicit
label and, when configured, escaped help text connected to its input with
`aria-describedby`. If its matching URL query param is present (for example,
`/register?promo=WELCOME100`), the value is captured silently and the row stays
hidden; otherwise the page reveals the input. A `capture_only` field never
emits a row or editable input, even when its query value is absent. The hosted
collector receives a server-sanitized matching query value and includes it in
the registration payload. One value is accepted only when it is a non-empty
scalar string no longer than 512 characters and contains no ASCII controls.
Repeated/list-shaped, empty, control-bearing, and oversize values are dropped,
never truncated. Visible inputs expose the same 512-character maximum.
`required` remains a client-side UX hint only.

Safe declared values survive a Bouncer challenge on `/register` and `/auth`
and the login/register switcher in either direction. They do not propagate to
passkey, public-contact, or OAuth-consent destinations. The allowlist is the
resolved `registration.extra_fields` schema; the legacy
`REGISTRATION_EXTRA_FIELDS` capture setting does not authorize URL forwarding,
and undeclared `utm_*` or other query keys remain absent. Values are encoded as
query data with `urlencode` beneath a fixed server-selected root-relative path.

Template overrides must keep capture-only fields out of editable DOM while
retaining them in the collector schema. A custom client may choose its own
presentation, but should forward a matching query value when it wants the same
deep-link behavior. `capture_only` is not an integrity or security boundary:
any client can submit an allowlisted key, so the registration handler must
validate promo/referral values before granting benefits.

**Capture + storage** (`on_register`): the capture allowlist is the union of the
group's declared `extra_fields` names and the legacy global
`REGISTRATION_EXTRA_FIELDS` setting (so existing deployments are unaffected).
Captured values are persisted to `user.metadata["registration"]` (a
`name → value` dict) **and** passed in the `extra=` kwarg to the
`USER_REGISTERED_HANDLER`, so a consumer handler can act on them
(e.g. validate/grant a promo). The endpoint applies the same scalar/control/
length sanitizer as the hosted-page hops, so direct, pass-cookie, and
challenge-driven registrations cannot disagree about an accepted value.

---

## Multi-Tenant: Group Resolution

The hosted pages resolve the operator group from:
1. The request hostname matching a `Group.auth_domain`, or
2. The `?group_uuid=<uuid>` query parameter.

The resolved group's `uuid` is emitted as `window._matConfig.groupUuid`. Submit
handlers in `register.html` and `login.html` include it in the POST payload
automatically. See [auth_config.md](auth_config.md) for how the config
resolves down the parent chain.

For passkey sign-in, `login.html` passes `{ group_uuid: cfg.groupUuid }` to
`MojoAuth.loginWithPasskeyDiscoverable(options)`. Both passkey begin and
complete include the group; begin needs it for the per-group method gate.
The username variant, `loginWithPasskey(username, options)`, accepts the same
optional final argument. SMS start and `verifySmsLogin(identifier, code,
options)` likewise carry the group. Completion payloads still include the
usual device fields through `_withDevice`. Calls that omit `options` keep
the existing unscoped behavior, including the admin portal's username-only
passkey call.

The HTTP dispatcher resolves only active groups into `request.group`.
`jwt_login` passes that request to `fire_user_login` / `USER_LOGIN_HANDLER`;
the handler does **not** receive a membership-checked group argument.
Consumers must enforce their own membership and permission requirements.
Separately, `_attributable_login_group` attributes the sign-in activity row
only to an active direct membership of the credential-verified user. A valid
non-member login can succeed without brand attribution; an inactive group
is not resolved. Carrying `group_uuid` supplies context, not authorization.

This change fixes missing context in hosted credential submissions. Deploying
the updated framework/templates/static asset to a consuming app, verifying
its handoff path, and checking any downstream login rewards remain separate
steps; a framework login success alone is not proof of a reward payment.

The client-payload regression in `tests/test_auth/hosted_group_payload.py`
requires `node` on the test runner's PATH. It executes the shipped JavaScript
with a synthetic browser/transport and makes no network requests. Missing
Node.js fails the regression explicitly; it is not silently skipped.

---

## Bouncer Gate

`/auth`, `/register`, and `/contact` share `hosted_gate.page_check()`. A valid
v2 `mbp` pass must match `mbs` and the returning `_muid`, and current restrictions are checked
before serving a real page. Low risk without a pass and recoverable uncertainty
both get Continue, with touch, mouse, and keyboard activation, live status, and
visible focus. Stationary touch-down and activation count without mouse movement;
missing measurements are unknown. Continue is not proof of humanity. The hosted slider and its
three-miss cooldown are removed; old slider state and cached misses do not
prevent Continue after current policy checks. Challenge
descriptors expire after 5 minutes. Success appears only after a separate
same-origin `confirm` request verifies the exact pass cookie and current policy.
Failures stay on the shell with connection, cookie, expiry, or operator guidance.
Embedded contact cookie failures can offer a top-level tab. Current qualifying
bot evidence, active signatures, historical `blocked` devices, and streaming
freezes show honest recovery with a review form; a check never clears those
restrictions. Scanner decoys remain confined to their explicit routes.

Try again is manual and hidden after three errors; 429 counts down a bounded
wait on the disabled button. Restart reloads for a new descriptor and stays
reachable in every failed state — a quiet "Start over", or the primary "Try
again" when Try again is hidden. The reference shows once with a copy button.
Review is a separate step that never starts open; a sent request shows the
server's receipt and reference. Review requires a signed,
host-bound 30-minute ticket, a valid email, and an optional note of at most 500
characters. Its independent limit is 30 requests per IP per 300 seconds. The
form works without cookies or JavaScript and returns an HTML receipt in that
case. No credential is required, and recording/closing a review never unblocks
the visitor.

Assign an operator to the queue and follow the
[remediation runbook](bouncer.md#operator-remediation-runbook): inspect the
reference, correct only adjudicated device/signature/session restrictions,
refresh the signature cache after edits, record the resolution, then restart
with a new descriptor. Configure `BOUNCER_RECOVERY_SUPPORT_URL` to reachable
external support for storage outages; gated `/contact` is not a fallback.

Hosted v2 `mbp` and HttpOnly session cookie `mbs` share cookie scope and survive
IP changes within one browser session. Legacy passes retain IP-prefix binding.
Deploy Python workers, templates, and content-hashed scripts as a coherent
pool: old workers cannot validate v2 passes. No migrations are required. Keep
version queries in static-cache keys and honor `no-store` on descriptor-bearing
HTML and on static files whose `?v=` does not match their content.
(`mobile-1` remains the diagnostic `hosted_gate.version` label; it is no longer
a script cache key.)

Before production, validate physical iPhone Safari, physical Android Chrome,
and the actual Maestro app WebView, including stationary taps, network changes,
cookie/storage refusal, no-JavaScript review, timeout/429, and retained blocks.
Emulated touch does not establish these results. There is no camera/dot
challenge, passkey waiver, or automatic restriction override in this milestone.

### Hosted form-token integration

The real page receives a 30-minute form descriptor in `hosted_bouncer`.
`auth_base.html` loads `mojo-hosted-bouncer.js` and passes
`MojoHostedBouncer.tokenProvider(config)` as the optional async
`bouncerTokenProvider` to `MojoAuth.init()`. Template overrides must preserve
the inert `json_script` config block and this initialization.

`MojoAuth.getBouncerToken(purpose, context)` returns a Promise. `login`,
`startSmsLogin` (with the `login` purpose), `register`, and
`startPhoneRegister` await the provider before posting; contact awaits it with
`public_message`. A new single-use token is acquired for each protected attempt,
including wrong-password retries and phone-start followed by registration.
Provider failure stops the request. The hosted provider uses the descriptor's
server-held purpose/group; the caller's purpose argument cannot change them.
No hosted token is transported through localStorage.
Providers receive the optional `context.duid` for the protected request's device
binding; it does not override the descriptor's purpose or group.

For `login`, `startSmsLogin`, `register`, and `startPhoneRegister`, only the
exact `403` error `Invalid bouncer token` triggers one automatic fresh-token
retry, before credential/action processing. Network errors, uncertain outcomes,
and credential failures are never automatically replayed. Contact retains its
explicit flow.

`startSmsLogin` can therefore reject when verification is unavailable, where it
used to always resolve. The sign-in page shows that error like any other.

A `429` from any call is shown as "Too many attempts. Try again in N minutes."
when the response carries `retry_after` (seconds, rounded up to whole minutes),
and as "Too many attempts. Try again later." when it does not.

Without a provider, MojoAuth retains the existing request/token lookup behavior.
The public `mojo-bouncer.js` SDK and legacy assess requests are unchanged. Hosted
requests always use the page origin, even with an external `BOUNCER_API_BASE`;
split deployments still require shared signing and nonce infrastructure for
the auth API to validate their tokens. No new Origin allowlist or authentication
exception is introduced, and `BOUNCER_REQUIRE_TOKEN` keeps its existing semantics.

See [bouncer.md](bouncer.md) for the protocol, response actions, recovery policy,
and settings reference.

| Setting | Default | Description |
|---------|---------|-------------|
| `BOUNCER_LOGIN_PATH` | `'auth'` | Real login page URL path |
| `BOUNCER_REGISTER_PATH` | `'register'` | Real registration page URL path |
| `BOUNCER_PASSKEY_PATH` | `'passkey'` | Passkey enrollment page URL path |
| `BOUNCER_CONTACT_PATH` | `'contact'` | Bouncer-gated contact/support page URL path |
| `BOUNCER_RECOVERY_SUPPORT_URL` | `''` | File-backed, navigation-validated external support link on the recovery shell; configure a reachable outage fallback |
