# API Keys & Auth Tokens — REST API Reference

## Overview

MOJO provides two ways to authenticate programmatic access:

| | **API Keys** (recommended) | **User Auth Tokens** |
|---|---|---|
| **Endpoint** | `POST /api/group/apikey` | `POST /api/auth/generate_api_key` |
| **Scope** | Group-scoped with explicit permissions | User's full system-level permissions |
| **Header** | `Authorization: apikey <token>` | `Authorization: bearer <token>` |
| **Use case** | External services, bots, integrations | Server acting as a specific user |
| **Permissions** | Only what you grant in `permissions` dict | Everything the user can do |
| **IP restriction** | No | Optional (`allowed_ips`) |

**Use API Keys** for external integrations and services. They follow least-privilege — only the permissions you explicitly grant are allowed, and access is confined to a single group.

**Use Auth Tokens** only when you need to act as a specific user with their full permissions (e.g., a backend service performing user-level operations).

---

## API Keys (Group-Scoped)

### Create an API Key

**POST** `/api/group/apikey`

Requires `manage_group`, `manage_groups`, or the combined `groups` permission (global or member-level), in the group the key is for. Without it you get `403` and no key is created.

```json
{
  "group": 42,
  "name": "Mobile App v2",
  "permissions": {"view_orders": true, "create_orders": true}
}
```

| Field | Required | Description |
|---|---|---|
| `group` | Yes | Group ID the key is scoped to |
| `name` | Yes | Descriptive name for the key |
| `permissions` | No | JSON **object** of granted permissions (default: empty). Must be a real object — any other shape, including a JSON-encoded string, is rejected with `400` |
| `limits` | No | Positive per-key hard limits: `{endpoint_key: {"limit": N, "window": minutes}}`; use `"api"` for the global dispatcher ceiling |

**Moving a key** to another group (`{"group": <new group id>}` on
`POST /api/group/apikey/<id>`) needs that permission in both groups. You must
also be allowed to give, in the new group, every protected permission the key
holds, so such a key is usually moved by a platform administrator.
Otherwise you get `403` and the key stays where it was.

Six permissions are protected from ordinary group administrators:
`geoip_sync`, `dnsman_acme_federation`, `edge_node`, `mojosec_ingest`,
`admin_compliance`, and `admin_verify`. On the normal member assignment path
each requires its corresponding global `sys.*` grant; a platform
`manage_users` / `manage_groups` administrator can also provision them through
the global key-admin override. A member-level manager can neither grant nor
revoke them, so hide them from tenant permission editors. Do not present them
as routine tenant permission toggles. The first four authorize fleet-wide
federation, private edge material, or host-security ingestion rather than
tenant CRUD; `admin_compliance` and `admin_verify` let a key write a group's
protected settings. A key that acts as a member never writes protected
settings, whatever it carries. The
ACME hub additionally accepts only an active project's ApiKey carrying
`dnsman_acme_federation` — JWT users and group tokens cannot call it. See
[dnsman](../dnsman/README.md#acme-delegation-hub-optional) and
[MojoSec ingestion](../security/mojosec.md).

**Response:**

```json
{
  "status": true,
  "data": {
    "id": 7,
    "name": "Mobile App v2",
    "token": "aB3kR9...48chars",
    "is_active": true,
    "permissions": {"view_orders": true, "create_orders": true}
  }
}
```

> **The token is not "shown once" — but you have to ask for it.** It is stored encrypted server-side and stays retrievable through the `token` graph:
>
> ```
> GET /api/group/apikey/<id>?graph=token
> ```
>
> ```json
> {
>   "status": true,
>   "graph": "token",
>   "data": { "id": 7, "name": "Mobile App v2", "token": "aB3kR9...48chars", "is_active": true }
> }
> ```
>
> Ordinary reads never carry the secret: `GET /api/group/apikey` (list), `GET /api/group/apikey/<id>` (detail) and `GET /api/group/apikey/me` all omit `token` unless you pass `?graph=token`.
>
> **The list endpoint honors it too.** `GET /api/group/apikey?graph=token` returns a live token for every key in the group in one response — so this is a bulk credential read, not a per-key one. The opt-in changes *where the secret travels*, not *who may ask for it*: it is open to the same `manage_group` / `manage_groups` / `groups` holders as any other read, and every returned token is audited server-side. Read access to a group's API keys remains equivalent to holding those keys — grant it accordingly.
>
> **Watch the spelling.** `token` is not a common graph name, so an unrecognized name like `?graph=tokens` is refused with `400` rather than silently falling back to the default graph — see [Graphs → Unknown graph names](../core/graphs.md#unknown-graph-names-fall-back-or-refuse).

### Acting as a Member — `user` and `override_user`

A key can name the member it acts as. Both fields are writable on
`POST /api/group/apikey` and `POST /api/group/apikey/<id>`, and both appear in
the `default` and `me` graphs (`user` is nested using the User `basic` graph —
id, display name, username, activity flags and avatar; no email, phone,
permissions, or superuser flag).

| Field | Type | Meaning |
|---|---|---|
| `user` | user id, or `null` to clear | The member this key acts as |
| `override_user` | bool, default `false` | `false`: the link is a **reference** — it changes who your writes are attributed to, nothing else. `true`: the key **assumes** that member, and permissions come from their group membership. |

`user_id` is accepted as another name for `user` and follows the same rules.

```http
POST /api/group/apikey/42
Content-Type: application/json

{"user": 137, "override_user": true}
```

**Constraints** (403 if violated):

- The target must be an **active member of the key's own group** — not a parent
  group, not another tenant.
- The target must **not** be a superuser.
- You need key-management permissions (`manage_group` / `manage_members` /
  `manage_users` / `manage_groups`, or the global equivalents). That is enough
  to link a member as a **reference** (`override_user: false`).
- **Switching `override_user` on needs more.** You must be the linked member
  yourself, or a platform administrator (global `manage_users` or
  `manage_groups`), signed in with your own session. A group manager cannot
  make a key assume another member, and a per-user API key cannot do it at
  all, not even for its own user.
- On a key that already has `override_user` on, changing `user` to someone
  else needs the same authority for the new member. A refused request leaves
  the key as it was.
- `override_user: true` requires a linked `user`. Clearing `user` also clears
  `override_user`.
- A key with a linked `user` cannot be moved to a `group` that member is not
  an active direct member of.

Anyone who can manage the key can still switch `override_user` off, clear
`user`, deactivate, revoke or delete it.

**The token of a key that assumes a member** is returned only to that member
or a platform administrator. For anyone else `?graph=token` answers `200` with
`"token": null` (a list returns `null` for those keys and the token for the
others), and the admin `rotate` action answers `403`. Treat `null` as "you may
not read this token", not as "this key has no token". The response to the
request that created the key still carries its token.

**Who issued it.** Four read-only fields, in the `default`, `token` and `me`
graphs:

| Field | Meaning |
|---|---|
| `user_linked_by` | The user who linked the current member (User `basic` graph), or `null` |
| `user_linked_at` | When |
| `override_enabled_by` | The user who switched `override_user` on, or `null` |
| `override_enabled_at` | When |

They are set by the server and ignored when posted. They are `null` on keys
linked before these fields existed and on keys the server created itself.

**What an override key can and cannot do.** It can do the member's ordinary
work, bounded by the key's group. It **cannot**:

- reach any group the key itself doesn't belong to, even if the member does;
- use `sys.*` permissions;
- change the member's credentials — registering a passkey, generating a user
  auth token, setting up or disabling TOTP, changing the email, phone,
  username, or revoking sessions all return **403** for a key-authenticated
  request. This is deliberate: it keeps *deleting the key* sufficient to end
  the access.
- edit `User` records via `/api/user/<id>`.

If the linked member is deactivated, the key stops working and returns the same
`"API key is inactive"` error as a disabled key.

### Using an API Key

```
Authorization: apikey <token>
```

The key's group is automatically set on the request. Only permissions in the key's `permissions` dict are allowed. System-level permissions (`sys.*`) are always denied.

### Rate limits and observation

ApiKeys are unlimited on ordinary API throughput gates by default. A normal
`rate_limit` endpoint automatically skips its consumer IP/device budget for an
ApiKey; you do not need a per-endpoint `apikey_bypass` option. This supports
services that fan thousands of end-user operations through one key and one
shared egress address.

Positive `limits` entries opt that individual key into a hard ceiling. Windows
are minutes:

```json
{
  "limits": {
    "orders": {"limit": 500, "window": 1},
    "api": {"limit": 5000, "window": 1}
  }
}
```

The `orders` entry applies to a decorator whose bucket key is `orders`; `api`
applies globally. Two keys in the same group never share these counters.
Security-sensitive, credential, expensive, and write-amplifying endpoints use
strict limits and can still return 429 even when the key has no explicit
entry. Always honor `Retry-After` as described in
[Rate Limits & Required Client Backoff](../security/rate_limits.md).

Unlimited keys remain observable. The server records bounded non-blocking
threshold Events and five-minute concentration data identified by ApiKey id.
These flag traffic for operator review; they do not automatically disable the
key and are not proof of abuse. Raw tokens are never included in that evidence.
Missing, malformed, zero, and negative limits do not create a hard ceiling;
deactivate or delete the key when access must stop.

Global hard ceilings apply only while global throttle enforcement is enabled
and the route is not in the deployment's exempt-prefix list. A call to an
exempt route is not counted against the key's global ceiling or its
observation threshold; it still appears in the five-minute concentration data.
Strict endpoint limits are independent of that global switch.

**Deactivating the key's group instantly suspends the key** — every group-scoped request (list, detail, save, delete, custom endpoints, with or without a `group=` param) is denied while the group is inactive, including reads/writes of the group record itself. The key is never modified, so reactivating the group restores it immediately; you do not need to (and should not have to) deactivate the key itself. The key still *authenticates* (so the group-independent federation-sync path keeps working) — it simply has no group context. **Deactivating a parent group also suspends every descendant's keys** — a child group is only reachable via `group=<child id>` while it *and every ancestor* are active; an active child under a deactivated parent is treated as inactive too, with no flag written to the child. Reactivating the parent restores the whole subtree instantly.

**A key cannot reach platform-global data, even with a matching permission.**
Some models have no per-group ownership at all — `User`, `GeoLocatedIP`,
jobs (`Job`/`JobEvent`/`JobLog`/`ScheduledTask`), login events, bouncer
devices/signals/bot-signatures, and file renditions, among others. Because
there is no group to confine the key's access to, these reject an API key by
default regardless of what's in its `permissions` dict — e.g. a key with
`{"manage_users": true}` still gets `403` from `GET /api/user`. Use a
service-account `User` with a real permission grant for that kind of machine
access instead. A handful of endpoints are purpose-built to accept a key for
shared/global data and say so explicitly in their own docs — for `GeoLocatedIP`
that's **both** `GET /api/system/geoip/lookup` (authentication only — no
permissions needed at all) **and** `POST /api/system/geoip/sync` (requires
`geoip_sync`); see [GeoIP](geoip.md). The plain CRUD endpoints
(`GET/POST /api/system/geoip`, `GET/PUT/DELETE /api/system/geoip/<pk>`) still
reject a key by default like every other groupless model.

Endpoints that resolve or inspect a group or its membership — `GET
/api/group/uuid/<uuid>`, `GET /api/group/<pk>`, `GET /api/group/<pk>/member` —
and any group-scoped permission check now work correctly under
`Authorization: apikey <token>`: they cleanly grant or deny access instead of
returning HTTP 400 `Must be "User" instance.`.

### Check a Key — `GET /api/group/apikey/me`

Whoami for the **calling** API key. Authenticate with `Authorization: apikey <token>` and it returns that key's own identity and granted permissions — useful for confirming a token works and seeing what it can do. Requires no management permission. A normal user/JWT session has no API key and gets `401` (use `GET /api/user/me` instead). The raw token is never returned.

```json
GET /api/group/apikey/me
Authorization: apikey <token>

{
  "status": true,
  "data": {
    "id": 7,
    "name": "sms-bridge",
    "is_active": true,
    "permissions": {"send_sms": true},
    "group": {"id": 12, "name": "Acme Co"},
    "last_used": "2026-05-20T17:04:00Z",
    "expires_at": null
  }
}
```

`last_used` is coarse: it moves at most once every five minutes per key (the
server's `API_KEY_TOUCH_SECONDS`), not on every request. Read it as "used
within the last few minutes of this time", and do not use it to count or
order individual requests. The same holds for `last_used` on a user's
long-lived auth tokens.

### Rotate a Key — `POST /api/group/apikey/rotate`

Rotates the **calling** API key's secret **in place** — same key, same permissions, a new token. Authenticate with the key being rotated; the previous token stops working immediately and cannot be recovered. Save the new one — though note it is **not** write-once: a caller with `manage_group` / `manage_groups` / `groups` can read it back from `GET /api/group/apikey/<id>?graph=token` (see Security Notes). No management permission needed to rotate (you already hold the secret); a user/JWT session gets `401`.

```json
POST /api/group/apikey/rotate
Authorization: apikey <current-token>

{
  "status": true,
  "data": {
    "id": 7,
    "name": "sms-bridge",
    "permissions": {"send_sms": true},
    "group": {"id": 12, "name": "Acme Co"},
    "token": "<new-token-returned-once>"
  }
}
```

### Managing API Keys

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/group/apikey` | List keys for a group (no tokens) |
| `GET` | `/api/group/apikey?graph=token` | List keys **with their live raw tokens** (bulk read, audited) |
| `POST` | `/api/group/apikey` | Create a key |
| `GET` | `/api/group/apikey/<id>` | Get key details (no token) |
| `GET` | `/api/group/apikey/<id>?graph=token` | Get key details **plus the live raw token** (audited) |
| `POST` | `/api/group/apikey/<id>` | Update name, permissions, limits, is_active |
| `POST` | `/api/group/apikey/rotate` | Rotate the calling key's secret (returns new token once) |
| `DELETE` | `/api/group/apikey/<id>` | Delete key |

### Deactivate a Key

```json
POST /api/group/apikey/7
{"is_active": false}
```

The key keeps its permissions, and anyone who manages keys in the group can
switch it on again. To end its access for good, delete it or remove its
permissions.

---

## User Auth Tokens (JWT)

These generate a long-lived JWT that carries the user's full permissions. **Use API Keys instead** unless you specifically need to act as a user.

### Generate a Token (Own Account)

**POST** `/api/auth/generate_api_key`

Requires a signed-in session. A user auth token cannot generate another one: it gets `403`.

```json
{
  "allowed_ips": ["192.168.1.1", "10.0.0.0/24"],
  "expire_days": 90
}
```

| Field | Required | Description |
|---|---|---|
| `allowed_ips` | No | List of allowed IP addresses/CIDR ranges (default: unrestricted) |
| `expire_days` | No | Expiry in days (default 360, max 360) |

**Response:**

```json
{
  "status": true,
  "data": {
    "token": "eyJhbGci...",
    "jti": "abc123",
    "expires": 1736899200
  }
}
```

### Using a User Auth Token

```
Authorization: bearer <jwt_token>
```

The request runs with the user's full permissions. If `allowed_ips` was set, requests from IPs not in that list are rejected.

**What a user auth token cannot do.** It cannot create, change or revoke the user's tokens, and it cannot change how the user signs in. These calls return `403` and need a signed-in session:

- `POST /api/auth/generate_api_key`
- `POST`, `PUT` and `DELETE` on `/api/account/api_keys/<id>` (revoke, `is_active`, `allowed_ips`, `label`); listing the tokens still works
- passkey registration and passkey changes, the authenticator app (setup, confirm, disable, recovery codes)
- email, phone and username changes, the sign-in hand-off, `POST /api/auth/sessions/revoke`, `POST /api/auth/session/revoke`, `POST /api/account/security-events/logout`
- writes to linked sign-in accounts (`/api/account/oauth_connection`) and OAuth consent approval

So the holder of a leaked token cannot mint a replacement for themselves before it is revoked.

A token whose user is an administrator is also refused (`403`) on the three admin routes that hand out a sign-in or a key secret:

- `POST /api/account/admin/user/password/temporary`
- `POST /api/account/admin/user/password/reset`
- `POST /api/account/admin/apikey/action` (rotate, revoke, deactivate and reactivate)

Use a signed-in session for those. The token still reaches the other admin routes its permissions open, so treat an administrator's leaked token as serious and revoke it at once.

---

## Security Notes

- Store all tokens securely — treat them like passwords
- **A key that assumes a member gives its token only to that member or a platform administrator.** A group manager, and any API key, gets `"token": null` for it and cannot rotate it through the admin action. See [Acting as a Member](#acting-as-a-member--user-and-override_user).
- **API key tokens are recoverable, not write-once — but read-back is opt-in.** The raw token is stored encrypted on the record and returned only by `GET /api/group/apikey/<id>?graph=token`; plain list and detail reads omit it. Every opt-in read is audited server-side. `manage_group` is intentionally a full-trust credential-management grant inside the tenant, so an API key carrying it may request the `token` graph and recover sibling keys' live tokens. The framework does not block that path: the opt-in narrows *where the secret travels*, not *who may ask for it*. Give ordinary integrations narrower permissions. If a management key is compromised, rotate or revoke every sibling it could have read; revoking only that key is not sufficient containment. Rotation does invalidate the previous token permanently.
- **API Keys**: scoped to one group, explicit permissions, `sys.*` always denied
- **Ordinary ApiKey traffic is unlimited by default, not unmonitored.** Set a
  positive per-key limit when a contractual hard ceiling is required; strict
  security/write endpoints remain hard for every caller.
- **User Auth Tokens**: carry full user permissions including `sys.*` — use with caution. They cannot create, change or revoke tokens or change sign-in details (see above).
- Set short expiry periods for temporary integrations
- All key generation is logged in the audit trail

### Admin People lifecycle

The built-in portal uses `POST /api/account/admin/apikey/action` with
`{"api_key": 91, "action": "rotate|deactivate|reactivate|revoke"}`. The caller
must hold edit authority for that key, must be an interactive JWT user, and
must have authenticated within 600 seconds. Rotate returns the new token once;
creation uses the ordinary create response. Rotate answers `403` for a key
that assumes a member unless the caller is that member or a platform
administrator; `deactivate`, `reactivate` and `revoke` stay open to anyone
with edit authority, so a manager can always stop such a key. Clear the value when its dialog
closes. The portal deliberately never requests `graph=token`, although that
audited backend recovery API remains available for compatible clients.
