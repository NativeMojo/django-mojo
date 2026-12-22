# OAuth / Social Login — REST API Reference

> **Configure in the Admin:** provider credentials and on/off can be set on the Admin Sign-in page instead of `django.conf` — see [Sign-in Setup](signin_setup.md). A value saved there overrides the deployment file with no restart.

OAuth allows users to log in with a third-party provider (Google, etc.) without a password. The server handles the token exchange — your frontend only needs to redirect the user and handle the callback.

**Supported providers:** `google`, `apple`, `github`, `microsoft`

All four are group-toggleable auth-config methods: a group can disable a
provider for login (`auth_config.login.methods`) or new-user signup
(`auth_config.registration.methods`), and the hosted `/auth` and `/register`
pages render a button for each enabled provider. See
[Auth Config](auth_config.md). Google, Apple and GitHub are on by default;
**Microsoft is off until an admin switches it on** on the Sign-in page.

> **Trusted second factor.** OAuth is treated as a strong, trusted authentication event. Completing an OAuth login bypasses any local MFA requirement. A login confirms the user's email address only when the provider has verified that email (Google's and Apple's `email_verified`, GitHub's primary verified address, Microsoft's verified-domain claim). A new account on an unverified email is created only after the person enters a code we email to that address ([Confirm the email first](#confirm-the-email-first)). See [Security Behaviour](#security-behaviour) below.

---

## Flow Overview

**Google, GitHub and Microsoft** — redirect flow through the backend:
```
1. GET  /api/auth/oauth/google/begin        → get authorization URL
2. Redirect user to authorization URL
3. Google redirects back to the backend     → /api/auth/oauth/google/callback
4. Backend redirects browser                → your page ?code=...&state=...
5. POST /api/auth/oauth/google/complete     → exchange code, get JWT
```

**Apple** — backend relay required (Apple prohibits query-param redirects when email scope is requested):
```
1. GET  /api/auth/oauth/apple/begin         → get authorization URL
2. Redirect user to authorization URL
3. Apple POSTs code+state to backend       → /api/auth/oauth/apple/callback
4. Backend redirects browser               → your page ?code=...&state=...
5. POST /api/auth/oauth/apple/complete     → exchange code, get JWT
```

For Apple's POST return, the callback answers with a small same-origin page that forwards the browser to your frontend URL (instead of a 302), so your site's cookies — including Bouncer's pass — arrive with it. Your frontend sees the same `?code=…&state=…` landing either way.

Steps 3–4 are invisible to your JS — your page still receives `?code=` and `?state=` in the URL, identical to Google. **No changes needed to your completion code.**

---

## Step 1 — Get Authorization URL

**GET** `/api/auth/oauth/google/begin`

**Optional query parameter:**

| Parameter | Description |
|---|---|
| `redirect_uri` | Override the default callback URL. Must be on the server's allowlist. Returns `400` if provided but not allowed. It is matched as a **URL** — same scheme, same host (case-insensitive), same port, and a path at or under the allowlisted path on a `/` boundary; the query string is ignored, so you may append your own. Sharing a string prefix with an allowlisted URL is *not* enough, and a path with a `.`/`..` segment (any `%2e` spelling) is refused outright. The allowlist is the server's `ALLOWED_REDIRECT_URLS` **plus** the `allowed_redirect_urls` registered on the group you name — so passing `group_uuid` (or `group`) can admit a landing URL that would 400 without it. Write that group value as a JSON **array**; a plain string is taken as the single entry it spells, and a number/boolean/object is ignored (see [Registering a landing URL on your group](#registering-a-landing-url-on-your-group)). |

**Response:**

```json
{
  "status": true,
  "data": {
    "auth_url": "https://accounts.google.com/o/oauth2/v2/auth?client_id=...&state=abc123...",
    "state": "abc123..."
  }
}
```

Redirect the user to `auth_url`. Store `state` if you need it client-side (the server validates it automatically).

If your app has a custom callback URL, pass it as `redirect_uri`:

```javascript
const resp = await fetch('/api/auth/oauth/google/begin?redirect_uri=' + encodeURIComponent('https://portal.example.com/auth/callback'));
```

The server binds the `redirect_uri` to the state token — you do not need to re-send it in the complete step.

---

## Step 2 — Redirect User

```javascript
const { data } = await fetch('/api/auth/oauth/google/begin').then(r => r.json());
window.location.href = data.auth_url;
```

The user authenticates with Google and is redirected back to your `redirect_uri` with `?code=...&state=...`.

---

## Step 3 — Complete Login

**POST** `/api/auth/oauth/google/complete`

```json
{
  "code": "<code-from-callback>",
  "state": "<state-from-callback>"
}
```

**Response:**

```json
{
  "status": true,
  "data": {
    "access_token": "eyJhbGci...",
    "refresh_token": "eyJhbGci...",
    "user": {
      "id": 42,
      "username": "alice",
      "display_name": "Alice"
    }
  }
}
```

Same JWT response as password login. Store and use tokens as normal.

### New User Flag

When a brand-new account is created (auto-link path 3), the response includes an extra field:

```json
{
  "status": true,
  "data": {
    "access_token": "eyJhbGci...",
    "refresh_token": "eyJhbGci...",
    "user": { ... },
    "is_new_user": true
  }
}
```

`is_new_user` is only present in the response when a new account was just created — it is absent (not `false`) for existing users logging in. Use it to redirect new users to an onboarding flow.

### Email Code Required

`complete` can answer **without tokens**. This happens for a new account
whose email the provider has not verified: most often a personal Microsoft
account, but Google and Apple can report an unverified email too:

```json
{
  "status": true,
  "data": {
    "email_verification_required": true,
    "pending_token": "3f1c9a0e5b7d4c2a8e6f1b9d0c7a5e3f",
    "email": "j***@example.com",
    "expires_in": 600,
    "provider": "microsoft"
  }
}
```

Nothing has been created yet, and there is no session. A 6-digit code was
emailed to the address. **Any client that calls `complete` itself must check
`email_verification_required` before looking for `access_token`.** See
[Confirm the email first](#confirm-the-email-first) for
the two endpoints that finish it. If the email could not be sent, `complete`
answers `503` with "Unable to send the email right now. Please try again in a
few minutes." and nothing is held; start the sign-in again.

---

## Auto-Link Behaviour

The server automatically resolves which account to log in to:

1. **Existing OAuth connection** — a previous login with this provider/account is found → log in that user, as long as an administrator hasn't switched the connection off and the provider's email matches the account's email (see below)
2. **Matching email** — no connection but an existing account has the same email, and the provider verified it → create a connection, mark email as verified, and log in
3. **New user** — no match → create a new account and connection, mark email as verified (when the provider did not verify the email, a code check comes first)

No manual linking step is required.

**A linked sign-in must carry the account's email.** When the provider account
is already linked, its email must equal the account's email (case and spaces
ignored), and be confirmed by the provider or already verified here. If it is
missing, different, or confirmed by nobody, `complete` refuses with `403`:

```json
{"status": false, "error": "The email on your sign-in provider account doesn't match the email on your account here, so we can't sign you in with it. Sign in another way, or ask your administrator for help.", "code": 403}
```

Nothing is changed and no tokens are issued. Show the message and offer another
sign-in method. This happens when someone changed their email at the provider
or here: once they sign in another way and make the two emails match, the
provider sign-in works again. An older account with no email takes the
provider's confirmed email on its next sign-in, if no other account uses it.

**A switched-off sign-in method is refused.** When an administrator has
switched the connection off (`is_active: false`), `complete` refuses with `403`
before any email check:

```json
{"status": false, "error": "This sign-in method has been turned off for your account. Sign in another way, or ask your administrator for help.", "code": 403}
```

Nothing is changed and no tokens are issued. It is never linked again as a new
connection; only an administrator switches it back on.

**A sign-in with no email is refused.** If Google, Apple or GitHub gives the
server no email address, `complete` answers `401` with that provider's message
(for example "Google did not return an email address"), even for a person who
signed in with that account before. Any other provider except Microsoft that
gives no email, for an account not yet linked, gets `401` with:

```json
{"status": false, "error": "Your sign-in provider did not give us an email address, so we can't sign you in with it. Sign in another way.", "code": 401}
```

Nothing is created in either case. Show the message and offer another sign-in
method. Microsoft follows its own rule below.

**An unverified email never links.** The server links by email only when the
provider verified the address: Google's and Apple's `email_verified` claim,
GitHub's primary verified address (the public profile email is never used), or
Microsoft's verified-domain claim. If the address is unverified and already
belongs to an account, `complete` refuses with `403`:

```json
{"status": false, "error": "An account already uses this email. Sign in with your existing method.", "code": 403}
```

Show that message and offer the person's usual sign-in method. If the address
is unverified and unknown, nothing is created yet: `complete` answers
`email_verification_required` and emails a code (see
[Confirm the email first](#confirm-the-email-first)).

**Microsoft only:** if Microsoft sends **no email at all** (the organization left the person's
Email property empty) and the Microsoft account is not yet linked to any user,
`complete` refuses with `403` and creates nothing:

```json
{"status": false, "error": "Your Microsoft account has no email address, so we can't sign you in with it. Ask your administrator to add an email address to your Microsoft account, then try again, or sign in another way.", "code": 403}
```

Show the message as given. The hosted pages already show it under "We couldn't
finish signing in". A Microsoft account that is already linked follows the
linked-sign-in email rule above.
This refusal is always on: the old `MICROSOFT_REQUIRE_EMAIL` setting was
removed, and setting it to `False` changes nothing. Microsoft sign-ins that fail token validation
return `401` "Microsoft sign-in could not be verified".

### Confirm the email first

When `complete` answers `email_verification_required`, show a code field (and
the masked `email`) and keep `pending_token` in memory only, never in storage
or a URL. The code and the token expire together after `expires_in` seconds
(10 minutes by default).

**POST** `/api/auth/oauth/<provider>/verify_email`

```json
{"pending_token": "3f1c9a0e5b7d4c2a8e6f1b9d0c7a5e3f", "code": "123456"}
```

The right code creates the account with that email marked verified, links the
provider account, adds any group from the original sign-in, and answers with
the normal login response (tokens and `"is_new_user": true`). The token works
once.

| Status | Meaning |
|---|---|
| `200` | Signed up; store the tokens |
| `400` | Wrong code (try again), or the token is expired, replaced by a newer sign-in, already used, or posted to another provider's path (start the sign-in again) |
| `403` | Sign-up closed while the code was out, or the email now belongs to an account ("An account already uses this email. Sign in with your existing method.") |
| `409` | This provider account was linked to an account meanwhile; sign in again |
| `429` | Too many wrong codes for this address (5 per 15 minutes); `retry_after` says how long to wait |

**POST** `/api/auth/oauth/<provider>/verify_email/resend`

```json
{"pending_token": "3f1c9a0e5b7d4c2a8e6f1b9d0c7a5e3f"}
```

Sends a fresh code and restarts the lifetime; the old code stops working. The
answer is always the same `200`:

```json
{"status": true, "message": "If this sign-up is still waiting, a new code is on its way."}
```

It is the same for an expired or unknown token and when the address has had
its five codes in 15 minutes (nothing is sent then). The only other answer is
`503` when the mail provider would not take the new code.

With `mojo-auth.js`, `MojoAuth.completeOAuthLogin()` returns this answer
unsaved (like `login()` returns an MFA challenge), then:

```javascript
const result = await MojoAuth.completeOAuthLogin(provider);
if (result.email_verification_required) {
  // show a code field for result.email; keep result.pending_token in memory
  await MojoAuth.verifyOAuthEmail(result.provider, result.pending_token, code); // stores tokens
  // MojoAuth.resendOAuthEmail(result.provider, result.pending_token) for "Resend"
}
```

The hosted sign-in pages already show this code step with Verify and Resend.

**Native apps** get the same answer from their own `POST` to `complete`. Show
the code step in the app and call `verify_email` with the pending token; the
person reads the code from their email. The email warns never to share the
code: only the app that started the sign-up holds the pending token.

### Email Verification on Auto-Link

When the provider has verified the email address, the framework marks `is_email_verified = True` on the resolved account in all three cases above. An email the provider did not verify never links or marks an account verified (see above):

- **Existing connection** — user was already verified when they first connected; flag unchanged
- **Email match** — if the matched account was not yet verified, it is marked verified at link time
- **New user** — account is created with `is_email_verified = True`

This means a user who signed up via password but never clicked their verification email will be automatically verified the first time they log in with Google (or another provider) using the same, provider-verified address.

---

## Security Behaviour

### Email Verification

A login is treated as equivalent to clicking an email verification link only when the provider has verified the address: Google's or Apple's `email_verified`, GitHub's primary verified address, or Microsoft's verified-domain claim. When it has not, a new account is created only after the person enters the code we email to the address, and the address is then verified by that code (see [Confirm the email first](#confirm-the-email-first)).

If your project has `REQUIRE_VERIFIED_EMAIL` enabled, users who log in via OAuth are not blocked by it: the gate applies only to email-based password login. Skipping the gate is not verification: an account whose email is unverified keeps it unverified after an OAuth login, and the gate still applies to it if it later logs in by email and password.

### MFA Bypass

A user with MFA enabled (`requires_mfa = True`) is **not** challenged for TOTP or SMS after a successful OAuth login. The JWT is issued directly.

**Why:** OAuth is itself a trusted second factor:

- The user has authenticated to an external identity provider
- The provider may have enforced its own MFA (Google Workspace policies, Advanced Protection, etc.)
- The CSRF `state` token is single-use and Redis-backed — replay and CSRF attacks are prevented
- The authorization `code` is exchanged server-side only

Requiring an additional local second factor after a trusted provider assertion is redundant for most applications. If your project has a strict policy requiring local MFA regardless of OAuth, contact your backend developer to configure a project-level override.

---

## JavaScript Example

The begin/complete pattern is identical for Google and Apple:

```javascript
// Begin — call on "Login with Google" or "Login with Apple" button click
async function startOAuthLogin(provider) {
  const resp = await fetch(`/api/auth/oauth/${provider}/begin`);
  const { data } = await resp.json();
  window.location.href = data.auth_url;
}

// Complete — call on your OAuth callback page (handles both Google and Apple)
async function completeOAuthLogin(provider) {
  const params = new URLSearchParams(window.location.search);
  const resp = await fetch(`/api/auth/oauth/${provider}/complete`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      code: params.get('code'),
      state: params.get('state'),
    }),
  });
  const { data } = await resp.json();
  if (data.email_verification_required) {
    // Unverified email: ask for the emailed code, then POST
    // /api/auth/oauth/${provider}/verify_email (see above)
    return data;
  }
  // data.access_token, data.refresh_token, data.user
}
```

For Apple, the backend relay (step 3–4 above) delivers `?code=` and `?state=` to your page exactly as Google does — `completeOAuthLogin` works unchanged.

**Preserving a post-login redirect.** If your login page was reached with a
`?redirect=<path>` (or `?next=`/`?returnTo=`), pass the page's *current* URL —
query string included — as `redirect_uri` when you call `begin`, so the target
survives the provider round-trip:

```javascript
async function startOAuthLogin(provider) {
  // keep ?redirect= etc.; drop stale completion params from a prior attempt
  const qp = new URLSearchParams(window.location.search);
  qp.delete('code'); qp.delete('state');
  const qs = qp.toString();
  const returnUrl = window.location.origin + window.location.pathname + (qs ? '?' + qs : '');
  const resp = await fetch(`/api/auth/oauth/${provider}/begin?redirect_uri=${encodeURIComponent(returnUrl)}`);
  const { data } = await resp.json();
  window.location.href = data.auth_url;
}
```

The backend stores that URL and, after the provider callback, bounces the browser
back to it with `code`/`state` appended (merged into any existing query with `&`).
The bundled `mojo-auth.js` `startOAuthLogin()` already does exactly this when you
don't pass an explicit callback URL. `returnUrl` must still sit under the backend
allowlist (`ALLOWED_REDIRECT_URLS`); the appended query does not affect the
match, which compares scheme, host, port and path only.

To sign in under a group, pass it as an option:
`MojoAuth.startOAuthLogin('google', undefined, { group_uuid })`, or
`MojoAuth.startGoogleLogin(undefined, { group_uuid })` (the Apple, GitHub and
Microsoft shortcuts take the same arguments). An optional `signal` (an
`AbortSignal`) in the same options cancels the begin request; once aborted, a
late answer never navigates. The provider is saved to `sessionStorage`
(`oauth_provider`) only when the begin navigates, so the callback completes
with the provider the person was actually sent to. `begin` then gets
`&group_uuid=<uuid>`, and a new account is checked against that group's
registration rules (`registration.enabled` and `registration.methods`) and
joins the group. The hosted auth pages pass their own group this way. With no
options the request is unchanged.

### If your `redirect_uri` started returning 400

The `begin` endpoint used to accept any `redirect_uri` that shared a **string
prefix** with an allowlist entry. It now parses both sides and compares them as
URLs, which refuses some values that used to pass. Check yours against this list
before assuming a server outage:

- **Port** — `https://app.example.com:8443/...` needs its own entry now; an
  entry without a port means the scheme default (443/80).
- **Path boundary** — an entry of `.../app` admits `/app` and `/app/inner`, not
  `/application`. Add a trailing `/` to the entry to admit a whole host.
- **Dot segments** — a path with a `.` or `..` segment, in any `%2e` spelling,
  is refused rather than resolved: `.../callback/../../x` is rejected even though
  the string sits under the prefix, because a browser resolves it off the prefix
  before the request runs. Point `redirect_uri` at the real landing path. (A
  `%2f`-encoded slash or a double-encoded `%252e` is *not* a dot segment and
  still passes — a browser resolves neither.)
- **Scheme** — must match the entry exactly, and `http`/`https` never
  substitute for each other. A custom scheme (`myapp://callback`, a mobile deep
  link) **is** still accepted — see below.
- **Host spelling** — a trailing dot (`app.example.com.`), a unicode IDN host
  (list it in punycode instead), a bracketed IPv6 literal, or anything with a
  backslash or percent-encoding in the authority is refused.
- **Wildcards** — `*.example.com` is not supported in `ALLOWED_REDIRECT_URLS`
  and never was; it is skipped as an unusable entry. List each host.

What did **not** change: the status code (`400`), the error strings, the
response shape, and host case-insensitivity — in fact case now matches *more*
(`https://APP.Example.com/x` is admitted against `https://app.example.com`).

**A refusal is now visible to the operator.** A refused `redirect_uri` files a
server-side security event (`auth:oauth_redirect_refused`), suppressed to one per
host per hour. Nothing about the client response changes — you still get the same
`400` with the same body — but if your integration is refusing in production, the
operator can see the host and fix the allowlist without you shipping them a log.
An **unusable** allowlist entry (one that can never match) is likewise surfaced as
an event instead of a silent skip.

### Registering a landing URL on your group

If you run a white-label group, you can authorize your own OAuth landing origin
without a server deploy: set `allowed_redirect_urls` in your group's metadata,
then pass `group_uuid` (or `group`) on `begin`. A `redirect_uri` is admitted when
it matches **either** the server's `ALLOWED_REDIRECT_URLS` **or** your group's
list (inherited up the parent chain).

**Write the value as a JSON array of URL strings:**

```json
{ "allowed_redirect_urls": ["https://portal.mytenant.example/auth/callback"] }
```

- A **plain string** is accepted as the single entry it spells
  (`"https://portal.mytenant.example/"` → that one URL). A **comma-separated**
  string becomes the list it spells — so use an **array** when a URL itself
  contains a comma.
- A **number, boolean, or object is ignored entirely**: the whole per-group list
  is dropped and your request still validates against the server's
  `ALLOWED_REDIRECT_URLS`. In particular an object's *keys* are **not** treated as
  entries — write `["https://…"]`, not `{"https://…": true}`.
- Each entry is matched as a URL — same scheme, host, port and segment-bounded
  path prefix as the server list above; a shared string prefix is not enough.

### Native apps — custom URL schemes

A mobile deep link works as a `redirect_uri`, against an allowlist entry naming
the same scheme. It is matched under narrower rules than a web URL: **exact
scheme + exact authority (compared character for character, case-insensitive) +
the same `/`-boundary path prefix**. There are no default ports and no wildcards,
and the query string is still ignored.

| Entry | `redirect_uri` | Result |
|---|---|---|
| `myapp://callback` | `myapp://callback` | admitted |
| `myapp://callback` | `myapp://callback/oauth?code=…` | admitted — any path, query ignored |
| `myapp://callback` | `MyApp://CallBack` | admitted — case-insensitive |
| `myapp://callback` | `myapp://other` | **refused** — different authority |
| `myapp://callback` | `myapp://callback.evil` | **refused** — merely begins with the entry |
| `myapp://callback` | `otherapp://callback` | **refused** — different scheme |
| `myapp://callback/oauth` | `myapp://callback/oauthdone` | **refused** — not on a `/` boundary |
| `com.example.app:/oauth` | `com.example.app:///oauth` | admitted — the same value (empty authority, path `/oauth`) |

Refused outright, whichever side they appear on: the opaque form with no `//`
and no leading `/` (`myapp:callback`, `mailto:a@b`), a bare `myapp:` or
`myapp://`, and `javascript:` / `data:` / `vbscript:`.

**What the app observes.** Once the deep link is admitted at `/begin`, the
`/callback` responds with a **302** whose `Location` is your deep link with the
code and state appended — `Location: myapp://callback?code=…&state=…`. The OS
hands that URL to your app, which then reads `code` + `state` from the query and
`POST`s them to `/complete` exactly as a web page would (and handles an
`email_verification_required` answer the same way too). If the scheme was not
vetted at `/begin` (for example a state minted before this behavior shipped, or a
landing derived from the `Origin` header rather than an allowlisted
`redirect_uri`), the callback returns **400 `Cannot return to the redirect_uri in
this OAuth state`** instead of the 302 — re-run `/begin` with a `redirect_uri`
that is on the allowlist.

---

## Configuration

Add to your Django settings:

```python
GOOGLE_CLIENT_ID = "your-client-id.apps.googleusercontent.com"
GOOGLE_CLIENT_SECRET = "your-client-secret"

# Optional: the page the browser lands on after sign-in.
# This is NOT the URL you register with Google (see below).
OAUTH_REDIRECT_URI = "https://your-app.example.com/auth/oauth/google/complete"
```

If `OAUTH_REDIRECT_URI` is not set, the server builds it from the request `Origin` header as `<origin>/auth/oauth/<provider>/complete`.

The URL to register in the provider's console is the backend callback, `https://<login host>/api/auth/oauth/<provider>/callback`, once for each host your login page is served from. See [Sign-in Setup](signin_setup.md#callback-urls-and-domains).

### Apple Settings

```python
APPLE_CLIENT_ID   = "com.example.web"
APPLE_TEAM_ID     = "ABCD1234EF"
APPLE_KEY_ID      = "ABCD123456"
APPLE_PRIVATE_KEY = "-----BEGIN PRIVATE KEY-----\n..."  # .p8 file contents
```

Apple Sign In uses the same flow as Google. Replace `google` with `apple` in all endpoint URLs.

> **Note:** Apple only provides the user's name on the very first Sign In. The framework does not rely on the name field, so this has no impact on account creation.

### GitHub Settings

```python
GITHUB_CLIENT_ID     = "your-github-oauth-app-client-id"
GITHUB_CLIENT_SECRET = "your-github-oauth-app-client-secret"
```

GitHub Sign In uses the standard redirect flow — identical to Google. Replace `google` with `github` in all endpoint URLs.

> **Note:** The server always uses the GitHub account's primary, verified address from the GitHub emails API, never the public profile email. This needs the `user:email` scope (or the broader `user` scope), which the default `GITHUB_SCOPES` (`read:user user:email`) includes. If a site overrides `GITHUB_SCOPES` with neither, or the account has no primary verified address, every GitHub sign-in is refused. No frontend changes are needed.

### Microsoft Settings

```python
MICROSOFT_CLIENT_ID     = "6731de76-14a6-49ae-97bc-6eba6914391e"
MICROSOFT_CLIENT_SECRET = "your-client-secret-value"
MICROSOFT_TENANT        = "common"   # or organizations, consumers, or a tenant GUID
```

Microsoft uses the same redirect flow as Google (a `GET` callback): replace
`google` with `microsoft` in the endpoint URLs. Personal and work or school
accounts can sign in with `common`. PKCE and the nonce are handled on the
server; the frontend sees only `auth_url` and `state`. With the hosted pages or
`mojo-auth.js`, call `MojoAuth.startMicrosoftLogin()`, like
`startGoogleLogin()`. Setup steps for the Entra app are in the
[Django developer OAuth reference](../../django_developer/account/oauth.md#microsoft-settings).

### Optional Settings

| Setting | Default | Purpose |
|---|---|---|
| `GOOGLE_SCOPES` | `"openid email profile"` | OAuth scopes requested from Google. Keep `email`: without it every Google sign-in is refused (`401`) |
| `OAUTH_STATE_TTL` | `600` | Seconds a CSRF state token is valid before it expires |
| `ALLOWED_REDIRECT_URLS` | `[]` | URLs permitted as `redirect_uri` on the `begin` endpoint, matched by scheme + host + port + segment-bounded path prefix (not by string prefix). Combined at request time with the `allowed_redirect_urls` list in the metadata of the group you pass as `group_uuid` / `group` (inherited up its parent chain), so a tenant can register its own landing origin without a server deploy — that group value is coerced by the same list rules (a JSON array, or a plain / comma-separated string), and a non-list value is ignored. |
| `OAUTH_ALLOW_REGISTRATION` | `True` | Allow new accounts to be created via OAuth. Set to `False` for invite-only or closed deployments — the complete endpoint returns `403` if no existing account matches. |
| `EMAIL_VERIFY_CODE_TTL` | `600` | Seconds an OAuth sign-up waiting for its email code stays open (the code's lifetime). |

---

## Managing Connections

Once a user has linked one or more OAuth providers, they can list and unlink connections via the REST API.

### List Linked Providers

**GET** `/api/account/oauth_connection`

Returns the authenticated user's OAuth connections. Admins with `manage_users` permission see all connections.

`is_active: false` means an administrator switched the connection off: it can't
be used to sign in and its owner can't unlink it. Show it as turned off, not as a
sign-in option. Only an admin can change `is_active` (a `POST` to
`/api/account/oauth_connection/<id>` with `{"is_active": true}` or `false`).

**Response:**

```json
{
  "status": true,
  "count": 1,
  "data": [
    {
      "id": 7,
      "provider": "google",
      "email": "alice@example.com",
      "is_active": true,
      "created": "2025-01-15T10:30:00Z"
    }
  ]
}
```

### Unlink a Connection

**DELETE** `/api/account/oauth_connection/<id>`

Removes an OAuth connection. Admins with `manage_users` (or the combined `users` admin permission, which includes it) can delete any connection. Regular users can only delete their own, and not one an administrator switched off (`is_active: false`), which returns `403`:

```json
{
  "status": false,
  "error": "This sign-in method was turned off by an administrator. Ask your administrator to remove it."
}
```

**Response (success):**

```json
{
  "status": true
}
```

#### Lockout Guard

To prevent users from locking themselves out, the server blocks the delete if **both** of the following are true:

1. The user has **no usable password** (account was created via OAuth and no password has been set)
2. This is the user's **only active** OAuth connection

In that case the server returns `400`:

```json
{
  "status": false,
  "error": "Cannot unlink your only login method. Set a password first."
}
```

To unlink, the user must first set a password (via the password-reset or set-password flow) or link a second OAuth provider.

Admins with `manage_users` (or the combined `users` permission) bypass the lockout guard and can always delete any connection.

| Status | Cause |
|--------|-------|
| `200` | Connection deleted successfully |
| `400` | Lockout guard — only login method |
| `403` | Not authenticated or not permitted |
| `403` | The connection was switched off by an administrator (owner only) |
| `404` | Connection not found or not owned by user |

---

## Error Responses

| Status | Cause |
|--------|-------|
| `400` | Unknown provider, missing params, or `redirect_uri` not on the allowlist |
| `401` | Invalid or expired OAuth state token |
| `403` | Account is disabled |
| `403` | `begin`: the provider is switched off — for the named group, or, for a provider that is off by default (Microsoft), system-wide even with no group |
| `403` | An account already uses this email, and the provider did not verify it |
| `403` | Microsoft: the Microsoft account has no email and is not yet linked (always refused) |
| `403` | A linked sign-in whose provider email is missing, different from the account's, or unconfirmed |
| `403` | A linked sign-in through a connection an administrator switched off |
| `503` | The sign-up code email could not be sent (`complete` or `verify_email/resend`) |
| `401` | Microsoft: the ID token could not be verified |
| `401` | Google, Apple or GitHub gave no email address (linked or not); or any other provider except Microsoft gave none for an account not yet linked |
