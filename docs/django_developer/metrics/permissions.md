# Metrics Permissions — Django Developer Reference

Metrics uses a custom permission system (not RestMeta) because metrics are stored in Redis, not Django models. Permissions are checked per-account at the REST layer.

## Account Types

Every metrics operation targets an **account**. The account determines which permission rules apply:

| Account | Format | Example | Who can access |
|---------|--------|---------|---------------|
| `public` | literal | `public` | **Read**: anyone (no auth). **Write**: `write_metrics`/`metrics`, unless explicitly opted into anonymous writes (see below) |
| `global` | literal | `global` | Users with `view_metrics` / `write_metrics` / `metrics` permission |
| Group | `group-<id>` | `group-42` | Group members with the relevant permission, or users with system-level permission |
| User | `user-<id>` | `user-7` | The user themselves, or users with system-level permission |
| Custom | any string | `my-app` | Controlled by per-account permission config stored in Redis |

## Permission Levels

Two independent permission types exist per account:

- **View permissions** — who can `GET` (fetch) metrics data
- **Write permissions** — who can `POST` (record) metrics data

## How Permission Checks Work

All metrics REST endpoints call `check_view_permissions()` or `check_write_permissions()` from `mojo/apps/metrics/rest/helpers.py`.

### View Permission Flow

```
check_view_permissions(request, account):
    account == "global"?
        → user must have "view_metrics" or "metrics" permission
    account starts with "group-"?
        → user must have "view_metrics" or "metrics" at system level
          OR group-level "view_metrics"/"metrics" permission
          (plus any key in METRICS_GROUP_VIEW_ROLES — see
          "Consumer-declared group roles" below; default: none)
    account starts with "user-"?
        → user must have "view_metrics" or "metrics" at system level
          OR be the user whose ID matches the account
    account == "public"?
        → look up per-account view perms from Redis
        → if not set (the default), allowed (no auth)
        → if "public", allowed (no auth)
        → if set to anything else, user must have that permission
    otherwise (custom account)?
        → look up per-account view perms from Redis
        → if "public", allowed
        → if set, user must have that permission
        → if closed by an operator, denied
        → if not set, an app's declared default applies (see
          "Declared defaults" below); with none, denied
```

The `public` branch used to be a flat `allowed (no auth)` that never read the
configured value at all, so `metrics.set_view_perms("public", "view_metrics")`
(and the equivalent `POST /api/metrics/permissions`) returned success and
enforced nothing. The **default is unchanged** — an unconfigured `public`
account is still anonymously readable, which is what most deployments want —
but a deployment that locks it down now actually gets a `403`.

### Write Permission Flow

Same structure, but checks `["write_metrics", "metrics"]` instead of
`["view_metrics", "metrics"]` — **except for `public`**, which is NOT an
implicit allow on the write side:

```
check_write_permissions(request, "public"):
    per-account write perms == "public"?   → allowed (explicit opt-in)
    per-account write perms set?           → user must have that permission
    otherwise                              → user must have "write_metrics"/"metrics"
```

### Why public writes are gated

Every distinct slug recorded becomes a permanent member of the account's slug
registry (`mets:<account>:slugs`) plus never-expiring month/year counter keys.
An anonymous writer could therefore grow Redis without bound and pollute every
category listing. Deployments that genuinely want anonymous counters opt in
explicitly:

```python
from mojo.apps import metrics
metrics.set_write_perms("public", "public")   # restore anonymous public writes
```

Prefer an app-specific collect endpoint that records server-side with bounded
slug names over opening raw anonymous writes.

## Category Permission: `metrics`

The `metrics` category permission grants full read+write access to the standard
global, group, and user account types. It is the recommended permission for
administrators of those metrics. A custom account's configured permission
remains authoritative: `metrics` does not bypass an unrelated custom permission
string. A custom account is readable only when its policy is `public` or the
caller satisfies the configured permission.

Fine-grained alternatives:

| Permission | Grants |
|-----------|--------|
| `view_metrics` | Read metrics data from any account |
| `write_metrics` | Record metrics data to any account |
| `metrics` | Both read and write (category permission) |
| `manage_metrics` | Manage per-account permission configuration |

## Per-Account Permission Configuration

Custom accounts can have their own view/write permissions configured via the admin API or Python:

### Python API

```python
from mojo.apps import metrics

# Set who can view metrics for the "my-app" account
metrics.set_view_perms("my-app", "view_my_app_metrics")

# Set who can write metrics for the "my-app" account
metrics.set_write_perms("my-app", "manage_my_app")

# Make an account's metrics publicly viewable
metrics.set_view_perms("my-app", "public")

# Read current permissions
view = metrics.get_view_perms("my-app")   # effective value: string, list or None
state = metrics.view_perms_state("my-app")  # {"source": ..., "value": [...]}
write = metrics.get_write_perms("my-app")  # returns string or None

# List all accounts that have permissions configured
accounts = metrics.list_accounts()

# Remove permissions (denies all access)
metrics.set_view_perms("my-app", None)
metrics.set_write_perms("my-app", None)

# Forget the stored view value, so a declared default applies again
metrics.reset_view_perms("my-app")
```

### Declared defaults

An app that records to its own account declares who may read it, from
`AppConfig.ready()`:

```python
from mojo.helpers import declared_defaults

declared_defaults.declare("metrics.view_perms", "my-app",
                          ["view_my_app"], owner="my_app")
```

The default is applied when permissions are read. Nothing is written to Redis,
so existing deployments get it on upgrade.

- **A stored value wins** over the default.
- **A clear closes the account.** `set_view_perms(account, None)`, an empty
  `view_permissions` or a `DELETE` stores an explicit deny on a declared
  account, so the default does not come back. Everyone is refused, superusers
  included. On an account with no declared default a clear deletes the stored
  value, as before.
- **To restore the default**, POST `"view_permissions": "default"` or call
  `reset_view_perms(account)`. `delete_account(account)` also restores it.
- Declaring the same default twice is a no-op. A different value for the same
  account raises `ImproperlyConfigured`.
- There are no write defaults. Write permission stays unset until stored.
- **A group's credential is refused.** By default a declared account counts
  every tenant (`platform_only=True`), so a group API key or group token cannot
  read it, whatever permissions it holds and whether the value is stored or
  default. Only `"public"` opens it to them. A person's own session is
  unaffected. Pass `platform_only=False` for an account that is safe to share.

The framework declares one: the `incident` account is readable by holders of
`view_security` or `security`, the same permissions that read incidents. The
check is on the user's **global** permissions. The account counts the whole
platform, so a group-level `view_security` does not open it.

### REST API

The permissions endpoint requires `manage_incidents`, `metrics`, or `manage_metrics` permission.

**List all accounts with permissions:**

```
GET /api/metrics/permissions
```

```json
{
  "data": [
    {
      "id": "my-app",
      "account": "my-app",
      "view_permissions": ["view_my_app"],
      "view_permissions_source": "stored",
      "write_permissions": ["manage_my_app"]
    }
  ],
  "count": 1,
  "status": true
}
```

Both permission fields are always lists, `[]` when none is set. On a custom
account that means nobody has access. The `public` account stays readable by
anyone while its view list is empty (see the view flow above).
`view_permissions_source` says where the view list comes from:

| Source | Meaning |
|--------|---------|
| `stored` | An operator set it |
| `default` | Nothing stored; an app's declared default applies |
| `denied` | An operator closed the (custom) account |
| `unset` | Nothing stored and no default |

Accounts with a declared default are listed even when nothing is stored.

**Get permissions for a specific account:**

```
GET /api/metrics/permissions/<account>
```

**Set permissions:**

```
POST /api/metrics/permissions/<account>
```

```json
{
  "view_permissions": "public",
  "write_permissions": "manage_my_app"
}
```

Permission values are lists or comma-separated strings. Use `"public"` to allow
unauthenticated access, and `"view_permissions": "default"` to restore a
[declared default](#declared-defaults).

**Each list is written only when its key is present in the request body.** A
POST carrying just `write_permissions` leaves the view list untouched, and vice
versa. (Before this was fixed, an absent key was read as `""`, split into
`[""]` — truthy — and silently overwrote the other list with a permission
string no user can hold.) Send an **empty** value to clear a list explicitly:

```json
{"view_permissions": ""}
```

The response reports what applies after the write, not an echo of what was
sent, so a one-sided POST shows the untouched list's real value.

**Remove all permissions for an account:**

```
DELETE /api/metrics/permissions/<account>
```

On an account with a declared default this closes it. It does not restore the
default.

## Group-Scoped Permissions

When the account is `group-<id>`, the system checks permissions at two levels:

1. **System-level**: Does the user have `view_metrics` or `metrics` globally?
2. **Group-level**: Does the user have `view_metrics` or `metrics` within the group's membership permissions?

Either check passing grants access. If neither passes, a `PermissionDeniedException` is raised.

### Consumer-declared group roles

A deployment that has collapsed its permission vocabulary into a few role keys
(`admin` / `viewer` / …) and no longer grants `view_metrics` to anyone can
nominate those keys as satisfying **its own group accounts**:

```python
# settings
METRICS_GROUP_VIEW_ROLES = ["admin", "compliance", "viewer"]   # GET /api/metrics/*?account=group-<pk>
METRICS_GROUP_WRITE_ROLES = []                                  # POST /api/metrics/record?account=group-<pk>
```

The contract:

- **Default is empty.** Unset, `None` or `[]` leaves the gate byte-identical to
  the flow above — a deployment that declares nothing is unaffected. A bare
  string is accepted as a one-element list.
- **Two lists, never one.** The same helper serves both gates; a single list
  would silently make every reader a writer.
- **Only the `group-<pk>` branch reads them.** `global`, `user-<pk>`, `public`
  and custom accounts keep their unwidened `["view_metrics", "metrics"]` /
  per-account Redis checks — `global` carries every tenant's counters and must
  never widen.
- **Both grant paths widen.** A nominated key satisfies the user-level check
  (a platform-wide role reaches every brand's account without membership —
  the same reach a user-level `view_metrics` has always had) and the
  group-member check. The user-level path keeps its
  `is_override_user_session` guard, so a confined credential (ApiKey,
  GroupScopedToken) still cannot borrow its user's untenanted dict, and the
  `identity_allows_group` tenant bound still runs first.
- **Always-true tokens are refused.** `GroupMember.has_permission` answers
  True for `all` / `authenticated` / `member` / `full_member` regardless of
  what is stored, so a typo naming one of them would open a brand's counters
  to every member. They are dropped from the merge, not honored — and so is
  any `sys.`-prefixed key, which the member path resolves against the
  *user's* global dict (re-admitting `sys.all`). User-level reach is the
  `_global_perm` path already; nominate the bare key.
- Not the same thing as `metrics.set_view_perms(account, …)` — that is
  per-account policy in Redis and is never consulted for a `group-` account;
  this is a deployment-wide role vocabulary the consumer owns in settings.

## User-Scoped Permissions

When the account is `user-<id>`:

1. **System-level**: Does the user have `view_metrics` or `metrics` globally?
2. **Identity check**: Is the requesting user a real person (`is_request_user`) with the user ID in the account? A reference-mode API key is never that person, even when its own id equals the account's; an override key's member and a group token's user are (#9556).

Users can always see their own metrics. Admins with `metrics` can see anyone's.

## Discovery Permission Order

`GET /api/metrics/discover` dispatches among `accounts`, `categories`, and
`slugs` without introducing a second permission system.

Account enumeration first validates the complete query grammar, then checks
the existing `global` account view gate. Only after that does it check the
maintained account-index cardinality and materialize candidates. Every
candidate is passed through `check_view_permissions()` independently. An
expected `PermissionDeniedException` omits that name; Redis, database, or
programming errors abort the request. Therefore hidden candidates contribute
neither rows nor `count`, and a partial backend failure can never look like a
complete catalog.

Category and slug discovery validate the grammar and reserved account syntax,
then complete the explicit account view check before reading any Redis
category/slug registry. This preserves public, global, group, user, custom,
reference-key, override-key, and group-token behavior. It also means a global
`view_metrics` holder still cannot read a custom account whose configured
permission they do not hold. The endpoint performs no separate Group/User
existence query; syntactically valid missing group accounts keep the existing
identity-specific helper behavior.

The account catalog is authenticated global Admin discovery. Direct
category/slug discovery remains anonymous for `public` and custom accounts
whose view policy is `public`.

## REST Endpoints and Their Permission Checks

| Endpoint | Method | Permission Check |
|----------|--------|-----------------|
| `/api/metrics/record` | POST | `check_write_permissions(request, account)` |
| `/api/metrics/fetch` | GET | `check_view_permissions(request, account)` |
| `/api/metrics/series` | GET/POST | `check_view_permissions(request, account)` |
| `/api/metrics/value/get` | GET | `check_view_permissions(request, account)` |
| `/api/metrics/value/set` | POST | `check_write_permissions(request, account)` |
| `/api/metrics/categories` | GET | `check_view_permissions(request, account)` |
| `/api/metrics/category_slugs` | GET | `check_view_permissions(request, account)` |
| `/api/metrics/category_delete` | DELETE | `check_write_permissions(request, account)` |
| `/api/metrics/discover?resource=accounts` | GET | `check_view_permissions(request, "global")`, then each candidate's view check |
| `/api/metrics/discover?resource=categories|slugs` | GET | `check_view_permissions(request, account)` before registry access |
| `/api/metrics/permissions` | GET/POST/DELETE | `@md.requires_global_perms("manage_incidents", "metrics", "manage_metrics")` |

Unlike the account-based checks above, `/api/metrics/permissions` (which
manages the per-account config every other endpoint reads) is gated with
`@md.requires_global_perms` — the caller's **global** `User.permissions` (or
superuser) only, no group/member fallback. See
[Global vs Group-Scoped Permission Checks](../core/permissions.md#global-vs-group-scoped-permission-checks).
