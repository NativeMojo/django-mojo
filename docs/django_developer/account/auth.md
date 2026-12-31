# Authentication Flow — Django Developer Reference

## Overview

Authentication is JWT-based. `AuthMiddleware` validates Bearer tokens on every request and populates `request.user`. All REST endpoints in `mojo/apps/account/rest/user.py` handle the full auth lifecycle.

## Login

**Endpoint:** `POST /api/login` (also: `/api/auth/login`)

Required params: `username`, `password`

```python
# Pseudocode of what the framework does
user = User.objects.filter(Q(username=username) | Q(email=username)).last()
if not user.check_password(password):
    raise PermissionDeniedException()
token_package = JWToken(user.get_auth_key()).create(uid=user.id, ip=request.ip)
```

Returns `access_token`, `refresh_token`, and a `user` dict. Token lifetimes are carried in each JWT's `exp` claim — they are not returned as a separate field.

## `jwt_login` Helper

All login endpoints (password, OAuth, magic link, MFA complete, invite accept) issue tokens via the shared `jwt_login` helper:

```python
from mojo.apps.account.rest.user import jwt_login

return jwt_login(request, user)
```

### Extra response data

Pass an `extra` dict to merge additional fields into the response `data` without polluting the JWT payload:

```python
return jwt_login(request, user, extra={"is_new_user": True})
```

The JWT payload stays clean — `extra` fields are only in the HTTP response body. This is how the OAuth flow signals a newly-created account to the frontend.

### Webapp URL tracking

On every `jwt_login` call the framework captures the frontend origin from `request.DATA["webapp_base_url"]` or `HTTP_ORIGIN` and stores it on the user:

- `user.metadata["protected"]["orig_webapp_url"]` — set once at first login, never overwritten
- `user.metadata["protected"]["last_webapp_url"]` — updated on every subsequent login

Only a well-formed `http(s)` URL is stored — never `null`, a non-string or a
value with credentials, a query or a fragment.
Both values are **caller-supplied**, so
they are a record of where the user logged in from, not a trusted frontend.

`orig_webapp_url` is a fallback in the `build_token_url` lookup chain (see
[Token URLs](#token-urls)), and it is checked there like any other
request-derived value: it is used only when it is a frontend the operator
configured or the account's own tenant set. A value stored before 1.31.4 gets
the same check at read time, so a poisoned one is ignored.

### Geofence enforcement

`jwt_login` is also the post-credential geofence enforcement point (DM-043):
its first statement checks the geofence engine with the now-verified `user`
and, on block, returns the standard geofence 403 before `last_login`, the
`UserLoginEvent`, or `USER_LOGIN_HANDLER` fire — a blocked login has zero
success side effects. This only applies to `source`s not listed in
`GEOFENCE_EXEMPT_JWT_SOURCES` (`sessions_revoke`, `email_change` — authed
re-issues, not logins). See [Geofencing — Post-credential
enforcement](geofence.md#post-credential-enforcement-after_authtrue) for the
full contract, including the MFA-branch check in `on_user_login` and the
token-proven-action behavior (password reset / email verify / invite accept
apply their mutation before the session is withheld).

### Disabled accounts

No sign-in route issues a session, or an `mfa_token`, to an account whose
`is_active` is false. Which answer the client gets depends on what the person
proved:

- **A secret they typed** — password, TOTP code, SMS code, reset code — gets
  that step's wrong-secret or unknown-account answer, so the endpoint confirms
  neither the secret nor the account's state. Password login answers
  `401 "Invalid username or password"`, byte-identical to a wrong password,
  and only after the hash, so the timing matches too; it records a
  `login:inactive` incident for operators. Reset by code answers
  `"Invalid code"` and sets no password.
- **A link the server sent** — magic link, email-change link, and the
  existing invite, reset link, email verify and handoff — answers
  `403 "Account is disabled"`. The holder already proved the mailbox, so the
  reason is given.

`jwt_login` itself refuses a disabled account first
(`401 "Invalid credentials"`), so a new caller that forgets the check still
mints nothing; every route above refuses earlier with its own answer.

---

## MFA Challenge (Login with MFA enabled)

MFA is opt-in per user via the `requires_mfa` boolean field (default `False`). Your app sets this when creating or updating users — the framework never forces it automatically. When `requires_mfa=True`, the login endpoint does **not** return a JWT. Instead it returns an MFA challenge:

```json
{
  "status": true,
  "data": {
    "mfa_required": true,
    "mfa_token": "<short-lived token>",
    "mfa_methods": ["sms"],
    "expires_in": 300
  }
}
```

The client must detect `mfa_required: true` and route the user to the appropriate second factor.

**MFA methods:**
- `"sms"` — user has a verified `phone_number`; use the SMS OTP flow
- `"totp"` — user has an active TOTP device; use the TOTP flow (enrolling TOTP auto-sets `requires_mfa=True`)
- `"passkey"` — user has a registered passkey; can be used as second factor

**Completing MFA:**
- SMS: `POST /api/auth/sms/verify` with `mfa_token` + `code`
- TOTP: `POST /api/auth/totp/verify` with `mfa_token` + `code`

Both return the standard JWT response (`access_token`, `refresh_token`, `user`) on success.

The `mfa_token` is single-use and expires in `expires_in` seconds (default 300).

## Token Refresh

**Endpoint:** `POST /api/refresh_token` (also: `/api/token/refresh`)

Required param: `refresh_token`

Validates the refresh token and issues a new token pair. The endpoint enforces
token purpose before minting: only a JWT whose `token_type` is `refresh` is
accepted. An access token or a user API-key token cannot be exchanged for a
new access/refresh pair, even when it is otherwise valid and signed by the
same server.

The new pair carries the session's `sid` (a legacy refresh token without one
gets a new one), and a refresh token of a [signed-out session](#signing-out-one-session)
is refused with 401.

For authenticated requests, user API-key provenance is server-derived. The
request is marked as using a user API key only after the corresponding
database row, expiry, signature, and IP restriction have all passed. Code
which applies credential-specific policy must use that validated request
marker rather than trusting an unverified JWT claim.

## Password Reset

Two flows supported:

### Code-based (OTP)
1. `POST /api/auth/forgot` with `email` + `method=code`
2. 6-digit code emailed, stored encrypted in user secrets
3. `POST /api/auth/password/reset/code` with `email`, `code`, `new_password`
4. Returns new JWT on success, and ends every other session (see below)

### Link-based
1. `POST /api/auth/forgot` with `email` + `method=link`
2. Signed token emailed
3. `POST /api/auth/password/reset/token` with `token`, `new_password`
4. Returns new JWT on success, and ends every other session (see below)

## Sessions End When the Password Changes

A new password signs the account out everywhere else. Without that, a stolen refresh token keeps renewing after the owner has "fixed" the account.

One method does it for every flow, `User.end_sessions(reason, request=None, actor=None)`:

| What it does | Why |
|---|---|
| Replaces `auth_key` | Every session JWT, every group token, every OAuth-server access token and every unopened emailed link (reset, magic login, email verify, invite) is signed with it and stops verifying. |
| Revokes the account's OAuth-server grants (`revoked_reason` = the `reason` passed) | Their refresh tokens are opaque and not signed with the key, so they would keep minting. |
| Clears the cached invite token | It was signed with the old key. The next invite mints one that works. |
| Drops the account's live websockets | Websocket auth happens once, at connect. Best effort, after commit; a failed drop undoes nothing. |

The stored state is read and written under a lock on the account's row, and the caller's own copy is refreshed, so a later `save()` on it can't write the old key or the old secrets back.

**Which flows call it**

| Flow | The device that asked |
|---|---|
| `POST /api/auth/password/reset/code` and `POST /api/auth/password/reset/token` | Stays signed in: the reset answers with a new token pair, as before. |
| Password change on the account save (`new_password`), by the account's owner | Stays signed in: the save answers with a `tokens` object beside the account data. See [User — Password Change](user.md#password-change). |
| Password change on the account save, by an admin for someone else | The admin's own session is untouched. No tokens for the other person are returned. |
| An admin's temporary password, and the forced change that completes it | These already replaced the key. They now revoke the grants and clear the invite cache too. |
| `revoke_sessions` action and `POST /api/auth/sessions/revoke` | As before, and they now revoke the OAuth-server grants. `auth/sessions/revoke` now drops live websockets as well. |

For a reset and for a password change, the new password, the new key, the grant revocation and the cleared invite are one transaction. There is no moment with the new password and the old sessions, and if any of it fails none of it is stored: the request answers with an error and the old password still stands. Only the websocket drop is outside it, after the commit.

**What survives:** per-user API keys and passkeys. They are separate credentials with their own revocation.

**What it costs the user:** other devices sign in again. Any unopened emailed link for that account stops working. The websocket of the device that changed the password drops and reconnects. A password-reset link opened a second time now answers `Invalid token signature` where it used to answer `Token already used`, because the first use replaced the key.

**From your own code:** when a custom flow sets a password or must sign an account out, call the helper after your save, in the same transaction. Do not set `user.auth_key` by hand, which leaves the grants and the invite cache behind.

```python
with transaction.atomic():
    user.set_permanent_password(new_password)
    user.save()
    user.end_sessions("password_reset", request=request)
return jwt_login(request, user, source="password_reset")   # signed with the new key
```

Not routed through the helper: the email-change confirm, and disabling or closing an account. Each replaces the key itself. A disabled account's grants are refused because the account is inactive.

## Signing Out One Session

`end_sessions` ends every session at once. To end only one, each session carries its own id (maestro #13119):

- **`sid` claim.** `jwt_login` stamps a random 128-bit hex `sid` (`utils.jwtoken.new_session_id()`) on both tokens of every sign-in. The refresh exchange and a password change's re-issue (`User._own_session_tokens`) carry it forward; `generate_jwt` stamps one if `extra` gives none. A token minted before the upgrade has none and gets one on its next refresh. Per-user API keys and OAuth-server (`mcp`) tokens carry none: they are revoked by their own rows.
- **`RevokedSession`** (`account.models.RevokedSession`, migration `0061`): `user`, `sid` (unique), `expires`. `RevokedSession.revoke(user, sid, expires)` lists a session and purges expired rows; `is_revoked(sid)` reads on the primary. No REST route; `sid` is never shown.
- **The check.** `User.validate_jwt` refuses a token whose `sid` is listed with `"Invalid token"`, after the signature, expiry and `allowed_ips` checks. It is the one function behind the bearer middleware, the refresh exchange and realtime auth, so all three honour it. Never `"Token expired"`: a client would refresh on that.
- **The endpoint.** `POST /api/auth/session/revoke` (`rest/user.on_session_revoke`) lists the caller's own session, named by its bearer access token or a `refresh_token` in the body; closes that session's websockets with `manager.disconnect_session()` after commit; writes the `sessions:logout` history row. Refuses per-user API keys, group ApiKeys, OAuth-server tokens and anonymous callers. See [Sign out this session on the server](../../web_developer/account/authentication.md#sign-out-this-session-on-the-server).
- **Retention.** A row is kept until the later of now + the longest of the organisation's and the settings' access/refresh lifetimes (the refresh exchange mints with the settings, #13120) and the presented token's `exp`, plus 300 s for a refresh in flight. If an organisation shortens its refresh lifetime inside that window, a sibling token can outlive its row by the reduction (known limit).
- **Not covered.** A group token (`gt1.`) minted from the session is not a session and is not ended with it; it expires within the hour. A socket authenticating in the same instant as the revoke may stay open until it drops; its token is still refused everywhere.

## Magic Login

Passwordless login via a signed single-use `ml:` token, delivered by email or SMS.

```python
from mojo.apps.account.utils.tokens import generate_magic_login_token

# Email (default)
token = generate_magic_login_token(user)
user.send_template_email("magic_login_link", {"token": token})

# SMS
token = generate_magic_login_token(user, channel="sms")
phonehub.send_sms(user.phone_number, f"Your login token: {token}")
```

`verify_magic_login_token(token)` returns `(user, channel)` — the channel is whichever was passed to `generate_magic_login_token`. On success the framework automatically marks `is_email_verified` or `is_phone_verified` depending on the channel.

Tokens are single-use and expire after `MAGIC_LOGIN_TOKEN_TTL` seconds (default 3600). The channel is stored encrypted in `mojo_secrets` and cleared on consume.

`POST /api/auth/magic/send`'s SMS branch normalizes the stored number and absorbs every send failure — an un-normalizable number is treated as no number (filing a `magic_login:phone_unusable` incident) and a failed or raising transport files `magic_login:sms_send_failed` — so the single generic response is enumeration-invariant by construction rather than by convention.

See the [Magic Login REST API](../../web_developer/account/magic_login.md) for the full client-facing flow.

## Cross-Origin Auth Handoff

When the auth page (`/auth`) and the consuming app live on different origins,
`localStorage` is partitioned, so the destination cannot read tokens minted at
the auth origin. The handoff service mints a short-lived, single-use code that
the auth page appends to the redirect URL; the app exchanges it for a JWT.

```python
from mojo.apps.account.services import auth_handoff, redirect_allowlist

# Issued from the authenticated POST /api/auth/handoff handler. Destination
# ENFORCEMENT IS OPT-IN and off until a deployment configures it — see below.
destination = request.DATA.get("redirect_uri")
if redirect_allowlist.is_enforced():
    if not destination:
        raise merrors.ValueException("redirect_uri is required for auth handoff")
    if not redirect_allowlist.is_allowed_destination(destination, request):
        redirect_allowlist.report_unlisted_destination(
            destination, request=request, enforced=True)
        raise merrors.ValueException("redirect_uri is not permitted for auth handoff")
elif destination and not redirect_allowlist.is_allowed_destination(destination, request):
    # Monitor mode: mint anyway — that is the pre-existing behavior — but file
    # an incident naming the destination.
    redirect_allowlist.report_unlisted_destination(
        destination, request=request, enforced=False)
code = auth_handoff.create_handoff_code(request.user, destination=destination, ip=request.ip)

# Consumed by the public POST /api/auth/exchange handler
data = auth_handoff.consume_handoff_code(code)
# -> {"uid": <id>, "ip": "...", "dest": "https://app.example.com/"} or None
#    plus "cc": "<S256 challenge>" when the code was minted with one
```

### PKCE: binding a code to the party that asked for it

`create_handoff_code(..., code_challenge=...)` stores an already-validated S256
challenge in the record as `cc`. The handlers use four service functions:

| Function | Answers |
|---|---|
| `get_pkce_mode()` | `"off"` or `"native"`, from `AUTH_HANDOFF_REQUIRE_PKCE`. File-only; an unknown value is logged and read as `"native"`. |
| `is_app_destination(dest)` | False only for http/https on a host that is not loopback. A custom scheme, `127.0.0.1` in any spelling a browser accepts (`127.1`, `2130706433`, `0x7f000001`, `0177.0.0.1`), `[::1]`, `0.0.0.0`, `localhost`, an absent destination and one that does not parse are all True. So is a web host this function cannot read the way a browser does: one with a percent-escape, a non-ASCII character or a backslash. A name that only *resolves* to loopback is not detected; refuse it with the allowlist. |
| `pkce_required(dest)` | `get_pkce_mode() == "native" and is_app_destination(dest)`. |
| `check_exchange(data, code_verifier=NOT_SENT)` | True when the verifier is what the consumed record calls for. Pass `NOT_SENT` when the request has no such field; a field sent as `null` was sent. Never raises. |
| `request_facts(request)` | The request facts a handoff incident keeps: address, path, method, user agent, signed-in user. Never the query string or body. |

`check_exchange` has three cases. No `cc` and no verifier field: True, a client
from before PKCE. No `cc` and a verifier field of any value, `null` included:
**False**, because accepting it would let
an attacker mint a code for their own account and feed it to the real app. A
`cc`: the verifier must be its S256 pre-image. The validation and comparison
are the OAuth server's own (`oauth_server.codes.validate_pkce_challenge`,
`verify_pkce`); there is one implementation.

`on_auth_exchange` runs the check right after the code is consumed and before
the user is looked up, so a caller without the secret cannot tell a disabled
account (403) from a bad code (401). A failed check spends the code. A code
minted with a challenge needs the verifier in **every** mode; the setting only
decides whether a code may be minted without one.

Presence is tested, not value: `code_challenge`, `code_challenge_method` and
`code_verifier` sent as JSON `null` are fields that were sent. A null challenge
or method is a `400`; a null verifier fails the check.

The three PKCE incidents are filed **without** the request object. The incident
reporter stores the query string of a request it is handed, and both endpoints
accept their fields there, so the code, the challenge and the verifier would be
kept. `request_facts` passes the address, path, method, user agent and user
instead.

**What PKCE does not cover.** A sign-in the hostile app starts itself: it
supplies its own challenge and holds the verifier (RFC 8252 section 8.6).
django-mojo has no consent step of its own; a project that hands codes to apps
must have its page ask the person before it calls `/api/auth/handoff`.

Rolling it out: leave the setting `off`, ship apps and pages that send a
challenge, watch `auth:handoff_pkce_missing` until it goes quiet, then set
`"native"`.

Codes are 32-hex random strings stored under Redis key `auth:handoff:<code>`,
with a TTL controlled by the `AUTH_HANDOFF_CODE_TTL` setting (default `60`
seconds). Single-use is enforced atomically via Redis `GETDEL`, so concurrent
exchange attempts cannot both win. The exchange endpoint reuses
`jwt_login(request, user, source="handoff")`, so the standard login-event
tracking, last-login bump, and webapp-URL metadata all fire on the handoff
exchange.

### The destination is decided at issuance

A handoff code buys an access **and** refresh token pair, so where it is going
is decided when it is minted, and nowhere else. Neither `dest` nor `ip` is
re-checked on consume: `POST /api/auth/exchange` is a server-to-server call from
the consuming app's own backend, which chooses its own egress IP and its own
headers, so an `Origin`/`Referer` check there would reject honest callers and
stop nobody who already holds the code. Both stored fields are audit records.

### Enforcement is OPT-IN — the setting is the switch

Whether that decision is *binding* is a deployment choice, and it is **off until
you make it**. As with [`JOBS_ALLOWED_CHANNELS`](../jobs/settings.md#channels),
the setting itself is the switch — there is no flag day:

| State | `redirect_uri` | Destination not on the allowlist | Incident filed |
|---|---|---|---|
| **Neither `AUTH_HANDOFF_ALLOWED_URLS` nor `AUTH_HANDOFF_RESOLVER` set** — *monitor mode*, what every deployment upgrades into | optional | code is **minted anyway**, exactly as before | `auth:handoff_destination_unlisted`, level 3 |
| **Either one set** — a resolver dotted path, or a list, **even an empty one** — *enforced* | **required**, `400` when missing | `400`, **no code minted** | `auth:handoff_destination_refused`, level 3 |

Both incidents are suppressed to **one per destination host per hour**, so a
crafted-link flood cannot spam the incident plane — the host is the useful unit,
since that is what goes in the allowlist. The body names the destination, so in
monitor mode the incident feed writes `AUTH_HANDOFF_ALLOWED_URLS` for you.

Expect noise on day one: in monitor mode there is no list, so **every**
destination is unlisted and each distinct destination host produces one incident
per hour until you list it. That is the feature — the feed converges on exactly
the set of hosts you need to allow. A handoff with no `redirect_uri` at all
reports nothing (there is no destination to name) and still mints.

`redirect_allowlist.is_enforced()` is the mode predicate.
`is_allowed_destination()` answers allow/deny **only** and never considers the
mode — callers pair the two, which is why a `False` in monitor mode is reported
rather than acted on.

`matches_allowlist(url, entries, source="allowlist", allow_wildcard=False,
request=None, tenant=False)` is the matcher underneath, in its pure form: it
reads no settings, just "does this URL match one of these entries". It never
raises. Reach for it when you already hold the entries — the OAuth `redirect_uri`
allowlist is the second in-tree caller, which is what keeps one implementation
behind two lists. Reach for `is_allowed_destination()` instead when you want the
handoff list *plus* any configured resolver. `allow_wildcard` decides whether a
`*.host` entry is honored or dropped as unusable.

`source` names the origin of the list (the setting name, or `group:<pk>` for a
tenant list) and is the **suppression key** for the unusable-entry incident it
files when an entry can never match: an unusable entry no longer logs a
per-request line (that was free amplification on the public `/begin`), it files a
Redis-suppressed `auth:redirect_allowlist_unusable_entry` incident (level 3, one
per source per hour). Because the handoff list shares this matcher, a broken
`AUTH_HANDOFF_ALLOWED_URLS` entry files that **same** operator category — an
unusable handoff entry is equally a deployment bug. `request`/`tenant` only steer
which category and posture that incident uses (see
[OAuth › redirect allowlist incidents](oauth.md#redirect-allowlist-incidents));
they never change the match.

Same-origin and relative redirects are unaffected in either mode — they never
mint a code, because the tokens already live in `localStorage` on the
destination origin.

#### The scheme is refused client-side, in both modes

Before any of the above runs, the hosted auth page itself refuses a destination
that does not resolve to `http:`/`https:` — **no request is made**, the page
navigates nowhere, and it shows "That destination isn't allowed. Please return
to the app and try again." The check lives in `auth_base.html` and is the same
guard `?back=` uses.

This matters to an operator reading this page because monitor mode mints for
anything: monitor mode is no longer the only thing standing between a
`javascript:` destination and the browser's navigation sink, and the guard also
covers the direct-navigation branch, which does not consult the server at all.
It is a **scheme** check only — the destination host is not restricted by it,
which stays the job of the opt-in allowlist above.

One consequence to know before upgrading: the guard runs on the group's
`theme.success_redirect` too, not only on a `?redirect=` param. A group whose
success redirect uses a custom app scheme (`myapp://home`) dead-ends sign-in on
**every** attempt, not just on crafted links — point it at an `https`
universal/app link instead.

**The browser guard and the allowlist disagree about custom schemes, and that
is deliberate.** A custom scheme *is* a usable `AUTH_HANDOFF_ALLOWED_URLS` entry
(see [Settings](#settings) below), but the bundled auth pages never reach the
server to find out: `safeNavUrl` refuses it in the browser, in both modes,
whatever the allowlist says. So listing `myapp://callback` buys a valid handoff
destination for a **custom frontend** calling `POST /api/auth/handoff` itself —
not for the shipped pages. The OAuth `redirect_uri` on
`GET /api/auth/oauth/<provider>/begin` is a different parameter on a different
endpoint and does not pass through this guard at all, so the browser guard never
touches a native-app OAuth flow landing on a deep link. That guard was only ever
half the story, though: the server still has to emit the deep-link `Location` on
the `/callback` bounce, and Django refuses a non-`http(s)` redirect scheme unless
the scheme was vetted at `/begin` and recorded in the OAuth state. See
[OAuth § Custom URL schemes](oauth.md#custom-url-schemes-mobile-deep-links) and
its [callback bounce](oauth.md#the-callback-bounce) subsection for the exact
rule and the 400 that a non-vetted scheme now returns.

#### Rolling enforcement out

1. **Upgrade.** Nothing breaks. With neither setting present you are in monitor
   mode and the endpoint mints exactly as it always has.
2. **Watch the incident feed** for `auth:handoff_destination_unlisted`. Each one
   names a destination that is currently receiving token-buying codes.
3. **Add the legitimate ones** to `AUTH_HANDOFF_ALLOWED_URLS` (or write a
   resolver, below).
4. **You are now enforcing.** The setting exists, so anything unlisted is
   refused with a `400` instead of reported. There is no third setting to flip.

Turning enforcement back off means removing **both** settings.
`AUTH_HANDOFF_ALLOWED_URLS = []` is not "no opinion" — it is "enforce, and allow
nothing".

#### What enforcement actually buys you — and what it does not

Worth being honest about, because the answer is narrower than "stops phishing".

**It closes a specific one-click token leak.** An attacker sends an
already-signed-in user a link to *your own* auth page carrying
`?redirect=https://attacker.example/`. The page has a live session, so it mints
a handoff code — good for an access **and** refresh token pair — and the browser
navigates straight to the attacker's origin with that code in the URL. The
victim types nothing, the URL bar shows your real domain the whole time, and
there is no credential prompt to be suspicious of. **A password manager, a
passkey and a 2FA prompt do not stop this**, because none of them is involved:
the user is already authenticated and never enters anything.

**It is not a general anti-phishing control.** Nothing here stops an attacker
from building their own login page against your public REST API and phishing
your users directly. That attack is always available, needs no `?redirect=`
param, and against a password-only user population it yields the attacker *more*
than a handoff code does — the password itself, reusable and not expiring in 60
seconds.

So: worth turning on, cheap once the incident feed has named your destinations,
and a narrow, specific hardening rather than a category of protection.

### Settings

| Setting | Default | Purpose |
|---|---|---|
| `AUTH_HANDOFF_CODE_TTL` | `60` | Seconds before a handoff code expires |
| `AUTH_HANDOFF_ALLOWED_URLS` | **unset** (monitor mode) | Static list of allowed destination URLs. **Setting it — even to `[]` — turns enforcement on** |
| `AUTH_HANDOFF_RESOLVER` | `""` | Dotted path to `fn(url, request=None) -> bool`. **When set it decides**, the static list is not consulted, and enforcement is on |

The matching rules below define what "allowed" means. They run in **both**
modes — in monitor mode the same evaluation decides whether an incident is
filed, it just does not decide whether the code is minted.

Static entries match on **exact host + path prefix**:

```python
AUTH_HANDOFF_ALLOWED_URLS = [
    "https://app.example.com/",        # any path on that host
    "https://portal.example.com/app",  # /app and /app/... only, not /application
    "https://*.tenants.example.com/",  # one extra dot-free label, plus the base host
]
```

- Scheme **must match the entry** — an `https://` entry never admits an
  `http://` destination. A **custom scheme** (`myapp://callback`, a mobile deep
  link) is also a usable entry, matched on exact scheme + exact case-folded
  authority + the same path rule, with no default ports and no wildcards; it can
  never admit an `http(s)` URL, or vice versa. `javascript:`, `data:` and
  `vbscript:` are refused outright — a navigation sink is never a destination.
  A handoff code is a bearer credential, so a deep-link entry deserves the same
  scrutiny as a web one: the OS decides which installed app receives that scheme.
- Host comparison is case-folded and exact. `*.example.com` admits
  `example.com` and `a.example.com`, but **not** `a.b.example.com` and **not**
  `example.com.evil.tld`.
- Path matching stops at a segment boundary, so `/app` does not admit
  `/application`. Query strings are ignored. Host-only matching was
  deliberately rejected — it would turn every open redirector, query reflector
  and analytics beacon on an allowed host into a token-deposit site. A path
  carrying a `.`/`..` segment (in any `%2e` spelling) is **refused outright**
  rather than normalized, on both the destination and every entry — a browser
  resolves it out of the prefix before the request, so admitting one would
  degrade this segment boundary to host-only matching.
- Hostnames must be plain ASCII host characters; list IDN destinations in
  punycode. That closes the parser-differential class where Python keeps a
  character inside the host that a browser treats as an authority terminator.

`AUTH_HANDOFF_ALLOWED_URLS` is deliberately **separate** from
`ALLOWED_REDIRECT_URLS` (the OAuth `redirect_uri` allowlist). Operators wrote
those values under different semantics — notably, wildcards are inert there and
live here — so handoff destinations are never inherited from them. Note the
side effect of the opt-in design: an existing `ALLOWED_REDIRECT_URLS` does not
put you into handoff enforcement, and adding a handoff entry for the first time
does. What the lists share is the matcher: both go through
`redirect_allowlist.matches_allowlist`, so the rules above apply verbatim to
`ALLOWED_REDIRECT_URLS`, minus wildcard support. Separate *values*, one
implementation, so the next hardening lands on both.
Where they differ is the source. `AUTH_HANDOFF_ALLOWED_URLS` is **deployment
configuration only**; `ALLOWED_REDIRECT_URLS` is combined with a per-group
`Group.metadata["allowed_redirect_urls"]`, which is tenant-writable and selected
by the caller's `?group=` — deliberate, so a white-label tenant can self-serve
its OAuth landing origin. See
[OAuth](oauth.md#the-per-group-source). A handoff destination is never inherited
from either of those.

### Supplying a resolver instead of a list

A multi-tenant platform that cannot enumerate destinations in a settings file
implements one function against its own domain registry:

```python
# myapp/services/handoff.py
def allow_tenant_destination(url, request=None):
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.scheme != "https":
        return False
    return TenantDomain.objects.filter(
        hostname=(parts.hostname or "").lower(), is_active=True).exists()
```

```python
AUTH_HANDOFF_RESOLVER = "myapp.services.handoff.allow_tenant_destination"
```

Loaded once via `mojo.helpers.modules.load_function()` and cached by dotted
path. **Setting it also turns enforcement on** — a resolver is one of the two
opt-in switches, so `redirect_uri` becomes required and a `False` answer is a
`400` rather than an incident.

**A resolver is security-critical code in your deployment**: compare hosts
exactly, never substring- or prefix-match a hostname, and check the scheme. The
framework fails closed around it — a resolver that raises, or a dotted path that
fails to import, refuses **everything** and is logged. Unlike
`USER_LOGIN_HANDLER`, which swallows errors so a failing analytics hook cannot
lock users out, a broken resolver must never open the gate. (Fail-closed here is
about the *resolver*, not about the feature: with no resolver and no list
configured at all, the deployment is in monitor mode and nothing is refused.)

See [Auth Pages — Cross-Origin Redirect Handoff](../../web_developer/account/auth_pages.md#cross-origin-redirect-handoff)
for the end-to-end client-side flow.

### Gated destinations — deliver a group token instead of a JWT

**Off by default.** A deployment can declare certain destination hosts
**gated**: a handoff code minted for one exchanges into a
[group-scoped token](#group-scoped-tokens) package — a `gt1.` bearer confined
to one group, with **no refresh token** — instead of the platform access +
refresh pair every other destination still receives.

The property, stated honestly: *a gated destination host never receives a
platform JWT through a mojo-hosted auth flow.*

```python
AUTH_HANDOFF_GROUP_TOKEN_MODE  = "enforce"          # off (default) / monitor / enforce
AUTH_HANDOFF_GROUP_TOKEN_HOSTS = {"tenant-a.example.com": "<group uuid>"}
```

All three settings are **file-only** (`settings.get_static`), unlike the
`AUTH_HANDOFF_*` pair above. A DB/Redis-backed `Setting` row is writable
through the generic settings REST plane, so a remotely-writable mode would let
settings-write access silently downgrade every gated destination back to a
platform JWT. Group-scoped `Setting` rows are not consulted either, and neither
is `group.metadata` — a tenant must never hold the switch that decides which
credential its own visitors receive.

#### The decision is taken at the mint and never re-taken

`POST /api/auth/handoff` already has a server-validated `redirect_uri`, so
gating resolves there, stamps the group id into the Redis handoff payload as
`gid`, and `POST /api/auth/exchange` honors it **without consulting the mode or
the destination again**. Re-resolving would let a resolver that breaks inside
the code's TTL turn a gated code back into a JWT. Consequences worth knowing:

- a code minted before a mode flip is honored under the decision taken when it
  was minted — in **both** directions — for up to `AUTH_HANDOFF_CODE_TTL`;
- a code minted before this feature existed carries no `gid` and behaves
  exactly as it always has;
- rolling deploys: an older server ignores `gid`. Deploy the fleet **first**,
  then set the mode.

Gating is never selected at login and never from a client-supplied
`group_uuid` — an attacker simply omits a parameter they control.

#### The matcher is a DENY rule, deliberately not the allowlist's

`AUTH_HANDOFF_ALLOWED_URLS` matches on exact scheme, exact port and a path
prefix, and its wildcard admits exactly one extra label. Every one of those is
correct for an **allow** rule and a bypass in a **deny** rule: an entry of
`gated.example.com` that failed to gate `http://gated.example.com`,
`https://gated.example.com:8443`, `https://gated.example.com.` or
`https://a.b.gated.example.com` would mint a plain JWT whose code lands right
back on the gated origin. So the gating matcher is separate and looser:

- **Entries are hosts.** A full URL is accepted and reduced to its host, and the
  dropped scheme, port and path file a suppressed
  `auth:handoff_group_token_entry_widened` incident (level 3, one per derived
  host per hour). A deny rule must never be narrowed by them — and the notice is
  explicit that the bare host now covers **MORE, not less**: the host **and every
  one of its subdomains**. List the bare host to make that intent visible.
- **Every entry covers the host and all of its subdomains, at any depth.**
  `example.com` and `*.example.com` are the same rule; the `*.` is normalized
  away. A forgotten star is a silent hole, and `app.tenant.example.com` is the
  same tenant as `tenant.example.com`. When several entries match, the most
  specific (most labels) wins. **An operator who gates an apex gates the whole
  zone**, including their own admin app on a sibling subdomain — which then
  receives a scoped token or a refusal instead of a JWT. That fails closed and
  shows up immediately in monitor mode.
- **List IDN destinations in punycode.** A non-ASCII host is reported
  *suspicious*, not guessed at.
- **IP-literal entries are refused in every encoding** — dotted-quad, decimal,
  hex, octal, bracketed IPv6 — and so are single-label names like `localhost`.
  We do not normalize numeric host forms and must not pretend to. A destination
  in one of those shapes is *suspicious* too: no entry can ever be an IP form,
  so treating an IP-literal destination as "matches nothing" would be
  fail-**open** for a deployment whose gated box is an internal address. Use a
  real dotted hostname.
- **Suspicious fails CLOSED** — the exact inversion of the allowlist's "no
  match". A backslash in the URL, a unicode label, a bracketed IPv6 literal or
  a malformed port refuses under `enforce` rather than falling through as
  ungated.
- **A defective entry, or two entries normalizing to one host with different
  groups, refuses every handoff until it is fixed** — plus a `logit.error` and
  a level-2 incident. A dropped entry would be a silent hole; a fatal entry is
  a loud, correctable outage.

#### `enforce` hard-requires handoff-destination enforcement

`AUTH_HANDOFF_GROUP_TOKEN_MODE = "enforce"` without
`AUTH_HANDOFF_ALLOWED_URLS` or `AUTH_HANDOFF_RESOLVER` **refuses every
handoff** — `400`, no code, a `logit.error` and a level-2
`auth:handoff_group_token_misconfigured` incident. A deny map cannot enumerate
"every host that is not mine", so that combination would let a tenant point
`?redirect=` at any host it controls that is merely *absent* from the map and
collect a full JWT pair while the operator believes gating is on. The
alternatives — degrade to monitor, or refuse only gated destinations — both
keep shipping JWTs under that belief. A two-line settings mistake becoming a
loud handoff outage is the correct trade; the rollout below orders the settings
so it cannot happen by following instructions.

**Necessary, but not sufficient.** `is_enforced()` is a configuration-*presence*
check: a resolver that admits every registered tenant domain satisfies it while
leaving hosts unmapped, and an unmapped host is by definition not gated. So an
allowlist-**admitted** destination that matches no gating entry files a
suppressed `auth:handoff_group_token_unmapped` incident under `enforce` — the
feed writes the gating map the way it already writes the allowlist. **Gating is
complete only when the allowlist and the gating map are co-extensive per tenant
zone.**

`monitor` never requires the prerequisite. That is what makes step 2 of the
rollout a safe rehearsal.

#### Fail-closed table

| Condition | `monitor` | `enforce` |
|---|---|---|
| mode `off`, sources unset | sources not read at all; plain JWT | — |
| mode `off` **but sources configured** | inert; plain JWT + one `auth:handoff_group_token_inert` incident (level 6) | — |
| allowlist enforcement missing | n/a | **400 on every handoff**, misconfiguration incident |
| no `redirect_uri` | plain JWT | plain JWT (the allowlist already required one) |
| destination matches no entry | plain JWT | plain JWT + `..._unmapped` incident |
| destination host suspicious/unparsable | report, plain JWT | **400**, no code |
| any defective entry in the map | report, plain JWT | **400 on every handoff** until fixed |
| two entries → one host, different groups | report, plain JWT | **400**, no code |
| resolver raises / won't import / junk type | report, plain JWT | **400**, no code |
| unknown group uuid | report, plain JWT | **400**, no code |
| group inactive, or an ancestor is | report, plain JWT | **400**, no code |
| visitor is not a direct active member, or is a superuser | report `would_refuse`, plain JWT | **403**, no code |
| gated destination is also this request's own host | misconfiguration incident, plain JWT | misconfiguration incident, **400** |
| gated + eligible | report, plain JWT | code stamped with `gid` |
| **OAuth** `/begin` or `/complete`, destination gated or suspicious | report, proceed to JWT | **400**, no provider exchange |

Every enforce-mode handoff refusal reuses the existing
`"redirect_uri is not permitted for auth handoff"`, so gated-versus-unlisted-
versus-misconfigured is not an oracle. The non-member case is a distinct `403`
with a comprehensible message, because it is read by a real human at the auth
origin and discloses only what the visitor already knows about their own
membership.

#### Never list an auth-page origin

A gated destination that equals the request's own `HTTP_HOST` is a
configuration error: the auth page short-circuits a same-origin redirect to
direct navigation, so no code is ever minted and the JWT already lives in that
origin's storage. It files a level-2 misconfiguration incident.
`HTTP_HOST` is only as trustworthy as `ALLOWED_HOSTS` is specific: a
multi-tenant deployment cannot list a database-driven set of tenant domains in
Django settings, so it runs `["*"]` — and `*` validates nothing. Treat the
request host as a hint here, not a guarantee; the authoritative answer lives in
the registered auth domains. Also note a **white-label `auth_domain` on a
different host cannot be detected this way**. Do not gate a host you serve auth
pages from.

#### What a gated exchange does, and deliberately does not do

`group_token_login` is a sibling of `jwt_login`, not a branch inside it — the
JWT pair is never constructed. The mint runs **before any side effect**, so a
refused mint leaves no `last_login` and no login event behind.

The trusted group stamped on the handoff code is bound to a shallow copy of
the request **before geofencing**. Enforcement, login tracking, security-history
recording, and `USER_LOGIN_HANDLER` all receive that copy. Its `request.group`
is the destination group even when the incoming request omitted a group or
named another one; the caller's original request is unchanged. Geofencing and
the extension's `user` argument use the code's verified subject, including when
the incoming request carries another user's bearer. A geofence block returns
before minting, and a refused mint or forced-password challenge fires no
successful-login hook.

`User.track()` uses the framework's ambient request to attach a device, so
that call temporarily uses the same copy and restores the ambient context on
exit. The login event and callback retain the signed-in user's device.

| Side effect | Gated exchange |
|---|---|
| geofence enforcement (`scope="auth"`) | yes, first |
| `last_login` | yes |
| `UserLoginEvent` with the device | yes, `source="handoff:grouptoken"` |
| `USER_LOGIN_HANDLER` | **yes** — this IS a login; an auth path that fires no handler is an invisible one |
| `orig_webapp_url` / `last_webapp_url` | **no** |
| `user.org.metadata["access_token_expiry"]` | **ignored** — that knob tunes JWT lifetimes; `GROUP_TOKEN_TTL` governs here |

The declined `webapp_url` write is the point of the feature, not an oversight:
`webapp_base_url` and `HTTP_ORIGIN` on an exchange call come from the gated
destination's **own backend**, so honoring them would let a tenant origin
overwrite protected metadata on the platform account of anyone who visits its
site.

**Superusers can never receive a group token**, so a superuser cannot sign into
a gated destination through this flow at all — they get a `403` at the mint.
Correct and fail-closed, but surprising the first time an operator hits it.

**Realtime/WebSocket is out.** `mojo/apps/realtime/auth.py` calls bearer
handlers with `request=None` and `group_token` fails closed on exactly that. A
gated app has no group-token WebSocket story yet.

#### The OAuth leg refuses instead of delivering

`POST /api/auth/oauth/<provider>/complete` ends at `jwt_login` and hands a full
pair to whichever origin posted to it. It cannot deliver a scoped token
instead: `_find_or_create_user` can create a brand-new account, add a
`GroupMember` from the client-supplied `state.group_uuid`, fire
`USER_REGISTERED_HANDLER` and persist provider tokens **before** a membership
pre-flight could fail — a `403` after four side effects — and auto-joining the
visitor to avoid that would be a membership grant driven by a URL.

So under `enforce`, a gated site that runs its **own** OAuth callback page
loses OAuth login and must move that flow to the hosted auth pages, where OAuth
already works and already routes through the gated handoff. This is the one
place where turning gating on can break a working consumer integration —
`monitor` names every such destination in the feed
(`auth:handoff_group_token_oauth_refused`) before enforcement binds.

Checked at `/begin` (both branches — the `else` one derives the landing URL
from the **unvalidated** `Origin` header) and, authoritatively, at `/complete`
before any provider call. Not checked at `/callback`, which only 302s the
browser with a provider code that is useless without your client secret.
**Same-host is exempt**: the hosted pages' OAuth buttons set the landing URL to
the page's own URL and are served white-label on the tenant's own host, so
without the carve-out a zone-wide entry would refuse a tenant's own Google
button.

> **The OAuth half is a deny-list, and its allow-list backstop is only as
> good as your entries.** `_validate_redirect_uri` now matches a parsed URL —
> so with `ALLOWED_REDIRECT_URLS = ["https://gated.example.com"]` an
> attacker-registered `gated.example.com.evil.tld` is refused by the allowlist
> before gating is consulted. (It used to be a bare `startswith`, which
> admitted it; gating then correctly reported *that* host as not gated, so the
> headline property survived literally while the tenant-facing intent did
> not.) The residual risk is ordinary allowlist hygiene: every host you list is
> a place tokens can land, so keep that list minimal and treat it as
> security-critical. Gating entries cover a host **and all its subdomains**;
> allowlist entries do not, which is the asymmetry that keeps a deny rule from
> being narrowed by a missing star.

#### Rolling gating out

1. **Deploy the whole fleet first.** An older server ignores `gid`.
2. **Set `AUTH_HANDOFF_GROUP_TOKEN_MODE = "monitor"`** with your host map.
   Nothing binds. Watch `auth:handoff_group_token_preview` — it names every
   destination that would be gated and, per visitor outcome, whether they
   would have been **refused** (not a member, or a superuser). Watch
   `auth:handoff_group_token_oauth_refused` for gated sites running their own
   OAuth callback; those must move to the hosted pages first.
3. **Turn destination enforcement on** (`AUTH_HANDOFF_ALLOWED_URLS` or
   `AUTH_HANDOFF_RESOLVER`) — see the rollout above. `enforce` refuses every
   handoff without it, so this step comes **before** the next one.
4. **Set the mode to `enforce`.** Watch `auth:handoff_group_token_unmapped`
   and close the gap between the allowlist and the gating map.

**Gating is forward-only.** Turning it on does **not** evict platform JWTs that
are already sitting in a newly-gated origin's `localStorage`, and a destination
app running its own token manager will keep trading its stale refresh token for
fresh pairs until that token dies. The levers that actually evict are
`POST /api/auth/sessions/revoke` (rotates `auth_key`, killing every JWT and
group token that user holds) and letting `JWT_REFRESH_TOKEN_EXPIRY` run out.
`POST /api/auth/session/revoke` ends only one session's JWTs and leaves its
group tokens.
Plan for one of those when you flip a live destination.

#### What gating is, and is not

It is a **least-privilege** control for a cooperating tenant, and a
**containment** control for a compromised one: XSS on the tenant's page reaches
a group token confined to that tenant, not a platform JWT good for every group
the visitor belongs to.

It is **not** a defense against a malicious tenant. A tenant that hosts its own
login form collects the password itself, which is strictly worse and is already
out of scope (same reasoning as the handoff enforcement section above). An
oversold property is a security liability; this one is worth having and narrow.

## API Keys

Long-lived JWTs restricted by IP allowlist.

**Generate own key:** `POST /api/auth/generate_api_key`
- Optional: `allowed_ips` (list), `expire_days` (default and max 360), `label`
- Always for the caller. There is no admin route that generates a key for
  another user.

**A per-user key cannot manage keys or sign-in details (#7635).** A per-user
API key (`UserAPIKey`) is otherwise the person's own session, but it is refused
with `403` on every route that creates, changes or revokes a credential or
sign-in detail of the caller: `generate_api_key`, writes to
`/api/account/api_keys` (revoke, `is_active`, `allowed_ips`, `label`),
passkeys, the authenticator (TOTP and recovery codes), email, phone and
username changes, the sign-in hand-off, session revoke, sign-out telemetry,
OAuth connection writes and OAuth consent approval. An administrator's per-user
key is also refused on three operator routes that hand out a sign-in or a key
secret: `account/admin/user/password/reset`, `account/admin/user/password/temporary`
and `account/admin/apikey/action`. It is refused too on every shared-validation
route, reads and writes: `account/admin/fleet/shared-validation` and its `/hub`
and `/recipient`, which choose the hub, enable sharing and issue the recipient
credential. All of these need a signed-in
session. Otherwise revoking a leaked key would not end the access: the holder
could mint a replacement first. These routes carry
`@md.denies_key_backed_session(deny_user_api_keys=True)`; the other operator routes
behind the same decorator still admit a per-user key, and
`tests/test_security/security_events.py` pins which is which.

## Group-Scoped Tokens

A third bearer scheme alongside `bearer` (JWT) and `apikey`:

```
Authorization: grouptoken gt1.<b64payload>.<sig>
```

It authenticates as a **real user** but authorization resolves **only** through
that user's membership in one signed group. No other group, no descendants, no
platform-global grants. Implementation:
`mojo/apps/account/services/group_token.py`.

**What it is for.** A JWT grants everything its account can reach in every group
it belongs to. Handing one to JavaScript on a page whose content a tenant
controls means the tenant receives a platform credential for every visitor who
signs in. A group token is the credential a gated-site flow can hand to a tenant
origin instead.

### Format and signing

`gt1.<b64payload>.<sig>`, where the payload is
`{"u": user_id, "g": group_id, "e": epoch, "iat": unix_ts}` and the signature is
`crypto.sign("gt1." + b64payload, user.get_auth_key())` — full 64-char
HMAC-SHA256 hex, verified with `hmac.compare_digest`.

The version tag is signed **inside** the HMAC, not merely prefixed to the wire
format. `mojo/apps/account/utils/tokens.py` signs a bare b64 payload with the
same per-user key; the domain tag keeps the two families apart.

The secret is `user.get_auth_key()`, which buys two properties for free:
rotating `auth_key` (what `POST /api/auth/sessions/revoke` already does) kills
that user's group tokens, and a token forged against one user's key cannot be
replayed as another.

**Deliberately not a JWT.** A JWT signed with the same key would be accepted
verbatim under `Authorization: bearer` and by `on_refresh_token` as a
`refresh_token` — trading the scoped token for a full unscoped pair.
`jwt.decode` cannot parse the `gt1.` format at all, so "a group token cannot be
upgraded into a JWT" holds by construction.

### Minting

Service-level only. No REST endpoint mints one; no login or handoff behavior
changes.

```python
from mojo.apps.account.services import group_token

token = group_token.mint(user, group)          # raises PermissionDeniedException on refusal
token = group_token.mint(user, group, issued_at=1234567890)   # tests / deterministic clock
```

`mint` refuses: a superuser, an inactive user, an effectively-inactive group (it
or any ancestor), and anything but **direct** active membership
(`check_parents=False` — delegation must not exceed the delegator, so a member
of the parent gets no token for a child group).

### Revocation

| Lever | Scope | How |
|---|---|---|
| Epoch bump | every token for one group | `group.bump_group_token_epoch()`, or `POST /api/group/<pk>` with `{"revoke_group_tokens": true}` |
| `auth_key` rotation | every token for one user | `POST /api/user/me {"revoke_sessions": true}`, a password reset or change, or `user.end_sessions(reason)` |
| Membership removal | that user in that group | delete the `GroupMember` row |
| Group (or ancestor) deactivation | every token for the subtree | `group.is_active = False` |
| User deactivation | every token for that user | the `disable` action or an admin `{"is_active": false}` save; turning the user off or back on replaces `auth_key` |

The epoch lives in `group.metadata["protected"]["group_token_epoch"]` — no
migration. The `protected` root key is REST-guarded by
`MojoModel._can_edit_protected_json` (superuser or
`RestMeta.PROTECTED_JSON_PERMS`, which on `Group` is `admin_compliance` /
`admin_verify`), so a tenant group admin holding `manage_group` cannot rewind
the epoch to un-revoke tokens. Absent reads as `0`; a payload whose epoch does
not match fails closed.

Read-modify-write on the epoch is **not** atomic: two simultaneous bumps can
land `N+1` instead of `N+2`. Both callers intend "invalidate everything issued
before now", and anything that survives the race expires within
`GROUP_TOKEN_TTL`. Documented and accepted.

### What a group token can and cannot do

Confined by `is_group_allowed` — **strict equality with the signed group, no
descendants** (unlike an ApiKey, which covers its subtree).

Refused:

- any group other than the signed one — via `?group=`/`group_uuid=`, a
  `group-<id>` metrics account, a `room_id`, `group/<pk>/member`, or a detail
  row whose owning tenant differs;
- **`Group` records entirely** — detail *and* list, own group included. The
  token's own `has_permission` is always `False`, so `Group` is opaque; tenant
  UI reads branding from `public_auth_config`, not the `Group` row;
- every groupless model (`group_token.groupless_denied`), including under
  `RestMeta.ALLOW_API_KEY_GLOBAL` — that flag is an ApiKey-specific opt-in;
- `@md.requires_global_perms`, **including with `allow_api_keys=True`**;
- every `@md.denies_key_backed_session` endpoint — passkeys, TOTP, user API
  keys, email/phone change, and `POST /api/auth/handoff`;
- every write to the platform account (`POST /api/user/me`, password/email
  change, `revoke_sessions` and every other POST_SAVE_ACTION, `DELETE`);
- WebSocket auth (`mojo/apps/realtime/auth.py` calls handlers with
  `request=None`; the handler fails closed on the first check).

Allowed:

- `GET /api/user/me` — the documented client bootstrap stays read-only self;
- group-scoped rows in the signed group, resolved through the user's
  `GroupMember` grants **in that group** (`check_user=False`, so the member's
  untenanted global dict is never consulted).

Every failure returns the same `401 {"error": "Invalid group token"}` — no
account or group-state oracle. The one exception is expiry, which reports
`"Group token expired"` so a client can re-mint instead of prompting a full
re-auth.

### Registration — opt-in per deployment

Both entries are required, and **both settings replace their defaults
wholesale** (`middleware/auth.py` reads them with `settings.get_static` and a
default dict — there is no merge). Always write the complete NAME_MAP:

```python
AUTH_BEARER_HANDLERS = {
    "grouptoken": "mojo.apps.account.services.group_token.validate_token",
}
AUTH_BEARER_NAME_MAP = {
    "bearer": "user",
    "apikey": "user",
    "grouptoken": "user",
}
```

A deployment that declares only the `grouptoken` entry in `AUTH_BEARER_NAME_MAP`
silently un-maps `bearer` and `apikey`: `request.user` never populates and every
request degrades to anonymous 403s with no diagnostic. A deployment that
registers neither entry rejects `Authorization: grouptoken …` with
`401 Invalid token type`, exactly as it does today.

### Writing group-token-safe endpoints

Model security (`@md.uses_model_security(Model)` + `RestMeta`) and
`@md.requires_perms` / `@md.requires_group_perms` are confined already — nothing
to do.

An endpoint that authorizes against a **caller-named group** instead (a
`group-<id>` account param, a `room_id`, a pk in the path) never gets model
security's instance re-bind, so it must apply the bound itself:

```python
from mojo.helpers.request import identity_allows_group, is_override_user_session

if not identity_allows_group(request, group):        # True for ordinary users
    raise merrors.PermissionDeniedException()
```

An endpoint that short-circuits on the caller's **global** permission dict must
skip that read for a session that assumes a member:

```python
check_user = not is_override_user_session(request)
if not group.user_has_permission(request.user, perms, check_user):
    raise merrors.PermissionDeniedException()
```

`restricted_identity(request)` returns the ApiKey or GroupScopedToken behind the
request, or `None`. Both duck-type `is_group_allowed`, `has_permission`,
`get_groups` and `get_groups_with_permission`, so one code path covers both.

**Known gap.** These helpers cover the framework's own gates. A third-party app
that reads `request.user.has_permission(...)` directly, with no group in the
question, remains the deployment's responsibility — under a group token that
read returns the visitor's untenanted platform grants. Use the two helpers, or
route the endpoint through model security.

## Current User

**Endpoint:** `GET /api/user/me`

Returns the authenticated user's own record using their `pk`.

## Middleware Auth Flow

1. `Authorization: Bearer <token>` header parsed
2. Bearer type looked up in handler registry
3. Default handler: `User.validate_jwt(token)` → returns `(user, error)`. A
   disabled user (`is_active=False`) is rejected here with the generic
   `"Invalid token user"` error — same message as a missing user, so a stale
   token never discloses account state. This applies to `user_api_key`
   tokens too. See the [kill switch](disable_lifecycle.md#kill-switch-disable-is-instant-dm-042)
   (DM-042).
4. `request.user` set to the resolved user (or anonymous)
5. `request.group` set if `group` param present, the group is **effectively** active (it and every ancestor — DM-048), and user is a member (an inactive group's id — including an active child under a deactivated ancestor — resolves to no group, same as a nonexistent one)

**The `mcp` branch.** A JWT carrying `token_type="mcp"` is an OAuth 2.1 access
token issued by this installation's [authorization server](oauth_server.md). It
takes its own branch in `validate_jwt`, which accepts it **only** on the request
path named by its `aud` claim, and only while that path is a registered, enabled
resource with a live grant behind it. It also refuses outright when there is no
`request` — which is what stops the refresh endpoint or the realtime consumer
turning one into a session. On success it stamps `request.oauth_grant`. Session
JWTs and `user_api_key` JWTs carry no `aud` and never reach this code.

**`WWW-Authenticate` on the 401.** A bad bearer never reaches a view — the
middleware answers 401 before dispatch — so the mcp branch stamps
`request.www_authenticate` on every refusal at a live resource path and the
middleware copies it onto its response. Nothing else stamps that attribute, so
no other endpoint's 401 grows the header. `mojo/middleware/cors.py` exposes it
so a browser client can read it.

**Malformed headers don't error.** If the `Authorization` value isn't exactly `<scheme>
<token>`, the middleware treats the request as unauthenticated and continues — it does not
500. A bare scheme-less single token is exposed on `request.auth_token` (prefix `"raw"`) so a
public endpoint can read/validate it; an empty or 3+-part value is ignored. `request.bearer`
stays unset in all these cases, so anything requiring auth still rejects.

## Custom Bearer Handlers

Register additional token types via settings:

```python
# settings.py
MOJO_BEARER_HANDLERS = {
    "ApiKey": "myapp.auth.validate_api_key",
}
```

The handler receives the raw token string and must return `(user_or_None, error_or_None)`.

## User CRUD Endpoint

```python
@md.URL('user')
@md.URL('user/<int:pk>')
def on_user(request, pk=None):
    return User.on_rest_request(request, pk)
```

- **List:** requires `view_users` or `manage_users`
- **Create:** handled via invite flow or direct admin creation
- **Get/Update own record:** allowed via `owner` permission (`OWNER_FIELD = "self"`)
- **Update others:** requires `manage_users`

## Registration / Onboarding Patterns

### Built-in Registration

The framework provides a built-in registration endpoint gated by the `ALLOW_USER_REGISTRATION` setting (default `False`).

**Enable it:**

```python
# settings.py
ALLOW_USER_REGISTRATION = True
```

**Endpoint:** `POST /api/auth/register`

The default schema requires email and password. With password sign-up disabled,
a new account can register here only when the resolved identity is phone and
`registration.fields` requires SMS verification for that phone. This works
with an empty methods list. [Registration configuration](auth_config.md#passwordless-registration).

| Param | Required | Description |
|---|---|---|
| `email` | Conditional | Required when `email` is the configured identity field |
| `phone` | Conditional | Required when `phone` is the configured identity field |
| `password` | Conditional | Required and strength-checked when both the method and field are enabled. Ignored for passwordless sign-up. |
| `first_name` | Conditional | Required when configured as such |
| `last_name` | Conditional | Required when configured as such |
| `dob` | Conditional | ISO `yyyy-mm-dd`. Required when configured; age-gated by `AUTH_MIN_AGE_YEARS` |
| `verified_phone_token` | Conditional | Required when the schema marks `phone` with `verify: "sms"` |

**Behavior depends on `REQUIRE_VERIFIED_EMAIL`:**

- **`REQUIRE_VERIFIED_EMAIL = True`** — A new account registered with an email receives `requires_verification: true` and must verify the email before login. A phone-only registration receives the normal login response.
- **`REQUIRE_VERIFIED_EMAIL = False`** (default) — User is logged in immediately with a JWT. A verification email is sent as a nudge when the user has an email on file.

The registration page is served by the bouncer at `/auth/register` and uses `MojoAuth.register()` on the frontend.

**Phone-identity existing-account behavior:**

When `identity_field` is `phone` and the schema marks the phone field with
`verify: "sms"`, a submitted phone that already belongs to an account is treated
as a login rather than a duplicate error. The `verified_phone_token` proves
phone ownership (the same proof SMS login uses), so the existing account is
returned. Profile fields in the request body are ignored. Without
`verify: "sms"` on the phone field, an existing phone is still a hard
duplicate error (ownership unproven).

If `group_uuid` is supplied and the existing account is not yet a member of
that group, a `GroupMember` is created and `USER_REGISTERED_HANDLER` fires for
that group. If the account is already a member, `USER_REGISTERED_HANDLER` does
not fire. Email-identity registration is unchanged — an existing email is always
a duplicate error.

**Token restore on failure (`phone_register.restore()`):**

The `verified_phone_token` is consumed before `USER_REGISTERED_HANDLER` fires. If
the handler raises, `on_register` calls `phone_register.restore(verified_token, phone)`
to re-mint the token so the caller can retry the same `/api/auth/register` POST
without re-verifying the phone. The restore is scoped to the handler-firing step only —
post-handler failures (JWT issuance, email send) keep the token consumed, preventing
double-firing of the handler on retry. This applies to both the existing-account login
path and new-user creation.

**Protections:**

- Rate limited: 5 requests per IP per 5 minutes
- Bouncer token required (bot detection)
- Password strength validated via `check_password_strength()`
- Content guard validates username and name fields on save
- Duplicate email returns a clear error
- Duplicate phone without `verify: "sms"` returns a clear error

### Pattern A — Invite-only

For projects that need tighter control, create accounts server-side and send invite links. The user sets their password on first visit.

```python
# In your project's admin, management command, or REST endpoint:
from mojo.apps.account.models import User

user = User(email="alice@example.com")
user.username = user.generate_username_from_email()
user.set_unusable_password()
user.save()
user.send_invite()  # builds token URL, sends invite email
```

`send_invite()` accepts optional `request` and `group` kwargs for multi-tenant URL resolution (see [Token URLs](#token-urls) below). They can only *select* a frontend: the invite link lands on the inviting group's `webapp_base_url` when that group is in the tenant tree that owns the account (`user.org`), or when the operator listed that origin. Otherwise it lands on the account's home frontend or `WEBAPP_BASE_URL`. Set `user.org` before `send_invite()` if the invite must land on a tenant's own frontend.

User clicks the link → the hosted `/auth` page opens "Accept your invitation" → they choose a password, which is sent with the token to `POST /api/auth/password/reset/token` → password set, email verified, JWT issued. A disabled account is refused with 403 and the link stays unused.

The email names the inviting group when `send_invite(group=...)` is given one (`Group.invite` and `GroupMember.send_invite` both do). A deployment that already has an `invite` EmailTemplate row keeps its stored wording; edit that row to adopt the new copy.

`POST /api/auth/invite/accept` remains for SPAs that accept without setting a password. It uses the token up, so the same token can no longer set a password afterwards; the person uses Forgot password to get one.

### Pattern B — Custom registration

For projects that need registration logic beyond the built-in endpoint (domain restriction, approval queues, CAPTCHA, etc.), add your own endpoint:

```python
# In your project's REST layer:
@md.POST("auth/register")
@md.public_endpoint()
@md.strict_rate_limit("register", ip_limit=5, ip_window=300)
@md.requires_params("email", "password")
def on_register(request):
    from mojo.apps.account.models import User
    from mojo import errors as merrors

    email = request.DATA.email.lower().strip()
    if User.objects.filter(email=email).exists():
        raise merrors.ValueException("Email already registered")
    user = User(email=email)
    user.username = user.generate_username_from_email()
    user.set_new_password(request.DATA.password)
    user.save()
    # Trigger the framework's verify-send flow via internal call or redirect
    # user.send_template_email("email_verify_link", ...) or POST to /api/auth/email/verify/send
    return JsonResponse({"status": True, "message": "Check your email to verify your account."})
```

With `REQUIRE_VERIFIED_EMAIL = True`, the user cannot log in until they click the verification link — no additional gate logic needed.

### Registration Extension Hooks

Three settings let consumer apps plug custom logic into the register and login flows without forking the built-in endpoints.

#### `PRE_REGISTER_VALIDATOR`

Dotted-path callable invoked before the user record is created. Raise `ValueException` to reject the request with a 400. The plaintext password is intentionally **not** passed.

```python
# settings.py
PRE_REGISTER_VALIDATOR = "myapp.validators.check_registration"
```

```python
# myapp/validators.py
from mojo import errors as merrors

def check_registration(*, email, group, request, extra):
    if not email.endswith("@acme.com"):
        raise merrors.ValueException("Only @acme.com addresses may register.")
```

#### `USER_REGISTERED_HANDLER`

Fires inside the register `transaction.atomic()` block, and also from the OAuth path when a new user is created. Raising an exception rolls back the entire registration transaction.

```python
# settings.py
USER_REGISTERED_HANDLER = "myapp.handlers.on_user_registered"
```

```python
# myapp/handlers.py
def on_user_registered(*, user, request, group, source, extra):
    # source ∈ {"password", "oauth", "sms"}
    # "sms" fires for: new phone-identity accounts AND existing accounts
    #   joining a new group via the phone register flow.
    # Avoid slow I/O here — this is inside a DB transaction
    user.metadata["registration_source"] = source
    user.save(update_fields=["metadata"])
```

#### `USER_LOGIN_HANDLER`

Fires from every successful `jwt_login()` call and gated `group_token_login()`
exchange. Errors are caught, logged, and swallowed — they never affect the login response.

```python
# settings.py
USER_LOGIN_HANDLER = "myapp.handlers.on_user_login"
```

```python
# myapp/handlers.py
def on_user_login(*, user, request, source, is_new_user):
    pass
```

`source` values: `"password"`, `"magic"`, `"oauth"`, `"email_verify"`, `"invite"`, `"password_reset"`, `"email_change"`, `"sessions_revoke"`, `"totp"`, `"totp_mfa"`, `"totp_recovery"`, `"passkey"`, `"sms"`, `"sms_mfa"`, `"handoff"`, `"handoff:grouptoken"`.

For `source="handoff:grouptoken"`, read the trusted destination from
`request.group`. The request is a shallow copy scoped to that exchange; no new
`group` keyword is passed. Always use the explicit `user` argument as the
authenticated subject: `request.user` still describes the incoming request and
may be anonymous or carry an unrelated bearer. Other login sources retain
their existing request context.

**Error contract asymmetry:**

| Hook | Raises | Effect |
|---|---|---|
| `PRE_REGISTER_VALIDATOR` | `ValueException` | Rejects with 400, propagates |
| `USER_REGISTERED_HANDLER` | Any exception | Rolls back registration transaction |
| `USER_LOGIN_HANDLER` | Any exception | Caught + logged; login succeeds anyway |

**Guidance:** Enqueue background jobs from `USER_LOGIN_HANDLER` rather than performing slow I/O inline. For `USER_REGISTERED_HANDLER`, keep work minimal — it is inside a database transaction.

### Registration Extra Fields

The built-in `POST /api/auth/register` endpoint accepts an optional `group_uuid` body param to associate the new user with a group at registration time. It also forwards an allowlisted set of arbitrary key/value pairs to the `USER_REGISTERED_HANDLER` via the `extra` argument.

```python
# settings.py — keys not in this list are silently dropped
REGISTRATION_EXTRA_FIELDS = ["referral_code", "plan"]

# Require group_uuid to be present and valid
REQUIRE_GROUP_ON_REGISTRATION = True   # default False
```

### Framework primitives available

| Need | How |
|---|---|
| Enable built-in registration | `ALLOW_USER_REGISTRATION = True` |
| Create a user | `User(...).save()` + `user.save_password()` |
| Send invite link | `user.send_invite(request=request)` — the request selects among configured frontends, it cannot add one (see [Token URLs](#token-urls)) |
| Accept invite + set password | `POST /api/auth/password/reset/token` with the `iv:` token (what the hosted `/auth` page does) |
| Accept invite without a password | `POST /api/auth/invite/accept` (uses the token up) |
| Send email verify link | `POST /api/auth/email/verify/send` |
| Confirm email verify | `POST /api/auth/email/verify` |
| Require verified email before login | `REQUIRE_VERIFIED_EMAIL = True` |
| OAuth auto-registration | Built into `auth/oauth/<provider>/complete` — gate with `OAUTH_ALLOW_REGISTRATION` |
| Block OAuth new-user creation | `OAUTH_ALLOW_REGISTRATION = False` in settings |

---

## Token URLs

Transactional token links come in two shapes, and which one a flow gets is
deliberate (#3257).

**Frontend links** — `invite`, `magic_login`, `password_reset`. Their
confirmation pages are implemented by the deployment's own SPA, so:

```
{base_url}{auth_path}?flow={flow}&token={token}
```

The frontend dispatches on `flow=` so only one auth path needs to be configured
per tenant. The resolution order below applies to these.

**Framework landing links** — `email_verify`, `email_change`,
`account_deactivate`. Those three confirmation pages are served by django-mojo
itself, on the API origin, so they ignore the chain below entirely:

```
{BASE_URL}{MOJO_PREFIX}/<landing route>?token={token}
```

`WEBAPP_BASE_URL` is the *frontend* origin; on a separate-SPA deployment there
is no page there that can handle an `ev:`/`ec:`/`dv:` token, and a custom
`WEBAPP_AUTH_PATH` could even land the link on the bouncer decoy page. Routes
come from `mojo.apps.account.services.token_landing`; a deployment that wants
its own SPA to own these overrides the email templates. Links already in inboxes
using the old `/auth?flow=…` shape are redirected server-side by
`on_login_page`, keyed on the token prefix.

### Which frontends a link may point at

A frontend link carries a live sign-in token, so it only ever points at a
frontend that is **trusted for that account** (1.31.4, #6225). There are two
kinds:

- **Operator origins** — `WEBAPP_BASE_URL`, `BASE_URL` (when absolute) and the
  file-only list `WEBAPP_ALLOWED_ORIGINS`. Trusted for every account.
- **Home-tenant values** — the `webapp_base_url` metadata of `user.org`, and of
  a group only when that group is in the same tenant tree as `user.org` (same
  `top_most_parent`). Trusted for the accounts that tenant created, and for no
  one else. Membership is **not** enough: `add_member` creates an active
  membership without the user's consent, so a group cannot earn trust over an
  account by adding it.

A value that comes from the request — `request.DATA["webapp_base_url"]`, a
`?group=` the caller named, the `Origin` header, the stored `orig_webapp_url` —
can **select** one of those frontends. It can never introduce a new one.

**Resolution order** (first usable value wins):

1. `request.DATA["webapp_base_url"]` — selects among trusted values only
2. `group.metadata["webapp_base_url"]` — tenant config, traverses parent chain. Used only for a home-tenant group, or when its value matches an operator origin
3. `user.org.metadata["webapp_base_url"]` — the account's home tenant. A relative value such as `/portal` is allowed here, from a home-tenant group and from settings, never from the request
4. `WEBAPP_BASE_URL` setting
5. `user.metadata["protected"]["orig_webapp_url"]` — URL recorded at the user's first login; used only if trusted by the same rule
6. `HTTP_ORIGIN` header — selects among trusted values only
7. `BASE_URL` setting (legacy fallback)

What the resolver guarantees:

- **It returns the configured value that matched, never the request's text.** A
  request for `https://app.example.com/some/path` that matches the operator
  origin `https://app.example.com` yields `https://app.example.com`. A caller
  cannot choose a path on a trusted host.
- **A candidate must be a plain `http(s)` URL** — a string with a host and no
  userinfo, query, fragment, backslash or whitespace. A list, a number,
  `Origin: null`, `javascript:` and `//host` are ignored without an error.
  Custom-scheme (mobile deep-link) bases are not accepted. This holds for the
  request value, the `Origin` header, the stored `orig_webapp_url` and a
  tenant's `webapp_base_url` metadata alike.
- **A tenant value has one extra allowed form: a plain relative path** such as
  `/portal` — one leading `/` and no `//`, `@`, `\`, `?`, `#`, whitespace or
  control character. A home-tenant `webapp_base_url` that is neither that nor a
  plain `http(s)` URL (`https://app.acme.com#x`, `https://app.acme.com?x=1`,
  `myapp://callback`, `//app.acme.com`) is skipped like any other untrusted
  value: the incident is filed and the next source is used. Being the home
  tenant decides **whether** a value is trusted, never what shape it may have.
- **`WEBAPP_BASE_URL` and `BASE_URL` are the operator's own settings and are
  used as written.** Only the operator can set them, and they are the trust
  root every other value is measured against.
- **Matching is exact on scheme, host and port** (the same matcher as the
  redirect allowlists), and the request's path must be at or under the
  configured value's path. `app.example.com.evil.tld` does not match
  `app.example.com`. A wildcard entry `https://*.example.com` matches
  `example.com` and exactly one label under it (`a.example.com`, not
  `a.b.example.com`); a wildcard match yields the request's bare
  `scheme://host[:port]`.
- **An untrusted value is ignored, not refused.** The request still succeeds and
  the link goes to the next source in the order. `POST /api/auth/magic/send` and
  `POST /api/auth/forgot` keep their uniform response.
- **Each ignored value files one `auth:webapp_base_url_refused` incident**
  naming the source and the host, at most once per host per hour and for at
  most 50 distinct hosts an hour (the send endpoints are public, so a caller
  cannot mint one incident per made-up host). That incident is how you find a
  frontend you forgot to list.
- **The composed link is re-checked.** After the base and auth path are joined,
  the URL is parsed again and its scheme, host and port must equal the chosen
  base's.

**Auth path.** `group.metadata["webapp_auth_path"]` is used only for a
home-tenant group; otherwise `WEBAPP_AUTH_PATH` (default `"/auth"`). Every
value must start with a single `/` and contain no `//`, `@`, `\`, `?`, `#`,
whitespace or control character. A group value that fails is skipped in favour
of `WEBAPP_AUTH_PATH`; a `WEBAPP_AUTH_PATH` that fails falls back to `/auth`.

One exception, kept from earlier releases: `WEBAPP_AUTH_PATH = ""` is accepted
and means **no path** — the link is `{base}?flow=...&token=...`, for a frontend
whose base URL is already the auth page. It does not fall back to `/auth`. An
empty group `webapp_auth_path` is not that: it counts as unset, and
`WEBAPP_AUTH_PATH` is used.

Configure per tenant without a deploy — this applies to accounts whose
`user.org` is in this group's tenant tree:

```python
group.metadata["webapp_base_url"] = "https://app.acme.com"
group.metadata["webapp_auth_path"] = "/login"  # optional, default /auth
group.save()
```

**Who may set a tenant's address.** The address decides where every account
of that tenant is sent with a sign-in token, so over REST only a signed-in
person holding **global** `manage_groups` or `groups`, or a superuser, can
set, change or clear either key. A member-level grant is not enough, whatever
it is named, and a group API key or a group token never passes, even one that
acts as a member who holds the permission. The same permission is needed to
move a group into, out of or between group trees (a change of `parent` that
changes the top of the tree), because a group is trusted by the tree it sits
in. Moving a sub-group inside its own tree is not affected. An allowed change
writes one `group:webapp_url_changed` log row with the old and new values.

The guard is in `Group.on_rest_pre_save`, so it covers every save that goes
through the REST machinery: a merge, a `"__replace": true` payload, a dotted
key, `metadata` sent as a JSON string, a nested save through another row, and
`update_from_dict` / `create_from_dict`. Called with no request (a job, a
management command, a shell), those two are **refused** when they change either
key or the tree: server code that sets a tenant's address assigns
`group.metadata[...]` and calls `group.save()`, as above. A plain ORM write is
not guarded.

The decision that counts is made in `Group.save()`, on the locked row, so a
save that overlaps an operator's change cannot undo it: a value the saving
instance did not change is taken from the stored row, and a value it did
change is judged against what is stored at that moment. See
[group.md](group.md#keys-that-need-a-global-permission).

The same guard and the same global permission cover where the hosted sign-in
page loads its script and stylesheet from (`auth_config.theme.api_base`,
`auth_config.theme.custom_css_url`) and the group's `auth_domain`. A manager
may clear those three, and each change writes one
`group:signin_source_changed` log row. See
[auth_config.md](auth_config.md#who-may-set-the-sign-in-sources).

List an operator frontend (file-only, so a database row cannot widen it):

```python
# settings.py
WEBAPP_BASE_URL = "https://app.example.com"
WEBAPP_ALLOWED_ORIGINS = [
    "https://admin.example.com",
    "https://*.tenants.example.com",   # tenants.example.com and one label under it
]
```

Listing an origin makes it selectable for **any** account, so list only
frontends you trust with any user's session. A bad entry stops startup with
`ImproperlyConfigured`.

**Token links are never fetched by the framework.** `maybe_shorten_url` creates
the short link with `scrape=False`, so the link-preview scraper does not request
a URL that carries a token. These short links therefore have no scraped preview
title or image; they carry one fixed, neutral preview title instead. They keep
`bot_passthrough=False`, and because the title is always present, a recognised
link-preview bot (Slack, iMessage, WhatsApp and the rest of the short-link bot
list) gets the preview page with HTTP 200 and is **not** redirected to the token
URL. A browser is redirected as before. The preview page forwards with a meta
refresh, so a person whose in-app browser is taken for a bot still arrives.

**Upgrading to 1.31.4.** Nothing changes when links already go to
`WEBAPP_BASE_URL` or to the account's own tenant frontend. In every other case
the link goes to the default frontend instead and an incident names the host:

| Before 1.31.4 | Now | What to do |
|---|---|---|
| A frontend sends `webapp_base_url` for an origin configured nowhere | Link goes to the default frontend | Add the origin to `WEBAPP_ALLOWED_ORIGINS` |
| A white-label login page (`?group=`) is used by an account that tenant did not create | Link goes to the account's home frontend or the default | List that tenant's origin in `WEBAPP_ALLOWED_ORIGINS`, if you trust it with any user's session |
| An invite from a second tenant to an account that has never logged in | Link lands on the account's home frontend | Same as above, or set `user.org` to the inviting tenant when it creates the account |
| No `WEBAPP_BASE_URL`; links relied on the first-login origin or the `Origin` header | Links go to `BASE_URL` | Set `WEBAPP_BASE_URL` (readiness already reports it unset) |
| A request `webapp_base_url` with a path | The path is dropped | Use `WEBAPP_AUTH_PATH` or the tenant's `webapp_auth_path` |
| A custom-scheme (deep-link) base in a request or in tenant metadata | Not accepted | Use an `https` frontend origin |
| A tenant `webapp_base_url` with a query, a fragment, credentials or no scheme (`//host`) | Skipped; the link goes to the next source | Store a plain `https://host[/path]` or a relative path such as `/portal` |

**Upgrading to the release that carries #6350.** A stored address keeps
working exactly as before, whoever stored it; nothing records who wrote it.
Before this release anyone who could save a group could store one, so list
every group that has one and check each:

```python
from mojo.apps.account.models import Group

for key in ("webapp_base_url", "webapp_auth_path"):
    for group in Group.objects.filter(metadata__has_key=key):
        print(group.pk, group.name, group.parent_id, key, group.metadata.get(key))
```

An address on a **sub-group** deserves the closest look: the public send
endpoints accept `?group=`, so any anonymous caller can select that sub-group's
address for every account of its tenant. Remove any you did not put there.
After the upgrade:

| Before | Now | What to do |
|---|---|---|
| A tenant manager (member-level `manage_group`) or a group API key sets `webapp_base_url` / `webapp_auth_path` over REST | `403` | Set it as a holder of global `manage_groups` / `groups` |
| The same caller moves a group to another tree, or detaches it from its tree | `403` | Same |
| Server code calls `group.update_from_dict({"metadata": {"webapp_base_url": ...}})` outside a request | `PermissionDeniedException` | Assign `group.metadata[...]` and call `group.save()` |

## Failed Login Protection

The login endpoint applies a layered, bypass-resistant throttle stack. Each tier is independent — tripping one does not bypass any other.

| Tier | Scope | Limit | Window | Notes |
|---|---|---|---|---|
| 1 | IP | 100 req | 60 s | First line; always active |
| 2 | muid (server-set cookie) | 10 req | 300 s | Server-controlled; cannot be rotated by the client |
| 3 | per-account (user.id) | 10 req | 900 s | Applied after username resolves; `LOGIN_USERNAME_LIMIT` / `LOGIN_USERNAME_WINDOW` |
| 4 | `invalid_password` ruleset | 5 events | 15 min | Level-5 events → IP block fleet-wide for 30 min |
| 5 | MFA verify endpoints (IP) | 10 req | 60 s | TOTP and passkey verify; `MFA_VERIFY_IP_LIMIT` / `MFA_VERIFY_IP_WINDOW` |

**muid** is an `HttpOnly` cookie set by mojo middleware; unlike `duid` (client-supplied), the client cannot manufacture or cycle it. `duid` is still checked as an additive tier.

**Per-account counter** is cleared automatically on a successful password match, so one legitimately mistyped password does not permanently penalise an account. On block the endpoint returns a standard 429 with `Retry-After`.

**`invalid_password` ruleset** — the `ensure_auth_rules()` call during startup registers a bundled incident rule: 5 `invalid_password` events at level >= 5 from the same IP within 15 minutes triggers a fleet-wide IP block for 30 minutes. The rule name is `"Auth - Password Brute Force"`. This rule is idempotent — calling `ensure_auth_rules()` more than once is safe.

### Settings

| Setting | Default | Purpose |
|---|---|---|
| `LOGIN_USERNAME_LIMIT` | `10` | Max failed attempts per account per window |
| `LOGIN_USERNAME_WINDOW` | `900` | Window in seconds for per-account counter |
| `MFA_VERIFY_IP_LIMIT` | `10` | Max TOTP/passkey verify attempts per IP per window |
| `MFA_VERIFY_IP_WINDOW` | `60` | Window in seconds for MFA verify IP counter |
| `CODE_ATTEMPT_LIMIT` | `5` | Max tries at a one-time code per account per window. Never below 1 |
| `CODE_ATTEMPT_WINDOW` | `900` | Window in seconds for the code counter. Keep it at or above the longest code lifetime |
| `TOTP_ATTEMPT_DAILY_LIMIT` | `20` | Max authenticator sign-in tries per account per 24 hours |
| `CODE_SEND_LIMIT` | `5` | Max one-time codes sent per account (or per phone number at sign-up) per window |
| `CODE_SEND_WINDOW` | `900` | Window in seconds for the send counter |

### One-time codes — per-account try limit

The per-IP limits on the code endpoints do nothing against a guesser who rotates addresses, so every check of a one-time code is also counted against the **account** the code belongs to: five tries per 15 minutes, whatever address they come from. Password sign-in keeps its own ten.

| Code | Checked by | Counter |
|---|---|---|
| SMS sign-in / SMS second factor | `POST /api/auth/sms/verify` | `code:sms` |
| Password reset code | `POST /api/auth/password/reset/code` | `code:reset` |
| Phone verification | `POST /api/auth/verify/phone/confirm` | `code:phone_verify` |
| Email verification | `POST /api/auth/verify/email/confirm` | `code:email_verify` |
| Email change (code method) | `POST /api/auth/email/change/confirm` | `code:email_change` |
| Phone sign-up | `POST /api/auth/phone/register/verify` | `code:phone_register`, keyed on the normalised phone number — no account exists yet |
| Held OAuth sign-up (unconfirmed provider email) | `POST /api/auth/oauth/<provider>/verify_email` | `code:oauth_email`, keyed on the email address — no account exists yet |
| Authenticator second factor | `POST /api/auth/totp/verify` | `code:totp` |
| Authenticator passwordless sign-in | `POST /api/auth/totp/login` | `code:totp_login` |
| Authenticator set-up checks (confirm, regenerate recovery codes) | `POST /api/account/totp/confirm`, `POST /api/account/totp/recovery-codes/regenerate` and the matching `User` actions (`confirm_totp`, `regenerate_totp_codes`) | `code:totp_manage` |

How a try is handled, in `mojo.decorators.limits.check_code_attempt`:

- **Refused tries are not counted.** When the account already has its five tries in the window, the try is refused before the compare and leaves the counter alone. Retrying while locked does not extend the wait.
- **Otherwise the try is counted before the compare**, in one Redis script, so two tries arriving together are both counted and no sixth compare happens in a window.
- **The refusal is the standard 429**, with `Retry-After` and a `retry_after` field in the body. Both carry the real wait in seconds: the time until the oldest counted try ages out. The hosted pages show it as "Too many attempts. Try again in N minutes."
- **A right code clears the counter at once**, before anything else can fail. A right reset code with a weak new password is not a guess.
- **The window is never shorter than the code's own lifetime.** A deployment that lengthens `SMS_OTP_TTL` beyond `CODE_ATTEMPT_WINDOW` gets a window stretched to match for that code. Keep `CODE_ATTEMPT_WINDOW` at or above the longest code lifetime you configure, so the number in the settings is the number in force.
- **Fail-open on Redis errors**, like the password counter. The codes still expire.
- Each wrong guess still files its incident, as before. The counter itself writes nothing to the database.

`totp_login` is no longer the password `login` bucket, so wrong authenticator codes cannot lock password sign-in. `totp_manage` is separate from both sign-in checks, so set-up typos cannot lock sign-in either.

#### Code length

The per-account limit bounds guessing at one account. It does nothing against a guesser who spreads single guesses over many accounts: each guess at a six-digit code is one in a million whichever account it hits. A deployment that wants longer odds sets `SMS_OTP_LENGTH`.

- **What it covers:** the two SMS codes that can sign someone in. The SMS sign-in / second-factor code (`auth/sms/login`, `auth/sms/send`, checked by `auth/sms/verify`) and the phone sign-up code (`auth/phone/register/start`, checked by `auth/phone/register/verify`), which signs in an existing account when the number already has one.
- **What it does not cover:** the phone verification, phone change, email and password reset codes. They stay six digits.
- **Range:** `6` to `10`, default `6`. The value is read by `mojo.apps.account.utils.tokens.sms_otp_length()`. A value below `6` reads as `6`: the setting is DB-backed, so it must not be a way to shorten a code. A value above `10` reads as `10`. A value that is not a finite number reads as `6`, including an infinity stored or set in the settings file.
- **A code already sent keeps its length.** The check compares against the stored code and does not look at the setting, so a code sent before a change stays valid until it expires. New codes use the new length.
- **The hosted sign-in and register pages follow it in their wording only.** `_auth_context` passes `sms_code_length` for the wording and `sms_code_max_length` (always `10`) for the two code boxes. The boxes take the longest code whatever the setting is, because a code sent before a change is still valid at its old length and an open page is not redrawn. For up to one code lifetime after a change, the wording can name the new length while the live code has the old one. An application with its own sign-in screen must accept the longer code itself: do not hard-code six.

**Authenticator daily cap.** Three authenticator codes are valid at any moment and the secret never expires, so `totp` and `totp_login` also share a cap of `TOTP_ATTEMPT_DAILY_LIMIT` (20) tries per 24 hours, in the counter `code:totp_daily`. When both the 15-minute and the daily counter are full, the wait reported is the longer one.

**The phone-change code has no counter.** Its session token is consumed before the compare, so each request already gets one guess.

**Reset codes are counted per identifier as typed.** `POST /api/auth/password/reset/code` answers "Invalid code" for an unknown account and for a wrong code alike. So that the 429 cannot tell them apart either, each try is counted against every identifier sent, whether or not an account was found, and against the account when there is one. Each value is counted in every form the account lookup can match it in: as typed (lowercased and trimmed), and also in its normalised phone form when it reads as a phone number. **The field a value is sent in makes no difference to its counters**: the lookup accepts an email under `email` or `username` and a phone number under `phone_number` or `username`, so a counter that followed the field name would give one string a fresh set of tries under each name. The try is refused when any of those counters is full, and is then counted against none. A right code and an admin release clear both forms. One case is left open on purpose: someone who already holds two different identifiers of the same account, say its username and its email, sees them share that account's counter.

A cost of counting the phone form: two unrelated values that hold the same ten digits, such as a username `5551234567` and an email `jo_5551234567@example.com`, share one counter.

**What this costs.** Someone who knows a username can lock that account's code entry for 15 minutes at a time with five wrong tries. Password sign-in has the same property at ten. The lock ends on its own, or an admin releases it (below).

### One-time codes — sends

`POST /api/auth/sms/login`, `POST /api/auth/forgot` (code mode) and `POST /api/auth/phone/register/start` are open to anyone who knows a username or a phone number. Three rules apply to them (`limits.allow_code_send`, `tokens.live_or_new_code`):

- **A repeat request inside a code's life re-sends the same code** (`sms/login` and `forgot`). Its life is not extended. A stranger can no longer replace the code a user is typing. Finding the live code and storing a new one are one step under a lock on the account row, so two requests arriving together send the same code. `POST /api/auth/sms/send` (the second-factor send) re-sends the live code in the same way. `phone/register/start` is different and unchanged: every call opens its own session with its own code, and an earlier session stays valid until it expires.
- **At most `CODE_SEND_LIMIT` (5) sends per account, or per phone number at sign-up, per `CODE_SEND_WINDOW` (900 s).** Over the cap nothing is sent.
- **Nothing is sent while the account's code entry is locked.** A code sent then could expire before the lock ends.

In the last two cases the endpoint answers exactly as if the code had been sent. `phone/register/start` still returns its `session_token`; the code for that session was simply never texted.

### Current-password checks by a signed-in caller

A signed-in session must not be a way to guess the account's password. Every check of `current_password` is counted per account in the counter `password_check`, with the password sign-in numbers (`LOGIN_USERNAME_LIMIT` per `LOGIN_USERNAME_WINDOW`, ten per 900 s):

- the password change on the account save (`new_password` + `current_password`, `User.set_new_password`),
- `POST /api/auth/email/change/request`,
- `POST /api/auth/phone/change/request`.

It works like the code counter (`limits.check_password_attempt`): counted before the compare, refused uncounted at the limit with the 429 above, cleared by a right password. A right password sent while the counter is full is refused too. The counter is its own, so these tries cannot lock password sign-in. A request that sends no `current_password` is not counted.

The 429 is raised from inside the model setter as `mojo.errors.RateLimitException(retry_after)`; the REST dispatcher turns it into the response. Use it for any limit reached below the view.

### Per-address limits added with the above

| Endpoint | Limit |
|---|---|
| `POST /api/auth/verify/phone/confirm` | 10 requests / 300 s per IP |
| `POST /api/auth/verify/email/confirm` | 10 requests / 300 s per IP |

### SMS sign-in and the bouncer token

`POST /api/auth/sms/login` carries `@md.requires_bouncer_token('login')`, the same check as password sign-in. With enforcement off (`BOUNCER_REQUIRE_TOKEN=False`, the default) a missing or invalid token is only logged and nothing changes. With enforcement on, a request without a valid `login` token gets 403 before anything is looked up or sent, so every client that calls this endpoint must send one. The hosted sign-in page does. See [Bouncer](bouncer.md).

### Admin — releasing a stuck account

When a user is locked out by tier 3, by a code counter or by the current-password counter, an admin with `manage_users` can release them. This endpoint (and `GET /api/auth/manage/throttle`) is gated with `@md.requires_global_perms` — the grant must be global on the User, not a group/member-scoped permission:

```
POST /api/auth/manage/clear_rate_limit
{
  "username": "alice@example.com"
}
```

Or by user ID:

```
POST /api/auth/manage/clear_rate_limit
{
  "user_id": 42
}
```

**An account-scope clear releases every per-account counter for that user, whatever `key` is sent**: the password counter, `password_check`, each code counter, the authenticator daily cap and the send counters (`limits.clear_account_limits`, the names in `limits.ACCOUNT_BUCKETS`). It also clears the reset-code counters for the account's own username, email and phone as typed. Support tooling that sends `"key": "login"` therefore releases a user locked out of code entry unchanged:

```
POST /api/auth/manage/clear_rate_limit
{
  "username": "alice@example.com",
  "key": "login"
}
```

A phone sign-up lock has no account. It is not released here and ends on its own after the window.

The endpoint also accepts `ip`, `duid`, and `muid` to clear other tiers independently. `duid` and `muid` need a `key`.

`GET /api/auth/manage/throttle` reads one counter. `key` defaults to `login` and may be any name in `limits.ACCOUNT_BUCKETS`: `login`, `password_check`, `code:sms`, `code:reset`, `code:phone_verify`, `code:email_verify`, `code:email_change`, `code:totp`, `code:totp_login`, `code:totp_manage`, `code:totp_daily`, `code_send:sms`, `code_send:reset`. The `limit` and `window` in the answer are those of the counter asked for. Any other key is a 400.

## Incident Reporting

Failed login attempts, unknown usernames, and invalid password resets are automatically reported to the incident system with appropriate severity levels. `invalid_password` events are emitted at level 5 once the username resolves (level 1 from `set_new_password`).
