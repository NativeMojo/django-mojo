# Auth Pages — Web Developer Reference

Django-served login and registration pages. These are fully functional out of
the box — no frontend app required. The pages handle all auth flows including
OAuth, passkeys, SMS login, password reset, administrator-issued temporary
passwords, and magic login links.

All branding and feature configuration is controlled per group via the auth
config. See [Auth Config](auth_config.md) for details and the
`GET /api/auth/config` endpoint.

---

## Page URLs

| URL | Purpose |
|-----|---------|
| `/auth` | Login page (default, configurable via `BOUNCER_LOGIN_PATH`) |
| `/register` | Registration page (configurable via `BOUNCER_REGISTER_PATH`) |
| `/contact` | Contact/support page (configurable via `BOUNCER_CONTACT_PATH`) |
| `/passkey` | Passkey enrollment page (authenticated, not bouncer-gated) |
| `/api/account/oauth/authorize` | OAuth 2.1 consent screen for a third-party app (configurable via `OAUTH_SERVER_PATH`) — see [oauth_server.md](oauth_server.md) |

`/auth`, `/register`, and `/contact` use the hosted bouncer gate. Without a pass,
low-risk visits and recoverable uncertainty get Continue.
Confirmed success sets HttpOnly `mbp` and `mbs` cookies; later visits skip the
check while those cookies and the returning `_muid` match and there is no current restriction. See
[Bouncer Challenge](#bouncer-challenge) for retries and recovery.

---

## Login Page (`/auth`)

Which methods are shown depends on the resolved auth config's `login.methods`.
Default set: `password`, `sms`, `passkey`, `magic`, `google`, `apple`, `github`.

- **password** — email/password sign in
- **sms** — phone number + SMS code sign in (6 digits by default; up to 10 where the deployment sets `SMS_OTP_LENGTH`; the code box always takes up to 10)
- **google** — redirects to Google, returns to `/auth?code=...&state=...`
- **apple** — same flow
- **github** — same flow
- **passkey** — WebAuthn discoverable credential flow
- **magic** — sends a one-click sign-in email
- Forgot password (code or link; auto-routes via SMS when identity is phone)
- Session check — asks "Continue as …?" when the browser already holds a session
  (see [Stored session](#stored-session-continue-as))

When `password` is not among `login.methods` but `sms` is (a passwordless
config), the page opens directly on the SMS phone-entry form rather than a
sign-in form — so SMS sign-in is the first thing the user sees. With
`password` present, the sign-in form leads and "SMS code" is a button
alongside passkey/Google/Apple/GitHub; it opens the "Sign in with a code" view.

**Anti-enumeration UX.** SMS sign-in never reveals whether a phone number has an
account — `POST /api/auth/sms/login` returns the same generic success for known
and unknown numbers, and a code is only actually sent to a real account. So the
form sets honest expectations instead of branching on existence: it states up
front that a code arrives *only if the number is already linked to an account*,
and surfaces a "New here? Create an account" link in the SMS view. A person with
no account is no longer dead-ended on a code screen waiting for a text that never
comes — they are pointed to sign-up — while a snooping third party still learns
nothing about whether the number has an account. When the resolved auth config
sets `registration.enabled` to `false`, both this SMS sign-up link and the main
"Create one" switcher are omitted so invite-only groups do not advertise a
disabled registration path.

The page fetches a fresh bouncer token for each SMS code request, as it does for
password sign-in, so SMS sign-in keeps working on a deployment that enforces
bouncer tokens. "Resend code" sends the same code again while it is still live.
After five wrong codes in 15 minutes the page shows "Too many attempts. Try
again in N minutes."; see
[Too many attempts](authentication.md#too-many-attempts-on-a-code-or-a-current-password).

### URL Parameters

| Param | Purpose |
|-------|---------|
| `?token=ml:...` | Magic login token — auto-consumed on page load |
| `?token=pr:...` | Password reset token — opens "Set New Password" view |
| `?token=iv:...` | Invite token — opens the same view as "Accept your invitation"; submitting it sets the password and signs the person in |
| `?code=...&state=...` | OAuth callback — the page shows a branded "Signing you in" view (never the sign-in form), completes the OAuth flow once, and removes `code`/`state` from the address bar |
| `?redirect=<url>` | Custom redirect after login (also `?next=` or `?returnTo=`). Preserved through the bouncer challenge **and** the OAuth provider round-trip. Only `http`/`https` URLs and same-origin relative paths are accepted — see below. |
| `?back=<url>` | Override the destination back link. Relative and absolute HTTP(S) values are accepted; script/data schemes are ignored. |
| `?group_uuid=<uuid>` | Load per-group branding and restrict to the group's enabled methods. Must be `group_uuid` — the framework reserves `?group=` for integer IDs. |
| `?auth_theme=<preset>` | Preview/use `minimal`, `compact`, `branded-panel`, or `editorial`. Unknown values are ignored. |
| `?auth_appearance=<mode>` | Preview/use `light`, `dark`, or `system`. Unknown values are ignored. |

Theme and appearance overrides are safe enum selections only; the URL cannot
inject custom copy, colors, images, or CSS. Valid values ride the same
login/register/passkey and bouncer links as `group_uuid` and `redirect`.
The split `branded-panel` and `editorial` layouts show hero artwork; `minimal`
and `compact` intentionally do not.

### Brand context on passkey and SMS login

The hosted login page passes `{ group_uuid: cfg.groupUuid }` to passkey sign-in
and SMS-code verification. Passkey begin **and** complete carry `group_uuid`;
SMS start and verify carry it too. This lets the server resolve the active
group on the request that completes sign-in, not just on the branded page.

Custom pages using `mojo-auth.js` can pass the same optional final argument:

```javascript
const options = { group_uuid: 'abc123uuid' };
// Choose one passkey flow:
await MojoAuth.loginWithPasskeyDiscoverable(options);
await MojoAuth.loginWithPasskey(username, options);
// Or complete an SMS login with the same identifier used to start it:
await MojoAuth.startSmsLogin(phoneNumber, options);
await MojoAuth.verifySmsLogin(phoneNumber, code, options);
```

Existing calls without `options` remain supported and send no `group_uuid`.
Brand context does not grant group membership or permissions. Any rewards or
other application login effects remain the consuming application's responsibility.

### After Login

1. Access and refresh tokens are stored in `localStorage`
2. An overlay shows "Signed in! Taking you there now..." — or, after an OAuth
   provider sign-in, the "Signing you in" view plays "Welcome back, <first
   name>" and then "Taking you to <destination>…" (see [OAuth Flow](#oauth-flow))
3. User is redirected to `?redirect=` (or `theme.success_redirect`, default `/`)

### Temporary passwords

An administrator-issued temporary password is an incomplete login, not a
session. After the password is accepted, the server returns
`requires_password_change: true` and a single-use `forced_password_token`
instead of access, refresh, or MFA tokens. The hosted `/auth` page immediately
switches to its permanent-password form, submits the replacement through
`POST /api/auth/password/forced`, then stores the ordinary login tokens and
continues the normal redirect.

The `tp:` credential stays only in page memory. Reloading the page requires the
user to enter the temporary password again; it is never placed in
`localStorage` or `sessionStorage`. Custom login pages using `mojo-auth.js`
must branch on `result.requires_password_change` and call
`MojoAuth.completeForcedPassword(result.forced_password_token, newPassword)`.

### Two-step verification

When an account has an authenticator app (TOTP), the server answers the first
factor with a challenge — `{ mfa_required: true, mfa_token, mfa_methods }` —
instead of tokens. The hosted `/auth` and `/register` pages then show a
**Two-step verification** step in the same card, for password sign-in and for
an OAuth landing alike:

- The code field takes the 6-digit authenticator code. Spaces are ignored;
  anything that is not exactly six digits is refused on the page and nothing is
  sent, so the same challenge stays usable. The field has no length limit, so a
  pasted seven-digit value is refused whole rather than cut to six and sent. "Use a recovery code instead"
  switches the same step to a recovery code. "Start over" abandons it.
- Nothing is stored until the code is verified. The `mfa_token` stays in page
  memory only, never in storage or the URL. The first-factor password field is
  cleared and masked again, even if "Show password" had revealed it. An earlier
  session already in storage is left exactly as it was.
- A submitted code always spends the challenge on the server, right or wrong
  (see [the TOTP reference](mfa_totp.md#2fa-login--step-2-submit-totp-code)).
  After a wrong code, an expired challenge or an unknown network outcome, the
  step closes where it stands and asks the person to sign in again: the code
  field and Verify are disabled and focus moves to Start over. Nothing is sent or
  started by itself. It never retries a code, and it never replays an OAuth
  provider code. Start over after an OAuth landing begins a new provider
  sign-in, exactly once, and only when the person clicks it.
- If the verified account must replace a temporary password, the step turns into
  the permanent-password form ([Temporary passwords](#temporary-passwords)), on
  `/register` as well as `/auth`.
- A challenge that offers no authenticator method shows an explanation and
  Start over. It does not fall back to another factor.
- Leaving the page (including the back/forward cache) drops the challenge and
  ends any sign-in, verification or session check still in flight, along with a
  scheduled redirect. A page restored from the back/forward cache shows usable
  controls, and a late answer for the old attempt never stores, redirects or
  changes the page.
- The startup session check counts only a completed session. If the refresh is
  answered with a challenge, the page shows the sign-in form; it neither says
  "Signed in" nor logs the stored session out. A completed session is offered,
  never continued by itself: see [Stored session](#stored-session-continue-as).
- `saveTokens` checks every token before it writes anything: an access token,
  and a refresh token when present, must be a non-empty string with no spaces.
  A malformed answer is refused and leaves the stored session as it was.

Custom pages using `mojo-auth.js`:

```js
const result = await MojoAuth.login(username, password, { signal });
if (result.mfa_required) {
  // result.mfa_token, result.mfa_methods — nothing has been stored.
  await MojoAuth.verifyTotp(result.mfa_token, code, { signal });
  // or: MojoAuth.recoverTotp(result.mfa_token, recoveryCode, { signal })
}
```

`login`, `completeOAuthLogin`, `refreshToken`, `completeForcedPassword`,
`verifyTotp` and `recoverTotp` accept an optional `signal` (an
`AbortSignal`). Abort it when the person abandons the attempt. The request is
cancelled, and an answer that arrives anyway is refused before anything is
stored. `verifyTotp` and `recoverTotp` also take `group_uuid` and resolve like
`login`: a session (stored), or a temporary-password challenge (not stored). An
answer with `status: false` is rejected, never treated as a challenge.
`startOAuthLogin` takes the same `signal` option: once it is aborted, a late
begin answer never sends the page to the provider. The hosted pages start
every provider sign-in (the provider buttons, "Start over" and "Try again")
as its own attempt. Choosing another provider, "Use a different sign-in
method", another view or the passkey button, a newer password sign-in or
leaving the page cancels it, so only the provider chosen last can take the
page away. A password sign-in is cancelled the same way, and its Sign In
button is usable again straight away; the cancelled login's late answer
neither signs in, shows an error, nor resets a newer submit.

OAuth sign-in skips this step by default, because the framework treats the
provider as a second factor
([OAuth MFA behaviour](../../django_developer/account/oauth.md#mfa-behaviour)).
The step appears after an OAuth landing only when a project's own
`on_oauth_complete` returns an MFA challenge.

---

### Stored session: "Continue as …?"

When `/auth` or `/register` opens and the browser already holds a session on the
auth host, the page names the account and asks "Continue as <name>?" with a
masked email (or "phone ending 42" when there is no email). It never continues
by itself, so a session someone else left there is seen before it is used.

- **Continue** goes to the redirect destination. If another tab changed the
  stored session meanwhile, the page asks again and names the new account, or
  shows the form when no session is left.
- **Use another account** forgets the session stored in this browser and shows
  the normal form.
- If the account name can't be loaded, the page still asks, without a name.
- If the display name contains the account's own email or phone number, the
  page shows the masked form in its place.

It doesn't ask when a sign-in link (`?token=`) or a provider return
(`?code=&state=`) completes the sign-in, with `force_reauth=1` or
`signed_out=1`, or for a group-scoped session. `/contact` never checks the
stored session.

If your deployment replaces `auth_base.html`, keep this prompt in your version.

## Registration Page (`/register`)

Default fields (configurable via `registration.fields` in the auth config):
- First name / Last name (optional, side-by-side)
- Email (required)
- Password (required, with visibility toggle)
- Terms & Conditions checkbox (when `theme.terms_url` is set)

**Phone-first flow** — when the schema marks `phone` with `verify: "sms"`, the
form is a three-step state machine:

1. **Step 1 — Identity**: phone number entry only
2. **Step 2 — Verify**: 6-digit SMS code with "Resend code" and "Back" links
3. **Step 3 — Profile**: remaining fields (name, DOB, password) and final submit

When `/auth/phone/register/verify` returns `account_exists: true`, the hosted
form **skips step 3** and immediately submits the register call with only
`phone` + `verified_phone_token`. The server signs the user into the existing
account and returns JWT tokens — the same response shape as a new registration.
Profile fields submitted alongside the token are ignored for an existing account.

**Existing-phone behavior summary:**

| Schema `phone.verify` | Phone already registered | Result |
|---|---|---|
| `"sms"` | Yes | Signed into existing account (JWT tokens returned) |
| `"sms"` | No | New account created (JWT tokens or `requires_verification`) |
| absent | Yes | 400 — duplicate account error |

**Passwordless registration** — an SMS-verified phone identity supports this
three-step flow even with an empty `registration.methods` list. If the password
method is disabled or the schema omits the field, the hosted form skips the
password input. The server ignores any submitted password and creates the
account without a usable one. The user can sign in afterward using SMS:

1. `POST /api/auth/sms/login` with `{"phone_number": "<phone>"}` — sends a 6-digit code and returns `{"status": true}`.
2. `POST /api/auth/sms/verify` with `{"phone_number": "<phone>", "code": "<code>"}` — returns JWT tokens on success.

A passwordless schema always includes a `phone` field with `verify: "sms"` — you
can confirm this by inspecting `registration.fields` from `GET /api/auth/config`.

### SMS code autofill

OTP texts (login and registration) are a plain single line —
`Your verification code is: 123456`. There is **no** origin-bound
`@<your-domain> #<code>` line: it was removed because it suppressed Chrome's
own native one-time-code chip. The hosted `/auth` and `/register` pages rely
on the platform's native autofill, and so should you. If you build a custom
code-entry UI:

- Put `autocomplete="one-time-code"` on the code `<input>`. Android Chrome and
  iOS Safari both offer the code from a message in this shape — that attribute
  is the whole integration.
- Do **not** call the WebOTP API (`navigator.credentials.get({ otp: ... })`).
  It requires the `@host` binding line the server does not send, so it will
  never resolve.
- Serve the page over HTTPS.

Passwordless accounts may also enroll a passkey (if `registration.passkey_prompt`
is enabled) as an additional login path.

**DOB field** — three segmented numeric inputs (`MM` / `DD` / `YYYY`), mobile
numeric keyboard, paste-aware (`MM/DD/YYYY`, `MM-DD-YYYY`, `YYYY-MM-DD`),
submits as ISO `yyyy-mm-dd`.

**After registration** — when `registration.passkey_prompt` is `"optional"` or
`"required"`, the page redirects to `/passkey` instead of straight to
`success_redirect`.

Also supports Google/Apple/GitHub OAuth sign-up (same buttons, same flow).

---

## Passkey Enrollment Page (`/passkey`)

A standalone, themeable passkey enrollment page. Not bouncer-gated — the
visitor must already be authenticated. The page reads the JWT from `localStorage`
and runs the WebAuthn registration round-trip.

**Typical use:**
1. User registers on `/register`
2. When `registration.passkey_prompt` is `"optional"` or `"required"`, the
   register page redirects here
3. Can also be linked standalone from account settings

**URL parameters:** same as `/auth` (`group_uuid`, `redirect`, `back`).

---

## Passkey Error Handling

Passkey sign-in (`MojoAuth.loginWithPasskeyDiscoverable()` /
`loginWithPasskey()`) and enrollment (`MojoAuth.registerPasskey()`) reject with
a **plain `Error`** carrying user-safe, plain-language `message` text — never
the browser's raw `DOMException`. WebAuthn collapses "no passkey found", "user
cancelled", and "timed out" into a single `NotAllowedError` whose native
message includes a W3C spec URL; the library maps all of that to friendly copy
before rejecting, so you can surface `err.message` directly.

The rejection still preserves diagnostics:

- `err.message` — friendly, display-ready copy (sign-in vs enrollment flavored).
- `err.name` — the original `DOMException` name (`NotAllowedError`,
  `SecurityError`, `NotSupportedError`, `InvalidStateError`, …), so you can
  still branch on it.
- `err.cause` — the original `DOMException`, untouched.
- The original error is also `console.error`-logged (`WebAuthn error:`) for
  field debugging.

Server-side failures from the begin/complete round-trip (method disabled,
rate-limit, 4xx/5xx) are **not** remapped — only the browser prompt is wrapped —
so a backend error still reaches you in the backend's own error shape.

Two helpers back this and are safe to reuse in a custom UI:

- `MojoAuth.getError(err)` — extract a display string from any caught error (an
  `Error`, a string, a backend `{error, message, detail}` / `{errors:[…]}` shape,
  or a raw `DOMException` as a backstop). Shows geofence explanations with
  location, connection, or retry/support guidance. Other refusals prefer a
  readable `message` or `detail`, including the first nested error, over the
  `error` code; unknown machine codes receive a retry/support fallback. Strips
  spec URLs from the result and preserves the original error for diagnostics.
- `MojoAuth.sanitizeMessage(text)` — strip URLs and `See: https://…` fragments
  out of an arbitrary message string (non-strings pass through unchanged). The
  hosted pages also run this at the render layer on every error-type message,
  and offer an inline "Sign in with a text code instead" fallback when a passkey
  sign-in fails and the group also offers SMS login.

---

## OAuth Flow

1. User clicks "Google", "Apple", or "GitHub" button
2. `MojoAuth.startGoogleLogin()` / `MojoAuth.startAppleLogin()` / `MojoAuth.startGitHubLogin()` redirects to provider
3. Provider redirects back to `/auth?code=xxx&state=yyy`
4. The page opens on a full-screen "Signing you in…" view in the tenant's
   theme — the username/password form is hidden and not focusable. The page JS
   calls `MojoAuth.completeOAuthLogin()` **once** and immediately removes
   `code`/`state` from the URL, so a reload never re-sends the single-use code
5. Backend exchanges code for tokens, creates/links user
6. The view shows "Welcome back, <first name>" (from `user.display_name`;
   "Welcome, <first name>" for a new account, "You're signed in" when there is
   no name),
   then "Taking you to <destination>…", and the user is redirected — with the
   cross-origin handoff when the destination needs one

If the completion is refused, the view says "We couldn't finish signing in"
with the server's message and offers **Try again with <Provider>** (a fresh
provider redirect, never the old code; not offered after a 429 or a location
block) and **Use a different sign-in method** (shows the normal form with the
message). After 15 seconds without a result it says "Still signing you in…" and
offers **Start over**, a link to a fresh sign-in page that keeps `?redirect=`
and `?group_uuid=`; a late result still completes normally. The status line is
announced to screen readers, and `prefers-reduced-motion` turns the animation
down. Password, passkey, SMS, magic-link and reset sign-ins are unchanged.

The `mbp` pass and `mbs` session cookies use `SameSite=Lax` so they are included on the OAuth
redirect back from the provider.

---

## Linking to Auth Pages

```html
<a href="/auth">Sign In</a>
<a href="/register">Create Account</a>

<!-- With redirect back to current page -->
<a href="/auth?redirect=/dashboard">Sign In</a>

<!-- With absolute redirect (cross-origin app) -->
<a href="/auth?redirect=http://myapp.example.com/portal/">Sign In</a>

<!-- With group-specific branding and methods -->
<a href="/auth?group_uuid=abc123uuid">Sign In to Client Brand</a>

<!-- Link to passkey enrollment from account settings -->
<a href="/passkey?group_uuid=abc123uuid&redirect=/settings">Add Passkey</a>
```

---

## Per-Group Branding

When the platform hosts multiple groups with different branding, the auth pages
resolve a group automatically and apply its auth config (theme, methods,
passkey policy).

**Custom auth domain** — point `auth.clientbrand.com` at the same Django
backend. The server detects the hostname, resolves the group, and serves that
group's auth config. No URL params needed.

**`?group_uuid=<uuid>` param** — for shared-domain deployments, append
`?group_uuid=<uuid>` to the auth page URL. The group's auth config is applied
and the param is preserved through navigation (login ↔ register switcher), the
OAuth round-trip, and the login → passkey enrollment redirect.

`redirect`, `next`, `returnTo` and `back` ride the same links, so a destination
you hand a group-scoped portal survives the whole flow. **This is fixed in this
release:** the register → passkey-enrollment hop previously dropped every param
after the first whenever `group_uuid` was combined with one of them, and the
visitor landed on the group's `success_redirect` (or `/`) instead of where they
came from. Nothing changes on your side — links that already worked keep
working, and a `?group_uuid=` with no second param was never affected.

The resolved `registration.extra_fields` names also ride the Bouncer redirect
and login ↔ register switcher. This includes visible and `capture_only` fields
from deployment-wide or inherited group auth config. It does not include keys
that exist only in the legacy server capture allowlist, undeclared keys such as
`utm_*`, or reserved canonical, identity, device, credential, OAuth, passkey,
and navigation names. Each forwarded value must be one non-empty string of at
most 512 characters with no ASCII control;
duplicates/lists and invalid values are dropped rather than truncated. These
attribution values do not ride the `/passkey`, `/contact`, or OAuth-consent
links. They are URL-encoded data and cannot replace the destination path.

**Group forwarded on submit** — when the auth page resolves a group, the
rendered forms automatically include `group_uuid` in the POST body. This
satisfies servers configured with `REQUIRE_GROUP_ON_REGISTRATION = True`.

Fetch `GET /api/auth/config?group_uuid=<uuid>` to get the resolved config for
a group — useful for custom front-ends. See [Auth Config](auth_config.md).

The bouncer challenge uses the resolved group's `theme.app_title`, `logo_url`,
`accent_color`, `appearance` (light/dark/system, and the `?auth_appearance=`
override) and custom CSS — it loads the same theme stylesheet as the sign-in
page — then names `theme.auth_provider_name` in its "Secure sign-in via …"
footer. With no tenant logo or title it falls back as the sign-in page does
(no logo, "DJANGO MOJO") unless the operator has explicitly set
`BOUNCER_CHALLENGE_LOGO_URL` (fills an empty logo) or `BOUNCER_CHALLENGE_BRAND`
(used when the tenant has not configured its own title; a tenant `app_title`
always wins). Its "One quick check" heading and the sentence under it are
the defaults; an operator can replace them per product with
`BOUNCER_CHALLENGE_HEADING` and `BOUNCER_CHALLENGE_TEXT`. This tells visitors both which destination they
are entering and whose account credentials they should use before the login
form appears.

---

## Cross-Origin Redirect Handoff

When `?redirect=` points to a different origin from the auth page, the auth
page issues a short-lived single-use handoff code:

```
https://app.example.com/portal?auth_code=<32-hex>
```

The flow:
1. Auth page completes login.
2. Detects cross-origin redirect, POSTs `/api/auth/handoff` with
   `{"redirect_uri": "<resolved destination>"}` → gets `code`.
3. Browser navigates to `<redirect>?auth_code=<code>`.
4. The app calls `MojoAuth.handleAuthCodeFromURL()` on bootstrap — strips the
   param, POSTs `/api/auth/exchange`, stores resulting tokens.

Codes are single-use and expire after `AUTH_HANDOFF_CODE_TTL` seconds (default 60).

**The destination may be allowlisted server-side — that is an operator
choice.** `?redirect=` is attacker-supplied and the code buys an access +
refresh token pair, so a deployment can restrict which destinations get one.
**The check is opt-in and off by default:** with neither
`AUTH_HANDOFF_ALLOWED_URLS` nor `AUTH_HANDOFF_RESOLVER` configured the server
mints for any destination (and records an internal incident naming it); with
either configured it returns `400` and mints nothing for anything unlisted. See
[Cross-Origin Auth Handoff](authentication.md#cross-origin-auth-handoff).

Either way, **when the mint is refused the auth page shows an error and stays
put** — it does not fall back to navigating to the destination without a code.
If your app's origin is a legitimate destination, ask the operator to add it
before pointing `?redirect=` at it on a deployment that enforces; on one that
does not, it works today but shows up in their incident feed as a destination to
allowlist.

`MojoAuth.requestHandoffCode(destination)` takes the destination as a required
argument and rejects without one, regardless of what the server enforces. Treat
a rejection as "do not navigate".

**Both navigation params are scheme-guarded.** `?back=` (the "Back to website"
link) and `?redirect=`/`?next=`/`?returnTo=` (the post-login destination) accept
only `http`/`https` URLs and same-origin relative paths. One guard, two
different outcomes:

- a refused **`?back=`** value is dropped and the hero link stays hidden;
- a refused **`?redirect=`** value means the page navigates nowhere and shows
  "That destination isn't allowed. Please return to the app and try again."

So `javascript:` and `data:` are refused, and so is any non-web scheme —
`mailto:`, `tel:`, and custom app schemes like `myapp://home`. If you were
bouncing users into a native app that way, point `?redirect=` at an `https`
universal/app link instead. The same guard applies to the group's configured
`success_redirect`, which is where the destination comes from when no param is
present.

> **A custom scheme *is* accepted as an OAuth `redirect_uri` — different
> parameter, different endpoint.** `redirect_uri` on
> `GET /api/auth/oauth/<provider>/begin` is matched server-side against the
> operator's allowlist and supports mobile deep links (see
> [OAuth § Native apps](oauth.md#native-apps--custom-url-schemes)). It does not
> pass through this browser guard. `?redirect=` on the hosted auth pages does,
> and refuses one no matter what the operator has allowlisted.

This is a **scheme** check only, and it runs in the browser before any request
is made — the destination **host** is not restricted by it. Host restriction is
the separate, opt-in, server-side allowlist described above.

**Your origin may be *gated*, which changes what the exchange returns.** A
deployment can declare certain destination hosts gated: the exchange then
answers with a [group-scoped token](authentication.md#group-scoped-tokens-grouptoken)
package — `access_token` starting `gt1.`, `token_type`, `expires_in`, `group`,
and **no `refresh_token` key at all** — instead of the usual JWT pair. Off by
default; nothing changes for a deployment that has not opted in. Three
consequences for a destination app:

- **Never assume `refresh_token` is present.** Branch on the token string
  (`gt1.` ⇒ group token), not on a stored flag.
- **There is no refresh.** On expiry, bounce back through the auth origin with
  `?redirect=<current url>` — the snippet below already does exactly that.
- **If you run your own OAuth callback page, it stops working** once gating
  enforces (`400 "redirect_uri is not on the allowlist"`). Use the hosted auth
  pages' OAuth buttons instead; they route back through this same handoff.

A visitor who is not a member of the group that owns a gated destination gets a
`403` at the handoff, and the auth page shows the server's message rather than
the generic one. Superusers get the same `403` — they can never hold a group
token.

```html
<script src="https://auth.example.com/api/account/static/mojo-auth.js"></script>
<script>
  MojoAuth.init({ baseURL: 'https://auth.example.com' });

  function toAuth() {
    // No refresh path for a group-scoped session — re-bounce instead.
    window.location.href = 'https://auth.example.com/auth?redirect=' +
      encodeURIComponent(window.location.href);
  }

  MojoAuth.handleAuthCodeFromURL().then(function (data) {
    if (data) return bootApp();                       // just exchanged a code
    if (!MojoAuth.isAuthenticated()) return toAuth();
    // Kind-aware: a JWT is judged on its exp claim, a gt1. token on the
    // token_expires_at saved from the exchange response.
    if (MojoAuth.isTokenExpired()) {
      if (MojoAuth.getTokenType() === 'grouptoken') return toAuth();
      return MojoAuth.refreshToken().then(bootApp).catch(toAuth);
    }
    bootApp();
  }).catch(toAuth);
</script>
```

---

## Static Assets

```
GET /api/account/static/mojo-auth-theme.css   → responsive layout + appearance presets
GET /api/account/static/mojo-auth.js          → MojoAuth library
GET /api/account/static/mojo-hosted-bouncer.js → hosted recovery and form-token provider
```

Served with `Cache-Control: public, max-age=86400` in production. The hosted
pages load `mojo-auth.js` and `mojo-auth-theme.css` behind a `?v=` query that
follows each file's content, so deploy the files together with the templates
and browsers fetch the new copies immediately.

---

## Embedding — `/auth`, `/register` and `/passkey` may refuse to be framed

**Do not frame them.** On a deployment that has enabled the hosted-page
Content-Security-Policy, these three pages are served with
`Content-Security-Policy: … frame-ancestors 'none' …`, so a browser refuses to
render them inside an `<iframe>`, `<frame>`, `<embed>` or `<object>` from any
origin, including your own. They hold access and refresh tokens in
`localStorage`; framing them is a clickjacking surface with no legitimate use.

**The header is opt-in and off by default** (`AUTH_CSP_ENABLED` ships `False`),
so on a stock deployment no CSP header is sent at all and these pages can still
be framed. Treat that as an accident of configuration, not a supported
integration — an operator can turn the header on at any time and a framed
embed breaks that day.

Link or redirect to them instead — see
[Linking to Auth Pages](#linking-to-auth-pages) and
[Cross-Origin Redirect Handoff](#cross-origin-redirect-handoff).

`/contact` is **never** affected: even with the policy enabled it deliberately
omits `frame-ancestors` so it can stay embeddable from an external marketing
site. See [Public Messages](public_messages.md).

No REST endpoint, request payload, response body or status code is affected
either way. The policy, when enabled, also locks `script-src` to a per-request
nonce, which matters only if your deployment overrides the page templates — see
the backend note in `docs/django_developer/security/csp.md`.

---

## Honeypot Decoy Pages

These are the explicit scanner routes; their existing behavior is unchanged.

| Path | GET | POST |
|------|-----|------|
| `/login` | Decoy login page | Logs credentials, returns "Invalid credentials" |
| `/signin` | Decoy login page | Same |
| `/signup` | Decoy login page | Same |

High-risk and signature-matched visitors to `/auth`, `/register`, and `/contact`
receive honest recovery guidance and a review form; these hosted pages do not
present fake credential forms.

---

## Bouncer Challenge

| Situation | Experience |
|---|---|
| Low risk without a pass | Continue button |
| Recoverable uncertainty | Continue button |
| Current qualifying bot evidence or active signature | Honest recovery and review form; restriction remains |
| Existing blocked device/frozen session | Operator-recovery guidance; restriction remains |
| Missing cookies, expired check, server or connection failure | Honest recovery/error message; no automatic navigation |

Continue supports touch, mouse, and keyboard activation, with visible focus and
live status. Stationary touch-down and activation count without mouse movement;
missing measurements are unknown. It is not proof that a visitor is human. Input modality, storage
refusal, and connection failures do not train bot
signatures or increase device risk.

The hosted slider and its three-miss cooldown are removed. Old slider state and
cached misses do not prevent Continue after current policy checks. The server
owns the descriptor scope and expiry; challenge descriptors last 5 minutes.
After an accepted check the client sends a separate same-origin `confirm` request to
verify the exact HttpOnly `mbp` pass, its `mbs` session cookie, and current restrictions. Only confirmed
success displays Verified and navigates once. The pass TTL remains 24 hours by
default; later valid passes still cannot bypass new restrictions.

Failed requests time out after 8 seconds and offer a manual Try again. After
three errors it is hidden and the reload control takes its place as the main
"Try again" button; otherwise a quiet "Start over" (also a reload) sits under
"Ask for a review". One of the two is reachable in every failed state. A 429 counts down on the
disabled Try again until the wait expires. Cookie failure offers a restart and
a review; an embedded contact page can offer a top-level tab. Expired checks
require restarting for a new descriptor. The reference shows once, with a copy
button.
Existing blocked/frozen records are never automatically cleared.

The review step (opened by "Get help" or "Ask for a review"; never open on
arrival) POSTs `/api/auth/bouncer/recovery` with its signed
30-minute host-bound ticket, a required email, and an optional note (max 500
characters). It works without JavaScript or cookies and needs no password/pass.
Its independent limit is 30 requests per IP per 300 seconds. Success records a
pending review and returns a reference; the page shows "Request sent" with the
server's message and that reference. It does not grant access. Queue reads
and resolution require global security permissions. See the
[Recovery Review API](bouncer.md#recovery-review-api) for payloads, errors, and
the operator remediation procedure. An assigned operator must inspect the
evidence and explicitly correct adjudicated restrictions; marking a review
reviewed never unblocks the visitor.

Operators must configure `BOUNCER_RECOVERY_SUPPORT_URL` to reachable external
support for database/intake outages and keep recovery/static routes outside
nginx `auth_request`. Django still protects queue GETs and resolution POSTs.
The configured support link appears on the shell without sending visitors
through gated `/contact`.

Hosted v2 passes survive IP changes within a browser session using the `mbp` +
`mbs` pair. `mbp` defaults to 24 hours; `mbs` is a session cookie. Legacy passes
retain their IP-prefix binding and protected form tokens still bind to the
exact request IP. Roll out workers, templates, and content-hashed scripts
together: old workers cannot validate v2 passes. No migration is required.

Physical iPhone Safari, physical Android Chrome, and the actual Maestro app
WebView still need pre-production validation for taps, Wi-Fi/cellular changes,
refused cookies/storage, no-JavaScript review, timeout/429, and retained blocks.
Emulated touch is not physical-device proof. This milestone adds no camera/dot
challenge, passkey waiver, or automatic restriction override.

### MojoAuth token provider

The hosted templates install an optional async `bouncerTokenProvider` in
`MojoAuth.init()`. `MojoAuth.getBouncerToken(purpose, context)` always returns a Promise:

```javascript
const token = await MojoAuth.getBouncerToken('public_message');
// Include token as bouncer_token in the contact submission.
```

The real page's form descriptor lasts 30 minutes and is scoped server-side to
its host, returning cookie, group, and purpose. `login`, `register`, and
`startPhoneRegister` obtain a fresh single-use token automatically before each
protected submission; contact awaits it explicitly. Retries after incorrect
credentials and phone-start followed by registration each acquire a new token.
Provider failure stops the form request and shows recovery guidance. The hosted
provider cannot change purpose just because a caller supplies another argument.
Optional `context.duid` supplies the protected request's device ID to the provider.

With the hosted provider, `login`, `register`, and `startPhoneRegister` acquire
one replacement token and retry only for the exact `403` error
`Invalid bouncer token`, which occurs before credentials/actions are processed.
Network failures, uncertain outcomes, and credential errors are never
automatically replayed. Contact retains its explicit token/submission flow.

The provider uses same-origin hosted assessment requests and keeps tokens out of
localStorage. An expired form descriptor requires reloading the page. Other
MojoAuth methods retain their current behavior; without the optional provider,
the legacy token lookup/request behavior remains. Public `mojo-bouncer.js`
embeds and assess bodies without `hosted_gate` keep their existing API/SDK
semantics. See [Bouncer](bouncer.md#hosted-assess-protocol) for the typed request
and response contract; this flow introduces no new CORS allowlist.

### A `pr:` reset link works on the first click

A password-reset link opened by someone with no session hits the challenge
page before `/auth`, and the redirect that follows drops the `token` query
parameter. The challenge page stashes a `pr:` (or invite `iv:`) token in
`sessionStorage["mat_reset_token"]` before redirecting, and `/auth` reads it
back — so the visitor lands directly on "set your new password" rather than on
a sign-in form.

What this means for you:

- **Do not assume `?token=` is still on the URL** when `/auth` loads. It may
  have arrived through `sessionStorage` instead, and `/auth` clears it from the
  address bar even when it did not.
- The hand-off is **per tab**, and that is fine: opening the link in a new tab
  simply runs the challenge page again there, which stashes the token again.
  If `sessionStorage` is unavailable, the client confirms the pass cookie and
  reloads the original same-origin reset-link URL once. The login page retains
  that URL token in memory before attempting storage and strips it from the
  address bar. No token is appended to another destination, and refused storage
  does not require a second click on the email link. This reset link takes precedence over an older code-reset email saved in the tab.
- **The stash is spent by the first attempt.** `/auth` removes it as soon as a
  redemption resolves either way, so a failed reset does not leave a dead token
  for the next visit to replay. Retrying with a stronger password on the same
  page still works — the token is held in page memory for that.
- Nothing about this changes the token itself or any API call: the reset is
  still submitted the same way, with the same `pr:` token.
- An invite (`iv:`) link takes the same path. An expired, used or invalid
  invite is reported in plain words when the person presses the button, and
  the page returns to sign-in.
