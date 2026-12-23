# Serialization & Graphs — Django Developer Reference

## What Are Graphs

Graphs are named serialization shapes defined in `RestMeta.GRAPHS`. They control exactly which fields are returned and how related objects are nested. The client selects a graph via `?graph=<name>`.

## Defining Graphs

```python
class RestMeta:
    GRAPHS = {
        "list": {
            "fields": ["id", "title", "created"]
        },
        "default": {
            "fields": ["id", "title", "body", "created", "modified"],
            "graphs": {
                "author": "basic"  # nest User.GRAPHS["basic"] under "author" key
            }
        },
        "full": {
            # empty dict = all model fields
        }
    }
```

## Graph Definition Keys

| Key | Type | Description |
|---|---|---|
| `fields` | list | Fields to include. Omit for all fields. |
| `exclude` | list | Fields to always exclude (useful in full graphs) |
| `graphs` | dict | Nested graphs: `{"field_name": "graph_name"}` |
| `localize` | dict | Timezone localization config for datetime fields |
| `extra` | list | Computed fields, sourced from a method/property instead of a column: `[("method_name", "output_key")]`, or a bare `"method_name"` to use the method name as the key. Called on the instance for every row serialized under that graph — put anything with a side effect (an audit write, a decrypt) here rather than in `fields`, since `extra` runs per-graph, not globally. |

## Standard Graph Names

Use these names consistently across models:

| Name | Purpose |
|---|---|
| `list` | Minimal fields for list responses |
| `default` | Standard single-instance response |
| `basic` | Minimal for use as a nested graph in other models |
| `full` | All fields (use `exclude` to protect sensitive fields) |

### Graph Resolution — Fallback, Refusal, and the Whole-Model Guard

Two layers resolve a requested graph, with different jobs.

**At the REST boundary** (where the caller controls the name via `?graph=`), an
undefined name is resolved three ways:

| Requested | Defined on the model? | Result |
|---|---|---|
| any name | yes | serve it (subject to `GRAPH_PERMISSIONS`) |
| a **common** name — `default`, `basic`, `list`, `simple`, `detail`, `detailed`, `full` | no | fall back to `default` (`200`) |
| a **special** name — anything else (`admin`, `token`, `federation`, …) | no | **refused with `400`** |

A common name describes *how much* of a record you want, so an undefined one is
a harmless generic request and falls back. A special name is a deliberate
request for a particular view; answering it with `default` would mislead the
caller and hand a prober a `200` for every name they try, so it is refused. The
common set is `COMMON_GRAPH_NAMES` in `mojo/models/rest.py`, overridable per
deployment via the conf-file-only `REST_COMMON_GRAPH_NAMES` setting.

The `on_rest_list` path requests graph `"list"`, so a model without an explicit
`list` graph still serves its `default` field set (and any `extra` values on it)
on lists — define an explicit `list` graph, or keep that field off `default`, if
that matters.

**In the serializer** (which has no request — services and `to_dict(graph=…)`
call it directly), resolution is two-way: a defined graph is served, otherwise
`default` is served. **If the requested graph AND `default` are both undefined
on a model that declares `GRAPHS`, the serializer raises** rather than dumping
every field — a model shipping a partial graph set with no `default` is a
misconfiguration, and the meta-test in `tests/test_models/graph_permissions.py`
keeps it from shipping. A model that declares **no** `GRAPHS` at all (or an empty
map) keeps its deliberate whole-model serialization: that is an opt-out gated by
`VIEW_PERMS`, not the partial-graph bug.

## Nested Graphs

Reference another model's graph by name using the `graphs` key:

```python
GRAPHS = {
    "default": {
        "fields": ["id", "title", "author_id"],
        "graphs": {
            "author": "basic"   # serializes self.author using User.GRAPHS["basic"]
        }
    }
}
```

The related model must also define a `GRAPHS["basic"]` (or whatever name you reference).

## Protecting Sensitive Fields

```python
GRAPHS = {
    "default": {
        "fields": ["id", "name", "created"],
        "exclude": ["mojo_secrets", "password_hash", "api_key"]
    },
    "full": {
        "exclude": ["mojo_secrets", "password_hash"]
    }
}
```

Also use `NO_SHOW_FIELDS` in RestMeta to globally exclude fields from all graphs:

```python
class RestMeta:
    NO_SHOW_FIELDS = ["mojo_secrets", "internal_notes"]
```

`NO_SHOW_FIELDS` removes a field from **every** caller with no way to opt back
in — a superuser cannot see it through the REST path either. When a field should
be visible to *privileged* readers but not everyone, prefer a permission-gated
graph (below) over `NO_SHOW_FIELDS`.

## Per-Graph Permissions (`GRAPH_PERMISSIONS`)

`GRAPHS` alone carries no permission — any caller who can read a record at all
can request its richest graph. To require a permission for a specific graph,
declare `RestMeta.GRAPH_PERMISSIONS`, a map of graph name → permissions:

```python
class RestMeta:
    VIEW_PERMS = ["view_platform", "manage_platform", "admin"]
    GRAPH_PERMISSIONS = {"admin": ["manage_platform", "admin"]}
```

- **Opt-in and additive.** A model that declares no `GRAPH_PERMISSIONS`, or has
  no entry for the requested graph, behaves exactly as before. `VIEW_PERMS`
  gates reading the model at all; the graph's permissions are then required *on
  top*, with the same OR-semantics (`implied_perms`, bare-domain grants) as
  every other gate.
- **Enforced on the graph actually served.** A request for an undefined common
  name that falls back to `default` is checked against `default`'s permissions,
  not the requested name's.
- **Denied → `403`** naming the graph and the permission required — never a
  silent downgrade to a thinner graph, so an operator seeing missing fields can
  tell "withheld" from "absent".
- **Enforced at the REST boundary and the assistant model tools**, not in the
  serializer (which has no request). Internal `to_dict(graph=…)` and service
  callers are unaffected — a service that needs a privileged graph already has
  its own authorization. The assistant never takes a graph name from a caller:
  it serializes through `ai`, else `default` (see [The `ai` Graph](#the-ai-graph-what-the-assistant-reads)),
  and this gate is checked on that selected name.
- **Tenancy caveat.** A member-level grant satisfies a graph permission only on
  a model whose tenancy is derivable (a `group` FK or `GROUP_FIELD`), where the
  check binds to the row's own tenant. On a groupless model, or one gated only
  by a membership view-hook, **only a global grant** satisfies the graph
  permission — fail-closed by construction.

Nested graphs are **not** permission-gated: a graph's field lists and its nested
`graphs` are developer-authored config trusted like the fields themselves. Keep
sensitive related data out of a nested graph (the convention is to snapshot the
needed fields rather than nest — see `incident/models/event.py`), or gate the
top-level graph that pulls it in. The one exception is a model that declares
`NESTED_PRIVATE_FIELDS`, below.

### `NESTED_PRIVATE_FIELDS`: A Nested Person's Account Settings

A model whose rows describe a person's account declares
`RestMeta.NESTED_PRIVATE_FIELDS`, `RestMeta.NESTED_PRIVATE_LOOKUPS` and an
instance hook `rest_nested_full_view(request)`. When a row of that model is
rendered **nested** inside another row, the serializer renders the graph the
parent named, as before, and then drops the `NESTED_PRIVATE_FIELDS` keys
unless the hook returns True for the active request. Only `account.User`
declares them today (#8648):

- `NESTED_PRIVATE_FIELDS`: `permissions, is_superuser, requires_mfa,
  requires_password_change, has_password, has_passkey, metadata`.
- `NESTED_PRIVATE_LOOKUPS`: `is_superuser, requires_mfa,
  requires_password_change, passkeys, totp`.

The rules:

- **Who sees a nested User in full:** exactly who could `GET /api/user/<pk>`
  for that user: the user themselves; a holder of the global `view_users`,
  `manage_users` or `users`; a superuser. The hook reads only the `request`
  it is given, never the bound one, so a streamed CSV is judged by the
  request it was created for. ApiKeys and group tokens go through
  `User.check_edit_permission(VIEW_PERMS, request)`, so ApiKeys are refused,
  even on their own user, and a group token sees only its own user, on GET.
- **Everyone else** gets the same graph without the seven keys. The keys are
  absent, not null. Every other field, email, names, phone, birthday,
  activity, verification and `org` included, is unchanged.
- **Every nested graph name is covered**, `basic`, `list` and `full`
  included, on every model that nests User (`GroupMember.user`,
  `RegisteredDevice.user`, docit `created_by`, a consumer app's own FKs). A
  `?graph=` override on the parent cannot widen it.
- **The top-level row is unchanged.** `GET /api/user` and `/api/user/<pk>` are
  gated by User's own `VIEW_PERMS` as before.
- **No active request, no change.** Jobs, emails and the shell serialize as
  before. Code that serializes on a request's behalf outside the REST
  middleware (the assistant tools do) must bind `ACTIVE_REQUEST` around the
  call.
- **Filters and search:** a lookup that crosses a relation into User and
  names one of `NESTED_PRIVATE_LOOKUPS` (`?user__requires_mfa=True`,
  `?members__user__is_superuser=True`) is dropped silently, with no incident,
  for a viewer without the global account view. `_mode=count` and `_stats`
  follow it. The assistant's model tools refuse such a filter with an error.
  Email, username and name filters and search are untouched.
- **CSV:** a dotted `FORMATS` path into one of the private fields or lookups
  (`user.requires_mfa`, `user.metadata.note`) is written as an empty cell for
  such a viewer.
- **Cache:** the strip runs after every cache read and builds a new dict, so a
  cached entry is never changed. A viewer without the account view neither
  reads nor writes the persistent cache (a graph with `cache_ttl`), because a
  parent entry would carry its nested user from one viewer to another. The
  per-request cache is unchanged.

### `rest_list_row_graph`: Narrowing One List Row

A list serializes every row in the requested graph. A model whose detail read
can narrow one caller's view of one row (Group caps a plain member at `basic`
in `check_view_permission`) keeps its list in line by overriding two
classmethods on `MojoModel`:

- `rest_list_row_graph(request, obj, graph)` returns the graph `obj` is served
  in; the default returns `graph`, the one the request asked for (already
  resolved and permission-checked). Only a model that overrides it is
  serialized row by row, with the serializer's `row_graph` option; every other
  model gets the exact call it got before. The cache key carries the graph, so
  the two renderings never share an entry, and the envelope's `graph` stays the
  requested name. Work out per-request state once (Group stores the caller's
  full-view group ids on the request in `on_rest_handle_list`) rather than
  querying per row.
- `rest_list_export_fields(request, fields)` returns the `FORMATS` columns a
  non-JSON export writes; the default returns `fields`. An export is one column
  set for the whole file, so a model drops a hidden column for every row.

A narrowed row's hidden fields can still be probed through filters, `sort` and
`_mode` aggregates; the model narrows the queryset itself for such a query
(Group: `metadata`, `auth_domain` and `parent`/`parent_id` queries reach only full-view rows, #11001).

## The `ai` Graph: What the Assistant Reads

`ai` is a reserved graph name. The admin assistant's generic model paths —
`query_model`, `export_data`, generic context, and a model or queryset returned
in a tool result — serialize a row through `GRAPHS["ai"]` when the model
declares it and through `GRAPHS["default"]` otherwise. No caller can name a
different graph, so a `detail` or special-purpose graph is unreachable through
the assistant even when it has no `GRAPH_PERMISSIONS` entry.

```python
GRAPHS = {
    "default": {"fields": ["id", "name", "status", "created"]},
    "detail": {"fields": ["id", "name", "status", "notes", "metadata"]},
    "ai": {"fields": ["id", "name", "status"]},   # optional
}
```

- Declare `ai` when the assistant should see less (or differently shaped data)
  than `default`. Leave it out and the assistant reads `default`.
- A malformed `ai` (`None`, a string, a list) is an error for the assistant,
  not a fall back to `default`. `{}` is valid and means all fields.
- **`ai` is not private.** A REST caller with the model's `VIEW_PERMS` can still
  request `?graph=ai`. Put nothing on it that those callers may not read, or
  gate it with `GRAPH_PERMISSIONS["ai"]`, which the assistant also honors.

Details: [Assistant → serialization graph](../assistant/README.md#the-assistants-serialization-graph-ai-else-default).

### Opt-In Sensitive Graphs

`exclude` and `NO_SHOW_FIELDS` hide a field everywhere. Sometimes a field
should be readable, just not on every ordinary read — a live credential that
a caller may deliberately ask for, but that shouldn't ride along on a list or
a routine detail fetch (and, because of the [fallback](#graph-resolution-fallback-refusal-and-the-whole-model-guard)
above, defining no `list` graph means `default` doubles as the list response
too). The pattern: leave the sensitive value off `default`/`list`, and expose
it only from a dedicated graph the caller must name explicitly, via an
`extra` method — which also gives you a hook to audit-log the read:

```python
class ApiKey(MojoSecrets, MojoModel):   # secrets model — stores the token via MojoSecrets
    def rest_get_token(self):
        # decrypt + write an audit log row here; see mojo/apps/account/models/api_key.py
        ...

    class RestMeta:
        GRAPHS = {
            "default": {
                "fields": ["id", "name", "is_active"],   # no token
            },
            "token": {
                "fields": ["id", "name", "is_active"],
                "extra": [("rest_get_token", "token")],  # only here, and audited
            },
        }
```

The permission bar for `?graph=token` is whatever `VIEW_PERMS` already grants
— this pattern narrows *where* a value travels, not *who* may ask for it. See
[account/api_keys.md](../account/api_keys.md#security-notes) for the full
worked example, including why creation and `/rotate` responses attach the
token explicitly rather than relying on a request-selected graph.

## Programmatic Serialization

```python
# Single instance
data = book.to_dict(graph="default")

# Queryset
data_list = Book.queryset_to_dict(Book.objects.all(), graph="list")
```

## Download Formats

For CSV/Excel exports, define `FORMATS` in RestMeta:

```python
class RestMeta:
    FORMATS = {
        "csv": ["id", "title", "created"],
        "csv_detailed": ["id", "title", "body", "author", "created"],
    }
```

Request via `?download_format=csv` or `?download_format=csv_detailed`. The response will be a file download rather than JSON.

Text that a spreadsheet would run as a formula gets a leading apostrophe in the file. That is text starting with `=`, `+`, `-` or `@`. Numbers, dates, phone numbers and amounts such as `-$5.00` stay as they are.

## Response Envelope

All list responses are wrapped in:

```json
{
  "status": true,
  "count": 42,
  "start": 0,
  "size": 10,
  "data": [...]
}
```

Single-instance responses:

```json
{
  "status": true,
  "data": { ... }
}
```

Error responses:

```json
{
  "status": false,
  "code": 403,
  "error": "GET permission denied: Book",
  "is_authenticated": true
}
```
