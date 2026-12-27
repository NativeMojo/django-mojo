# Group API — REST API Reference

## Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/api/group` | List groups |
| POST | `/api/group` | Create group |
| GET | `/api/group/<id>` | Get group |
| POST/PUT | `/api/group/<id>` | Update group |
| POST | `/api/group/<id>` body `{"disable": {...}}` | Disable (archive/block) group — see [Disable Lifecycle](#disable-lifecycle) |
| POST | `/api/group/<id>` body `{"reactivate": {...}}` | Reactivate a disabled group |
| GET | `/api/group/member` | List group members |
| POST | `/api/group/member` | Add member |
| GET | `/api/group/member/<id>` | Get membership |
| POST | `/api/group/member/invite` | Invite user by email |
| GET | `/api/group/member/invites` | List my own pending invites |
| POST | `/api/group/member/invite/accept` | Accept my invite to a group |
| POST | `/api/group/member/invite/decline` | Decline my invite to a group |
| DELETE | `/api/group/member/<id>` | Revoke an invite nobody accepted (no other member row can be deleted) |
| GET | `/api/group/<id>/member` | Get current user's membership in group |

## Group Context

When working with group-scoped resources, pass the group ID as a parameter:

```
?group=<id>
```

This scopes all requests to that group. Only **active** groups resolve — a
deactivated group's id behaves exactly like an unknown one (no group context;
member-scoped requests are denied). Active means the group **and every parent
above it**: deactivating a parent group disables its entire subtree — child
group ids stop resolving, memberships (inherited *or* direct) stop
authorizing, and the children's API keys are suspended, even though the
children's own `is_active` flags are untouched. Reactivating the parent
restores all of it instantly.

This holds with **no** `group=` param too: list endpoints derive your
permitted groups from your member grants, and a deactivated tenant (or one
under a deactivated ancestor) contributes no rows — its data simply
disappears from your lists until the group is reactivated.

## Get Group

**GET** `/api/group/7`

```json
{
  "status": true,
  "data": {
    "id": 7,
    "name": "Acme Corp",
    "kind": "organization",
    "is_active": true,
    "parent": null,
    "metadata": {"timezone": "America/New_York"},
    "created": "2024-01-01T00:00:00Z",
    "modified": "2024-01-15T10:00:00Z",
    "avatar": null,
    "member_count": 12
  }
}
```

`member_count` is the count of active direct members of the group (does not include descendant groups). Available on the `default` graph only — `basic` stays minimal. List endpoints use `default` by default, so the field appears without needing `?graph=`.

> **Reads are downgraded for plain members.** A member whose member row (in
> this group, else the nearest parent group they belong to) holds none of
> `view_group`, `manage_group`, `view_groups`, `manage_groups` or `groups`
> still gets a `200` on `GET /api/group/<id>`, but the response is the minimal
> `basic` graph (no `metadata`, `auth_domain`, or `parent`), whatever `graph`
> was asked for. Grant `view_group` (or higher) to see the full `default`
> graph. The group list applies the same rule to each row (see List Groups).

## Update Group

**POST/PUT** `/api/group/<id>`

Updates top-level Group fields (`name`, `kind`, `auth_domain`, `metadata`, …).
**Requires a write grant** — `manage_group` (member-level), or a global
`manage_groups`/`groups`. Being a plain member is **not** sufficient: a member
without one of these perms receives a `403` (they can still read the group, see
above). An API key must be scoped to the group **and** hold the perm.

```json
POST /api/group/7
{ "name": "Acme Holdings", "metadata": {"timezone": "America/New_York"} }
```

Note: `metadata.geofence_strict` (compliance posture) is additionally gated by
the **global** `manage_geofence`/`security` perm held by a signed-in user — a
tenant admin with `manage_group`, and any group API key or group token, cannot
flip it. The member-reachable `realtime_message`
POST_SAVE_ACTION also requires `manage_group`.

Note: `metadata.webapp_base_url` and `metadata.webapp_auth_path` (where the
tenant's sign-in, password-reset and invite links land) can be set, changed or
cleared only by a signed-in user holding the **global** `manage_groups` or
`groups` permission. A tenant admin with `manage_group`, and any group API key
or group token, receives a `403` and nothing is stored. A per-user API key is
that person's own session: it passes when the person holds the global
permission. Sending the stored value back unchanged is fine, so a form that
resubmits the whole `metadata` keeps working. If an operator changes the
address while your save is on its way, your save keeps the operator's value and
still stores your other edits.

Note: `auth_domain`, `metadata.auth_config.theme.api_base` and
`metadata.auth_config.theme.custom_css_url` (the host name the group answers
for, and where its hosted sign-in page loads script and styles from) can be set
or changed only by a signed-in user holding the **global** `manage_groups` or
`groups` permission, on create and on update. Anyone else receives a `403` and
nothing is stored. Clearing one with `null` or `""` needs no more than the write
grant, and sending the stored value back unchanged is fine. If platform staff
change one while your save is on its way, you receive a `403`, even if you were
clearing it: load the group again and resend.

Note: `metadata.protected.*` requires `admin_compliance` or `admin_verify` — a
write grant alone is not enough. Any update that would touch it (a merge
carrying `"protected"`, a `"__replace": true` payload, or a non-dict `metadata`
value that would overwrite the existing `protected` subtree) returns a `403`.
An API key or group token that acts as a member is refused even when that
member is a superuser. Only staff (a global `manage_groups` / `manage_users`
administrator, or a member who holds the permission globally) can put
`admin_compliance` or `admin_verify` on a group API key; a tenant admin cannot
grant or remove them.

## List Groups

```
GET /api/group?kind=organization&sort=name
```

- A global `view_groups`, `manage_groups`, `manage_group` or `groups` grant
  lists every group, in the requested graph.
- Any other signed-in user lists the groups they belong to and the groups
  their member grants cover. Each row reads exactly as opening that group
  would: a group where they are a plain member (see Get Group) comes back in
  the `basic` graph, with no `metadata`, `auth_domain` or `parent`, whichever
  `graph` was asked for. The other rows use the requested graph, so one page
  can mix both. The envelope's `graph` is still the requested name.
- For such a user, a filter, `sort`, `_field`, `_agg_field` or `_stats` bundle
  on `metadata` (including `metadata__…` paths) or `auth_domain` only ever
  matches the groups they read in full; plain-member groups are left out of
  the result, the counts and the aggregates. It is not an error.
- The same holds for `parent`: `?parent=<id>`, `?parent_id=<id>`, `sort=parent`
  or a `parent__…` / `parent_id__…` path only ever matches the groups they read
  in full.
- Their CSV export (`download_format=csv`) leaves out the `Parent Id`,
  `Parent Name` and `timezone` columns, for every row.
- An API key lists its own groups and a group token lists none, as before.

## Available Graphs

| Graph | Fields |
|---|---|
| `basic` | id, name, created, modified, last_activity, is_active, kind, avatar |
| `default` | basic fields + parent, auth_domain, metadata, member_count |
| `simple` | id, uuid, name, created, modified, is_active, parent, kind |

## Group Membership

### What a Member Row Shows About Its User

Every member row (`/api/group/member` list and single row) nests its `user`,
except a [pending invite](#invite-a-user). Who sees how much of it (#8648):

- **Your own row, and every row for a global `view_users`, `manage_users` or
  `users` holder or a superuser:** the full user, as before.
- **Everyone else** (`view_members`, `manage_group`, member-level grants of any
  kind, API keys): the same user without `permissions`, `is_superuser`,
  `requires_mfa`, `requires_password_change`, `has_password`, `has_passkey`
  and `metadata`. Those keys are absent, not null. Email, names, phone,
  activity and verification fields are unchanged.
- The member row's own `permissions` and `metadata` (the member's group role)
  are not affected.
- Filters on `user__is_superuser`, `user__requires_mfa`,
  `user__requires_password_change`, `user__passkeys` and `user__totp` are
  ignored for those viewers (`?user__requires_mfa=True` returns the
  unfiltered list). Email and name filters and search still work.

The same rule applies to a user nested in any other row (devices, docit
pages, a consumer app's own models).

### Get My Membership

**GET** `/api/group/<id>/member`

Returns the authenticated user's membership record in the specified group.

```json
{
  "status": true,
  "data": {
    "id": 15,
    "permissions": {"manage_content": true},
    "is_active": true
  }
}
```

Succeeds only when the caller is an active member of an **active** group — "active"
here means the group and every parent above it (see [Group Context](#group-context)
above). Every other outcome — the caller is not a member, the group (or an
ancestor) is inactive, or the id does not exist — returns the standard `403`
permission-denied response
(`{"error": "GET permission denied: GroupMember", "code": 403, "status": false}`),
indistinguishable by design (no existence oracle: probing an id reveals nothing
about whether a group exists). Treat a `403` from this endpoint as "no
membership here."

> **Changed:** this endpoint previously returned `200` with
> `{"id": -1, "permissions": []}` for non-members. Clients branching on
> `id === -1` must instead handle the `403`.

### Invite a User

**POST** `/api/group/member/invite`

Requires `manage_users`, `manage_members`, `manage_group`, `manage_groups`, or the combined `users`/`groups` term within the group (each combined term satisfies its `manage_` form by definition).

Requires authentication: an unauthenticated request receives a clean `403` (`{"error": "Permission Denied", "code": 403, "status": false}`), never a `500`. A `group` that does not resolve to an active group is likewise rejected with a generic `403` (not distinguished from a permission denial).

```json
{
  "email": "bob@example.com",
  "group": 7,
  "permissions": {"files": true, "comms": true}
}
```

The reply is the same for every email that is not already an active member. It
shows nothing about the person, or whether they had an account:

```json
{"status": true, "data": {"id": 31, "status": "pending"}}
```

For an active member, `status` is `"member"`, and any `permissions` you sent
are applied to them.

**An invite is not a membership.** The person has no access until they accept.
Until then, and after they decline (`invite_status` is `"declined"`), a caller without the global `view_users`, `manage_users` or
`users` permission:

- does not get the invite in the member list, its count, search or export
- gets only `id`, `created`, `is_active`, `invite_status` and `group` from
  `GET /api/group/member/<id>`, never `user`

Keep the `id` from the reply. With it a manager can send the email again
(`{"resend_invite": true}`), change the `permissions` the person will get, or
revoke the invite with `DELETE /api/group/member/<id>`. Resending works while
the invite is pending, or for someone who has never signed in; otherwise it
returns `400` and sends nothing. After a decline, invite the person again to ask
again. Setting `is_active` on
an invite nobody accepted returns `403` for everyone. Inviting someone again whose
membership was switched off starts from no permissions.

An invite nobody accepted cannot be moved to another group: changing `group`
returns `400` and saves nothing. The person was asked about one group only, so
revoke the invite and invite them to the other group.

The person can answer while a manager is working on the same invite. Their
answer always stands: an edit made at that moment keeps it, and revoking an
invite they have just accepted returns `403`.

> **Changed (#8764):** an invite used to add the person at once and return the
> full member row with their details. Your app now needs a place where people
> see and answer their invites.

Use [category permissions](admin_portal.md#category-permissions-use-these-in-your-ui) (`users`, `groups`, `security`, `comms`, `jobs`, `metrics`, `files`) for simplicity. Fine-grained permissions are also supported.

### Answer an Invite

For the signed-in person only: API keys and group tokens get `403`.

**GET** `/api/group/member/invites` lists the caller's own pending invites to
active groups:

```json
{
  "status": true,
  "data": [{"id": 31, "group": {"id": 7, "name": "Acme"}}]
}
```

`group` is the group's `basic` graph (shortened here).

**POST** `/api/group/member/invite/accept` or
`/api/group/member/invite/decline` with `{"group": 7}`:

```json
{"status": true, "data": {"id": 31, "status": "member"}}
```

A decline answers `"status": "declined"`. If the caller was added to the group
while the invite was open, either answer only removes the invite: their
membership and its permissions stay as they were, and `id` is the membership.
When the caller has no pending
invite to that group, for whatever reason, both answer the same `403`.

Two things accept an invite without this call:

- **Finishing the emailed account setup**, for an account that has never signed
  in (`POST /api/auth/password/reset/token` with the `iv:` token, or
  `POST /api/auth/invite/accept`). It accepts every invite waiting for that
  account.
- **Joining the group yourself**, by registering into it. This also works after
  a decline, without the permissions the declined invite offered.

### Update Member Permissions

**POST** `/api/group/member/<id>`

```json
{
  "permissions": {
    "files": true,
    "security": true,
    "comms": true
  }
}
```

A deployment can protect some member permissions (`MEMBER_PERMS_PROTECTION`):
only a caller who holds what that rule asks may give or take them, and others
get `403`. Platform administrators are not limited by it. The rule applies
here, on the invite endpoint, and when a member who holds such a permission is
[moved to another group](#moving-a-member-to-another-group). It also applies
to a group API key that manages members. A key never meets a rule that asks for a
platform-wide permission. A key that acts as a person, or a group token, is
judged by that person's membership in the group.

Switching a member off (`"is_active": false`) keeps their permissions, and
switching them on again brings those back. To end someone's access for good,
remove their permissions too.

A request's permission changes are saved together, in one save: if any one of
them is refused (`403`) or an application's required member-save cleanup
fails, none of them is saved and the request fails. Refresh the member before
retrying.

Every request that really changes the member's permissions writes one audit
record (kind `member:permissions_changed`) holding who made the change, what
was added and removed, and the permission names before and after. Resending
the stored values unchanged writes nothing. Read it at
`GET /api/logs?kind=member:permissions_changed&model_id=<member id>`, which
needs the global `manage_logs`, `view_logs`, `security` or `admin`
permission; group managers cannot read it.

### Moving a Member to Another Group

**POST** `/api/group/member/<id>` with `{"group": <new group id>}` (or
`group_id`, or `?group=`) moves the membership. It needs manage rights on
**both** groups. Rights come from your nearest membership: your own
membership in the group, or else the closest parent group you belong to. A
closer membership replaces what you hold higher up. Without manage
rights on the destination the request gets `403` and the membership stays
where it was. The member keeps their permissions, so if they hold a protected
one you must also be allowed to give it in the new group. Otherwise the
request gets `403` too. An allowed move is recorded in the audit log.
An [invite nobody accepted](#invite-a-user) cannot be moved (`400`). A move also
gets `400`, and saves nothing, when the membership was switched on or off, or
its invite answered, while the move was in progress: load it again.

A membership's person is fixed: sending `user` or `user_id` with a different
person for an existing membership returns `400`, and nothing is saved. Sending
the membership's own person unchanged is allowed. Creating a membership puts it in the group the
request names (`?group=`); a body `group` that differs returns `403`.

### Guest Members (view-only)

Setting the `guest` marker makes a member view-only for any endpoint whose
write tier checks `full_member` (requires manage-level permissions to set):

```json
{
  "permissions": {"guest": true}
}
```

- A guest still passes plain `member` (view) checks; only `full_member`
  (write-tier) checks fail. Send `{"permissions": {"guest": false}}` to
  restore full membership.
- `full_member` cannot be granted directly on a member — it is derived from
  the absence of the `guest` marker.
- **Demoting an existing manager requires removing their manage grants too**
  (e.g. `{"permissions": {"guest": true, "manage_group": false}}`) — the
  marker alone does not strip other permissions, and a member who retains a
  manage-level grant can still edit members, including clearing their own
  marker.

## Hierarchical Groups

Groups can have a parent group. Child groups inherit parent-level permissions for members. Use `parent=<id>` to filter by parent:

```
GET /api/group?parent=7
```

`POST /api/group/<id>` may update `name`, `kind`, `uuid`, and `parent`. Parent
validation rejects the group itself, a descendant, and any already-corrupt or
over-depth candidate ancestry. The write is serialized server-side; excluding
the current id in a relationship picker is only a convenience, not the safety
boundary.

Moving a group to a **different tree** — giving a top-level group a parent,
setting `parent` to `null`, or choosing a parent under another top-level group
— needs the global `manage_groups` or `groups` permission and returns a `403`
without it.

Moving a sub-group to another parent **inside the same tree** needs
`manage_group` (or `manage_groups`/`groups`) held **as a member** of both the
parent it leaves and the parent it joins. A grant on a group higher up covers
the parents below it, so a manager of the top group can move any sub-group in
the tree. A manager of the sub-group alone, or of only one of the two parents,
gets a `403` and the parent is unchanged. Creating a group with a `parent`
needs the same grant on that parent. Three details:

- A global `manage_group` on the user's own record lets them save any group,
  but it is not a grant on a parent: such a user needs the member grant too,
  or the global `manage_groups`/`groups`, which passes everywhere.
- The **nearest** membership decides. A manager of the top group who also has
  a plain member row, with no grant, on one of the two parents is refused.
- A group API key may move a group only between parents inside its own tree,
  and can never move the group it belongs to.

Posting the `parent` a group already has is not a move and is never refused,
so a form that sends every field on save keeps working.

### Creating sub-groups as an organization's administrator

Creating a group (`POST /api/group`) normally needs a global group permission.
If the platform has opted an organization in, its own administrators can
create groups directly under it without one:

```
POST /api/group
{"name": "North Region", "kind": "region", "parent": 42}
```

This works when all of these hold:

- Group `42` carries `metadata.protected.allow_member_subgroups: true`. Only the
  platform sets this, with the switch below. The organization's own
  administrators cannot change it.
- The caller is signed in as a person (a session, or their own per-user API
  key) and holds `manage_group` (or `manage_groups`/`groups`) **as a member** of
  group `42` or of a group above it.
- Group `42` and every group above it are active.

Otherwise the create returns `403` and nothing is created, as before. Some
details:

- The new group goes **directly** under the opted-in parent. The setting does
  not pass down, so creating under the new group needs the platform to opt it
  in too, and the new group cannot be created with the setting already on.
- Send the parent once, as `parent` or `parent_id`. Two values that disagree,
  or a parent that is not an id, are refused. A `?group=` parameter does not
  stand in for the parent.
- A group API key or group token cannot create groups this way.
- The Assistant's generic model-create tool does not use this setting; use the
  Group API.

#### Turning it on or off (system admins)

```
POST /api/group/42
{"allow_member_subgroups": true}
```

Response: `{"status": true, "allow_member_subgroups": true}`. Send `false` to
turn it off. The current state is `metadata.protected.allow_member_subgroups`
in the group's `default` graph: `true` means on, anything else means off.

- Only a signed-in person whose own account holds the global `manage_groups`
  or `groups` permission (or a superuser) may call it, the same as Disable and
  Reactivate. An organization's administrators, group API keys and group
  tokens get `403`; signed out gets `401`.
- The value must be `true` or `false`. A string or number is refused with
  `400`.
- Sending the current value changes nothing. Turning it off does not touch
  groups that were already created under it.
- If it is sent together with other changes in the same request, and the
  caller may not switch or the value is not a boolean, the whole request is
  refused and nothing is saved.

---

## Disable Lifecycle

Admins manage group `is_active` state through two named POST_SAVE_ACTIONS. Writing the bare `is_active` field directly still works but does not populate the disable namespace or emit audit events. The actions below are the recommended path for any new code. Requires a global `manage_groups` grant (the combined `groups` term includes it) — stricter than the rest of the Group `SAVE_PERMS` since disable is destructive: a member-level grant is not sufficient, and a group API key or group token carrying `manage_groups` (for example a parent group's key) receives `403`.

### Disable a group

**POST** `/api/group/<id>`

```json
{"disable": {"reason": "archived", "note": "Project sunset 2026 Q2"}}
```

`reason` must be one of: `admin`, `abuse`, `archived`. Server-set reasons (`inactive`) are rejected from REST.

Effect: `is_active=False`, populates `metadata.protected.disable` with `{reason, at, by_user_id, by_username, note}`. Members are unaffected — `GroupMember.is_active` does not cascade.

### Reactivate a group

**POST** `/api/group/<id>`

```json
{"reactivate": {"note": "Project resumed"}}
```

Effect: `is_active=True`. Appends a history entry to `disable.history` (FIFO cap 20) with the prior disable context and `reactivated_*` fields.

### Read disable state

`metadata` is in the default graph, so `data.metadata.protected.disable` is on every group response. `disable.reason` distinguishes admin-disabled, archived, abuse-disabled, and auto-disabled (inactivity sweep) cases.
