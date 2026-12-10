# Authentication — REST API Reference

## Login

**POST** `/api/login`

```json
{
  "username": "alice@example.com",
  "password": "mysecretpassword"
}
```

| Field | Required | Description |
|---|---|---|
| `username` | yes | Email, phone number, or username. |
| `password` | yes | User-supplied password. |
| `group_uuid` | optional | Operator/group UUID. When supplied, `request.group` middleware uses it to resolve multi-tenant context and `USER_LOGIN_HANDLER` receives the group. Best-effort: an unrecognized uuid falls back to other resolvers instead of returning an error. |

Phone-number identity is accepted in the `username` field as well — the server resolves the channel automatically and `USER_LOGIN_HANDLER` receives `source="password"` regardless of which identifier was used.

From JavaScript, pass `group_uuid` via the third `options` arg on the SDK:

```javascript
MojoAuth.login(username, password, { group_uuid: '<uuid>' });
```

Two-arg `MojoAuth.login(username, password)` callers omit the key entirely and behave identically to single-tenant deployments. The bouncer-hosted login page (`/auth`) forwards `group_uuid` automatically when the page resolves a group via custom auth domain or `?group_uuid=` — see [Auth Pages § Per-Group Branding](auth_pages.md#per-group-branding).

**Response:**

```json
{
  "status": true,
  "data": {
    "access_token": "eyJhbGci...",
    "refresh_token": "eyJhbGci...",
    "user": {
      "id": 42,
      "username": "alice@example.com",
      "display_name": "Alice"
    }
  }
}
```

Store both tokens. Use `access_token` in subsequent requests.

**Disabled accounts.** A disabled account never gets tokens. Password login
for one answers exactly like a wrong password —
`401 {"error": "Invalid username or password"}` — and so do TOTP, SMS and
reset-code sign-ins, each with its own wrong-code answer. Sign-in by an emailed
or texted link (magic link, email-change link, invite, reset link, email
verify) answers `403 {"error": "Account is disabled"}`.

## Login Rate Limiting

`POST /api/login` applies layered throttling. A 429 with `Retry-After` can arrive from several independent tiers:

- **IP limit** — 100 attempts per 60 seconds per source IP. Shared across all clients on the same network.
- **Per-client limit** — 10 attempts per 5 minutes keyed on a server-set cookie. Cannot be bypassed by changing the `duid` parameter.
- **Per-account limit** — 10 failed attempts per 15 minutes for a single account (resolved by username). Rotates the IP or device to a new address does not reset this counter.

When the per-account limit is hit, the response is:

```json
{
  "status": false,
  "code": 429,
  "error": "Rate limit exceeded"
}
```

With a `Retry-After` header indicating seconds until the window resets.

**Client guidance:**

- Always read `Retry-After` and surface a generic "Too many attempts, try again in X minutes" message. Do not say which specific tier triggered the block.
- Do not retry automatically on 429 — wait for the indicated interval.
- The per-account counter is cleared on a successful login, so one legitimately mistyped password does not cause a prolonged lockout.

MFA verify endpoints (`POST /api/auth/totp/verify`, `POST /api/auth/passkeys/login/complete`, etc.) have their own separate IP-level rate limit (10 requests per 60 seconds by default).

### Too many attempts on a code or a current password

Every endpoint that checks a one-time code also limits tries **per account**: 5 per 15 minutes, whatever address they come from. That covers the SMS code, the password reset code, the phone and email verification codes, the email-change code, the phone sign-up code (per phone number) and authenticator codes. Authenticator sign-in also has a cap of 20 tries per 24 hours. A signed-in user's `current_password` (password change, email-change request, phone-change request) gets 10 tries per 15 minutes.

At the limit the answer is:

```json
{
  "status": false,
  "code": 429,
  "error": "Rate limit exceeded",
  "retry_after": 540
}
```

with the same number in the `Retry-After` header. `retry_after` is the real wait in seconds until the next try will be accepted.

- **A correct code or password is refused too while the limit is in force.** Do not keep submitting; show the wait.
- **Retrying while locked does not extend the wait.** A refused try is not counted.
- **A correct code or password inside the limit clears the count.**
- Show "Too many attempts. Try again in N minutes", rounding the wait **up**. The hosted pages do this.
- The lock ends on its own. An admin can end it sooner with [`POST /api/auth/manage/clear_rate_limit`](user.md#clear-login-throttle).

**Code requests are capped as well.** `POST /api/auth/sms/login` and `POST /api/auth/forgot` (code method) send at most 5 codes per account per 15 minutes, `POST /api/auth/phone/register/start` at most 5 per phone number, and none of them sends while that account's code entry is locked. They answer exactly as usual in those cases — nothing tells the client that no message went out. Inside a code's lifetime, a repeat request to `sms/login` or `forgot` re-sends the **same** code and does not extend its lifetime, so a "resend" button never invalidates the code the user already has.

## Token Storage (UI Guidance)

For this Bearer-token API, a practical default is:

- Store `access_token` in `localStorage`
- Store `refresh_token` in `localStorage`

Example keys:

```text
mojo_access_token
mojo_refresh_token
```

Recommended for higher-security deployments: move refresh token handling to secure `HttpOnly` cookies. That requires backend/session design changes; the flow below assumes token storage in `localStorage`.

## Authenticating Requests

Include the access token in every authenticated request:

```
Authorization: Bearer <access_token>
```

## Group-Scoped Tokens (`grouptoken`)

Some deployments hand a page a **group-scoped token** instead of a JWT — a
credential that authenticates as you but is capped at **one group**:

```
Authorization: grouptoken gt1.<payload>.<signature>
```

It is opaque: do not parse it, and do not feed it to any JWT helper — it is not
a JWT and `atob`/`jwt-decode` will fail on it.

**What works**

- `GET /api/user/me` — read-only self, so the usual boot check still works.
- Any group-scoped resource in the token's own group, subject to your
  membership permissions **in that group**.

**What is refused (403)** — this is by design, not a bug to work around:

- anything in another group, including a **child** of the token's group, and any
  `group=` / `group_uuid=` parameter naming a different group;
- `GET /api/group` (always an empty list) and `GET /api/group/<pk>` (always
  403 — including the token's own group). Read tenant branding from the auth
  config endpoints instead;
- every write to the account: `POST /api/user/me`, password change, email or
  phone change, `revoke_sessions`;
- every credential endpoint: passkeys, TOTP setup/confirm/recovery codes, user
  API keys;
- `POST /api/auth/handoff` — a group token cannot be traded up.

**No refresh.** `POST /api/refresh_token` does not accept one, and neither does
`Authorization: Bearer`. When the token expires, obtain a new one from whatever
flow issued it — do not run your JWT refresh loop against it.

**401 semantics.** Every rejection is
`401 {"error": "Invalid group token"}` — expiry, a bad signature, a revoked
group, a removed membership and a deactivated account are deliberately
indistinguishable. The single exception is
`401 {"error": "Group token expired"}`, which is your cue to re-mint rather than
send the user through a full re-authentication.

A deployment that has not registered the scheme answers
`401 {"error": "Invalid token type: grouptoken"}`.

### Where one comes from: a gated handoff destination

A deployment can declare your app's host **gated**. When it does,
`POST /api/auth/exchange` answers with a **different shape** — no
`refresh_token` key at all:

```json
{
  "status": true,
  "data": {
    "access_token": "gt1.…",
    "token_type": "grouptoken",
    "expires_in": 3600,
    "group": { "id": 7, "uuid": "…", "name": "Tenant A" },
    "user": { "...": "the same basic user object a JWT login returns" }
  }
}
```

Branch on the token itself, not on a stored flag: **a token starting `gt1.` is
always a group token.** `mojo-auth.js` does this for you —
`MojoAuth.getTokenType()` returns `"grouptoken"` or `"bearer"`,
`getAuthHeader()` emits the right scheme per call, `saveTokens()` **clears any
stored refresh token when a response carries none**, and `refreshToken()` /
`requestHandoffCode()` reject immediately under a group session.

**Expiry: re-bounce, do not refresh.** A `gt1.` payload carries no `exp` claim,
so `expires_in` at exchange time is the only lifetime you get — store it as an
absolute deadline (`mojo-auth.js` writes `token_expires_at`, and
`MojoAuth.isTokenExpired()` reads it; a missing or unparsable value counts as
expired). On expiry, navigate back to the auth origin with
`?redirect=<current url>` and let the handoff issue a fresh one. There is no
refresh path and adding one would defeat the point of the credential.

**`403` at handoff or exchange.** Two cases, both deliberate and neither
retryable by the client:

- `403` from `POST /api/auth/handoff` — *"You are not a member of the group
  that owns this destination"*. The visitor authenticated fine; they simply
  are not a member of your tenant. **Superusers land here too** — a superuser
  can never hold a group token, so they cannot sign into a gated destination
  through this flow at all.
- `403` from `POST /api/auth/exchange` — membership, group state or account
  state changed between the mint and the exchange. Every guard is re-run at
  exchange, and a refusal **never** falls back to issuing a JWT.

A gated exchange also applies the destination group's geofence policy before
issuing a token. The group comes from the server-issued handoff code; omitting
`group`/`group_uuid` or naming another brand on the exchange request cannot
change that policy or the successful login's brand attribution. A geographic
refusal returns the standard `403` with `error="geofence_blocked"` and creates
no successful-login record or callback. The successful token response above is
unchanged.

**OAuth is refused for gated destinations.** If your app runs its **own** OAuth
callback page, `GET /api/auth/oauth/<provider>/begin` and
`POST /api/auth/oauth/<provider>/complete` answer
`400 {"error": "redirect_uri is not on the allowlist"}` once gating enforces —
the completion endpoint can only produce a full JWT pair, so it refuses rather
than hand one to a gated origin. Move that flow to the hosted auth pages, which
already offer Google/Apple/GitHub and already route back through the gated
handoff.

## Refreshing a Token

**POST** `/api/refresh_token`

```json
{
  "refresh_token": "eyJhbGci..."
}
```

**Response:**

```json
{
  "status": true,
  "data": {
    "access_token": "eyJhbGci...",
    "refresh_token": "eyJhbGci..."
  }
}
```

Refresh before the access token expires. The refresh token itself has a longer TTL (typically 7 days).

Only the issued `refresh_token` is valid at this endpoint. Do not send the
access token or a user API key in the `refresh_token` field: the server checks
the token's purpose and refuses either credential instead of upgrading it into
a new session token pair.

## App Boot / Page Reload Session Check

On every app load:

1. Read `mojo_access_token` and `mojo_refresh_token` from `localStorage`.
2. If no access token exists, treat as logged out.
3. If access token exists, call `GET /api/user/me` with `Authorization: Bearer <access_token>`.
4. If `/api/user/me` succeeds, user session is active.
5. If `/api/user/me` fails with auth error and refresh token exists, call `POST /api/refresh_token`.
6. If refresh succeeds, save new tokens and retry `/api/user/me`.
7. If refresh fails, clear stored tokens and send user to login.

Pseudo-flow:

```javascript
const access = localStorage.getItem("mojo_access_token");
const refresh = localStorage.getItem("mojo_refresh_token");

if (!access) return loggedOut();

let me = await api.get("/api/user/me", access);
if (me.ok) return loggedIn(me.data);

if (!refresh) {
  clearTokens();
  return loggedOut();
}

const refreshed = await api.post("/api/refresh_token", { refresh_token: refresh });
if (!refreshed.ok) {
  clearTokens();
  return loggedOut();
}

localStorage.setItem("mojo_access_token", refreshed.data.access_token);
localStorage.setItem("mojo_refresh_token", refreshed.data.refresh_token);
me = await api.get("/api/user/me", refreshed.data.access_token);
if (!me.ok) {
  clearTokens();
  return loggedOut();
}
return loggedIn(me.data);
```

## Cross-Origin Auth Handoff

Used when the auth page and the consuming app live on **different origins** —
`localStorage` is partitioned by origin, so the destination can't read tokens
minted at the auth origin. The handoff is an authorization-code flow:

1. Auth page mints a one-time code and appends it to the redirect URL.
2. App page reads the code from the URL and exchanges it for tokens.

**Step 1 — Mint a code (auth origin, authenticated)**

**POST** `/api/auth/handoff`

```json
{
  "redirect_uri": "https://app.example.com/dashboard"
}
```

| Field | Required | Notes |
|---|---|---|
| `redirect_uri` | **optional by default, required where the server enforces** | The absolute URL the code will be handed to. **Always send it.** |
| `code_challenge` | **required for an app on the device where the server requires it**, otherwise optional | PKCE challenge: base64url of the SHA-256 of your `code_verifier`, no padding. 43 to 128 characters. |
| `code_challenge_method` | required whenever `code_challenge` is sent | Must be `"S256"`. `plain` and a missing method are refused. |

**Response:**

```json
{
  "status": true,
  "data": {
    "code": "f9a4...e2",
    "expires_in": 60
  }
}
```

Whether the destination is checked is a server-side opt-in — see
[below](#destination-enforcement-is-a-server-side-opt-in). The auth-page JS
calls this automatically when `?redirect=` points to a different origin, so apps
usually don't call it directly. When the mint is refused, the auth page shows an
error and **does not navigate**. Rate-limited to 30 requests/IP.

**Step 2 — Exchange the code (app origin, public)**

**POST** `/api/auth/exchange`

```json
{
  "code": "f9a4...e2"
}
```

| Field | Required | Notes |
|---|---|---|
| `code` | yes | The code from step 1. |
| `code_verifier` | **yes when the code was minted with a `code_challenge`**, otherwise must not be sent | The secret the challenge was made from: 43 to 128 characters of letters, digits and `-._~`. |

Returns the same `data` shape as `/api/login` (access/refresh tokens, user
dict). Codes are single-use and expire after `AUTH_HANDOFF_CODE_TTL` seconds
(default 60). Rate-limited to 20 attempts/min/IP.

### Apps on the device: bind the code to the app (PKCE)

A code handed to a custom-scheme link (`myapp://auth`) or to a loopback listener
(`http://127.0.0.1:<port>/`) can be received by any other app on the same device
that claims the same link. PKCE ([RFC 7636](https://www.rfc-editor.org/rfc/rfc7636),
as [RFC 8252](https://www.rfc-editor.org/rfc/rfc8252) asks of native apps) makes
a caught code useless on its own:

1. **Before opening the sign-in page**, the app makes a random `code_verifier`
   (32 random bytes, base64url, no padding) and keeps it in memory. It never
   goes in a URL.
2. The app computes `code_challenge = base64url(sha256(code_verifier))`, no
   padding, and gives it to the page that will call `/api/auth/handoff`.
3. That page sends `code_challenge` and `code_challenge_method: "S256"` with
   the handoff request.
4. The app receives the code on its link and posts `code` **and**
   `code_verifier` to `/api/auth/exchange`.

The rules the server applies:

- A code minted with a challenge exchanges **only** with the matching
  `code_verifier`. A missing or wrong one answers `401` *"Invalid or expired
  handoff code"*, and the code is spent.
- A `code_verifier` sent for a code that was minted **without** a challenge is
  also `401`. So the page and the app must switch together: both send, or
  neither.
- A malformed challenge, `plain`, or a missing method answers `400` and no code
  is minted. A field sent as `null` counts as sent: leave a field out rather
  than sending `null`.
- Where the server sets `AUTH_HANDOFF_REQUIRE_PKCE = "native"`, a handoff with
  no challenge answers `400` *"code_challenge is required for this
  destination"* for a custom scheme, a loopback address in any spelling
  (`127.0.0.1`, `127.1`, `[::1]`), `localhost`, or no `redirect_uri`. An `https://` web destination is unaffected.

**What this does not protect against.** PKCE stops another app from using a
code it *caught*. It does not stop a hostile app from *starting* the sign-in
itself: that app supplies its own challenge and holds the secret. If your
sign-in page mints a code for whoever opens it while the person is already
signed in, the page must ask the person first ("Sign in to *App* as *name*?").
Prefer verified `https://` app links over custom schemes where the platform
offers them. The social sign-in return (`/api/auth/oauth/...`) is not covered
by this either.

**Bootstrap helper**

```javascript
MojoAuth.init({ baseURL: 'https://auth.example.com' });
MojoAuth.handleAuthCodeFromURL().then(function (data) {
  if (data) {
    // tokens stored, URL scrubbed of ?auth_code=
  }
});
```

`handleAuthCodeFromURL()` reads `?auth_code=` from `location.search`, calls
`/api/auth/exchange`, stores the tokens, and replaces the URL with the param
removed. Resolves to `null` if no `auth_code` is present.

### Destination enforcement is a server-side opt-in

Whether `/api/auth/handoff` checks `redirect_uri` against an allowlist depends
on the deployment, and it is **off unless the operator turned it on**
(`AUTH_HANDOFF_ALLOWED_URLS` or `AUTH_HANDOFF_RESOLVER` in the server settings):

| Server state | `redirect_uri` | Destination not allowed |
|---|---|---|
| Neither setting configured — **the default** | optional | the code is **minted anyway**; the server files an internal incident naming the destination |
| Either setting configured | **required** (`400` when missing) | `400`, **no code minted** |

**Send `redirect_uri` on every call regardless of what the server does today.**
It is forward-compatible — the same client keeps working when the deployment
turns enforcement on — and it is what makes the server's audit trail and its
monitor-mode incidents useful. A client that omits it works now and breaks the
day an operator adds the setting.

The destination is decided at mint time, before a credential exists, and is
never re-checked at exchange time. `/api/auth/exchange` is unaffected by any of
this.

**The two `400` shapes**, both only reachable on a deployment that enforces:

```json
{
  "status": false,
  "code": 400,
  "error": "redirect_uri is required for auth handoff"
}
```

```json
{
  "status": false,
  "code": 400,
  "error": "redirect_uri is not permitted for auth handoff"
}
```

Treat either as "do not navigate to the destination" — there is no code, and
sending the user on without one just lands them logged out. If your origin is a
legitimate destination that gets refused, the operator has to add it to the
server's allowlist; there is nothing a client can do.

See [Auth Pages — Cross-Origin Redirect Handoff](auth_pages.md#cross-origin-redirect-handoff)
for end-to-end flow and security trade-offs.

## Logout

On logout, always remove every token key you store. The example key names in
[Token Storage](#token-storage-ui-guidance) are generic UI guidance — pick your
own:

```javascript
localStorage.removeItem("mojo_access_token");
localStorage.removeItem("mojo_refresh_token");
```

If you use `mojo-auth.js`, call `MojoAuth.logout()`. It clears the **four** keys
that library actually uses — `access_token`, `refresh_token`, `token_type` and
`token_expires_at`. The last two carry the kind and deadline of a
[group-scoped token](#group-scoped-tokens-grouptoken); a stale marker or
deadline left behind outlives the session it described.

### Sign out this session on the server

Clearing storage forgets the tokens on this device; a copy of them elsewhere
keeps working until it expires. To end the session on the server — and only
this session; the account's other devices stay signed in — call:

```
POST /api/auth/session/revoke
Authorization: Bearer <access_token>
```

If the access token has expired, send **no** `Authorization` header (an expired
bearer is refused before the endpoint runs) and name the session by its
refresh token instead:

```
POST /api/auth/session/revoke
Content-Type: application/json

{"refresh_token": "<refresh_token>"}
```

```json
{"status": true, "data": {"revoked": true}}
```

- Both tokens of the session stop working: the access token, the refresh token
  (as a bearer and on `/api/auth/token/refresh`), and every pair refreshed from
  them. Its open websockets are closed with reason `session_revoked`.
- `revoked: false` means the tokens were issued before session ids existed (or
  another call revoked them first). Such a session can be revoked after its
  next refresh or a fresh sign-in.
- A second call with the revoked token gets **401**. Treat it as "already
  signed out".
- Other sessions, per-user API keys and connected OAuth apps are untouched.
  `POST /api/auth/sessions/revoke` signs out every session (the caller gets a
  fresh token) and every connected OAuth app; it does not revoke per-user API
  keys, which are revoked one by one.
- A per-user API key, a group API key or an OAuth-server token is refused
  (403/401). A group-scoped token (`gt1.`) minted from the session is not ended
  with it; it expires within the hour.
- It writes one `sessions:logout` row in the security history, so do not also
  post the audit call below.

Call it, then clear storage regardless of the answer — the local sign-out must
never depend on the call succeeding.

### Optional: make the sign-out show up in security history

Clearing local storage leaves no server-side record, so an ordinary sign-out
never appears on the user's Security page. A client may report it:

```
POST /api/account/security-events/logout
Authorization: Bearer <access_token>
```

**This is a record, not a revocation.** It writes one `sessions:logout` row and
nothing else — no token is invalidated, `auth_key` is not rotated, and no other
device is affected. Use [`POST /api/auth/session/revoke`](#sign-out-this-session-on-the-server)
to end this session on the server, or `POST /api/auth/sessions/revoke` to end
every session.

Fire it *before* clearing storage (it needs the token), ignore the result, and
clear regardless — the local sign-out must never depend on the call succeeding.
See [User Self-Management § Record a browser sign-out](user_self_management.md#record-a-browser-sign-out).

## Security Notes

- Do not store `mfa_token` long-term; it is short-lived and only for MFA completion.
- Any XSS issue can expose tokens in `localStorage`, so enforce strong frontend security:
  - strict CSP
  - output escaping/sanitization
  - dependency hygiene
- **Sign out one session:** `POST /api/auth/session/revoke` ends only the calling session's tokens and sockets; the account's other sessions keep working. See [Sign out this session on the server](#sign-out-this-session-on-the-server).
- **Revoke all sessions:** `POST /api/auth/sessions/revoke` rotates `auth_key`, immediately invalidating every outstanding JWT. No `current_password` required — ownership is the authenticated session; when `FRESH_AUTH_WINDOW` is enabled a recent login is required instead (see [Step-Up Auth](step_up_auth.md)). Returns a fresh JWT for the calling session so the user stays logged in. See [User Self-Management § Sessions & Devices](user_self_management.md#8-sessions--devices).
- **Email change also rotates `auth_key`** — after a successful email change confirm, all other sessions are invalidated as a side effect.
- **A new password signs the account out everywhere else.** A password reset (by code or by link) and a password change both end every other session: old access and refresh tokens are refused, connected apps authorised through the OAuth server must be authorised again, and any unopened emailed link for the account (reset, magic login, email verify, invite) stops working. The device that did it stays signed in with the tokens in the response. See [A new password ends other sessions](#a-new-password-ends-other-sessions).
- **Security events feed:** `GET /api/account/security-events` returns auth-relevant audit events (logins, failed passwords, MFA events, email/phone changes, session revokes, etc.) scoped to the authenticated user. No special permission required. See [User Self-Management § Security Events](user_self_management.md#15-security-events).
- **`login`** — written for every real authentication, for the account whose credentials were verified. A blocked, unfinished or refused attempt writes nothing, and neither does a silent refresh or a re-issue from session revoke / email change.
- **`sessions:logout`** — written when a client posts `/api/account/security-events/logout` (a note in the history, not a revocation) or signs its session out with `/api/auth/session/revoke` (which also revokes it).

## Get Current User

**GET** `/api/user/me`

Returns the profile of the authenticated user.

```json
{
  "status": true,
  "data": {
    "id": 42,
    "username": "alice@example.com",
    "email": "alice@example.com",
    "display_name": "Alice",
    "permissions": {"manage_reports": true},
    "is_active": true,
    "requires_mfa": false,
    "has_passkey": false
  }
}
```

## Password Reset — Code Method

**Step 1: Request reset code**

**POST** `/api/auth/forgot`

```json
{
  "email": "alice@example.com",
  "method": "code"
}
```

The identifier can be supplied as `email`, `phone`, or `username`. A 6-digit code is dispatched via email by default. Pass `"channel": "sms"` to route the code via SMS instead; the server also routes via SMS automatically when the matched account has no email on file. Response always returns success (to prevent account enumeration).

A repeat request while the code is still live (10 minutes) re-sends the same code. At most 5 codes are sent per account per 15 minutes, and none while the account's reset-code entry is locked; the response is the same success either way.

**Step 2: Submit code and new password**

**POST** `/api/auth/password/reset/code`

```json
{
  "email": "alice@example.com",
  "code": "483921",
  "new_password": "newpassword123"
}
```

Returns a JWT on success (automatically logs the user in). Every other session of the account is ended; see [A new password ends other sessions](#a-new-password-ends-other-sessions).

A wrong code, and an identifier that matches no account, both return **400** `"Invalid code"`. Tries are limited to 5 per 15 minutes per account and per identifier as typed; the sixth returns **429** with `retry_after` — see [Too many attempts](#too-many-attempts-on-a-code-or-a-current-password). A correct code with a new password the server rejects as too weak does not use up a try: fix the password and resubmit the same code.

## Password Reset — Link Method

**Step 1: Request reset link**

**POST** `/api/auth/forgot`

```json
{
  "email": "alice@example.com",
  "method": "link"
}
```

A reset link with a signed token is emailed.

The link lands on a frontend the deployment's operator configured, or on the
frontend of the tenant that owns the account. An optional `webapp_base_url`
(an origin such as `https://app.example.com`), a `group` / `group_uuid`
parameter and the browser's `Origin` header can **select** one of those
frontends; they cannot add a new one (1.31.4). A value that is not configured
is ignored — the response is the same and the link goes to the default
frontend. The same rule applies to magic login links and invites; see
[Magic Login Links](magic_login.md). A tenant's own frontend address is set by
the platform operator (a holder of the global `manage_groups` or `groups`
permission), not by the tenant's own managers — see
[Update Group](group.md#update-group).

**Step 2: Submit token and new password**

**POST** `/api/auth/password/reset/token`

```json
{
  "token": "<token-from-email>",
  "new_password": "newpassword123"
}
```

Returns a JWT on success. Every other session of the account is ended.

A reset link works once. Opened a second time it returns **400** `"Invalid token signature"` (it used to answer `"Token already used"`): the first use replaced the account's signing key.

## A new password ends other sessions

Whenever an account's password is set, every session that existed before is ended.

| What sets the password | Other devices | The device that did it |
|---|---|---|
| `POST /api/auth/password/reset/code` | signed out | signed in: the response is a token pair, as before |
| `POST /api/auth/password/reset/token` (reset link or invite link) | signed out | signed in: the response is a token pair, as before |
| `POST /api/user/me` with `new_password` (own password) | signed out | signed in **only if you store the new tokens**: the response carries `tokens` beside `data` |
| `POST /api/user/<id>` with `new_password` (an admin, for someone else) | that person is signed out everywhere | the admin's session is untouched; no tokens are returned |

**What "signed out" covers**

- Access and refresh tokens issued before: refused with 401. A refresh attempt fails, so the app must send the user to sign in.
- Group tokens the account holds: refused.
- Apps authorised through the OAuth server (for example an MCP connector): their access is revoked and they must be authorised again.
- Emailed links not yet opened (reset, magic login, email verify, invite): they stop working. Request a new one.
- Open websockets: closed. A client that reconnects with a new token is back on.

Per-user API keys and passkeys are not affected.

**Changing your own password: store the new tokens.** The response to `POST /api/user/me` is the account, as always, with one more top-level field:

```json
{
  "status": true,
  "data": {"id": 42, "username": "alice"},
  "tokens": {"access_token": "eyJ...", "refresh_token": "eyJ..."}
}
```

Replace your stored access and refresh tokens with these before the next request. The tokens you sent the request with are dead as soon as it returns, and your websocket is closed; reconnect it with the new access token. A client that ignores `tokens` sends its user to the sign-in page once. `tokens` appears only on a save that changed the caller's own password.

The new pair keeps the sign-in time of the session that asked (`auth_time`). A password change does not count as a new sign-in for [step-up auth](step_up_auth.md).

## Admin Password Reset (for another user)

Admins with `manage_users` can set any user's password directly:

**POST** `/api/user/<target_id>`

```json
{
  "new_password": "NewPass##123"
}
```

No `current_password` needed. No forgot-password email is sent — the password is changed immediately. Password strength validation still applies.

The target is signed out everywhere (see above). The response carries no `tokens`, unless the admin set their own password.

See also [User API — Admin Password Reset](user.md#admin-password-reset-for-another-user).

---

## Login with MFA Enabled

If the account has TOTP or SMS MFA enabled, the login response is different — a short-lived `mfa_token` is returned instead of a JWT:

```json
{
  "status": true,
  "data": {
    "mfa_required": true,
    "mfa_token": "a3f1c9d2...",
    "mfa_methods": ["totp", "sms"],
    "expires_in": 300
  }
}
```

`mfa_methods` lists the available second factors for this account. Complete the login using the relevant endpoint:

- TOTP (authenticator app) → see [TOTP / Authenticator App](mfa_totp.md)
- SMS OTP → see [SMS OTP](mfa_sms.md)

## Registration

**POST** `/api/auth/register`

Creates a new user account. No authentication required. Rate-limited to 5 requests per IP per 5 minutes.

Both `ALLOW_USER_REGISTRATION` (default `False`) and the resolved
`registration.enabled` must allow sign-up. With the `password` registration
method disabled, new email/password sign-up returns 403. A phone identity
with `verify: "sms"` can still register with `registration.methods: []`.

### Request

```json
{
  "email": "alice@example.com",
  "password": "mysecretpassword",
  "first_name": "Alice",
  "last_name": "Smith",
  "group_uuid": "abc123",
  "bouncer_token": "<token-from-assess>",
  "duid": "browser-generated-device-uuid"
}
```

| Field | Required | Description |
|-------|----------|-------------|
| `email` | conditional | Required when `email` is in the server's `AUTH_REGISTER_FIELDS` schema (default config). Unique across all accounts. |
| `phone` | conditional | Required when `phone` is in the server's `AUTH_REGISTER_FIELDS` schema. Normalized to E.164 server-side. Unique across all accounts. |
| `password` | conditional | Required when the password method and field are enabled. Omit for passwordless sign-up. The server ignores any submitted password in that flow. |
| `first_name` | conditional | Required when configured as such in `AUTH_REGISTER_FIELDS` |
| `last_name` | conditional | Required when configured as such in `AUTH_REGISTER_FIELDS` |
| `dob` | conditional | ISO `yyyy-mm-dd`. Required when configured. Age-gated against `AUTH_MIN_AGE_YEARS` if that setting is set. |
| `verified_phone_token` | conditional | Required when the schema marks `phone` with `verify: "sms"`. Obtain via the two-step phone verify endpoints below. |
| `group_uuid` | conditional | UUID of a group to associate the new user with. Required when the server has `REQUIRE_GROUP_ON_REGISTRATION = True` |
| `bouncer_token` | conditional | Required when bouncer is active. Must be a token issued with `page_type: "registration"` — a login-scoped token will be rejected |
| `duid` | conditional | Device UUID, required when bouncer is active |

Additional keys may be included in the payload. The server silently drops any key not allowlisted (the global `REGISTRATION_EXTRA_FIELDS` setting, plus any names the group declares in `registration.extra_fields`), so it's safe to forward extra fields without causing errors. `MojoAuth.register()` forwards the full payload as-is.

**Extra registration fields (promo / referral / tracking).** A group can
configure extra fields via `registration.extra_fields` (see the Auth Config
[reference](auth_config.md)). On the bouncer-hosted register page these are captured
automatically: a matching non-empty URL query param (for example,
`/register?promo=WELCOME100`) is captured silently; otherwise a normal field is
shown with an explicit label and optional accessible help text. A field with
`capture_only: true` never renders an editable input and is included only when
the URL supplies its value. Missing `required` and `capture_only` values default
to `false`; missing help text defaults to empty. If raw legacy config combines
`capture_only: true` with `required: true`, treat the field as optional. SPAs
implementing their own form should mirror that presentation and include the
declared key in the register payload.
Captured values are stored on the new user under `metadata.registration` (a
`name → value` map) and passed to the server's registration handler.

The Bouncer and login/register switcher preserve a declared extra from
`/auth` or `/register` until the hosted registration form loads. The field name
must be in the resolved `registration.extra_fields` schema; a legacy global
capture allowlist by itself does not enable browser forwarding. Each value must
be one non-empty scalar string of at most 512 characters with no ASCII control.
Repeated/list-shaped, empty, control-bearing, and oversize values are dropped,
not truncated. Undeclared keys such as `utm_*` and reserved canonical,
identity, device, navigation, callback, credential, OAuth, and passkey names
are not forwarded. Extras do not
propagate into passkey, contact, or OAuth-consent destinations. URL encoding
keeps even URL- or scheme-looking values inert beneath the fixed auth/register
path.

`capture_only` is not a security or integrity check. The endpoint accepts any
allowlisted extra-field value a client submits, whether or not that client
rendered an input. Validate referral/promo values in the server-side
registration handler before granting credit or rewards.

### Phone-Based Registration (verify-then-register)

When the server's `AUTH_REGISTER_FIELDS` schema marks `phone` with `verify: "sms"`, the client must complete a two-step phone verification before calling `/api/auth/register`. The bouncer-hosted register page does this automatically; SPAs implementing their own form follow the same pattern.

**Step 1 — Start verification**

**POST** `/api/auth/phone/register/start`

```json
{ "phone": "+14155550123" }
```

Response:

```json
{ "status": true, "data": { "session_token": "<32-hex>", "expires_in": 600 } }
```

The server sends a 6-digit code via SMS (longer, up to 10 digits, where the deployment sets `SMS_OTP_LENGTH`; accept 6 to 10 digits in your code field). Rate-limited per IP (5 requests / 300s). A phone number is also texted at most 5 codes per 15 minutes, and none while its code entry is locked (below); the response is then the same `session_token` body, but no message went out.

If the transport did not accept the message the call returns **503** with `{"status": false, "code": 503, "error": "Unable to send the text message right now. Please try again in a few minutes."}` (retryable); if the provider rejected the number itself it returns **400** with `{"status": false, "code": 400, "error": "This phone number cannot receive text messages."}` (retrying the same number will not help). Neither returns a `session_token` — restart at step 1. Provider error text and codes never reach the client.

**Step 2 — Verify**

**POST** `/api/auth/phone/register/verify`

```json
{ "session_token": "<32-hex>", "code": "123456" }
```

Response:

```json
{ "status": true, "data": { "verified_phone_token": "<32-hex>", "expires_in": 600 } }
```

A wrong code returns **400** but does **not** invalidate the session — resubmit the correct code on the **same** `session_token` until it succeeds or the session expires (`expires_in`). Only a successful verification consumes the session. Repeated attempts are bounded by the per-IP rate limit and by a limit of 5 tries per 15 minutes per phone number, counted across sessions for the same number; the sixth returns **429** with `retry_after` — see [Too many attempts](#too-many-attempts-on-a-code-or-a-current-password).

The returned `verified_phone_token` is single-use on a successful registration. Include it (and the same `phone`) in the subsequent `/api/auth/register` POST. The server consumes the token, marks `is_phone_verified=True`, and creates the User row in a single transaction.

**Retry behavior on failure:** if `/api/auth/register` fails (e.g. a server-side registration handler raises an error), the token is automatically restored and remains valid. You can retry the same `/api/auth/register` call with the same `verified_phone_token` — there is no need to re-verify the phone. The token is consumed for good only when registration succeeds.

**Dev bypass** — when the server has `AUTH_PHONE_VERIFY_DEV_BYPASS_CODE` set (development environments only), that fixed code is accepted in place of the real SMS code. This setting must never be set in production. It is file-only: it can only be armed from the server's static config, never through the settings API.

For a passwordless phone form with required first and last names:

```javascript
const { session_token } = await MojoAuth.startPhoneRegister(phone);
// user enters the 6-digit code from SMS
const { verified_phone_token } = await MojoAuth.verifyPhoneRegister(session_token, code);
await MojoAuth.register({
  first_name, last_name, phone, verified_phone_token,
});
```

### Response — Auto-Login (default)

When `REQUIRE_VERIFIED_EMAIL` is `False` (default), the user is logged in immediately. A verification email is sent as a nudge when the user has an email address on file (phone-only registrations skip this).

```json
{
  "status": true,
  "data": {
    "access_token": "eyJhbGci...",
    "refresh_token": "eyJhbGci...",
    "user": {
      "id": 43,
      "username": "alice@example.com",
      "display_name": "Alice"
    }
  }
}
```

### Response — Verification Required

When `REQUIRE_VERIFIED_EMAIL` is `True`, no JWT is issued. The user must verify their email before they can log in.

```json
{
  "status": true,
  "requires_verification": true,
  "message": "Account created. Please check your email to verify your account before logging in."
}
```

Show a "check your email" screen — **not** a logged-in state. After the user clicks the verification link, they must go through the normal [login flow](#login).

If your frontend handles the verification token (SPA flow), `POST /api/auth/email/verify` both verifies the email and returns a JWT in one step. See [Email Verification § Link Flow — Option B](email_verification.md#confirm--link-flow).

### Error Responses

| Status | `error` | Cause |
|--------|---------|-------|
| 403 | `Permission denied` | `ALLOW_USER_REGISTRATION` is `False` |
| 400 | `An account with this email already exists` | Duplicate email |
| 400 | (password error) | Password fails strength validation |
| 403 | `bouncer_token_*` | Invalid, expired, or wrong-scope bouncer token (see [Bouncer § Token Error Codes](bouncer.md#bouncer-token-error-codes)) |
| 429 | `Too many requests` | Rate limit exceeded |

### Bouncer Integration

When the bouncer is active, the registration page at `/register` is gated by the same challenge flow as login. The bouncer token must use `page_type: "registration"`:

1. User visits `/register` → bouncer challenge (or skip if pass cookie exists)
2. `POST /api/account/bouncer/assess` with `page_type: "registration"` → token
3. `POST /api/auth/register` with `bouncer_token` and `duid`

See [Bouncer](bouncer.md) for the full challenge flow and [Auth Pages](auth_pages.md) for the built-in registration page.

---

## Error Responses

**Invalid credentials:**

```json
{
  "status": false,
  "code": 401,
  "error": "Permission denied"
}
```

**Unauthenticated request to protected endpoint:**

```json
{
  "status": false,
  "code": 403,
  "is_authenticated": false
}
```

## Email Verification Gate

When the server has `REQUIRE_VERIFIED_EMAIL` or `REQUIRE_VERIFIED_PHONE` enabled, a login attempt by an unverified user returns a structured 403 with a machine-readable `error` field instead of a generic failure.

**Important:** `REQUIRE_VERIFIED_EMAIL` only gates logins where the identifier submitted is an **email address** (i.e. the user typed their email into the username field, or used the `email` parameter). Logging in with a plain username is never blocked by this gate, regardless of the user's email verification status.

```json
{
  "status": false,
  "code": 403,
  "error": "email_not_verified",
  "message": "Please verify your email before logging in."
}
```

Detect this error and show a **Resend verification email** prompt rather than a generic error message. The user does not need to re-enter their password — they only need to click the link.

See [Email & Phone Verification](email_verification.md) for the full send/verify flow, invite link handling, phone verification, and settings reference.

## Geofence Block

When the deployment has geofencing rules configured, login-type endpoints can
return a geofence 403 **after the credentials have been verified** — the
credential check always runs first, so invalid credentials return the normal
401 regardless of location:

```json
{
  "error": "geofence_blocked",
  "code": 403,
  "reason": "country_not_allowed",
  "detail": "Service is not available in your country."
}
```

The body carries only `reason` + `detail` (no country/region/connection
signals — intentional). Users holding the `bypass_geofence` permission are
exempt and log in normally from anywhere.

Notes for clients:

- MFA users are blocked before the challenge — a geofenced login never
  returns an `mfa_token`.
- Token-proven actions still complete: a password reset / email verify /
  invite accept from a blocked region **applies the action** but returns this
  403 instead of a session — show "done, but you can't sign in from this
  location", not "failed".
- `POST /api/auth/sessions/revoke` and the email-change confirm are never
  geofenced (an already-authenticated user can always take those security
  actions).
- Identity-less steps (register, forgot-password, magic-link/OTP send, OAuth
  begin) are still checked up front and can return the same 403 before any
  processing.

Use `GET /api/geo/check` as a pre-flight to render a "not available in your
region" page before showing the login form — see [GeoIP & Geofencing](geoip.md).
