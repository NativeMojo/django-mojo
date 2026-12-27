# Auth Config — REST API Reference

Per-group structured configuration that controls what the hosted auth pages
look like and which login/registration methods they offer.

---

## Overview

The auth config has three sections:

- `theme` — branding, layout, and CSS
- `login` — which sign-in methods are shown
- `registration` — which sign-up methods are shown, passkey policy

Configuration is resolved per group: code defaults are overridden by a
deployment-wide `AUTH_CONFIG` setting, then further overridden by
`group.metadata["auth_config"]` walked down the group parent chain.

---

## `GET /api/auth/config`

Returns the resolved, public-safe auth config for a group. Use this to
drive your own custom auth UI so it respects the group's theming and offered
methods.

**Auth:** none required (public endpoint)

**Query parameters:**

| Param | Description |
|-------|-------------|
| `group_uuid` | Optional. Resolve config for this group. Omit for the deployment default. |

**Response:**

```json
{
  "status": true,
  "data": {
    "theme": {
      "app_title": "Acme Platform",
      "auth_provider_name": "DJANGO MOJO",
      "logo_url": "https://cdn.acme.com/logo.svg",
      "favicon_url": "",
      "hero_image_url": "",
      "hero_image_url_light": "",
      "hero_image_url_dark": "",
      "hero_headline": "Welcome back",
      "hero_subheadline": "Admin Portal",
      "hero_image_position": "center",
      "back_to_website_url": "",
      "back_to_website_label": "Back to website",
      "terms_url": "",
      "layout": "minimal",
      "appearance": "system",
      "accent_color": "#6384ff",
      "api_base": "",
      "success_redirect": "/dashboard",
      "custom_css": "",
      "custom_css_url": ""
    },
    "registration": {
      "enabled": true,
      "fields": null,
      "extra_fields": [],
      "identity_field": "",
      "min_age": null,
      "methods": ["password", "google"],
      "passkey_prompt": "optional"
    },
    "login": {
      "methods": ["password", "google", "passkey"],
      "heading": "Sign In",
      "supporting_copy": ""
    }
  }
}
```

**Saving these values.** A group's config is stored with
[Update Group](group.md#update-group), under `metadata.auth_config`. Setting or
changing `theme.api_base` or `theme.custom_css_url` needs the **global**
`manage_groups` or `groups` permission, held by the signed-in user. A group
manager without it, a group API key and a group token receive a `403` and
nothing is stored. Sending the stored value back unchanged, or clearing it with
`""` or `null`, is fine. `theme.api_base` must be an `https://host[:port]`
origin (an international host name in its `xn--` form) and `theme.terms_url` a
relative or http(s) link; anything else is a `400`.

Use `theme` for branding and `login.methods` for sign-in options (password,
SMS, passkey, magic link and the supported OAuth providers). When
`registration.enabled` is true, use these rules for the sign-up UI.

- Show the default email/password form only when `registration.methods` includes
  `password`. Otherwise `POST /api/auth/register` refuses email/password sign-up with 403.
- Show the SMS form when the resolved identity is `phone` and the phone field
  has `verify: "sms"`, even with `registration.methods: []`. Complete SMS
  verification and submit the token for that phone.
- Show an OAuth sign-up button for each provider in both `registration.methods`
  and `login.methods` (Google, Apple, GitHub or Microsoft). Each provider works
  independently of password and SMS sign-up.

Hosted pages offer four layout presets: `minimal`, `compact`,
`branded-panel`, and `editorial`. Appearance is independent: `light`, `dark`,
or `system` (the default). Legacy stored values remain compatible: `card`
maps to `compact`, while `fullscreen` maps to `branded-panel`.

On a hosted auth page (`/auth`, `/register`, or `/passkey`), a safe preview or
one-off journey override may pass
`?auth_theme=<preset>&auth_appearance=<appearance>`. Only known enum values
are accepted; arbitrary CSS, colors, copy, and image URLs cannot be supplied
through the query string. Valid overrides are preserved across login,
registration, passkey, and bouncer redirects.

`hero_image_url` is the common artwork for both appearances.
`hero_image_url_light` and `hero_image_url_dark` may replace it for their
respective mode; each missing variant falls back to the common URL. Hero
artwork is visible in `branded-panel` and `editorial`, not `minimal` or
`compact`. The bouncer challenge also uses `app_title`, `logo_url`,
`accent_color`, `appearance` (and the `?auth_appearance=` override) and
`custom_css` / `custom_css_url`, and explains the account provider with
`auth_provider_name`.

`registration.extra_fields` is the list of non-canonical fields the group has
configured (promo codes, referral tokens, etc.). An empty list means no extra
fields. Entries may be legacy name strings or objects with `name`, optional
`label`, optional `required`, optional `capture_only`, and optional `help_text`.
The public response preserves that configured wire shape. For object entries,
`capture_only` and `required` are booleans and `help_text` is a string. Apply
the hosted-page defaults when properties are absent: `required: false`,
`capture_only: false`, empty help text, and a title-cased field name as the
label. New config writes reject `capture_only: true` with `required: true`.
For unvalidated legacy or deployment config, treat `capture_only` as
authoritative and the field as optional; the raw public response itself is not
rewritten.

SPAs building a custom registration form should include declared extra-field
names in their register payload — the server captures values for allowlisted
names and silently drops the rest. Render visible fields with an explicit
label and connect `help_text` to the control accessibly. Do not render an
editable control for `capture_only: true`; instead, if the page URL contains a
matching non-empty query value, forward it in the registration payload.
`capture_only` is presentation policy, not an integrity or security boundary:
clients can still submit the allowlisted key, so the server-side registration
handler must validate it before granting a referral or promotional benefit.

On `/auth` and `/register`, the Bouncer redirect and login/register switcher
preserve only values whose names appear in this resolved list. Both string and
object entries, including `capture_only` entries, participate. A value must be
one non-empty string no longer than 512 characters with no ASCII control;
duplicates/list values and invalid values are dropped, never truncated. The
legacy server capture allowlist does not authorize browser-hop forwarding, and
undeclared keys such as `utm_*` remain absent. Extras do not propagate to
passkey, contact, or OAuth-consent destinations.

Reserved names cannot be extra fields: canonical/identity (`first_name`,
`last_name`, `email`, `phone`, `dob`, `password`, `username`, `phone_number`);
tenancy/navigation/display (`group`, `group_uuid`, `redirect`, `next`,
`returnTo`, `back`, `webapp_base_url`, `redirect_uri`, `force_reauth`,
`auth_theme`, `auth_appearance`); credential/device (`token`, `code`, `state`,
`auth_code`, `bouncer_token`, `verified_phone_token`, `session_token`,
`mfa_token`, `access_token`, `refresh_token`, `recovery_code`,
`current_password`, `new_password`, `duid`, `muid`, `fp`); and OAuth/passkey
(`client_id`, `response_type`, `scope`, `code_challenge`,
`code_challenge_method`, `code_verifier`, `grant_type`, `resource`,
`challenge_id`, `credential`). Forwarded values are URL-encoded data beneath a
fixed auth/register path.

`registration.fields: null` means the deployment default (email + password) is
in effect. A non-null `fields` list may omit `password` — when it does,
registration is **passwordless**: the account is created without a usable
password and the user signs in afterward via SMS code. In that case the
`fields` list always contains a `phone` entry with `verify: "sms"` (the server
rejects a passwordless config without it). Render a password input only when
both the schema and `registration.methods` include `password`. If a stale
phone schema still declares that field after the method was disabled, omit it
from the SMS form and request. The server ignores a submitted password.

---

## Login Method Soft-Gating

When you call a login endpoint with a `group_uuid` and the
resolved auth config does not include the method you are using, the server
returns 403:

```json
{"status": false, "message": "This sign-in method is not available for this group"}
```

This is a **UX guardrail** — it is only enforced when `group_uuid` is present.
Omitting `group_uuid` bypasses the restriction. Fetch `GET /api/auth/config`
first and only offer buttons for the methods listed. The hosted auth pages
always send their group, including on OAuth `begin`, so a new Google, Apple,
GitHub or Microsoft account made there is checked against the group's
`registration.enabled` and `registration.methods`.

Native sign-up through `POST /api/auth/register` applies the resolved
registration rules even when `group_uuid` is omitted. In that case it uses
the deployment's config.

Group-scoped login method checks include:

- `POST /api/auth/login`
- `GET /api/auth/oauth/<provider>/begin` (Google, Apple, GitHub or Microsoft)
- `POST /api/account/passkeys/authenticate/begin`

---

## Passkey Enrollment Page (`/passkey`)

A standalone, themeable passkey enrollment page served at `/passkey`
(configurable via `BOUNCER_PASSKEY_PATH`). Unlike `/auth` and `/register` it
is not bouncer-gated — the visitor must already be authenticated.

**Typical use:**
1. User registers on `/register`.
2. When `registration.passkey_prompt` is `"optional"` or `"required"`, the
   register page redirects to `/passkey?group_uuid=<uuid>` after signup.
3. User can also reach `/passkey` from your account settings page.

**URL parameters:** same as `/auth` (`group_uuid`, `redirect`, `back`).

---

## Per-Group Branding via `group_uuid`

All hosted auth pages (`/auth`, `/register`, `/passkey`) resolve a group from
`?group_uuid=<uuid>` and apply the group's auth config (theme, methods,
passkey policy). Use this for multi-tenant deployments where multiple groups
share one auth domain.

```html
<a href="/auth?group_uuid=abc123uuid">Sign In to Client Brand</a>
```

The `group_uuid` param is preserved through navigation (login ↔ register
switcher), the OAuth round-trip (Google/Apple/GitHub callback), and the
login → passkey enrollment redirect. `redirect`, `next`, `returnTo` and `back`
ride the same links, so a destination you hand the portal survives the whole
flow. **Fixed in this release:** the register → passkey hop used to drop every
param after the first when `group_uuid` was combined with one of them, landing
the visitor on the group's `success_redirect` instead. A `?group_uuid=` on its
own was never affected.

Branding includes the **browser tab icon**: when the resolved group sets
`theme.favicon_url`, that icon is the only one the page declares — the
deployment's default `/favicon/*` links and web manifest are suppressed, so the
tab cannot fall back to the host's favicon. Groups that leave the key empty get
the deployment's own icons. The `GET /api/auth/config` response is unchanged;
`theme.favicon_url` was always returned there.

---

## `mojo-auth.js` Helpers

```javascript
// Fetch the resolved auth config
const groupUuid = 'abc123';
const cfg = await MojoAuth.getAuthConfig(groupUuid);
// cfg.theme.app_title, cfg.login.methods, cfg.registration.passkey_prompt, …

// Register a passkey for the currently authenticated user
await MojoAuth.registerPasskey();

// SMS login — use the same phone number or username for both requests.
const options = { group_uuid: groupUuid };
await MojoAuth.startSmsLogin(phoneNumber, options);
const result = await MojoAuth.verifySmsLogin(phoneNumber, code, options);
```

`startSmsLogin` returns generic success, not a session token. Its identifier is
the phone number or username you must pass to `verifySmsLogin`. Both accept an
optional final `options` object with `group_uuid`; pass it on verification as
well as code delivery. Existing calls without it remain supported.

Passkey helpers likewise accept `loginWithPasskeyDiscoverable(options)` and
`loginWithPasskey(username, options)`, forwarding `group_uuid` on begin and
complete. The hosted login template supplies `{ group_uuid: cfg.groupUuid }`
for passkey sign-in and SMS verification automatically. See
[Auth Pages](auth_pages.md#brand-context-on-passkey-and-sms-login).

The email-link and reset helpers take the same final `options` object:
`sendMagicLink(email, options)`, `forgotPasswordCode(identifier, channel, options)`,
`forgotPasswordLink(email, options)` and `startPhoneRegister(phone, options)`.
With `group_uuid`, the emailed sign-in or reset link can land on the group's own
website, and the group's `login.methods` gate applies to the magic link. The
hosted login and register pages pass their group on all four. Calls without
`options` send the same body as before.
