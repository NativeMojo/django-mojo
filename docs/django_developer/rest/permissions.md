# REST Permission System — Django Developer Reference

## How RestMeta Permissions Work

Every model with `RestMeta` gets automatic CRUD via `Model.on_rest_request(request, pk)`. The framework handles permission checks, list filtering, pagination, and serialization.

## Permission Flow

```
on_rest_request(request, pk)
  ├─ pk provided:
  │    GET    → on_rest_handle_get(request, instance)    → checks VIEW_PERMS on instance
  │    POST   → on_rest_handle_save(request, instance)   → checks SAVE_PERMS → VIEW_PERMS on instance
  │    DELETE  → on_rest_handle_delete(request, instance) → checks CAN_DELETE, then DELETE_PERMS → SAVE_PERMS → VIEW_PERMS on instance
  │
  └─ no pk:
       GET    → on_rest_handle_list(request)             → step 0: LIST_REQUIRES_GROUP check (400 "group required");
                                                           then VIEW_PERMS (system-level first, then owner/group fallback)
       POST   → on_rest_handle_create(request)           → checks SAVE_PERMS → VIEW_PERMS
       POST with `batched` list (CAN_BATCH=True)
              → on_rest_handle_batch(request)            → class-level SAVE_PERMS → VIEW_PERMS gate, then a per-row
                                                           instance check (see "Batch Save Permissions" below)
```

## RestMeta Properties

| Property | Default | Purpose |
|---|---|---|
| `VIEW_PERMS` | `[]` | Permissions needed to view/list. Empty = public. |
| `SAVE_PERMS` | `[]` | Permissions needed to create/update. Falls back to VIEW_PERMS if empty. |
| `DELETE_PERMS` | `[]` | Permissions needed to delete. Falls back to SAVE_PERMS → VIEW_PERMS. |
| `CREATE_PERMS` | `[]` | Permissions needed to create (POST without pk). Falls back to SAVE_PERMS. |
| `CAN_DELETE` | `False` | Must be `True` for DELETE to work at all. |
| `CAN_UPDATE` | `True` | Set `False` to block PUT/POST against an existing instance (pair with `CAN_CREATE`/`CAN_DELETE`). Supersedes the deprecated `CAN_SAVE` — see below. |
| `NO_REST_SAVE` | `False` | Blocks POST/PUT entirely. |
| `NO_REST` | `False` | Blocks all REST operations. |
| `OWNER_FIELD` | `"user"` | FK field name pointing to the owning user. Used with `"owner"` perm. |
| `GROUP_FIELD` | `"group"` | FK field name pointing to the owning group. May be a related path (e.g. `"original_file__group"`, `"agent__project"`). Governs detail + list + `?group=` scoping and create-time auto-assign — see [Group-Scoped Permissions](#group-scoped-permissions). |
| `LIST_REQUIRES_GROUP` | `False` | Opt-in. A non-platform caller who lists without a resolved group gets 400 `"group required"` instead of the union of their groups. Covers count, `_stats` and downloads. For group-scoped models only. See [Requiring a group on lists](#requiring-a-group-on-lists-list_requires_group). |
| `CREATED_BY_OWNER_FIELD` | `"user"` | FK field auto-stamped with `request.user` on create when the body omits it. Set to `None` to disable auto-stamping entirely. See "Create-time owner stamping" below. |
| `UPDATED_BY_OWNER_FIELD` | `"modified_by"` | FK field set to `request.user` on every update. Unlike `CREATED_BY_OWNER_FIELD`, the update-path stamp always overwrites — "who last modified" is an actor fact, not a body fact. Both are skipped entirely when there is no real actor; see "When there is no real actor" below. |
| `DENY_AI` | `False` | Shorthand — denies all assistant model access, including context attachment, regardless of verb. |
| `DENY_AI_VIEW` | `False` | Blocks assistant context attachment plus `describe_model`, `query_model`, `aggregate_model`, `export_data`, and `add_context`. |
| `DENY_AI_CREATE` | `False` | Blocks the create path of the assistant's `save_model_instance`. |
| `DENY_AI_UPDATE` | `False` | Blocks the update path of the assistant's `save_model_instance`. |
| `DENY_AI_DELETE` | `False` | Blocks the assistant's `delete_model_instance`. |

## `CAN_UPDATE` — block writes to existing instances

`CAN_UPDATE` gates PUT/POST on an existing pk, mirroring how `CAN_CREATE` gates creates and `CAN_DELETE` gates deletes. Default `True` — no existing model changes behavior unless you opt in. Set `False` to make a model append-only:

```python
class RestMeta:
    CAN_CREATE = False
    CAN_UPDATE = False   # blocks PUT to existing rows
    CAN_DELETE = False
```

On denial the REST layer returns `403` with `error = "UPDATE not allowed: <ModelName>"` and emits a `feature_disabled` incident event — a distinct category so operators can tell the block is policy, not a per-user permission shortfall. `CAN_DELETE=False`, `CAN_CREATE=False`, and `CAN_BATCH=False` use the same `feature_disabled` category, each with a distinguishable `branch` (`can_update_false`, `can_delete_false`, `can_create_false`, `can_batch_false`). Batch save enforces `CAN_UPDATE`/`CAN_CREATE` per row too, dropping the offending rows with the same `feature_disabled` category under branches `batch_can_update_false` / `batch_can_create_false` (see [Batch Save Permissions](#batch-save-permissions)).

### `CAN_SAVE` is deprecated

Earlier versions referenced `CAN_SAVE` in RestMeta, but `rest.py` never read it — so `CAN_SAVE = False` on models like `LoginEvent` and `ShortLinkClick` did not actually block updates. `CAN_UPDATE` is the real gate. `CAN_SAVE` is now honored as a one-release deprecated alias: the framework prefers `CAN_UPDATE` when both are set, and emits a one-shot `logit.warning` for any class that still uses `CAN_SAVE` alone. Rename your models to `CAN_UPDATE` before the next release.

## Create-time owner stamping

When a row is created, the framework auto-assigns `CREATED_BY_OWNER_FIELD` (default `"user"`) to `request.user` — **but only when the body did not provide a value for that field**. This mirrors the long-standing behavior for `group`: body wins, auto-fill covers the omitted case.

```python
# Self-signup path (body omits user) — framework stamps request.user.
POST /api/shortlink/shortlink   body: {code: "abc"}          → user = request.user

# Admin enrols another user (body sets user) — framework respects it.
POST /api/routes/operator       body: {user: 7, group: 1}    → user = 7

# Explicit null / 0 / "" → coerced to None → auto-stamp still kicks in.
POST /api/shortlink/shortlink   body: {user: null}           → user = request.user
```

### When there is no real actor

The stamp needs someone real to attribute the write to. It resolves, in order:

1. `request.acting_user` — the member an `ApiKey` acts as, when the key is linked.
2. `request.user`, **only when it is an actual model instance**.

Anything else — an unlinked `ApiKey`, an anonymous caller, or the
`system_request()` pseudo-user used by jobs, crons and management commands —
yields no actor, and the field is **left as it is**: null on create, unchanged
on update. It is never assigned a non-`User` value, which would raise
`ValueError: Cannot assign ... must be a "User" instance`.

A background caller that needs its writes attributed to a real user should bind
one for the duration of the work with `ACTIVE_REQUEST.set(...)` — see
[Programmatic (Non-HTTP) Usage](../core/mojo_model.md#the-system-request). Note
that a model whose owner field is **not** nullable will now fail at the database
instead, since there is nothing to put in it.

**Audit caveat on the update path.** Leaving `UPDATED_BY_OWNER_FIELD` alone
means the *previous* editor stays in it, while a `modified` timestamp
(`auto_now`) still advances — so a system-context write leaves the row reading
"modified at T by user X" for a change X did not make. `modified_by` feeds no
permission decision, so this is audit fidelity rather than access control, but
bind a request for any system-context write to a row whose edit history is
meant to be trustworthy.

### Security implications

This default is permissive: **any caller with `SAVE_PERMS` on the model can designate another user as the record's owner by including `user` in the body**, provided they also pass the per-FK `VIEW_PERMS` check on `account.User` (`view_users` / `manage_users` / `users`). The framework does not enforce "admin-only" semantics on the owner field — that is per-model policy.

If you need strict self-ownership for a model (i.e. the framework must guarantee `user == request.user` on create regardless of body), disable the auto-stamp and re-assert in `on_rest_pre_save`:

```python
class RestMeta:
    CREATED_BY_OWNER_FIELD = None   # disable framework auto-stamp
    SAVE_PERMS = ["owner", "manage_foo"]

def on_rest_pre_save(self, changed_fields, created):
    if created:
        self.user = self.active_user   # pin to the caller; ignore body
```

Or — for models like `Operator` where admins legitimately create rows for other users — keep the default and add an explicit gate in `on_rest_pre_save`:

```python
def on_rest_pre_save(self, changed_fields, created):
    if created and self.user_id != self.active_user.id:
        if not self.active_user.has_perm("manage_routes"):
            raise me.PermissionDeniedException("manage_routes required to create operator for another user")
        # plus membership / activity checks for the target user
```

### Opt-out quick reference

| Behavior needed | How |
|---|---|
| Default — self-signup works, admin-for-another-user works with proper perms | Do nothing. |
| Auto-stamp a field other than `user` (e.g. `created_by`) | `CREATED_BY_OWNER_FIELD = "created_by"` |
| No auto-stamp at all | `CREATED_BY_OWNER_FIELD = None` |
| Force caller identity on create regardless of body | `CREATED_BY_OWNER_FIELD = None` + re-assign in `on_rest_pre_save` |

## Assistant Access Flags

The `DENY_AI_*` flags are **defense in depth on top of REST permissions**. They let model authors express "this model should not be accessible through the LLM assistant, even to users who have the REST perms for it." Ordinary model REST continues to work unchanged for human-driven requests; assistant tools and `POST /api/assistant/context` honor the flags.

| When to use | Typical flag |
|---|---|
| A model an operator could touch via the UI but the LLM shouldn't (e.g. `account.User` membership edits) | `DENY_AI_UPDATE` |
| Append-only / audit-style rows (`LoginEvent`, `Click`) that should never be mutated via chat | `DENY_AI_CREATE` + `DENY_AI_UPDATE` + `DENY_AI_DELETE` |
| Models containing secrets the LLM should not even introspect | `DENY_AI_VIEW` |
| Anything the LLM should stay away from entirely | `DENY_AI` |

The gate runs **before** the REST permission check in the assistant tools, so denied requests return a distinct error — `"<model> is not available to the assistant"` — that tells the user a permission change will not help. Denials emit a level-4 informational `assistant_ai_denied` incident event for operator visibility; these are expected policy events, not attack signals.

```python
class RestMeta:
    VIEW_PERMS = ["view_users", "users"]
    SAVE_PERMS = ["manage_users", "users"]
    DENY_AI_UPDATE = True   # humans via UI still fine; assistant cannot update
    DENY_AI_DELETE = True
```

Paths that honor the flags: `POST /api/assistant/context`, `describe_model`, `query_model`, `aggregate_model`, `export_data`, `add_context`, `save_model_instance` (create vs update picked from pk presence), and `delete_model_instance`.

## Special Permission Strings

| String | Meaning |
|---|---|
| `"all"` | No authentication required (public) |
| `"authenticated"` | Any logged-in user |
| `"owner"` | The instance's `OWNER_FIELD` matches `request.user` |
| `"member"` | Any member of the row's owning group (via `GROUP_FIELD`) — no per-member grant needed |
| Any other string | Checked via `request.user.has_permission(perm)` |

`"member"` is meaningful only on a group-scoped model (a direct `group` FK or
`RestMeta.GROUP_FIELD`) — `GROUP_FIELD` is what resolves "the row's owning
group" to check membership against. It is honored by `GroupMember.has_permission`
and `ApiKey.has_permission` (both always return `True` for it — a group-scoped
API key of the tenant satisfies it too), but **not** by `User.has_permission`,
which has no `"member"` case. That asymmetry is the point: it is not a global
grant, so it only ever widens access within the group-membership check that
`GROUP_FIELD` confinement already applies — a user with no membership in the
row's group still reads nothing. Reserve the literal string `member` as a
*global* `User` permission for nothing else; granting it platform-wide would
defeat the group confinement. See `mojo.apps.docit.models.book.Book.RestMeta`
for a real usage — `VIEW_PERMS` includes `"member"` so any member of a book's
group can read that group's docs without an explicit per-user grant.

## The "owner" Permission

`"owner"` is a special string in permission lists. It enables user-scoped access:

### For detail (GET/PUT/DELETE with pk):
`rest_check_permission` checks `instance.{OWNER_FIELD}.id == request.user.id`. If the requesting user owns the instance, permission is granted.

### For list (GET without pk):
`on_rest_handle_list` has a fallback path. If the user doesn't have system-level permissions but `"owner"` is in `VIEW_PERMS`, it filters the queryset: `Model.objects.filter({OWNER_FIELD}=request.user)`.

**The flow is:**
1. Try system-level perm check (e.g., does user have `"view_admin"`?)
2. If YES → `on_rest_list(request)` with **all** objects (admin sees everything)
3. If NO and `"owner"` in VIEW_PERMS → `on_rest_list(request, filtered_queryset)` with **owner's objects only**
4. If NO and the model is group-scoped (a direct `group` FK **or** a `RestMeta.GROUP_FIELD`) → check group-level permissions, filter by `{GROUP_FIELD}__in=<groups where the user holds the perm>`
5. Otherwise → 403 or empty list

### Example: Owner-scoped with admin override

```python
class Conversation(models.Model, MojoModel):
    user = models.ForeignKey("account.User", on_delete=models.CASCADE)

    class RestMeta:
        VIEW_PERMS = ["view_admin", "owner"]
        OWNER_FIELD = "user"
        CAN_DELETE = True
```

- User with `view_admin` → sees all conversations, can delete any
- User without `view_admin` but is owner → sees only their own, can delete their own
- User without `view_admin` and not owner → 403

### Example: Owner-only (no admin override)

```python
class UserNote(models.Model, MojoModel):
    user = models.ForeignKey("account.User", on_delete=models.CASCADE)

    class RestMeta:
        VIEW_PERMS = ["owner"]
        SAVE_PERMS = ["owner"]
        OWNER_FIELD = "user"
```

- Only the owning user can see, create, and edit their notes
- No admin override

## Group-Scoped Permissions

A model is **group-scoped** when it has a direct `group` FK **or** it declares
`RestMeta.GROUP_FIELD`. When the user lacks system-level permissions, the
framework checks whether they hold the required permission within any group and
filters to those tenants:

```python
groups_with_perms = request.user.get_groups_with_permission(perms)
group_field = cls.get_rest_meta_prop("GROUP_FIELD", "group")   # may be a related path
queryset.filter(**{f"{group_field}__in": groups_with_perms})
```

`get_groups_with_permission` (like `get_groups`/`get_group_ids`) only yields
**effectively active** groups by default — a member grant in a deactivated
group, or one under a deactivated ancestor, contributes no rows to the
narrowed queryset (maestro item 56). See
[Core → Permissions](../core/permissions.md#instance-level-permission-hooks).

This governs **all three** access paths consistently — the bare-list member
fallback (above), the `?group=` narrower (`on_rest_list`), and detail
permission checks. For detail (GET/POST/DELETE on a pk), the framework resolves
the **instance's** owning group by traversing `GROUP_FIELD` and checks
membership against that group — so a caller cannot read another tenant's row by
passing their own `?group=`. `request.group` is set automatically to the
resolved instance group.

### Permissions inherited from parent groups

`Group.user_has_permission` decides from the user's **nearest** active
membership: their own membership in the group, or else the closest parent
group they belong to. Rights are inherited by default, and the closest
membership wins (#14913):

- Bob is a member of group A. B is a child of A, and C is a child of B. With
  no membership in B or C, Bob has his A permissions in B and C.
- If Bob is given his own membership in B, his A permissions no longer count
  in B or C. In C, only his B permissions matter, whether they grant more or
  less than his A permissions.

The walk covers every depth the hierarchy allows
(`group_hierarchy.MAX_ANCESTOR_DEPTH`). A deactivated group or ancestor
darkens the whole chain. Platform-wide user permissions still grant
everywhere.

`Group.get_member_for_user(check_parents=True)` returns the same nearest
active membership, but stops at 8 levels; it serves callers that need the row
itself (graph choice, member-level permission edits).

### Moving a row to another group

An update is authorized against the row **as stored**. When the update then
changes the row's owning group (the direct `group` FK, or the local FK a
`GROUP_FIELD` names, in any spelling: `group`, `group_id`, `?group=`), the
framework re-runs the model's own `["SAVE_PERMS", "VIEW_PERMS"]` check with
the row in its **destination** group, using the nearest-membership
resolution above (#12924). A move to no group needs the platform-wide permission.

Without it the update is refused with **403**, nothing is saved, and a
`group_move_denied` incident is filed (`model_name`, `model_id`,
`from_group_id`, `to_group_id`). A destination the caller cannot even view,
or that does not exist, counts as a refused move too, instead of the silent `fk_attach_denied` skip.
Single, batch and assistant updates all reach this check through
`on_rest_save`. `?group=` naming the row's current group is still a no-op
(#9250). Server code that saves the model directly is not checked.

An `ApiKey` and a `GroupMember` take their permissions along. So the caller
must also be allowed to give each protected one in the new group: see
[`APIKEY_PERMS_PROTECTION`](../account/api_keys.md) and
[`MEMBER_PERMS_PROTECTION`](../helpers/settings_reference.md#member). That
refusal is a 403 too, filed as `user_permission_denied`.

### Creating a row in another group

A create is authorized in the **request's** group (`?group=`, or `group` in the
body). The body can still land the row in a different one: `group_id`, the FK a
`GROUP_FIELD` names, or the parent record a related `GROUP_FIELD` path runs
through. When the landing group differs, the framework re-runs the model's
`["CREATE_PERMS", "SAVE_PERMS", "VIEW_PERMS"]` check in the **landing** group,
with the same nearest-membership resolution (#11429). A row that would land in
no group needs the platform-wide permission.

Without it the create is refused with **403**, nothing is saved, and a
`group_create_denied` incident is filed (`model_name`, `requested_group_id`,
`landing_group_id`). In a batch, a refused row follows the existing
[batch rules](#batch-save-permissions).

The check passes no instance, on purpose: the new row was just stamped with its
creator, so an `"owner"` entry in `SAVE_PERMS` would approve every create.

Unchanged:

- A request that names no group has nothing to compare, so it is not re-checked.
- A group the caller cannot view, or that does not exist, is still skipped
  (`fk_attach_denied`), and the row lands in the request's group.
- Models any signed-in user may create (`CREATE_PERMS = ["authenticated"]`)
  still accept another group.
- `system_request()` holds every permission, and server code that saves the
  model directly is not checked.

### `GROUP_FIELD` — naming a non-`group` or indirect owning FK

`GROUP_FIELD` defaults to `"group"`. Set it when the owning-group FK has a
different name, or when the tenant is reached through a related path:

```python
class FileRendition(models.Model, MojoModel):
    original_file = models.ForeignKey("fileman.File", ...)   # File has the group FK

    class RestMeta:
        VIEW_PERMS = ["view_fileman", "manage_files", "files"]
        GROUP_FIELD = "original_file__group"    # related path — traversed to the Group
```

```python
class AgentTask(models.Model, MojoModel):
    agent = models.ForeignKey("maestro.Agent", ...)          # Agent.project is the tenant Group

    class RestMeta:
        GROUP_FIELD = "agent__project"          # FK named "project", reached via "agent"
```

Notes:
- The path is traversed null-safe hop-by-hop; a null link along the way yields
  "no group" (fail-closed — the flat user/superuser check still applies).
- **"No group" is a real answer, and it is binding.** Before a per-instance
  permission check, `request.group` is re-bound to the row's owning tenant
  **unconditionally** — including to `None`. A row whose tenant path resolves to
  null belongs to no tenant, so any `?group=` / `?group_uuid=` the caller sent is
  discarded, the group-membership branch is skipped, and authorization falls
  through to the caller's **global** permissions. A `GroupMember` grant is not a
  global permission, so tenant-level access never reaches a null-tenant row.
  This is identical for a direct `group` FK and for a `GROUP_FIELD` (plain or
  related path) — the two shapes cannot diverge, because both resolve through
  one helper. Declaring `GROUP_FIELD = "group"` on a model that already has a
  direct `group` FK is therefore an exact no-op.
  (Until maestro item 953 the `GROUP_FIELD` branch re-bound only when the
  resolution was non-null, which left the caller's `?group=` standing and let a
  tenant-level grant read null-tenant rows. Any downstream model declaring its
  own `GROUP_FIELD`, or subclassing one that does, inherited that exposure.)
- **Create-time auto-assign** stamps a **direct**-FK `GROUP_FIELD` from
  `request.group` when the body omits it (body wins), mirroring the historical
  `group` behavior. A **related-path** `GROUP_FIELD` has no local field to
  stamp — its tenant is derived from the FK the body provides, which is itself
  gated by the FK-attach VIEW check (attaching a foreign-tenant FK is denied).
- A model scoped only via `GROUP_FIELD` (no direct `group` attribute) is still
  correctly confined for `ApiKey` callers; a *truly* groupless model (no `group`
  FK and no `GROUP_FIELD`) denies keys by default (see `ALLOW_API_KEY_GLOBAL`).

### Requiring a group on lists (`LIST_REQUIRES_GROUP`)

With no group named, a member's list is the union of every group where they
hold the view grant, plus those groups' children; an owner list is their rows
in every group. A model that must only ever be listed one tenant at a time opts
out of that union:

```python
class GroupMember(models.Model, MojoModel):
    class RestMeta:
        LIST_REQUIRES_GROUP = True
```

For a model you don't own (a framework model such as `account.GroupMember`),
list its label in the site setting instead — the effect is identical:

```python
REST_LIST_REQUIRES_GROUP = ["account.GroupMember"]
```

The check is **step 0** of `on_rest_handle_list`, before any permission branch,
so the plain list, `_mode=count` and every aggregate, `_stats` and
`download_format` all share it. It only narrows: it never sets `request.group`
and never grants anything. A request it lets through meets exactly the
permission checks it met before. In order:

1. Flag off (no RestMeta flag, label not in the setting) → unchanged.
2. A group is resolved (`?group=` / `?group_uuid=`, or the caller's API key)
   → unchanged: membership, tenant and field checks run as before. Naming a
   group never authorizes it.
3. An ApiKey or group token → unchanged. Its group is always set; `None` means
   its tenant is suspended, which already answers 403 with no rows.
4. Unauthenticated → unchanged (401).
5. A **platform caller** → unchanged (see below).
6. Otherwise → `ValueException("group required")`: HTTP 400, no rows, no count.
   It is a client error, not a security incident — the same request with a
   group may be allowed. Like every 400 it still records a level-5
   `mojo_rest_error` event.

**Platform caller** mirrors `@md.requires_global_perms`: a real user, not
key-backed and not a group token, who is a superuser or holds one of the
model's `VIEW_PERMS` in their **global** `User.permissions`. `all`,
`authenticated`, `owner` and `member` never count, and no GroupMember grant
ever makes a caller platform. Session, JWT, OAuth-grant and per-user API key
sessions act as the person and qualify; an ApiKey, a group token or a custom
bearer identity never does. The predicate is
`Model.rest_is_platform_list_caller(request)`.

Consequences to know before turning it on:

- **Parent-group admins lose the subtree view.** A member of a parent group
  lists each child with `?group=<child>` (allowed through parent membership)
  instead of one parent-plus-children list.
- **Owner lists need a group too**, and with one they return the caller's own
  rows in that group.
- `?group=<inactive or unknown id>` resolves to no group, so it gets the same
  400 — the two cannot be told apart.
- **Only for group-scoped models.** The flag on a model with no `group` FK and
  no `GROUP_FIELD` fails closed: every non-platform list is refused, and the
  framework logs the misconfiguration once.
- **Custom list endpoints** that build their own querysets are not covered.
  They can call `Model.rest_check_list_group(request)` themselves.
- The assistant's `query_model`, `aggregate_model` and `export_data` take no
  group, so they refuse a flagged model for a non-platform caller rather than
  return the union.

## Delete Gating

DELETE requires two checks:
1. `CAN_DELETE = True` (model-level gate — without this, DELETE always returns 403)
2. Permission check: `DELETE_PERMS` → falls back to `SAVE_PERMS` → falls back to `VIEW_PERMS`

The permission check passes the `instance`, so `"owner"` works for delete too.

## NO_REST_SAVE

When `NO_REST_SAVE = True`, POST/PUT are blocked. This is for models where mutations happen through service functions (not direct REST save). GET (list/detail) and DELETE (if `CAN_DELETE = True`) still work normally.

## Standard CRUD Endpoint Pattern

```python
from mojo import decorators as md
from myapp.models import MyModel

@md.URL('mymodel')
@md.URL('mymodel/<int:pk>')
@md.uses_model_security(MyModel)
def on_mymodel(request, pk=None):
    return MyModel.on_rest_request(request, pk)
```

`@md.uses_model_security(Model)` is required — it sets up the permission context. Do NOT add `@md.requires_auth()` alongside it (VIEW_PERMS handles auth).

## Graphs

Graphs control serialization — what fields are included in the response.

```python
GRAPHS = {
    "default": {
        "fields": ["id", "title", "created"],
    },
    "detail": {
        "fields": ["id", "title", "metadata", "created", "modified"],
        "extra": ["computed_field"],        # @property on the model
        "graphs": {"user": "basic"},        # serialize user FK with "basic" graph
    },
    "list": {
        "fields": ["id", "title"],
    },
}
```

- `"fields"` — model fields to include
- `"extra"` — `@property` names on the model (computed/virtual fields)
- `"graphs"` — related object serialization: `{field_name: graph_name}`

The client selects a graph via `?graph=detail`. Default is `"default"`.

The admin assistant is the exception: it never accepts a graph name. Its model
tools, generic context and tool results serialize through `GRAPHS["ai"]` when a
model declares it, otherwise `GRAPHS["default"]`, and `GRAPH_PERMISSIONS` is
checked on that selected name. `ai` stays requestable over REST by anyone with
`VIEW_PERMS`, so it is a narrower shape, not a private one. See
[Core → Graphs](../core/graphs.md#the-ai-graph-what-the-assistant-reads).

For list endpoints, the framework uses `"list"` graph if it exists, otherwise `"default"`.

## FK Assignment During Save

When a save payload assigns a ForeignKey field by primary key — e.g. `data={"group": 5}` — the framework looks up the target by primary key and then runs `field.related_model.rest_check_permission(request, "VIEW_PERMS", related_instance)` before assigning. On denial the assignment is silently skipped (the parent save proceeds with the field unchanged) and a `fk_attach_denied` incident event is emitted directly by `on_rest_save_related_field` via `_report_fk_attach_denied`.

The event carries these metadata fields: `field_name`, `related_model`, `related_id`, `branch`. It is not a 403 response — the request still returns 200 with the field left at its previous value.

**A missing id gets the same answer as one the caller can't view** (#8351): the assignment is skipped, the save returns 200, and one `fk_attach_denied` incident is filed. Otherwise a caller could try ids one by one and learn which records exist in other groups. Only the incident tells the two apart: `branch` is `related_pk_missing` (or `related_save_pk_missing` for a model with a custom `on_rest_related_save`) instead of `related_pk_assign` / `related_save_pk_assign`, and `related_id` is the id the caller sent. When the FK is the row's owning group, an update is refused with 403 in both cases (see [Moving a row to another group](#moving-a-row-to-another-group)). When it is the parent a related `GROUP_FIELD` path runs through, a create that names a group in the request but ends up in none is refused with 403 in both cases, unless the caller holds the create permission platform-wide (see [Creating a row in another group](#creating-a-row-in-another-group)).

This prevents cross-model privilege escalation: a user with SAVE_PERMS on model A but no view access to model B cannot attach B records to A. The same gate has always applied when the value is a dict (which triggers a cascading save and additionally requires SAVE_PERMS on the target).

A dict sent for a reverse one-to-one with no related row (e.g. `{"push_config": {...}}` on a group that has none) is refused with a 400 `ValueException` naming the field (`"push_config has no record to update"`); the addressed row is not saved and no related row is created (item #8184). Nested fields processed earlier in the same request may already be saved (#7690).

Related models may opt into a candidate-returning protocol with
`resolve_rest_related_candidate(parent, field_name, value, current, request)`.
The framework records the change and assigns the returned instance. Models
without that method keep the legacy four-argument `on_rest_related_save`
dispatch unchanged.

`fileman.File` uses the candidate protocol for stricter semantics than generic
FKs. Existing references must be a positive value whose exact type is `int`
(not a bool or numeric string). The File is resolved once, checked against
`VIEW_PERMS`, optionally passed to the parent's
`validate_<field_name>_file(file, request)`, and only then assigned. A missing
id and a non-viewable id both return `403 File unavailable`; the internal audit
branch distinguishes them without creating a client-visible existence oracle.
Inline base64/data URLs create a new independently owned File. Malformed or
ambiguous values return a bounded 400 instead of silently leaving the old FK.

Explicit `None` is handled before either custom protocol and detaches nullable
relations. The detached record is not deleted. Generic, non-File scalar FKs
retain numeric-string coercion, blank/whitespace/zero clearing, and silent
denied-attach auditing.

Every field resolution restores the request's original group in `finally`.
Permission evaluation may temporarily bind `request.group` to a target row;
that side effect cannot influence a later field, inline upload, validator, or
the caller after an exception.

Cases that do **not** require VIEW_PERMS on the target:

| Case | Reason |
|---|---|
| Self-reference (`a.parent = a.pk`) | Caller already authorized for self |
| Clear (`group=0` / `None` / `""`) | No target to view |
| Related model is non-MojoModel (no `rest_check_permission`) | Framework only gates models that opt in |
| Inline create via a custom relation hook (base64 / data-URL string) | New record the caller owns — a create, not an attach |
| Field listed in the parent's `NO_FK_VIEW_CHECK_FIELDS` | Model opts the field out (guarded elsewhere) |

A missing id is skipped for the fields in `NO_FK_VIEW_CHECK_FIELDS` too, never a
500, but it still counts as an attempted change: the field is in
`changed_fields` with the row unchanged. So a guard in `on_rest_pre_save` that
reads `changed_fields` gives a missing id the same answer as a real one. For
example, posting `org` to your own profile is a 403 whether or not that group
exists (#8351). When the guard allows the change, the save returns 200 with the
link unchanged, and the change log still lists the field. The exception is a
custom relation hook on an exempt field, which does its own lookup.

Known limit: don't exempt a row's own group field. On a create, a real group id
would be used and a missing one skipped, so the caller could tell the two apart.
No framework model does this.

## Batch Save Permissions

`on_rest_handle_batch` (`CAN_BATCH = True` + a `batched` list in the payload)
gates once at class level with `["SAVE_PERMS", "VIEW_PERMS"]` and no instance,
then re-checks **every row individually** with the same evaluation as the
single-instance paths:

- **Update rows** (`id`/`pk` resolves to an instance): `rest_check_permission(request, ["SAVE_PERMS", "VIEW_PERMS"], instance)` — the owner match, group/`GROUP_FIELD` tenant binding, and `check_view/edit_permission` hooks all apply per row, exactly as in `on_rest_handle_save`.
- **Create rows** (no `id`/`pk`, or the pk doesn't resolve): `rest_check_permission(request, ["CREATE_PERMS", "SAVE_PERMS", "VIEW_PERMS"])`, exactly as in `on_rest_handle_create`.

Batch also honors the per-verb feature flags, per row: **update rows** are
dropped when `CAN_UPDATE` is `False` (with the deprecated `CAN_SAVE` alias
resolved identically to the single-instance path), and **create rows** are
dropped when `CAN_CREATE` is `False`. This is enforced per row, not by refusing
the whole batch — a create-only ledger (`CAN_UPDATE = False`, `CAN_CREATE`
default `True`) with `CAN_BATCH = True` still batches its creates while its
update rows are dropped. A feature-disabled row gets an `errors` entry
(`"UPDATE not allowed"` / `"CREATE not allowed"`) and a `feature_disabled`
incident (the same category the single-instance gates emit), branch
`batch_can_update_false` / `batch_can_create_false`.

Denial is drop-with-audit, mirroring the FK-attach gate: the row is skipped,
the response's `errors` list gains `{"index": N, "error": "permission denied"}`,
and a `batch_row_denied` incident is emitted (level 2, metadata: `branch`
(`batch_update`/`batch_create`), `index`, `instance_id`, `model_name`,
`request_path`). It is not a 403 — the batch response is still 200 and the
remaining rows proceed. Rows are written sequentially with no transaction, so
failing the whole batch could not undo rows already written. The feature-flag
drops above use the same drop-with-audit shape.

`request.group` is restored between rows: the per-instance check binds
`request.group` to each row's owning group (the row's true tenant), and the
handler resets it to the caller's original group before every row so one row's
tenant binding cannot leak into the next row's check or save.

Without this per-row gate, a caller who cleared the class-level gate for their
own group could update rows belonging to other tenants in the same batch.
