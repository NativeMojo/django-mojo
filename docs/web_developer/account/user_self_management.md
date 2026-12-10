# User Self-Management — REST API Reference

Everything a logged-in user can do for their own account. This is the
**"me" perspective** — not admin/user-management, but what you surface on
a profile page, settings screen, or account portal.

All endpoints require a valid `Authorization: Bearer <token>` header unless
noted otherwise.

---

## Table of Contents

1. [Profile](#1-profile)
2. [Avatar](#2-avatar)
3. [Password](#3-password)
4. [Email Address](#4-email-address)
5. [Phone Number](#5-phone-number)
6. [Passkeys](#6-passkeys)
7. [Two-Factor Authentication (TOTP)](#7-two-factor-authentication-totp)
8. [Sessions & Devices](#8-sessions--devices)
9. [API Keys](#9-api-keys)
10. [Notifications](#10-notifications)
11. [Notification Preferences](#11-notification-preferences)
12. [Username Change](#12-username-change)
13. [Linked OAuth Accounts](#13-linked-oauth-accounts)
14. [Account Deactivation](#14-account-deactivation)
15. [Security Events](#15-security-events)
16. [Files](#16-files)
17. [Activity Log](#17-activity-log)
18. [QR Codes](#18-qr-codes)
19. [Realtime Events Reference](#19-realtime-events-reference)

---

## 1. Profile

### Read own profile

**GET** `/api/user/me`

```json
{
  "status": true,
  "data": {
    "id": 42,
    "username": "alice@example.com",
    "email": "alice@example.com",
    "phone_number": "+15551234567",
    "display_name": "Alice Smith",
    "first_name": "Alice",
    "last_name": "Smith",
    "full_name": "Alice Smith",
    "avatar": {
      "id": 124,
      "url": "https://cdn.example.com/avatars/alice.jpg",
      "thumbnail": "https://cdn.example.com/avatars/alice_thumb.jpg"
    },
    "is_email_verified": true,
    "is_phone_verified": false,
    "is_dob_verified": false,
    "dob": "1990-05-15",
    "permissions": {},
    "metadata": {},
    "org": {"id": 5, "name": "Acme Corp"},
    "last_login": "2026-01-15T09:00:00Z",
    "last_activity": "2026-01-15T10:30:00Z",
    "is_active": true
  }
}
```

`full_name` is computed read-only: `first_name + last_name` if set, then
`display_name`, then a name derived from the username.

---

### Update own profile

**POST** `/api/user/me`

Users can update any of the following fields on their own record:

| Field | Notes |
|---|---|
| `display_name` | Scanned for inappropriate content (advisory — flagged and allowed, not rejected) |
| `first_name` | Scanned for inappropriate content (advisory — flagged and allowed, not rejected) |
| `last_name` | Scanned for inappropriate content (advisory — flagged and allowed, not rejected) |
| `phone_number` | First-time set only — see [Phone Number](#5-phone-number) for replacing an existing number |
| `dob` | **First-time set only** (`YYYY-MM-DD`) — once a date of birth is stored it cannot be changed, cleared or re-set by the account owner; see below |
| `metadata` | Free-form JSON; app-defined |
| `avatar` | File ID from a completed upload — see [Avatar](#2-avatar) |

Fields **not** writable by the account owner:

| Field | Requires |
|---|---|
| `email` | Use the change flow — `POST /api/auth/email/change/request` |
| `username` | Use `POST /api/auth/username/change` — see [Username Change](#12-username-change) |
| `is_email_verified` | Internal token flows only |
| `id`, `uuid`, `created`, `date_joined`, `last_login` | Read-only, set by the server — a posted value is ignored and the save still answers `200` |
| `is_phone_verified` | Internal token flows only |
| `dob` (change, clear or re-set once stored) | Admin tier (`users` / `manage_users` / superuser). Date of birth is an eligibility record on age-gated deployments, not a preference — a correction is a support operation and is audit-logged. Re-posting the **unchanged** value is a `200` no-op, so round-tripping the user object is safe |
| `is_dob_verified` | System-only — never REST-writable; reset automatically when `dob` changes |
| `is_active` | Manager / superuser |
| `permissions` | Manager with `manage_users` |
| `requires_mfa` | Manager / superuser |
| `auth_key` | Not writable via REST |
| `last_activity` | Not writable via REST |

```json
POST /api/user/me
{
  "display_name": "Alice J. Smith",
  "first_name": "Alice",
  "last_name": "Smith"
}
```

---

## 2. Avatar

The avatar is a `fileman.File` foreign key on the user record. The
recommended flow for all environments is the **initiated upload** — it
keeps large files off the API server.

### Option A — Initiated upload (recommended for all sizes)

**Step 1: Initiate**

```json
POST /api/fileman/upload/initiate
{
  "filename": "avatar.jpg",
  "content_type": "image/jpeg",
  "file_size": 204800
}
```

Response includes an `id` (file record) and an `upload_url`.

**Step 2: Upload**

- **S3/cloud** — `PUT` the raw file bytes to the presigned `upload_url` directly from the client.
- **Local** — `POST` multipart to the returned `/api/fileman/upload/<token>` URL.

**Step 3: Confirm**

```json
POST /api/fileman/file/<id>
{ "action": "mark_as_completed" }
```

**Step 4: Set on profile**

```json
POST /api/user/me
{ "avatar": <file_id> }
```

The id must be a positive JSON integer, not a numeric string. The File must be
active, completed, groupless, owned by the user making the upload, and
classified as an image by both `category` and `content_type`. Invalid avatar
classification returns 400. A missing id and a File the caller cannot view both
return the same `403 File unavailable` response.

When an administrator replaces another user's avatar, the administrator must
use a File they uploaded. The File remains owned by the administrator; attaching
it does not transfer ownership to the target account. A target-owned or third
party File is rejected even for an administrator.

---

### Option B — Inline base64 (small images only)

For small thumbnails where a separate upload round-trip is disproportionate,
embed the image inline:

```json
POST /api/user/me
{
  "avatar": "data:image/jpeg;base64,/9j/4AAQSkZJRgAB..."
}
```

This passes through the API server, so keep it to avatars only — not
documents or large images. The created File is owned by the real acting user
and is always personal (`group=null`), even when the request has an active group.
If another field makes the profile save fail later, that File remains available
as an independently owned asset for retry.

---

### Remove avatar

```json
POST /api/user/me
{ "avatar": null }
```

Clearing or replacing the relation never deletes the old File.

---

### Serving the avatar

The `avatar` field in the user profile returns an object with `url` and
`thumbnail`. Use `thumbnail` in lists and `url` for full-size display.

```json
"avatar": {
  "id": 124,
  "url": "https://cdn.example.com/avatars/alice_full.jpg",
  "thumbnail": "https://cdn.example.com/avatars/alice_thumb.jpg"
}
```

---

## 3. Password

### Change password (authenticated)

The user is already logged in and knows their current password.

**POST** `/api/user/me`

```json
{
  "current_password": "currentpassword",
  "new_password": "newpassword123!"
}
```

`current_password` is required when changing password via the profile
endpoint. Omitting it returns a 400. An incorrect `current_password` returns a
400 `"Incorrect current password"` and logs a security incident.

**The change signs the account out on every other device.** The response is
the account, with a `tokens` object beside `data`:

```json
{
  "status": true,
  "data": {"id": 42, "username": "alice"},
  "tokens": {"access_token": "eyJ...", "refresh_token": "eyJ..."}
}
```

Replace your stored access and refresh tokens with these before the next
request, and reconnect your websocket with the new access token. The tokens
the request was sent with are dead. See
[A new password ends other sessions](authentication.md#a-new-password-ends-other-sessions).

Tries at the current password are limited to 10 per 15 minutes per account,
here and on the email-change and phone-change requests. At the limit the
answer is `429` with a `Retry-After` header and a `retry_after` field
(seconds), and a correct password is refused too until the wait is over. A
correct password inside the limit clears the count.

---

### Reset password (forgot password)

Used when the user is not logged in. Supports two delivery methods.

**Step 1 — Request reset**

**POST** `/api/auth/forgot`

```json
{ "email": "alice@example.com", "method": "link" }
```

`method` can be `"link"` (email with clickable link, default) or `"code"`
(6-digit OTP sent to email). Always returns 200 regardless of whether the
account exists — prevents enumeration.

**Step 2a — Redeem via token (link flow)**

**POST** `/api/auth/password/reset/token`

```json
{
  "token": "pr:4e6f...",
  "new_password": "mynewpassword!"
}
```

**Step 2b — Redeem via code (code flow)**

**POST** `/api/auth/password/reset/code`

```json
{
  "email": "alice@example.com",
  "code": "847291",
  "new_password": "mynewpassword!"
}
```

Both paths log the user in and return a JWT on success — no separate login
step is needed after a password reset.

The code flow allows 5 tries at the code per 15 minutes per account; the
sixth returns `429` with `retry_after`. A repeat `forgot` request while the
code is still live re-sends the same code, and at most 5 codes are sent per
account per 15 minutes. See
[Too many attempts](authentication.md#too-many-attempts-on-a-code-or-a-current-password).

---

## 4. Email Address

### Check verification status

Read `is_email_verified` from `GET /api/user/me`.

---

### Verify email — code flow (portal / in-context)

Use when the user is already logged in and you don't want them to leave
the page.

**Step 1: Send code**

```json
POST /api/auth/verify/email/send
{ "method": "code" }
```

A **503** here means the provider did not accept the message (`{"status": false, "code": 503, "error": "Unable to send the email right now. Please try again in a few minutes."}`) — show a Retry button rather than "check your email".

**Step 2: Confirm**

```json
POST /api/auth/verify/email/confirm
{ "code": "482916" }
```

On success: `is_email_verified` is set to `true`. No new JWT is issued —
the existing session continues. The `account:email:verified` WebSocket
event fires on all open tabs.

---

### Verify email — link flow

Use for post-registration flows or when the user is not in an active
browser session.

**Step 1: Send link**

```json
POST /api/auth/verify/email/send
```

(No body, or `{ "method": "link" }`)

Same failure contract as the code flow: **503** with the fixed safe-retry body when the provider did not accept the message, **400** when the account has no email address at all.

**Step 2: User clicks the link**

The shipped email template now links to the framework's own confirmation page
on the API origin: `{BASE_URL}/api/auth/verify/email/confirm?token=ev:...`
(#3257). Opening that page **verifies nothing** — it describes what will happen
and acts only when the person presses its button, which calls the verify-only
`POST /api/auth/email/verify/confirm`. That confirm sets `is_email_verified` and
returns **no JWT**: clicking a verification link is not signing in.

A deployment whose SPA wants to own this step overrides the `email_verify` /
`email_verify_link` email templates so the link points at its own route, and
submits the token itself — to `POST /api/auth/email/verify/confirm` for
verify-only, or `POST /api/auth/email/verify` to verify **and** log in (the
long-standing endpoint, unchanged). `WEBAPP_BASE_URL` / `WEBAPP_AUTH_PATH` no
longer steer this flow; a `/auth?flow=email_verify&token=ev:…` link already in
an inbox is redirected to the landing server-side.

---

### Change email address

The old address always receives a notification alerting the user that a
change was requested. Nothing is committed until the confirm step.

`current_password` is **optional**. If provided it is validated (wrong
password → 401). If omitted the request proceeds without a password check —
this supports OAuth-only and passkey-only users who have no usable password.

> **Security note:** A notification is always sent to the **current** email
> address when a change is requested. This gives the real account owner a
> window to react (revoke sessions, cancel the change) if the request was
> not initiated by them.

**Step 1: Request**

```json
POST /api/auth/email/change/request
{
  "email": "newemail@example.com",
  "current_password": "currentpassword",
  "method": "code"
}
```

`method` is optional — defaults to `"link"`. Use `"code"` for the
in-portal flow. `current_password` is optional — omit it for
OAuth/passkey-only users.

**Step 2: Confirm (code)**

```json
POST /api/auth/email/change/confirm
{ "code": "381924" }
```

**Step 2: Confirm (link)**

The confirmation email links to `GET /api/auth/email/change/confirm?token=ec:...`
on the API origin. Since #3257 that GET is a **confirmation page, not a commit**:
opening it changes nothing and consumes nothing, so a mail scanner or link
preview cannot burn the token. Its button POSTs the token to a **confirm-only
sibling endpoint**:

```json
POST /api/auth/email/change/apply
{ "token": "ec:4e6f..." }
```

`apply` commits the address and rotates `auth_key`, and returns **no session**:

```json
{ "status": true, "message": "Email address changed",
  "data": { "email": "newemail@example.com" } }
```

Clicking a link from an inbox is not signing in — the browser that opened it
may not even be the person's own — so the page tells them to return to the app
and sign in with the new address.

`POST /api/auth/email/change/confirm` is unchanged and remains the SPA's
endpoint: it accepts the same `{"token": …}` (and the 6-digit `{"code": …}`),
commits the same change, and **does** return a fresh JWT. Use it when your own
frontend handles the token and wants to keep the session going.

On success (all paths): the new email is committed, `is_email_verified` is
set to `true`, and all other sessions are invalidated. `/confirm` additionally
returns a fresh JWT — store the new tokens immediately; `/apply` does not.

**Cancel a pending change**

```json
POST /api/auth/email/change/cancel
```

Immediately kills any outstanding confirmation link or code. Idempotent.

---

### Email change error cases

| Condition | Status | Error |
|---|---|---|
| `current_password` provided but incorrect | 401 | `"Incorrect password"` |
| Too many tries at `current_password` (10 per 15 minutes) | 429 | `"Rate limit exceeded"`, with `retry_after` |
| `current_password` omitted | *(allowed — request proceeds)* | |
| New address already in use | 400 | `"Email already in use"` |
| New address same as current | 400 | `"New email must be different..."` |
| Invalid format | 400 | `"Invalid email address"` |
| Code expired (10 min) | 400 | `"Expired code"` |
| Token expired (1 hour) | 400 | `"Invalid or expired token"` |

---

## 5. Phone Number

### Add a phone number (first time)

If the account has no phone number, set it directly via the profile update.
This does **not** require OTP verification at write time, but the number
will be unverified until the verify flow is completed.

```json
POST /api/user/me
{ "phone_number": "+14155550123" }
```

Use E.164 format (`+` + country code + number) for maximum reliability.
Numbers are normalised server-side.

After setting the number, run the verification flow below.

---

### Verify phone number

**Step 1: Send SMS code**

```json
POST /api/auth/verify/phone/send
```

No body needed. Sends a 6-digit OTP to the number on the account.

**Step 2: Confirm**

```json
POST /api/auth/verify/phone/confirm
{ "code": "293847" }
```

On success: `is_phone_verified` is set to `true`. No new JWT. The
`account:phone:verified` WebSocket event fires on all open tabs.

| Error | Meaning |
|---|---|
| `"No phone number on account"` | Set a number first via `POST /api/user/me` |
| **503** `"Unable to send the text message right now. Please try again in a few minutes."` | The SMS transport did not accept the message — show a Retry button rather than "check your phone" (same contract as the email 503 above) |
| **400** `"This phone number cannot receive text messages."` | The provider rejected the number itself (invalid, blocked, or not SMS-capable) — retrying will not help; have the user fix the number |
| `"Invalid code"` | Wrong OTP — try again |
| `"Expired code"` | Code is older than 10 minutes — resend |

---

### Change phone number (replacing an existing verified number)

Direct REST replacement of an existing phone number is blocked. Use the
change flow, which proves ownership of the new number via OTP before
committing it.

`current_password` is **optional**. If provided it is validated (wrong
password → 401). If omitted the request proceeds without a password check —
this supports OAuth-only and passkey-only users who have no usable password.

> **Security note:** When the user already has a phone number on file, an
> SMS is sent to the **current** number alerting them that a change was
> requested. This gives the real account owner a chance to react if the
> request was not initiated by them.

**Step 1: Request**

```json
POST /api/auth/phone/change/request
{
  "phone_number": "+14155550199",
  "current_password": "currentpassword"
}
```

`current_password` is optional — omit it for OAuth/passkey-only users.
Response includes a `session_token` — keep it for Step 2.

**Step 2: Confirm**

```json
POST /api/auth/phone/change/confirm
{
  "session_token": "pc:3a1b2c4d...",
  "code": "847291"
}
```

On success: new number committed, `is_phone_verified` set to `true`, no
JWT rotation (phone is not a login credential by default).

**Cancel**

```json
POST /api/auth/phone/change/cancel
```

---

### Remove phone number

```json
POST /api/user/me
{ "phone_number": null }
```

Clearing is permitted while the server's `ALLOW_PHONE_CHANGE` setting is on
(the default). With it off the request returns 403
`"Phone number change is not allowed"`. `is_phone_verified` is automatically
reset to `false` whenever the phone number changes.

When the number removed was verified, the account's email address receives a
security notice naming the number by its last four digits.

---

## 6. Passkeys

Passkeys (FIDO2/WebAuthn) let the user log in with Face ID, Touch ID, or
a hardware key — no password required. The user must be logged in to
register one.

### Register a passkey

**Step 1 — Begin**

```http
POST /api/account/passkeys/register/begin
Authorization: Bearer <token>
Origin: https://your-app.example.com
```

Returns a `challenge_id` and a `publicKey` options object to pass to
`navigator.credentials.create()`.

**Step 2 — Complete**

```json
POST /api/account/passkeys/register/complete
{
  "challenge_id": "abc123",
  "credential": { ...WebAuthn response object... },
  "friendly_name": "MacBook Touch ID"
}
```

`friendly_name` is a human-readable label shown in the passkeys list.

---

### List registered passkeys

```
GET /api/account/passkeys
```

Returns all passkeys registered by the current user.

---

### Rename a passkey

```json
POST /api/account/passkeys/<id>
{ "friendly_name": "iPhone Face ID" }
```

---

### Delete a passkey

```
DELETE /api/account/passkeys/<id>
```

---

## 7. Two-Factor Authentication (TOTP)

TOTP lets the user link an authenticator app (Google Authenticator, Authy,
1Password, etc.) as a second factor.

> **Two endpoint groups exist for TOTP.** The `account/totp/*` endpoints below
> are for managing TOTP on a settings page (requires auth). The `auth/totp/*`
> endpoints are for the login page and are covered in
> [TOTP Authentication](mfa_totp.md).

### Check TOTP status

Check `requires_mfa` on the user profile:

```
GET /api/user/me
Authorization: Bearer <access_token>
```

```json
{ "data": { "requires_mfa": true } }
```

`requires_mfa: true` means a second factor (TOTP or SMS) is active on this account.

---

### Set up TOTP

**Step 1 — Generate a secret**

```
POST /api/account/totp/setup
Authorization: Bearer <access_token>
```

Returns a `secret`, a `qr_code` (base64 PNG), and a `uri` for deep linking
into authenticator apps. Display the QR code for the user to scan. The secret
is saved server-side but TOTP is **not active yet**.

**Step 2 — Confirm with first code**

```
POST /api/account/totp/confirm
Authorization: Bearer <access_token>
```

```json
{ "code": "123456" }
```

The user enters the 6-digit code from their app. A valid code proves the app
is correctly linked and activates TOTP on the account. Sets `requires_mfa: true`.

**Response:**

```json
{
  "status": true,
  "data": {
    "is_enabled": true,
    "recovery_codes": [
      "a1b2-c3d4-e5f6",
      "1122-3344-5566",
      "dead-beef-cafe",
      "abcd-ef01-2345",
      "6789-abcd-ef01",
      "f0e1-d2c3-b4a5",
      "9876-5432-1fed",
      "0a1b-2c3d-4e5f"
    ]
  }
}
```

> **Important:** Display the recovery codes immediately and instruct the user to
> store them in a safe place. The plaintext codes are shown **only once** — they
> are stored as bcrypt hashes on the server and cannot be retrieved again in full.

---

### Disable TOTP

```
DELETE /api/account/totp
Authorization: Bearer <access_token>
```

No request body required. TOTP is deactivated immediately. The current session
remains valid; the next password login will return a JWT with no MFA challenge.

---

### View recovery codes (masked)

Show the user which recovery codes they have remaining. Safe to call on a
settings page — codes are masked so they cannot be stolen from a screenshot.

```
GET /api/account/totp/recovery-codes
Authorization: Bearer <access_token>
```

**Response:**

```json
{
  "status": true,
  "data": {
    "remaining": 7,
    "codes": [
      "a1b2-xxxx-xxxx",
      "1122-xxxx-xxxx",
      "dead-xxxx-xxxx",
      "abcd-xxxx-xxxx",
      "6789-xxxx-xxxx",
      "f0e1-xxxx-xxxx",
      "0a1b-xxxx-xxxx"
    ]
  }
}
```

`remaining` is the count of unused codes. Only the first 4 hex characters of
each code are shown — enough for the user to identify which ones they've used.

Returns `400` if TOTP is not enabled on the account.

---

### Regenerate recovery codes

Invalidates all existing recovery codes and generates a fresh set of 8. Requires
a **live TOTP code** from the authenticator app — this prevents an attacker with
a stolen session from silently rotating the codes.

```
POST /api/account/totp/recovery-codes/regenerate
Authorization: Bearer <access_token>
```

```json
{ "code": "482910" }
```

**Response:**

```json
{
  "status": true,
  "data": {
    "is_enabled": true,
    "recovery_codes": [
      "f6e5-d4c3-b2a1",
      "6655-4433-2211",
      "aabb-ccdd-eeff",
      "1234-5678-9abc",
      "def0-1234-5678",
      "9abc-def0-1234",
      "5678-9abc-def0",
      "cafe-babe-feed"
    ]
  }
}
```

Display the new codes and instruct the user to replace any previously saved
codes. Old codes are permanently invalidated.

| Condition | Status |
|---|---|
| Invalid TOTP code | 403 — existing codes unchanged |
| TOTP not enabled | 400 |

---

### Recovery login (lost authenticator device)

When the user can enter their password but **cannot provide a TOTP code**
(lost phone, factory reset, etc.), they can use a recovery code instead.

This is a **public endpoint** — no Bearer token required. The user must first
complete the normal password login to obtain an `mfa_token`.

```
POST /api/auth/totp/recover
```

```json
{
  "mfa_token": "a3f1c9d2...",
  "recovery_code": "a1b2-c3d4-e5f6"
}
```

**Response (success):**

```json
{
  "status": true,
  "data": {
    "access_token": "eyJhbGci...",
    "refresh_token": "eyJhbGci...",
    "user": { "id": 42, "username": "alice", "display_name": "Alice" }
  }
}
```

**Behaviour:**

- The recovery code is **consumed on use** — it cannot be used again.
- An incident is logged (`totp:recovery_used`).
- If the last remaining code is consumed, a notification warns the user to
  generate new codes.
- The `mfa_token` is consumed on use.

**Typical UI flow:**

1. User enters username + password → receives `mfa_token` + `mfa_required: true`
2. User clicks "Lost your authenticator? Use a recovery code"
3. User enters one of their saved recovery codes
4. Frontend calls `POST /api/auth/totp/recover` with `mfa_token` + `recovery_code`
5. On success, store the JWT and redirect to the app

| Condition | Status |
|---|---|
| Invalid `mfa_token` | 401 |
| Invalid or already-used recovery code | 403 |
| Account inactive | 403 |

> **Full TOTP reference:** See [TOTP Authentication](mfa_totp.md) for complete
> endpoint details including standalone TOTP login and all error cases.

---

## 8. Sessions & Devices

### List tracked devices

The framework tracks the devices that have logged into the account.

```
GET /api/user/device
Authorization: Bearer <access_token>
```

Returns device records including `user_agent`, `ip`, `created`, and
`last_seen`. Useful for showing the user "where you're logged in" on a
security settings page.

---

### Revoke all sessions (log out everywhere)

Invalidate every active JWT across all devices. The calling session receives a
fresh token so the user stays logged in — every **other** session is killed.

```
POST /api/auth/sessions/revoke
Authorization: Bearer <access_token>
```

No request body required. Ownership is proven by the authenticated session.
No `current_password` — passwordless accounts (passkey / SMS-OTP) can revoke
sessions too. When `FRESH_AUTH_WINDOW` is enabled server-side, a recent login
is required (see [Step-Up Auth](step_up_auth.md)).

**Response (success):**

```json
{
  "status": true,
  "data": {
    "access_token": "eyJhbGci...",
    "refresh_token": "eyJhbGci..."
  }
}
```

**What happens on the backend:**

1. `auth_key` is rotated — every outstanding JWT signed with the old key is
   immediately invalid.
2. Apps the account authorised through the OAuth server are revoked, and its
   open websockets are closed.
3. A fresh JWT is issued with the new key and returned in the response.
4. An incident `sessions:revoked` is logged.

**Important:** Replace your stored access and refresh tokens with the ones
from this response. The old ones are dead.

| Condition | Status |
|---|---|
| Step-up auth required (stale session, `FRESH_AUTH_WINDOW` enabled) | 440 `reauth_required` |
| Unauthenticated | 401/403 |

Rate-limited: 5 requests per IP per 5 minutes.

> **Note:** Per-device revocation is not supported. This endpoint is
> all-or-nothing. Email change confirm, a password change and a password
> reset also rotate `auth_key`, which has the same "log out everywhere" result.

---

### Register device for push notifications

```
POST /api/account/devices/push/register
Authorization: Bearer <access_token>
```

```json
{
  "device_token": "...",
  "device_id": "unique-device-id",
  "platform": "ios"
}
```

```
POST /api/account/devices/push/unregister
Authorization: Bearer <access_token>
```

```json
{
  "device_token": "...",
  "device_id": "unique-device-id",
  "platform": "ios"
}
```

---

## 9. API Keys

A user can generate a long-lived JWT for programmatic access to the API
on their own behalf (e.g. from a script or automation). This token carries
the user's full permissions and is IP-restricted.

### Generate a personal API key

```json
POST /api/auth/generate_api_key
{
  "allowed_ips": ["203.0.113.0/24"],
  "expire_days": 90
}
```

`allowed_ips` is required. At least one IP or CIDR range must be specified.
`expire_days` defaults to 360, maximum 360.

**Response:**

```json
{
  "status": true,
  "data": {
    "token": "eyJhbGci...",
    "jti": "abc123",
    "expires": 1760000000
  }
}
```

> **Security:** Treat this token like a password. It carries full account
> permissions. Store it securely; do not expose it in client-side code.

---

## 10. Notifications

The user has an inbox of server-generated notifications. These are also
delivered in real-time via WebSocket and device push.

### List unread notifications

```
GET /api/account/notification
```

Returns unread notifications by default.

### List all notifications (including read)

```
GET /api/account/notification?is_unread=false
```

### Mark as read

```json
POST /api/account/notification/<id>
{ "mark_read": true }
```

### Filter by kind

```
GET /api/account/notification?kind=message
```

### Notification shape

```json
{
  "id": 101,
  "created": "2026-03-11T10:00:00Z",
  "title": "Your order shipped",
  "body": "Order #123 is on its way.",
  "kind": "general",
  "data": {},
  "action_url": "/orders/123",
  "is_unread": true
}
```

Real-time delivery comes via WebSocket — listen for `type === "notification"`
in your message handler to show banners without polling.

---

## 11. Notification Preferences

Users can control which notification types they receive and on which channels
(in-app inbox, email, push). Default is **allow** — only suppress when the
user explicitly opts out.

### Get preferences

```
GET /api/account/notification/preferences
Authorization: Bearer <access_token>
```

```json
{
  "status": true,
  "data": {
    "preferences": {
      "*":         { "email": false },
      "message":   { "in_app": true, "email": true,  "push": true  },
      "marketing": { "in_app": true, "email": false, "push": false }
    },
    "kinds": [
      { "kind": "general", "label": "General", "description": "Messages from this service", "channels": null },
      { "kind": "billing", "label": "Billing", "description": "Invoices and receipts", "channels": ["email", "in_app"] }
    ],
    "channels": ["email", "in_app", "push"]
  }
}
```

An empty `preferences` dict means everything is on (default).

| Field | Description |
|---|---|
| `preferences` | The user's stored opt-outs, `{kind: {channel: bool}}`. Only explicitly set values appear. |
| `kinds` | The kinds the server registered, **in registration order** (render them in this order). `channels: null` means the kind can be sent on every channel; a list names the channels it is sent on. `general` is always present. |
| `channels` | The valid channel names, sorted alphabetically. |

`preferences` may contain kinds that are not in `kinds` (older or
project-specific kinds) — they are still enforced.

### Master switch — the `"*"` kind

`"*"` is a reserved kind meaning **all kinds** on a channel:

- `"*": { "email": false }` turns email off for **every** kind, including kinds
  set to `true` individually. Master off always wins.
- `"*": { "email": true }` (or no `"*"` entry) turns nothing on by itself — each
  kind's own setting still applies, so a kind set to `false` stays off.
- It only affects the channels it names; `{"*": {"email": false}}` leaves
  in-app and push untouched.
- Transactional mail (password reset, verification, etc.) is never suppressed.

Turning the master back on does not erase per-kind choices: send
`{"*": {"email": true}}` and the user's previous per-kind settings take effect
again.

### Update preferences

Partial update — only the keys present in the request body are changed.

```
POST /api/account/notification/preferences
Authorization: Bearer <access_token>
```

```json
{
  "preferences": {
    "marketing": { "email": false, "push": false }
  }
}
```

Response returns the full current preferences after merging.

**Validation rules:**
- `preferences` must be a dict — 400 if not
- Each kind value must be a dict of channel booleans — 400 if not
- Valid channels: `in_app`, `email`, `push` — unknown channels are ignored
- Kind keys are free-form strings (projects define their own kinds, max 64 chars)
- `"*"` is accepted as a kind and stored as the master switch (see above)

```json
{ "preferences": { "*": { "email": false } } }
```

### Enforcement

Preferences are enforced in all three delivery paths:

| Channel | Enforcement point |
|---|---|
| In-app inbox | `Notification.send()` checks before creating the record |
| Email | `send_template_email()` checks when caller passes `kind=` |
| Push | `push_notification()` checks when caller passes `kind=` |

System / transactional emails (password reset, email verification, magic login,
deactivation confirmation) never pass a `kind` and are therefore **never
suppressed** by preferences.

---

## 12. Username Change

Change the authenticated user's username. Ownership is proven by the
authenticated session. No `current_password` is accepted or required —
passwordless accounts (passkey / SMS-OTP) can change their username too.
When `FRESH_AUTH_WINDOW` is enabled server-side, a recent login is required
(see [Step-Up Auth](step_up_auth.md)).

```
POST /api/auth/username/change
Authorization: Bearer <access_token>
```

```json
{
  "username": "new_username"
}
```

```json
{
  "status": true,
  "data": { "username": "new_username" }
}
```

**Behaviour:**
- Username is lowercased and trimmed before any check
- Validates via `content_guard` (blocked content rejected)
- Uniqueness checked (400 if taken)
- Same-as-current rejected (400)
- No `auth_key` rotation — existing session continues

**Error cases:**

| Condition | Status |
|---|---|
| Step-up auth required (stale session, `FRESH_AUTH_WINDOW` enabled) | 440 `reauth_required` |
| Username taken | 400 |
| Same as current | 400 |
| Invalid content (content guard) | 400 |
| `ALLOW_USERNAME_CHANGE = False` | 403 |
| Unauthenticated | 401/403 |

---

## 13. Linked OAuth Accounts

View and manage OAuth provider connections linked to the account. Useful for a
"Connected accounts" section on a settings page.

### List connections

```
GET /api/account/oauth_connection
Authorization: Bearer <access_token>
```

```json
{
  "status": true,
  "count": 2,
  "results": [
    {
      "id": 7,
      "provider": "google",
      "email": "alice@gmail.com",
      "is_active": true,
      "created": "2026-01-10T09:00:00Z"
    },
    {
      "id": 12,
      "provider": "github",
      "email": "alice@users.noreply.github.com",
      "is_active": true,
      "created": "2026-02-05T14:30:00Z"
    }
  ]
}
```

Only the authenticated user's own connections are returned — the `owner` filter
is enforced server-side.

### Unlink a connection

```
DELETE /api/account/oauth_connection/<id>
Authorization: Bearer <access_token>
```

**Success:**

```json
{ "status": true }
```

**Lockout guard:** If the user has no usable password and this is their only
active OAuth connection, the unlink is blocked — the user would have no way to
log in:

```json
{
  "status": false,
  "code": 400,
  "error": "Cannot unlink your only login method. Set a password first."
}
```

| Condition | Status |
|---|---|
| Success | 200 |
| Last connection + no password | 400 |
| Connection not found or not owned | 404 |

`manage_users` admins bypass the lockout guard.

> **Linking a new provider** does not require a separate endpoint — the user
> goes through the normal OAuth login flow (`GET /api/account/oauth/<provider>/begin`)
> while already logged in and the connection is created automatically.

---

## 14. Account Deactivation and Closure

Self-service account deactivation via a two-step email confirmation flow. By
default, confirmation calls `pii_anonymize()` directly, which anonymises all
PII (username, email, phone, display name, DOB, metadata), rotates `auth_key`
(invalidating all JWTs), deletes passkeys, registered push devices, TOTP
secrets, OAuth connections, per-user API keys, OAuth grants and authorization
codes, detaches reference-mode group API keys, disables and detaches
identity-override group API keys, and sets `is_active = False`. After closure,
passkey login fails with
the same generic error as an unknown passkey. A deployment that
configures `ACCOUNT_CLOSURE_HANDLER` runs its own cleanup first and calls
`pii_anonymize()` itself as the last step — either way the end state is the
same. The user row is preserved for FK integrity and audit trail — this is not
a hard delete.

OAuth-only users (no password set) are fully supported — the email confirmation
link is sufficient proof of ownership.

### Immediate in-app closure

Use this endpoint after the person confirms the destructive action in the app:

```http
POST /api/account/close
Authorization: Bearer <interactive_session_token>
Content-Type: application/json
```

Read `has_password` from `GET /api/user/me` to choose the re-authentication
flow. When it is `true`, require and send `current_password`. When it is
`false`, omit `current_password`; the interactive session must instead have a
successful sign-in within the configured fresh-auth window.

Password accounts send their current password:

```json
{ "current_password": "current password" }
```

Passwordless accounts send `{}`. Their session must carry an `auth_time` from
the last 10 minutes by default. This check is always applied to immediate
closure and is independent of `FRESH_AUTH_ENFORCE`. User API keys, group API
keys, group tokens and OAuth grant tokens are rejected; only an interactive
user session can close its account.

Success returns:

```json
{ "status": true, "message": "Your account has been deleted." }
```

An incorrect or missing password returns 400 `Incorrect password`. A stale or
legacy passwordless session returns 400 `Sign in again to delete your account`.
The endpoint uses the same closure service, `account:deactivated` incident,
five-per-five-minute IP limit and `ALLOW_SELF_DEACTIVATION` switch as the email
flow. A wrong password also consumes the normal per-account login attempt
budget.

Before local OAuth rows are removed, the closure service collects refresh
tokens from active Sign in with Apple connections. After closure has landed it
asks Apple to revoke each token. Apple failure is recorded but does not undo a
completed local erasure.

### Step 1 — Request deactivation

```
POST /api/account/deactivate
Authorization: Bearer <access_token>
```

No request body required. Returns 200 and sends a confirmation email containing
a server-resolved link with a `dv:` token (15-minute TTL, single-use):
`{BASE_URL}/api/account/deactivate/confirm?token=dv:...`.

Since #3257 that link opens a **confirmation page** the framework serves — the
flow used to have no page at all, so the link landed on the ordinary login form
and the deactivation could not be completed. The page states the consequence
plainly and closes nothing; its button performs Step 2 below. Opening,
prefetching or scanning the URL leaves the account active.

```json
{
  "status": true,
  "message": "A confirmation email has been sent. Follow the link to complete deactivation."
}
```

Rate-limited: 5 requests per IP per 5 minutes.

### Step 2 — Confirm deactivation

```
POST /api/account/deactivate/confirm
```

```json
{ "token": "dv:4e6f..." }
```

Public endpoint — the token is the credential (no Bearer token required).

```json
{
  "status": true,
  "message": "Your account has been deactivated."
}
```

**What happens on the backend:**

1. Token is validated (single-use, expiry, correct kind)
2. An `account:deactivated` incident is logged while the username is still readable
3. The closure runs — all PII cleared, `auth_key` rotated, account disabled.
   A deployment that sets `ACCOUNT_CLOSURE_HANDLER` runs its own cleanup here
   first; either way the account ends up anonymised
4. All active JWTs are immediately invalid

**Important:** After a successful confirm, clear all stored tokens on the client.
Any subsequent API call with the old JWT will return 401.

Rate-limited: 10 requests per IP per hour.

**Error cases:**

| Condition | Status |
|---|---|
| Already inactive | 200 (idempotent, no double-anonymise) |
| Token expired (>15 min) | 400 |
| Token already used | 400 |
| Wrong token kind (e.g. `pr:` or `ml:`) | 400 |
| Missing token | 400 |
| `ALLOW_SELF_DEACTIVATION = False` | 403 |
| Unauthenticated request to Step 1 | 401/403 |
| Rate limit exceeded | 429 + `Retry-After` header |
| Deployment's closure handler failed | 400 — **retryable, see below** |

**The retryable failure case.** If the deployment configures
`ACCOUNT_CLOSURE_HANDLER` and that handler fails, confirm returns 400 with a
generic "Account closure could not be completed. Please restart deactivation."
The account is **still active and fully usable** — nothing was anonymised.

The token is spent either way (it is consumed at validation, before the handler
runs), so there is no point re-posting it — that returns "Token already used".
Recovery is to start over at Step 1 and get a fresh token. Treat this like any
other retryable error in the UI: keep the user signed in and offer "try again",
not "your account is in a broken state".

**Settings:**

| Setting | Default | Purpose |
|---|---|---|
| `DEACTIVATE_TOKEN_TTL` | `900` | Seconds until confirmation token expires |
| `ALLOW_SELF_DEACTIVATION` | `True` | Feature flag — set `False` to disable entirely |
| `ACCOUNT_CLOSURE_HANDLER` | `None` | Backend-only. Dotted path to a product callable that owns closure; unset, the framework anonymises directly |
| `ACCOUNT_CLOSE_REAUTH_WINDOW` | `600` | Maximum age in seconds of a passwordless session's `auth_time` for immediate closure |

**Email template:** Django-MOJO ships `account_deactivate_confirm`. Its context
variables are `token_url` (the resolved frontend link) and `user`. Override the
database template when a deployment needs different branding or routing.

---

## 15. Security Events

A lightweight, user-scoped feed of auth-relevant audit events. No special
permission required — a user can only see their own events, and history is
private to the authenticated user. Useful for a "Recent security activity" card
on a settings or dashboard page.

```
GET /api/account/security-events
Authorization: Bearer <access_token>
```

**Sign-ins appear here.** Every real authentication — password, magic link,
OAuth, passkey, MFA finish, invite, forced-password, and the group-token
handoff exchange — writes one `login` row for the account whose credentials
were verified. Denied and re-issued paths write nothing: a bad password, a
geofence block, an unfinished MFA challenge, a silent token refresh, the JWT
re-issued by `POST /api/auth/sessions/revoke`, and the one re-issued by an
email-change confirmation all leave the feed unchanged.

A `login` row is attributed to a brand only when the sign-in request carried
that brand's context (`group` / `group_uuid`) **and** the verified user is an
active direct member of it. Naming a brand the user does not belong to never
fails the sign-in — the row is simply filed unattributed.

### Query parameters

| Param | Default | Notes |
|---|---|---|
| `size` | 25 | Max results; hard cap 100 |
| `dr_start` | — | ISO date range start (inclusive) |
| `dr_end` | — | ISO date range end (inclusive) |
| `group` | — | Scope the feed to one brand (group id). See below |
| `group_uuid` | — | Same, by group UUID |

### Brand scoping

Passing `group` or `group_uuid` narrows the feed to one brand. The visibility
matrix is:

| Row | No `group` | With `group=<brand>` |
|---|---|---|
| Your rows attributed to that brand | shown | **shown** |
| Your rows attributed to another brand | shown | hidden |
| Your account-global email-change rows (today: `email_change:confirmed`) | shown | **shown** — the address moved for the whole account |
| Your rows with no brand attribution (a request that carried no brand context) | shown | hidden |
| Rows written before brand markers existed | shown | hidden |
| Anyone else's rows | never | never |

Notes:

- **With no `group`, nothing changes** — the feed is owner-wide exactly as before.
- **Send the brand context on the originating request** if you want request-time
  rows (`email_change:requested`, `email_change:send_failed`) to appear on a
  brand page. A row can only be attributed to a brand the user is an active
  direct member of; without that it is filed unattributed and appears in the
  owner-wide view only.
- A row whose brand was later deleted does **not** become account-global; it
  stays out of every brand-scoped view.

### Response

```json
{
  "status": true,
  "count": 4,
  "results": [
    {
      "created": "2026-04-01T10:00:00Z",
      "kind": "invalid_password",
      "summary": "Failed login — incorrect password",
      "ip": "203.0.113.5"
    },
    {
      "created": "2026-04-01T09:55:00Z",
      "kind": "login",
      "summary": "Successful login",
      "ip": "203.0.113.5"
    }
  ]
}
```

Only `created`, `kind`, `summary`, and `ip` are returned. Internal fields
(`details`, `title`, `metadata`, `level`, etc.) are **never** exposed.

### Event kind → summary mapping

The `summary` field is a human-readable label derived from `kind`. Use these to
build icons, colours, or groupings in your UI.

| `kind` | `summary` |
|---|---|
| `login` | Successful login |
| `login:unknown` | Login attempt with unknown account |
| `invalid_password` | Failed login — incorrect password |
| `password_reset` | Password reset requested |
| `totp:confirm_failed` | TOTP setup — invalid confirmation code |
| `totp:login_failed` | Failed login — incorrect TOTP code |
| `totp:login_unknown` | TOTP login attempt with unknown account |
| `totp:recovery_used` | TOTP recovery code used |
| `email_change:requested` | Email change requested |
| `email_change:requested_code` | Email change requested (code flow) |
| `email_change:confirmed` | Email address changed |
| `email_change:send_failed` | Email change — confirmation message was not accepted for delivery |
| `email_change:notice_failed` | Email change — notice to the previous address was not accepted for delivery |
| `email_change:cancelled` | Email change cancelled |
| `email_change:invalid` | Email change — invalid token |
| `email_change:expired` | Email change — expired token |
| `email_verify:confirmed` | Email address verified |
| `email_verify:confirmed_code` | Email address verified via code |
| `phone_change:requested` | Phone number change requested |
| `phone_change:confirmed` | Phone number changed |
| `phone_change:cancelled` | Phone number change cancelled |
| `phone_verify:confirmed` | Phone number verified |
| `username:changed` | Username changed |
| `oauth` | Signed in with social account |
| `passkey:login_failed` | Failed passkey login |
| `account:deactivated` | Account deactivated |
| `account:deactivate_requested` | Account deactivation requested |
| `sessions:revoked` | All sessions revoked |
| `sessions:logout` | Browser sign-out requested |

Unknown `kind` values fall back to the `kind` string itself as the summary
(forward-compatible — new event types work without a client update).

### UI tips

- **Red / warning** — `invalid_password`, `totp:login_failed`, `passkey:login_failed`
- **Green / success** — `login`, `oauth`, `email_verify:confirmed`, `phone_verify:confirmed`
- **Neutral / info** — everything else (changes, requests, resets), including
  `sessions:logout`
- Show `ip` with a "not you?" prompt linking to the session revoke flow

### Sign out this session

```
POST /api/auth/session/revoke
Authorization: Bearer <access_token>
```

or, when the access token has expired, with **no** `Authorization` header:

```
POST /api/auth/session/revoke
{"refresh_token": "<refresh_token>"}
```

```json
{ "status": true, "data": { "revoked": true } }
```

Ends the calling session on the server and nothing else: its access and
refresh tokens (and every pair refreshed from them) are refused, and its open
websockets are closed with reason `session_revoked`. The account's other
sessions, per-user API keys and OAuth connections keep working. Writes one
`sessions:logout` row to the caller's history.

- `revoked: false` — the tokens predate session ids, or another call revoked
  them first. A pre-upgrade session can be revoked after one refresh.
- A repeat call with the revoked token is a `401`: already signed out.
- Per-user API keys and group API keys get `403`; OAuth-server tokens and
  anonymous calls are refused. A `refresh_token` of another account than the
  attached bearer is `403`.
- Not geofenced and not step-up gated: signing out always works.

Clear local credentials regardless of the answer.

### Record a browser sign-out

```
POST /api/account/security-events/logout
Authorization: Bearer <access_token>
```

Optional body: `group` or `group_uuid`, to attribute the row to one brand.
Nothing else in the body is read — a `uid`, `category`, `title`, `details` or
`source_ip` you send is ignored.

```json
{ "status": true, "data": { "recorded": true } }
```

**This is audit only — it is not a logout.** It writes one `sessions:logout`
row to the caller's own history and does nothing else. It does **not**:

- revoke or invalidate any token, on this device or another one
- rotate `auth_key`
- update `last_login`
- end a session anywhere

A JWT already copied elsewhere keeps working. To end this session on the
server, use [`POST /api/auth/session/revoke`](#sign-out-this-session) (it
writes the same row, so do not call both); to invalidate every session, use
`POST /api/auth/sessions/revoke`.

**Clear your own credentials regardless of the response.** The local sign-out
must never depend on this call succeeding — fire it, then clear storage.

The response is always `200`. `recorded: false` means no row was written:
either the named brand is unusable (deactivated, or the user is not an active
direct member of it) or the best-effort write failed. Neither is a failed
sign-out, and neither files a permission-denied event.

Accepted credentials: a current JWT session, and an OAuth grant holding the
`api` scope (the same equivalence every `Bearer` endpoint gives it). Refused:
an ApiKey (`Authorization: apikey …`) and a confined `GroupScopedToken`
(`Authorization: grouptoken …`) — both are bearer secrets held by software, not
a browser signing out. Unauthenticated calls are refused.

Rate limited per IP (30/min) and per browser (10 per 5 minutes).

---

## 16. Files

Users can upload and manage their own files — documents, images, and other
attachments.

### List own files

```
GET /api/fileman/file?sort=-created
```

Filter by type, status, or search term:

```
GET /api/fileman/file?content_type=image/jpeg
GET /api/fileman/file?upload_status=completed
GET /api/fileman/file?search=report
```

---

### Upload a file

Follow the initiated upload flow described in [Avatar](#2-avatar) but
without the final profile-update step:

1. `POST /api/fileman/upload/initiate` — get file record + upload URL
2. Upload to the returned URL (S3 presigned PUT or direct token POST)
3. `POST /api/fileman/file/<id>` with `{ "action": "mark_as_completed" }`

---

### View a file

```
GET /api/fileman/file/<id>
```

Returns the file record including `url`, `thumbnail` (for images), and
`renditions`.

---

### Update file metadata

```json
POST /api/fileman/file/<id>
{
  "is_public": true,
  "metadata": {"tags": ["invoice", "2026"]}
}
```

---

### Delete a file

```
DELETE /api/fileman/file/<id>
```

Deletes the database record and the underlying file from storage, including
all renditions (thumbnails, previews, etc.).

---

### File upload status values

| Status | Meaning |
|---|---|
| `pending` | Record created, upload not started |
| `uploading` | Transfer in progress |
| `completed` | Stored successfully |
| `failed` | Upload failed |
| `expired` | Upload token expired — initiate a new upload |

---

### Encrypted / sensitive files (FileVault)

For files that need AES-256-GCM encryption at rest — contracts, ID
documents, financial records — use the FileVault API.

```json
POST /api/filevault/file/upload   (multipart/form-data)
  file=@document.pdf
  name=Q4 Contract
  description=Signed copy
  password=optional-extra-password
```

Download via a time-limited, IP-bound token:

```json
POST /api/filevault/file/<id>/unlock
{ "ttl": 300 }
```

Then `GET /api/filevault/file/download/<token>`.

Uploading needs active membership of the request's group.

See [FileVault docs](../filevault/README.md) for the full reference.

---

## 17. Activity Log

The framework writes an audit log entry for significant account events.
These are readable by the user themselves as a "recent activity" feed.

> **Note:** Log access requires the `view_logs` permission. Whether your
> deployment grants this to ordinary users is a product decision. The
> endpoints below are available when it is granted.

### List own activity

```
GET /api/logs?uid=<me>&sort=-created&size=50
```

Filter by kind prefix to show specific categories:

```
GET /api/logs?uid=<me>&kind__startswith=email:
GET /api/logs?uid=<me>&kind__startswith=password
GET /api/logs?uid=<me>&kind__startswith=login
```

### Common audit kinds for user self-management

| `kind` | Meaning |
|---|---|
| `email:changed` | Email address was changed |
| `email_verify:confirmed` | Email address was verified |
| `email_verify:confirmed_code` | Email verified via OTP code |
| `email_change:requested` | Email change was requested |
| `email_change:confirmed` | Email address was changed and verified |
| `email_change:send_failed` | The confirmation message was not accepted for delivery |
| `email_change:notice_failed` | The notice to the previous address was not accepted for delivery |
| `email_change:cancelled` | Pending email change was cancelled |
| `phone:changed` | Phone number was changed |
| `phone_verify:confirmed` | Phone number was verified |
| `phone_change:requested` | Phone change was requested |
| `username:changed` | Username was updated |
| `invalid_password` | Failed login or bad current-password attempt |
| `password_reset` | Password reset was completed |

### Date range

```
GET /api/logs?uid=<me>&dr_start=2026-01-01&dr_end=2026-01-31
```

---

## 18. QR Codes

Generate a QR code for any string — useful for sharing profile links,
transfer codes, tickets, or MFA setup (see TOTP above).

```
GET /api/qrcode?data=https://app.example.com/profile/42&format=png&size=256
```

Or via POST for more options:

```json
POST /api/qrcode
{
  "data": "https://app.example.com/profile/42",
  "format": "base64",
  "base64_format": "svg",
  "size": 256,
  "color": "#0D9488",
  "background": "#FFFFFF"
}
```

**Formats:**

| `format` | Response |
|---|---|
| `png` (default) | Raw PNG image bytes |
| `svg` | Raw SVG text |
| `base64` | JSON with `data` field containing base64-encoded image |

Use `format=base64` when you need to embed the QR in a JSON API response
or store it server-side. Use `png` or `svg` when serving it directly to a
browser `<img>` tag or file download.

**Logo overlay:**

Pass a base64-encoded image in `logo` to center it over the QR code (e.g.
your app icon). `logo_scale` controls how much of the QR the logo covers
(default `0.2` = 20%).

```json
{
  "data": "https://app.example.com/profile/42",
  "format": "base64",
  "logo": "<base64-encoded-png>",
  "logo_scale": 0.2
}
```

---

## 19. Realtime Events Reference

Subscribe to these WebSocket events to update the UI without polling when
account state changes — including when the change happens in another tab
or on another device.

| Event | Fires after |
|---|---|
| `account:email:verified` | Email verified (any confirm POST — code, verify-only token, or verify-and-login). The link *landing* does not fire it: opening it verifies nothing |
| `account:email:changed` | Email change committed |
| `account:phone:verified` | Phone number verified |
| `notification` | New notification created server-side |

### Handling `account:email:changed`

This event signals that `auth_key` was rotated — all existing JWTs are now
invalid. On receiving it, redirect to login with a message:

```
"Your email address was updated. Please sign in again."
```

### Handling `account:email:verified` and `account:phone:verified`

These signal that a verification step completed in another tab or device.
Refresh the user profile to pick up the updated `is_email_verified` or
`is_phone_verified` flag and dismiss any verification prompts.

---

## Quick Reference — Self-Service Endpoint Summary

| Action | Method | Endpoint | Auth |
|---|---|---|---|
| Get own profile | GET | `/api/user/me` | Required |
| Update own profile | POST | `/api/user/me` | Required |
| Upload avatar (initiate) | POST | `/api/fileman/upload/initiate` | Required |
| Confirm upload | POST | `/api/fileman/file/<id>` | Required |
| Set avatar on profile | POST | `/api/user/me` | Required |
| Change password | POST | `/api/user/me` | Required |
| Forgot password (send) | POST | `/api/auth/forgot` | Public |
| Reset password (code) | POST | `/api/auth/password/reset/code` | Public |
| Reset password (token) | POST | `/api/auth/password/reset/token` | Public |
| Send email verify (code) | POST | `/api/auth/verify/email/send` | Required |
| Confirm email verify (code) | POST | `/api/auth/verify/email/confirm` | Required |
| Confirm email verify (link) | GET | `/api/auth/verify/email/confirm` | Public |
| Request email change | POST | `/api/auth/email/change/request` | Required |
| Confirm email change (code) | POST | `/api/auth/email/change/confirm` | Required |
| Confirm email change (link, returns JWT) | POST/GET | `/api/auth/email/change/confirm` | Public |
| Confirm email change (link, no session) | POST | `/api/auth/email/change/apply` | Public |
| Cancel email change | POST | `/api/auth/email/change/cancel` | Required |
| Set phone number (first time) | POST | `/api/user/me` | Required |
| Send phone verify | POST | `/api/auth/verify/phone/send` | Required |
| Confirm phone verify | POST | `/api/auth/verify/phone/confirm` | Required |
| Request phone change | POST | `/api/auth/phone/change/request` | Required |
| Confirm phone change | POST | `/api/auth/phone/change/confirm` | Required |
| Cancel phone change | POST | `/api/auth/phone/change/cancel` | Required |
| Begin passkey registration | POST | `/api/account/passkeys/register/begin` | Required |
| Complete passkey registration | POST | `/api/account/passkeys/register/complete` | Required |
| List passkeys | GET | `/api/account/passkeys` | Required |
| Rename a passkey | POST | `/api/account/passkeys/<id>` | Required |
| Delete passkey | DELETE | `/api/account/passkeys/<id>` | Required |
| Setup TOTP (get QR code) | POST | `/api/account/totp/setup` | Required |
| Confirm TOTP (activate) | POST | `/api/account/totp/confirm` | Required |
| View TOTP recovery codes | GET | `/api/account/totp/recovery-codes` | Required |
| Regenerate recovery codes | POST | `/api/account/totp/recovery-codes/regenerate` | Required |
| Recovery login (lost device) | POST | `/api/auth/totp/recover` | Public |
| Disable TOTP | DELETE | `/api/account/totp` | Required |
| Sign out this session | POST | `/api/auth/session/revoke` | This session's access token, or its `refresh_token` in the body |
| Revoke all sessions | POST | `/api/auth/sessions/revoke` | Required |
| List devices | GET | `/api/user/device` | Required |
| Register push device | POST | `/api/account/devices/push/register` | Required |
| Unregister push device | POST | `/api/account/devices/push/unregister` | Required |
| Generate personal API key | POST | `/api/auth/generate_api_key` | Required |
| List notifications | GET | `/api/account/notification` | Required |
| Mark notification read | POST | `/api/account/notification/<id>` | Required |
| Get notification preferences | GET | `/api/account/notification/preferences` | Required |
| Update notification preferences | POST | `/api/account/notification/preferences` | Required |
| Change username | POST | `/api/auth/username/change` | Required |
| List OAuth connections | GET | `/api/account/oauth_connection` | Required |
| Unlink OAuth connection | DELETE | `/api/account/oauth_connection/<id>` | Required |
| Request account deactivation | POST | `/api/account/deactivate` | Required |
| Confirm account deactivation | POST | `/api/account/deactivate/confirm` | Public |
| Close account immediately | POST | `/api/account/close` | Interactive user session |
| View security events | GET | `/api/account/security-events` | Required |
| Record a browser sign-out (audit only) | POST | `/api/account/security-events/logout` | Required |
| List own files | GET | `/api/fileman/file` | Required |
| Delete own file | DELETE | `/api/fileman/file/<id>` | Required |
| Upload encrypted file | POST | `/api/filevault/file/upload` | Required + group membership |
| Download encrypted file (get token) | POST | `/api/filevault/file/<id>/unlock` | Required |
| View own activity log | GET | `/api/logs` | Required + `view_logs` |
| Generate QR code | GET/POST | `/api/qrcode` | Public |
| Generate vCard QR code | POST | `/api/qrcode/vcard` | Public |
