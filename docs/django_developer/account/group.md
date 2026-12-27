# Group Model — Django Developer Reference

## Overview

`Group` is the framework's multi-tenancy and organization model. Users belong to groups via `GroupMember`. Groups can form hierarchies via the `parent` FK.

## Inheritance

```python
class Group(MojoSecrets, MojoModel):
```

## Key Fields

| Field | Type | Description |
|---|---|---|
| `name` | CharField | Group name |
| `kind` | CharField | Type: `"group"`, `"organization"`, custom |
| `parent` | FK → Group (self) | Parent group for hierarchy |
| `is_active` | BooleanField | Active flag |
| `uuid` | CharField | Unique identifier. Writable over REST by a caller with the group's `SAVE_PERMS`, by declaration: `RestMeta.ALLOW_SAVE_FIELDS = ["uuid"]` (every other model has `uuid` protected by the framework) |
| `metadata` | JSONField | Arbitrary group metadata (includes `timezone`, `short_name`) |
| `avatar` | FK → fileman.File | Group image |
| `last_activity` | DateTimeField | Last group activity |
| `auth_domain` | CharField (nullable, unique) | Custom hostname for white-label auth pages (e.g. `auth.yourproject.com`) |

## White-Label Auth Domain

`auth_domain` enables per-group white-label auth pages. When set, the bouncer
resolves the group from the request hostname and applies that group's
`AUTH_*` settings (logo, branding, OAuth state, success redirect, etc.).

```python
# Assign a white-label auth domain to a group
group.auth_domain = 'auth.clientbrand.com'
group.save()
```

Over REST only platform staff (global `manage_groups` / `groups`, or a
superuser) can set or change `auth_domain`: the host lookup wins over
`?group_uuid=`, so a group that claims a host name brands the sign-in page for
every visitor to it. A group manager may clear it. See
[Keys that need a global permission](#keys-that-need-a-global-permission).

The mapping is cached in Redis (`auth_domain:<hostname>` key, 24h TTL). The
cache is automatically invalidated when the group's own `auth_domain` or
`is_active` changes. It is keyed to the raw own-flag row, so it does **not**
get invalidated by an ancestor's `is_active` flip (DM-048) — effective
activeness is instead re-verified on every read, cache hit or miss, so a
parent deactivation/reactivation is reflected immediately without a stale
negative entry.

### Resolving a group by hostname

```python
group = Group.resolve_by_auth_domain('auth.clientbrand.com')
# Returns the effectively active Group with that auth_domain (it and every
# ancestor — DM-048), or None.
# Result is Redis-cached (24h for hits, 1h for misses).
```

The bouncer calls this automatically on every page request — no setup beyond
setting `auth_domain` is required.

### Per-group auth config

Hosted-auth-page branding and offered methods are configured through the
structured [auth config](auth_config.md) stored in
`group.metadata["auth_config"]` (the flat `AUTH_*` settings are retired — see
the migration table in that doc):

```python
from mojo.apps.account.models import Group

group = Group.objects.get(uuid='...')
group.metadata = group.metadata or {}
group.metadata["auth_config"] = {
    "theme": {
        "app_title": "Client Brand",
        "logo_url": "https://cdn.client.com/logo.svg",
        "success_redirect": "/client-dashboard/",
    },
    "login": {"methods": ["password", "google"]},
}
group.save(update_fields=["metadata"])
```

The config resolves per group: code defaults ← the global `AUTH_CONFIG`
setting ← each ancestor's `metadata["auth_config"]` deep-merged down the
parent chain (root → leaf; dicts merge key-by-key, lists replace wholesale).
Invalid configs (unknown method token, bad enum) are rejected at Group save
time.

### Challenge page branding (opt-in)

The bouncer challenge page follows the group's hosted sign-in theme
(`theme.logo_url`, `theme.app_title`, accent, appearance and custom CSS). Where
the theme has no logo (`logo_url` empty) or no configured title (`app_title`
still equal to the "DJANGO MOJO" code default), explicitly set challenge
settings fill the gap. A configured tenant title always wins over
`BOUNCER_CHALLENGE_BRAND`:

```python
from mojo.helpers import settings

settings.set('BOUNCER_CHALLENGE_LOGO_URL', 'https://cdn.client.com/logo.svg', group=group)
settings.set('BOUNCER_CHALLENGE_BRAND', 'CLIENT BRAND', group=group)
```

With neither the theme nor these settings, the challenge falls back exactly as
the sign-in page does: no logo, and the name "DJANGO MOJO".

The heading and the sentence under it ("One quick check" / "Select Continue to
proceed securely.") can be replaced per group with `BOUNCER_CHALLENGE_HEADING`
(up to 80 characters) and `BOUNCER_CHALLENGE_TEXT` (up to 240), as plain text.
See [bouncer.md](bouncer.md#challenge-page-branding).

## RestMeta

```python
class RestMeta:
    LOG_CHANGES = True
    LOG_META_CHANGES = True          # logs key-level changes to metadata
    VIEW_PERMS = ["view_groups", "manage_groups", "manage_group", "groups"]
    SAVE_PERMS = ["manage_groups", "manage_group", "groups"]
    PROTECTED_JSON_PERMS = ["admin_compliance", "admin_verify"]  # required to write metadata["protected"]
    POST_SAVE_ACTIONS = ['realtime_message', 'disable', 'reactivate',
                         'revoke_group_tokens', 'allow_member_subgroups']
    SEARCH_FIELDS = ["name"]
```

### Post-Save Actions

| Action | Body example | Effect |
|---|---|---|
| `realtime_message` | `{"realtime_message": {"topic": "group:<id>:...", "message": ...}}` | Publishes to a group-scoped realtime topic |
| `disable` | `{"disable": {"reason": "admin\|abuse\|archived", "note": "..."}}` | Flips `is_active=False`, writes `metadata.protected.disable.*` |
| `reactivate` | `{"reactivate": {"note": "..."}}` | Flips `is_active=True`, appends to `disable.history` (FIFO cap 20) |
| `allow_member_subgroups` | `{"allow_member_subgroups": true}` | Switches the sub-group policy on (`true`) or off (`false`); same global gate as `disable`. See [Letting a parent's administrators create sub-groups](#letting-a-parents-administrators-create-sub-groups) |

`disable`/`reactivate` require a global `manage_groups` grant held by a signed-in person — the combined `groups` term satisfies it too, since it includes `manage_groups` by definition (stricter than the broader Group `SAVE_PERMS` since these are destructive; a member-level `manage_group` grant is not sufficient, and a group API key or group token never passes, whatever it carries). See [disable_lifecycle.md](disable_lifecycle.md).

## Hierarchy

```python
group.parent          # immediate parent
group.groups          # direct children (related_name)
group.get_children()  # all descendants (if implemented)
group.get_parents()   # all ancestors (if implemented)
```

`top_most_parent` returns the root ancestor.

## Metadata & Timezone

```python
tz = group.timezone                    # from group.metadata["timezone"]
short = group.short_name               # from group.metadata["short_name"]
local_day = group.get_local_day()      # (start, end) in UTC for today in group's timezone
local_time = group.get_local_time(utc_dt)  # convert UTC to group's local time
```

Store arbitrary config in `metadata`:

```python
group.metadata["max_users"] = 50
group.metadata["feature_flags"] = {"new_ui": True}
group.save()
```

`metadata` is always an object. A REST save whose `metadata` is anything else
(`0`, `false`, `[]`, `""`, `null`, or a JSON string that parses to one of these)
is refused with `400 "metadata must be an object"`, and nothing is stored. An
object merges into the existing keys as before. A row stored as a non-object
before this check (#6365) reads as empty: `timezone` and `short_name` return
their defaults, and the next object save replaces it.

### Keys that need a global permission

Two metadata keys decide where a tenant's sign-in, password-reset and invite
links land: `webapp_base_url` and `webapp_auth_path` (see
[auth.md](auth.md)). Setting, changing or clearing either one over REST needs a
signed-in person holding **global** `manage_groups` or `groups`, or a
superuser. A member-level `manage_group` (or a member-level grant named
`manage_groups`) is refused with a `403`, and so is every group API key and
group token. An unchanged value in the payload is fine: a manager editing
another key, or resending the whole metadata as it is, still gets `200`.
A per-user API key is the person's own session and passes when that person
holds the global permission. `geofence_strict` has its own global gate
(`manage_geofence` / `security`).

Three more settings decide what the hosted sign-in page loads and which host a
group answers for: `metadata.auth_config.theme.api_base`,
`metadata.auth_config.theme.custom_css_url` and `auth_domain` (#11281). Setting
or changing one needs the same global permission, on an update and on a create.
**Clearing** one (`null` or `""`) does not. Each allowed change or clear writes
one `group:signin_source_changed` log row. These three are not taken from the
stored row as the link settings below are: a manager's save that was loaded
before platform staff changed one, a clear included, is refused with a `403`,
and passes when it is sent again on fresh data. See
[auth_config.md](auth_config.md#who-may-set-the-sign-in-sources).

**A save does not write back a link setting it did not change.** A `Group`
instance remembers the two keys and the parent it was loaded with. `save()`
locks the row, and for each of the three that this instance left as loaded it
takes the stored value instead of the loaded one. So a request or
a job holding a row loaded before an operator's change cannot put the old
address or the old parent back; its other edits are still stored. A value the
instance did change is written as before, and for a REST save the permission
is judged again on the locked row. This covers a full `save()` and any
`save(update_fields=...)` that names `metadata` or `parent`. Other metadata
keys are not merged: the last full save still wins for those. `touch()` is
not a save: it writes only `last_activity` with a one-column update, so it
never puts back any other field (#10297).

The lock `save()` takes is `FOR NO KEY UPDATE` on PostgreSQL
(`select_for_update(no_key=True)`), and so is the lock on the parent chain
during a move or a create under a parent. It excludes every other writer of
the row — another save, a delete, any `select_for_update` — but not the
`FOR KEY SHARE` that every insert of a row referencing the group (any model
with a `group` FK) takes on the group row and holds until its transaction
ends: at the insert where the constraint is immediate, at commit for the
deferred foreign keys Django creates on PostgreSQL. Code that locks a
`Group` row itself should take the same mode, through
`mojo.apps.account.services.group_hierarchy.lock_rows(queryset)`: a plain
`select_for_update()` (`FOR UPDATE`) waits behind every in-flight child insert,
is passed by newer inserts while it waits, and holds up every child insert
for that group while it is held. A save that leaves the unique column
(`auth_domain`) as it is never needs the key lock, and one that changes it
is escalated to it by PostgreSQL itself, so `FOR UPDATE` buys nothing there. The helper passes `no_key` from the write
connection's features, so a backend without the mode keeps its ordinary lock.

**Delete is the one exception.** `Group.delete()` first locks the group and
every descendant `FOR UPDATE`
(`group_hierarchy.lock_subtree_for_delete`), level by level in pk order, in
the same transaction as Django's collect, `SET NULL` and `DELETE`. Django
nulls and cascades references in Python and PostgreSQL checks the deferred
foreign keys only at commit, so without that lock a row referencing a group
in the subtree that commits during the delete either fails the delete
("still referenced") or fails itself ("not present in table
account_group"). With it, a referencing insert that already holds its
`FOR KEY SHARE` makes the delete wait and is then nulled or cascaded, and one
that arrives later waits for the delete. A subtree deeper than
`MAX_ANCESTOR_DEPTH` levels is refused with a `ValueException` (#13087).

What this does not cover:

- `QuerySet.delete()` and the admin bulk "delete selected" action do not call
  `Group.delete()` and keep the race. The admin single delete is covered.
  REST cannot delete groups.
- A transaction that already holds a row the delete will null or cascade and
  then inserts or re-keys a row referencing the group can deadlock with the
  delete. PostgreSQL aborts one side with `40P01`; the caller retries the
  whole aborted transaction, not just its last statement. Known cases:
  `Event.publish()` setting an incident's group, and a subgroup save or
  create under the deleted group, which locks its parent chain from the
  bottom up while the delete locks from the top down. That create can come
  from a member who manages a parent opted in to `allows_member_subgroups`,
  not only from an admin.
- A writer that waited and commits after the delete still fails on the
  missing group, as before, unless it re-reads the group under `FOR KEY
  SHARE` the way the queued incident writer does.

What the instance remembers follows what it really read and wrote, the two
keys and the parent separately:

- `refresh_from_db(fields=[...])`, and a field left out by `defer()` or
  `only()` that loads later, count as reading only the fields named. A value
  read this way is not an edit, and an edit of the other one is still pending.
- `save(update_fields=[...])` counts as writing only the fields named. An
  address or parent assigned before a partial save that leaves it out is
  stored by the later save that names it.
- A field that was never loaded is not compared and not written.
- An instance built with an existing `pk`, rather than loaded, is written as
  built: it has nothing remembered.

One limit. If a save is rolled back with its transaction and the same
instance is saved again without being reloaded, the address or parent it
assigned is treated as already stored and the stored value is kept. Django
does not revert an instance when a transaction rolls back
([Controlling transactions explicitly](https://docs.djangoproject.com/en/5.2/topics/db/transactions/#controlling-transactions-explicitly));
call `refresh_from_db()` and assign again. A write that skips `save()`
(`QuerySet.update()`, `bulk_update()`) is a plain ORM write and is not covered.

### Protected Metadata

The reserved root key `"protected"` in `metadata` is write-protected at the framework level. Only a superuser or a user with a permission listed in `PROTECTED_JSON_PERMS` (for Group: `"admin_compliance"` or `"admin_verify"`) can set or update it via the REST API. A key or group token that acts as a member is always refused, even when that member is a superuser or holds the permission. A group API key in reference mode passes when its own list carries one of them; both are on the API-key protection floor, so only staff can put them on a key (see [API keys](api_keys.md)). Any attempt by an unprivileged user raises a `403 PermissionDeniedException`. The gate cannot be bypassed with `"__replace": true` or a non-dict overwrite — a wholesale replace that would rewrite **or drop** the existing `protected` subtree is denied the same as a merge that touches it — or with a dotted `"protected.<key>"` key inside the metadata.

`metadata.protected.allow_member_subgroups` opts a parent into sub-groups created by its own administrators; see [Letting a parent's administrators create sub-groups](#letting-a-parents-administrators-create-sub-groups).

Use it to store config that group editors should be able to read but never overwrite:

```python
group.metadata = {
    "timezone": "America/New_York",       # any group editor can change
    "theme": "dark",                       # any group editor can change
    "protected": {
        "stripe_account_id": "acct_123",  # requires admin_compliance/admin_verify
        "webhook_secret": "whsec_abc",    # requires admin_compliance/admin_verify
        "plan": "enterprise",
        "disable": {                      # see disable_lifecycle.md
            "exempt_from_auto_disable": True,
        },
    }
}
```

**Audit trail:** Every successful REST field write to `metadata["protected"]` is unconditionally logged with `kind="meta:protected_changed"`, recording the username, changed keys, and instance pk — regardless of the `LOG_CHANGES` or `LOG_META_CHANGES` settings. Actions that write a protected key log their own kind instead (`disable`/`reactivate` through the disable service, `revoke_group_tokens` as `group:tokens_revoked`, `allow_member_subgroups` as `group:subgroup_policy_changed`).

When `LOG_META_CHANGES = True`, all root-level key changes across the entire `metadata` field are also logged with `kind="meta:changed"`.

See [MojoModel — Protected JSON Fields](../core/mojo_model.md#protected-json-fields) for full framework details.

### Python Helpers for Protected Metadata

`Group` provides helpers to read and write individual keys within `metadata["protected"]` without loading and re-saving the whole metadata dict:

```python
# Read a single key from metadata["protected"]
plan = group.get_protected_metadata("plan", default=None)

# Write a single key (saves immediately via update_fields=["metadata", "modified"])
group.set_protected_metadata("plan", "enterprise")

# Delete a key by setting it to None
group.set_protected_metadata("plan", None)
```

For disable lifecycle state (`metadata.protected.disable.*`) use the
[disable service](disable_lifecycle.md) — `disable_entity`, `reactivate_entity`,
`mark_warning`, etc. — instead of writing the namespace directly.

`set_protected_metadata` always persists immediately. It does not bypass the REST write-protection — that gate applies only to REST requests. Direct Python calls are unrestricted.

## Membership

```python
from mojo.apps.account.models import GroupMember

# Get a user's membership in a group
member = group.get_member_for_user(user, check_parents=True)

# Check permission within group context: the user's nearest active
# membership (this group first, then each parent) decides (#14913)
has_perm = group.user_has_permission(user, ["manage_members"])

# Invite a user by email: a pending row until they accept (see Invitations)
member = group.invite("alice@example.com")

# Add someone directly, without asking them (server code only)
member = group.add_member(user)

# Active direct member count (excludes inactive memberships and descendants)
n = group.member_count

# A group is EFFECTIVELY active only if it and every ancestor is active
alive = group.is_effectively_active()
```

> **Effective activeness — deactivating a parent disables the subtree (DM-048).**
> `Group.is_effectively_active(max_depth=8)` is the single owner of this
> contract: a group counts as active only if it **and every ancestor** (up to 8
> levels, matching the membership walk) is `is_active`. It is enforced
> dynamically — no flag is cascaded onto children — so reactivating the parent
> instantly restores individually-active descendants (no one-way door).
> `get_member_for_user(..., is_active=True)` returns `None` for any group whose
> chain is dark — a membership in a deactivated ancestor never resolves, and
> even a *direct* membership in an active child of a deactivated parent is
> denied. Pass `is_active=False` for raw admin/introspection lookups.
> `Group.get_active`, the dispatcher's `group=`/`group_uuid` resolution, API-key
> group context ([API Keys — Group Scoping](api_keys.md#group-scoping)),
> registration, OAuth state, geofence pre-flight, and `resolve_by_auth_domain`
> all route through the same check. List endpoints still filter on the group's
> *own* flag only (SQL-level) — a child of a deactivated parent may appear in a
> list to already-permitted callers, but every resolution/authorization gate
> denies it.
>
> **A membership only counts for its own holder** (maestro item 418):
> `get_groups()` binds "is a member" and "membership is active" to the *same*
> `GroupMember` row. Chaining them as two `.filter()` calls made Django join
> the relation twice, so a group in which *your* membership had been
> deactivated still resolved as long as *someone else's* was active.
>
> The **member-side derivations honor it too** (maestro item 56):
> `User.get_groups()`, `User.get_group_ids()`, and
> `User.get_groups_with_permission()` exclude effectively-inactive groups when
> called with the default `is_active=True` — a deactivated tenant (or one under
> a deactivated ancestor) contributes nothing to the RestMeta list fallback or
> `Group`'s own list endpoint, and an inactive child never inherits a parent
> grant. Pass `is_active=None` for the raw derivation (admin/introspection
> escape hatch — no admin flow needs member-grant resolution against inactive
> groups; system-perm admins pass the primary permission check and never reach
> these fallbacks).

> **Full view vs `basic`, one rule for detail and list (#11001).**
> `group.member_has_full_view(user)` is True when the user's nearest member row
> (`get_member_for_user(user, check_parents=True)`) holds any of
> `member_full_view_perms()`: `view_group`, `manage_group` plus `VIEW_PERMS`
> (`view_groups`, `manage_groups`, `manage_group`, `groups`).
> `check_view_permission` serves `basic` to any other member, and
> `on_rest_handle_list` does the same per row through `rest_list_row_graph`,
> using `Group.full_view_group_ids(user, ids)` (the same rule, batched: one
> query for the member rows and one per ancestor level). In that member branch
> only, a list query on `metadata*`, `auth_domain` or `parent` (`parent_id` too) (filter, `sort`, `_field`,
> `_agg_field`, `_stats`) is narrowed to the full-view groups, and the CSV
> export drops `LIST_HIDDEN_EXPORT_COLUMNS` (`metadata.timezone`, `parent.id`,
> `parent.name`) for every row. Admins with a global grant, ApiKeys and group
> tokens never reach that branch and are unchanged.

`member_count` is exposed via REST as an `extra` on the `default` graph (not `basic` — that stays minimal). List endpoints use `default` by, well, default, so the field appears in list payloads without an explicit `?graph=` parameter — for rows the caller reads in full (see above). Backed by `members.filter(is_active=True).count()` per record — at very large scale, consider an annotated queryset instead.

> **Non-`User` identities (e.g. API keys).** `get_member_for_user` returns `None`
> for any identity that is not a request `User`. An `ApiKey` authenticating a
> request (`Authorization: apikey <token>`) has no `GroupMember` row, so it is
> treated as "not a member" rather than raising `Must be "User" instance.` from
> `members.filter(user=…)`. `user_has_permission` likewise returns a bool for an
> API key: it grants/denies via `ApiKey.has_permission` (group-scoped; `sys.*`
> always denied) and never runs a `User`-typed membership query. Every group
> permission gate is therefore safe to call with `request.user` whether the
> caller authenticated with a JWT or an API key.
>
> **`check_view_permission` confines a key to its own group.** The gate behind
> `GET /api/group/<pk>` special-cases an ApiKey identity directly — it returns
> `api_key.is_group_allowed(self)` before any of the fallbacks above run, so a
> key can never read another tenant's group by pk (list is confined the same
> way via `ApiKey.get_groups`). It does **not** get the "any member sees a
> basic-graph view" fallback that applies to a real `User`. See
> [API Keys — Group Scoping](api_keys.md#group-scoping).
>
> **`check_edit_permission` gates writes — membership alone is not enough.**
> `POST`/`PUT`/`DELETE` on `/api/group/<pk>` (and its `POST_SAVE_ACTIONS`) route
> to `check_edit_permission`, **not** the view hook: the "any member sees a
> basic-graph view" fallthrough above is a *read* affordance and never
> authorizes a save. A write requires an actual `SAVE_PERMS` grant — global
> (`manage_groups`/`groups`) or member-level (`manage_group`) — or, for an
> ApiKey, confinement to its own group tree **and** the perm. So a plain member
> can read their group (downgraded) but cannot rename it or edit its
> `metadata`/`auth_domain`/`kind` without `manage_group`. The generic
> permission layer decides read-vs-write from the RestMeta keys of the call
> (a write carries `CREATE`/`SAVE`/`DELETE_PERMS`); see
> [Core → Permissions](../core/permissions.md#instance-level-permission-hooks).

## GroupMember Model

```python
class GroupMember(models.Model, MojoModel):
    group = models.ForeignKey(Group, related_name="members", ...)
    user = models.ForeignKey(User, related_name="memberships", ...)
    permissions = models.JSONField(default=dict)
    is_active = models.BooleanField(default=True)
```

Member-level permissions override group-level defaults:

```python
member.has_permission("manage_content")
member.permissions["manage_content"] = True
member.save()
```

### Invitations

`Group.invite(email)` never makes anyone a member (#8764). It creates the
account if the email has none, then a **pending** row: `is_active=False`,
`invite_status="pending"`. A pending row grants no permission and no reach,
like any inactive row. An active member is returned unchanged and gets no
email. Re-inviting an inactive row makes it pending again and clears its
`permissions`. Invites sent at the same moment leave one pending row.

`Group.add_member(user)` stays the deliberate direct add for server code. It
creates an active row, and leaves an existing inactive or pending row as it is.

| `GroupMember` | Does |
|---|---|
| `invite_status` | `"pending"`, `"declined"`, or `""` for any other row. REST saves cannot write it |
| `accept_invite()` | Makes the person's newest pending row in the group an active membership; logs `member:invite_accepted`. `False` if none was pending |
| `decline_invite()` | Marks that row `"declined"` and leaves it inactive; logs `member:invite_declined`. `False` if none was pending |
| `GroupMember.join(user, group)` | A person joining by their own action. Returns `(member, joined)`; `joined` is `True` only if this call made them a member. Creates a row if there is none, or accepts a pending invite. After a decline they join without the refused invite's permissions; logs `member:joined_after_decline`. Any other inactive row stays inactive. Registration into a group uses it, and calls `USER_REGISTERED_HANDLER` for an existing account only when `joined` is `True` |
| `GroupMember.accept_pending_for_new_account(user)` | Accepts every pending invite of an account that has never signed in. Emailed account setup calls it before the sign-in is recorded |

Nothing in the database stops one person having several rows in a group, for
example an invite beside an active or a switched-off membership. Joining and
answering then act on one row: an active one, else the newest pending, declined,
then ordinary inactive one. Its permissions are never combined with another
row's. The person's other pending and declined rows in the group are deleted, each
logged as `member:invite_removed`; ordinary rows never are. An active member who
accepts or declines keeps the membership unchanged. These calls lock the
person's `User` row and then their member rows, so code that locks both must use
the same order.

Over REST, a viewer without the platform account view (`view_users`,
`manage_users`, `users`, superuser) never sees who a pending or declined row belongs to.
The row is left out of lists, counts, aggregates and exports, and its detail
uses the `pending` graph whatever `graph` is asked for. Nobody can set
`is_active` on it. `DELETE` revokes it; other member rows still cannot be
deleted over REST. A REST save cannot move it to another group (400): the person
was asked about one group only. Queries of your own that read `GroupMember` must filter on
`is_active=True`, or leave these rows out, before showing people.

`GroupMember.send_invite()` sends the `group_invite` email, or account setup
to someone who has never signed in. The seed template changed with #8764. A
deployment that already has its own `group_invite` row keeps its old wording
("You've been added…") until someone edits it.

**Answers and other writes can overlap.** Every `save()` of an existing row that
writes `group`, `is_active`, `invite_status` or `permissions` locks the row and
decides from what is stored now:

- `invite_status` stays as stored. Only `Group.invite`, `accept_invite`,
  `decline_invite` and `join` change it; a value you assign is not saved.
- `is_active` and `permissions` keep what is stored, plus only what this copy
  changed since it was loaded. So a permission edit on an older copy does not
  undo an accept, a decline or a new invite, or bring back old grants.
- Setting `is_active` on an unaccepted invite raises `PermissionDeniedException`,
  from server code too.
- A group change raises `ValueException` when `is_active` or `invite_status`
  changed since the copy was loaded.
- Saving a row that was deleted raises `ValueException` instead of inserting it
  again.

`accept_invite` and `decline_invite` return `False` when that person no longer
has a pending invite to that group. Queryset `.update()` skips all of this.

### Member save transactions

`GroupMember.save()` encloses the member write and its synchronous Django
`pre_save`/`post_save` receivers in one transaction on the write database.
A receiver that raises rolls back that save and its same-database cleanup.
This lets applications remove dependent access together with a member role.
Receivers must propagate cleanup failures and use the signal's `using` alias.
Schedule external notifications with `transaction.on_commit(..., using=using)`.

The boundary covers each save, including `add_permission` and
`remove_permission`. `set_permissions` (the REST and invite path) applies every
toggle in memory and saves once, so a multi-permission payload is all or
nothing: a refused toggle leaves the row unchanged. Server code can do the same
with `add_permission(perm, commit=False)` / `remove_permission(perm,
commit=False)` followed by one `save()`. Bulk updates bypass saves and signals.
Use ordinary `save()` inside application-owned transactions; the legacy
`atomic_save()` helper still explicitly commits after `save()` returns.

### Permission change audit

Every `GroupMember.save()` that changes which permissions are granted writes
one `Log` record, kind `member:permissions_changed`, inside the save's
transaction. The before value is read from the locked row, not the loaded
instance, so in-place edits and every write path (REST, invite,
`add_permission`/`remove_permission`, a direct assign plus `save()`, the Django
admin form) are covered. A save that changes no grant writes nothing;
`touch()` (`update_fields=['last_activity']`) skips the check, as does any
`update_fields` without `"permissions"`.

| Log field | Value |
|---|---|
| `uid` | the actor (the member an API key acts as, else the request user); `0` with no request |
| `gid` | the member's group |
| `model_name`, `model_id` | `account.GroupMember`, the member id |
| `created` | the time |
| `log` | JSON: `member_id`, `user_id`, `username`, `group_id`, `added`, `removed`, `before`, `after`, plus `"actor": "system"` with no request |

`before`/`after` map each granted permission name to `true`; stored values are
never recorded. Readers are the `Log` model's: global `manage_logs`,
`view_logs`, `security` or `admin`. `Log` has no group scoping, so group
managers cannot read these records.

Queryset `.update()`, `bulk_update` and raw SQL bypass `save()` and write no
record; write member permissions through `save()`. If a host routes `Log` to
another database, the record and the member save are not in one transaction.

### Membership moves and the fixed person (#12924)

Over REST a membership's **person never changes**: an update that sets `user`
or `user_id` to someone else is refused with 400, whoever asks. Its **group**
can change, but only for a caller with manage rights on both groups, from
their nearest membership in each (see
[REST permissions](../rest/permissions.md#moving-a-row-to-another-group)).
Without rights on the destination the update gets 403 and a
`group_move_denied` incident, and the row stays. An allowed move writes one
`Log` record, kind `member:moved`, after the save: `member_id`, `user_id`,
`from_group_id`, `to_group_id`, `actor_id`. The two group ids are the group
the row was stored in and the group it ends in, whichever of `group` and
`group_id` the body used; a body that ends where it started logs nothing.
A moved member keeps their permissions. So for each one they hold that
`MEMBER_PERMS_PROTECTION` names, the caller must also be allowed to give it in
the new group, or the update gets 403. Members without such permissions move
as before.

**Switching a member off keeps their permissions.** Setting `is_active` back
to true brings them back, protected ones included, and anyone who manages
members can do that. To end what a person may do for good, remove the
permissions too. REST does not delete memberships; server code can. An
[API key](api_keys.md#deactivation) keeps its permissions in the same way.

A refused request writes nothing. During a REST save `set_permissions` leaves
its write to the framework's single save, which runs only after the move,
person and create checks pass. Called from server code it still saves at
once.

A REST create lands in `request.group` only; a body `group` that differs is
refused with 403, the same rule as `Setting`. Server code that saves a
`GroupMember` directly (support tools moving a member) is not checked and adds
no query.

### Membership Tiers: `member` vs `full_member`

`GroupMember.has_permission` recognizes two membership tiers:

- **`"member"`** — the view tier. Satisfied by ANY member row, unconditionally.
- **`"full_member"`** — the write tier. Satisfied by a member row that is **not
  marked guest**: the marker is `permissions["guest"]` (any truthy value), set
  and cleared with `member.add_permission("guest")` /
  `member.remove_permission("guest")`. The marker's absence (or a falsy value)
  means full member, so existing rows are unaffected.

```python
member.add_permission("guest")            # mark view-only
member.has_permission("full_member")      # False
member.has_permission("member")           # True — view tier untouched
member.remove_permission("guest")         # restore full membership
```

Rules that follow from the design:

- **`full_member` is derived, not grantable, on member rows.** A stored
  `permissions["full_member"]` key is ignored — the guest marker alone decides.
  To promote a guest, remove the marker.
- **Marking guest does not strip or freeze other grants.** A row with
  `{"guest": true, "manage_group": true}` still passes every tier that ORs in
  `manage_group` — including the gate that lets it clear its own marker.
  **Demoting an existing manager = remove their manage-level perms AND set the
  marker.** A plain guest (marker only) cannot clear its own flag.
- **Who may set/clear the marker**: the standard `can_change_permission` gate
  (member-level `manage_group`/`manage_members`/`manage_users`/`manage_groups`,
  or a global manager). Tune per-key via `MEMBER_PERMS_PROTECTION` — the bare
  (non-`sys.`) form checks the acting member's OWN row, so
  `{"guest": ["manage_groups"]}` only narrows which member-level term
  qualifies; to actually require a *global* grant, use the `sys.` prefix:
  `{"guest": "sys.manage_groups"}`. Note the gate's global short-circuit runs
  **before** the protection map is read: a user holding global `manage_groups`
  or `manage_users` can always set or clear the marker, regardless of any
  `MEMBER_PERMS_PROTECTION` entry. A group API key is not a global user: for a
  permission the map names, the key must itself hold what the map asks, and it
  never meets a `sys.` requirement. For any other permission its own
  `manage_groups`/`manage_users` (or `groups`/`users`) is enough. A key that
  acts as a person, or a group token, is judged by that person's membership in
  the group alone, and never meets a `sys.` requirement either. The gate is also skipped for a **no-op** —
  submitting a key whose value matches the stored state changes nothing and so
  needs no authority. That matters because the admin UI submits every switch on
  every save; without it, populating `MEMBER_PERMS_PROTECTION` at all would
  return a bare 403 on unrelated member edits. Real grants and revocations are
  still gated.
  The map is the settings-file value with the platform-wide `Setting` row
  merged under it: a row can add protected keys but never remove or loosen one
  the file names, and a blank row adds nothing. A malformed map in either
  source refuses every member-level change (global managers excepted) rather
  than reading as empty — see
  [`MEMBER_PERMS_PROTECTION`](../helpers/settings_reference.md#member).
- **Reserved keys on upgrade**: `guest` and `full_member` now carry framework
  meaning inside `GroupMember.permissions`. Deployments upgrading past this
  version should audit existing rows for either key — a pre-existing
  `full_member` grant is now ignored on member rows, and a pre-existing
  `guest` key (if used for an unrelated purpose) now marks those members
  view-only.
- **One row per (group, user) is assumed.** `Group.get_member_for_user`
  resolves a single row (`.last()` — the newest), so if duplicate member rows
  exist for a user, an unmarked duplicate wins over a marked one and the guest
  restriction fails open. `Group.add_member` uses `get_or_create` and never
  duplicates; schema-level uniqueness is tracked as a hardening follow-up.
- **`ApiKey.has_permission` is asymmetric here**: a key passes `"member"`
  unconditionally, but `"full_member"` on a key is an ordinary stored perm —
  False unless explicitly granted to the key.
- **`User.has_permission("full_member")`** is False for non-superusers unless
  explicitly granted in the user's global dict. Because
  `Group.user_has_permission` consults the global dict **first**, a global
  `full_member` grant (or superuser) overrides the per-group guest marker in
  every group — intentional platform-operator semantics.
- **Compose write tiers** as `["manage_group", ..., "full_member"]` — a bare
  `["full_member"]` list locks out platform operators who have no member row.

## request.group

When a request includes `?group=<id>`, `MojoMiddleware` and auth decorators auto-populate `request.group` with the `Group` instance if the user is a member. Only **effectively active** groups resolve (`Group.get_active` — see [Effective activeness](#membership) above) — an inactive group's id, including an active child under a deactivated ancestor, behaves exactly like a nonexistent one (`request.group` stays `None`, no touch side effect), for both the `group=` and `group_uuid=` params. `GET /api/group/<pk>/member` follows the same contract: it resolves via `Group.get_active` and returns one indistinguishable `403` for every non-member outcome (nonexistent, inactive, or not a member), only `touch()`ing the group/member (a one-column `last_activity` update) after membership in an effectively active group is confirmed. All permission checks and list queries are then scoped to that group — **except** endpoints gated with `@md.requires_global_perms`, which never consult `request.group` at all (global `User.permissions` or superuser only). See [Global vs Group-Scoped Permission Checks](../core/permissions.md#global-vs-group-scoped-permission-checks).

```python
# In a REST handler
if request.group:
    queryset = queryset.filter(group=request.group)
```

## Webhook Secret

`Group` stores a per-tenant HMAC-SHA256 signing secret inside its `MojoSecrets` blob (no migration). Three methods manage it:

```python
# Read — safe for verify paths; returns None if not yet minted
secret = group.get_webhook_secret()                  # auto_create=False

# Read with auto-mint — use on the emitter side
secret = group.get_webhook_secret(auto_create=True)

# Full record with timestamps
info = group.get_webhook_secret_info(auto_create=True)
# objict(value="wsec_…", created_at="…", last_rotated_at="…")

# Rotate — new value, preserves created_at, advances last_rotated_at
info = group.rotate_webhook_secret()
```

The secret format is `"wsec_"` + 48 alphanumeric characters. The REST endpoint `POST /api/group/webhook_secret` exposes read and rotation to operators with `manage_group` permission. See [Webhook Signing](webhook_signing.md) for the full signing and verification pattern.

Each Group's active webhook delivery targets are managed through the `WebhookSubscription` model (`group.webhook_subscriptions` related name). See [Webhook Subscriptions](webhook_subscriptions.md) for the subscription registry and fan-out dispatcher.

## Activity Tracking

```python
group.touch()   # updates last_activity (rate-limited by GROUP_LAST_ACTIVITY_FREQ)
```

`touch()` writes only the `last_activity` column, like `User.touch()`. It does
not call `save()`: `modified` does not move, `post_save` receivers do not
fire, and a disable, token-epoch bump or metadata change committed after the
group was loaded is never written back.

## Moving a group between trees

A change of `parent` that changes the **top of the tree** the group sits under
— attaching a top-level group beneath another tree, detaching a sub-group, or
moving it from one tree to another — needs the same global `manage_groups` or
`groups` permission (or a superuser) as the two link-address keys above, and a
group API key or group token never passes. The link resolver trusts a group by
the top of its tree, so a group moved into a tenant could otherwise bring an
address with it.

## Moving a group inside its tree, and creating one under a parent

A group's parent decides which settings, sign-in rules, administrators and API
keys reach it, so a REST save may change it only for a caller with authority
over both ends (`Group._guard_parent_change`):

- **A move inside one tree** needs save rights (`SAVE_PERMS`) on the parent the
  group leaves **and** the parent it joins.
- **A new group with a parent** needs them on that parent.
- The global `manage_groups` or `groups` permission (or a superuser) passes
  both, as it does for a move between trees.

"Save rights on a parent" (`Group._may_manage_tree_position`) means a member
row on that parent or one of its ancestors that holds a `SAVE_PERMS` grant; for
a group API key or group token, that the parent is inside the tree the
identity is confined to and it holds the permission. Three things follow from
how that is read:

- **A `manage_group` on the user row does not count.** `user_has_permission`
  accepts it for every group, so it says nothing about one parent; the helper
  calls it with `check_user=False`. That holder can still save any group and
  create a top-level one, but cannot place a group under a parent or move one
  between parents without the member grant.
- **The nearest member row decides.** `get_member_for_user` returns the first
  row found walking up, so a tenant manager who also has a plain member row on
  a branch is refused there. It fails closed; remove the plain row or put the
  grant on it.
- **A key cannot move its own group**: the parent it would leave is outside
  the key's tree.

The decision compares the stored `parent_id` with the new one, so a payload
that repeats the current parent is not a move. It runs in `on_rest_pre_save`
and again in `save()`, for a move and for a new group. That second pass is
the one that counts. By then `save()` holds row locks on the group itself, on
the new parent and every ancestor of it, and on the parent it leaves and
every ancestor of that, and it keeps them to the write. The new parent is
read again by primary key, so a parent that left the tree while the save was
in flight is judged as it now stands, and no parent involved can move between
the decision and the write. A save that moves one of those rows waits for
this one. Member rows are not locked: a grant removed while a save is in
flight may still carry that save.

**Server code is not checked.** The guard belongs to the REST save. A plain
`group.save()`, `Group.objects.create(parent=...)`, a queryset `.update()` and
Django admin set a parent with no permission question, here and for a move
between trees. `update_from_dict` runs the REST hooks, so outside a request it
is refused like any caller with no rights. Code that moves groups on a user's
behalf must check that user itself.

## Letting a parent's administrators create sub-groups

`Group` has no tenant field, so `POST /api/group` normally needs a **global**
group permission (`manage_groups`, `manage_group` or `groups` on the user
row). A tenant administrator who manages their organization only as a member
cannot create groups under it.

A parent can be opted in so that they can. Set the protected key
`allow_member_subgroups` to `true` on that parent:

```python
from mojo.apps.account.models.group import SUBGROUP_POLICY_KEY  # "allow_member_subgroups"

org.set_protected_metadata(SUBGROUP_POLICY_KEY, True)   # server code
org.allows_member_subgroups()                           # True only for exactly True
```

Over REST, a system admin switches it with the Group action
`allow_member_subgroups` (#9126):

```
POST /api/group/<id>
{"allow_member_subgroups": true}      # or false
→ {"status": true, "allow_member_subgroups": true}
```

The action takes a signed-in person whose **own** global permissions hold
`manage_groups` or `groups` (or a superuser), the same bar as `disable` /
`reactivate`. A member-level grant, a group API key and a group token are
refused, and so is a value that is not a boolean (400). Off removes the key.
The action re-reads the row under its lock before it writes, so it never puts
back protected metadata that was loaded earlier in the request. A no-op writes
nothing, and every change is logged as `group:subgroup_policy_changed`.
Because an action runs after the fields are saved, `Group.on_rest_save`
judges the switch first: a body that carries it alongside field edits, a
create, or a nested save of the group (`{"parent": {...}}`) is refused before
anything is written when the caller may not switch or the value is not a
boolean.

It is also an ordinary protected key, so a superuser or a holder of
`admin_compliance` / `admin_verify` can still write it through
`metadata.protected` (see [Protected Metadata](#protected-metadata)). A
tenant's own administrators cannot turn it on or off by any route.

Once it is set, `Group.on_rest_handle_create` admits a create whose `parent`
(or `parent_id`) is that group when the caller:

- **is a person.** A signed-in user, including their own per-user API key and
  OAuth session, as for every other member-grant check. A group API key or
  group token never takes this path, whatever it holds.
- **manages the parent as a member.** A member row on the parent or one of its
  ancestors that holds a `SAVE_PERMS` grant (`Group._may_manage_tree_position`
  rules: the nearest row decides, and a `manage_group` on the user row does
  not count).
- **names one parent.** `parent` and `parent_id` must agree and convert to an
  id the way the save converts them. `request.group` (`?group=`) is never
  read.

The parent must also be effectively active (it and every ancestor). The policy
is read from the parent's **own** row only. It does not pass to descendants, so
the administrators of a child created this way cannot create under that child
unless the platform opts the child in too. A new child cannot carry the policy
itself: its `metadata.protected` write is refused like any other.

A caller who is not admitted gets the base create's refusal, unchanged: 401
when signed out (whatever the parent, so the answer does not reveal which
groups are opted in), 403 otherwise. Global holders take the base path exactly
as before, so nothing changes for them.

`save()` judges an admitted create again, inside its transaction, after it has
locked the parent and every ancestor (`Group._guard_policy_create`). It re-reads
the parent and requires that it is still the admitted one, still carries the
policy, is still effectively active, and is still managed by the caller. A
policy switched off, a deactivation or a move that landed first refuses the
create. One that comes later waits for this write. Member rows are not
locked: a grant removed while the create is in flight may still carry it, as
for any move or create under a parent.

Every admitted create logs `model:created` and a `group:subgroup_created`
entry naming the parent. The assistant's create-record tool gates on the
caller's global permission directly and does not apply this policy.

## Hierarchy integrity

All parent-chain reads use `services/group_hierarchy.py`. The traversal tracks
visited ids, applies a fixed depth bound, and raises on a cycle, missing row,
unsaved parent, or excessive depth. Authorization-facing callers catch that
failure only to deny: corrupt ancestry never becomes an implicit root or
active group. Parent writes run in a transaction, lock the edited row and
candidate ancestry, and reject self-parenting or parenting beneath a
descendant. Do not add a second hand-written `while group.parent` traversal.

## Settings

| Setting | Default | Description |
|---|---|---|
| `GROUP_LAST_ACTIVITY_FREQ` | `300` | Min seconds between activity updates |
