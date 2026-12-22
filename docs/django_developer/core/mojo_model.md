# MojoModel — Django Developer Reference

## What Is MojoModel

`MojoModel` is a mixin that makes any Django model instantly REST-capable. It provides automatic CRUD handling, permission enforcement, serialization, lifecycle hooks, logging, and incident reporting. It adds no database fields — only behavior.

## Inheritance Patterns

```python
# Standard model
from django.db import models
from mojo.models import MojoModel

class Book(models.Model, MojoModel):
    ...

# Model with encrypted secrets
from mojo.models import MojoSecrets, MojoModel

class Integration(MojoSecrets, MojoModel):
    ...
    # DO NOT also inherit models.Model — MojoSecrets already provides it
```

## Minimal Model Template

```python
from django.db import models
from mojo.models import MojoModel

class Book(models.Model, MojoModel):
    user = models.ForeignKey("account.User", null=True, on_delete=models.SET_NULL)
    group = models.ForeignKey("account.Group", null=True, on_delete=models.SET_NULL)
    title = models.CharField(max_length=255)
    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    class RestMeta:
        VIEW_PERMS = ["view_books", "owner"]
        SAVE_PERMS = ["manage_books", "owner"]
        CAN_DELETE = True
        SEARCH_FIELDS = ["title"]
        GRAPHS = {
            "list": {"fields": ["id", "title", "created"]},
            "default": {"fields": ["id", "title", "created", "modified"]},
        }
```

## RestMeta Reference

| Attribute | Type | Default | Description |
|---|---|---|---|
| `VIEW_PERMS` | list | `[]` | Permissions required to read |
| `SAVE_PERMS` | list | `[]` | Permissions required to create/update |
| `DELETE_PERMS` | list | `[]` | Permissions required to delete (falls back to SAVE_PERMS) |
| `CREATE_PERMS` | list | `[]` | Permissions required to create (falls back to SAVE_PERMS) |
| `CAN_DELETE` | bool | `False` | Must be `True` to allow DELETE requests |
| `CAN_CREATE` | bool | `True` | Set `False` to block POST creation |
| `CAN_UPDATE` | bool | `True` | Set `False` to block PUT/POST against an existing instance (deprecated alias: `CAN_SAVE`) |
| `CAN_BATCH` | bool | `False` | Allow batch create/update via `batched` param |
| `SEARCH_FIELDS` | list | all CharField/TextField | Fields searched by `?search=` param |
| `LIST_DEFAULT_FILTERS` | dict | `{}` | Baseline filters applied to **list** requests only, overridable per field by the caller (see [Default list filters](#default-list-filters)) |
| `GRAPHS` | dict | `{}` | Serialization shapes (see [Graphs](graphs.md)) |
| `GRAPH_PERMISSIONS` | dict | `{}` | Per-graph required permissions, additive to `VIEW_PERMS` (see [Per-graph permissions](graphs.md#per-graph-permissions-graph_permissions)) |
| `NO_SAVE_FIELDS` | list | `[]` | Extra fields the REST body can never set, **added to** the always-protected `id`, `pk`, `created`, `uuid` (see notes below) |
| `ALLOW_SAVE_FIELDS` | list | `[]` | Hands `created` and/or `uuid` back to the REST body. Any other name here is ignored |
| `NO_SHOW_FIELDS` | list | `[]` | Fields never included in responses |
| `SENSITIVE_FIELDS` | list | `[]` | Columns that may never be filtered, searched, sorted or aggregated on (see [Sensitive fields](#sensitive-fields)) |
| `FILTER_RELATED` | list | `[]` | Relation paths every list caller may filter by, even one who cannot list the related model (see [Related-model walks](#related-model-walks)) |
| `LOG_CHANGES` | bool | `False` | Auto-log field changes via logit |
| `LOG_META_CHANGES` | bool | `False` | Auto-log key-level changes to all JSONFields via logit |
| `PROTECTED_JSON_PERMS` | list | `[]` | Permissions required to modify the `"protected"` root key in any JSONField |
| `OWNER_FIELD` | str | `"user"` | Field name for owner permission check |

> **`id`, `pk`, `created` and `uuid` are always protected, on every model.**
> A declared `NO_SAVE_FIELDS` list adds to those four; it does not replace
> them, and `NO_SAVE_FIELDS = []` still protects them. (Before maestro item
> 7189 a declared list replaced the default, so a model that pinned one field
> of its own made `id` writable: a posted `id` was assigned to the loaded row
> and the save updated the row with that id — another user's row.) A posted
> protected name is skipped silently and the save answers `200`; a body that
> holds only protected names plus a `POST_SAVE_ACTIONS` key runs the action and
> does not save the row. `MyModel.get_no_save_fields()` returns the effective
> list.
>
> A model that really does take `created` or `uuid` from the client declares
> it: `ALLOW_SAVE_FIELDS = ["uuid"]`. Only those two names can be handed back.
> `id`, `pk` and anything the model lists in its own `NO_SAVE_FIELDS` cannot.
> `Group` is the one framework model that declares it (`uuid`).
>
> **Never list `created` in `ALLOW_SAVE_FIELDS` on a model that keeps secrets**
> (`MojoSecrets`). `created` is part of the key that encrypts the row's
> secrets, so changing it leaves them unreadable.

> **`NO_SAVE_FIELDS` does not disable the create-time auto-stamps.** It only
> filters the request-body field loop. On create, the framework still stamps
> the group-scoping FK from `request.group` and the `CREATED_BY_OWNER_FIELD`
> from the acting user — and `request.group` can arrive from the caller's
> `group` param via the permission fallback. A model whose group/owner must be
> **system-derived** (never taken from request context) must enforce that
> itself: derive the field unconditionally in `save()`, or opt out
> (`CREATED_BY_OWNER_FIELD = None`) and re-stamp in `on_rest_pre_save`.
> Assuming `NO_SAVE_FIELDS` alone protects a tenant field is how a real
> cross-tenant write happened (mverify WalletSession, maestro item 2956).
| `GROUP_FIELD` | str | `"group"` | Field name (or related path, e.g. `"agent__project"`) for group scoping — governs detail, list, and `?group=` permission checks |
| `LIST_REQUIRES_GROUP` | bool | `False` | Non-platform list callers must name a group: with none resolved, list, count, `_stats` and download answer 400 `"group required"`. Group-scoped models only. The `REST_LIST_REQUIRES_GROUP` setting applies it to models you don't own — see [REST → Permissions](../rest/permissions.md#requiring-a-group-on-lists-list_requires_group) |
| `CREATED_BY_OWNER_FIELD` | str or None | `"user"` | Auto-stamped with `request.user` on create **only when the body omits it**, and only when there is a real user to attribute to. `None` disables. See [REST Permissions — Create-time owner stamping](../rest/permissions.md#create-time-owner-stamping). |
| `UPDATED_BY_OWNER_FIELD` | str or None | `"modified_by"` | Set to `request.user` on every update (who last modified). Left unchanged when there is no real user — e.g. a system-context save. See [REST Permissions](../rest/permissions.md). |
| `ALT_PK_FIELD` | str | `"uuid"` | Field used for non-integer PK lookups |
| `POST_SAVE_ACTIONS` | list | `["action"]` | Fields treated as post-save action triggers |
| `FORMATS` | dict | `None` | Field lists for download formats (CSV etc.) |

### Permission Values

- `"owner"` — grants access if `instance.user == request.user`
- `"all"` — public access, no authentication required
- Any string — must match a key in `user.permissions` or group permissions

## on_rest_request — The CRUD Entry Point

Route a URL to this class method to get full automatic CRUD:

```python
# rest/book.py
import mojo.decorators as md
from ..models.book import Book

@md.URL('book')
@md.URL('book/<int:pk>')
def on_book(request, pk=None):
    return Book.on_rest_request(request, pk)
```

Behavior by HTTP method and pk:

| Method | pk | Action |
|---|---|---|
| GET | None | List with filters/pagination |
| POST | None | Create new instance |
| GET | int | Retrieve single instance |
| POST/PUT | int | Update instance |
| DELETE | int | Delete instance (requires `CAN_DELETE=True`) |

### List response

`GET /api/myapp/book` returns a paginated envelope:

```json
{
  "status": true,
  "count": 42,
  "start": 0,
  "size": 10,
  "data": [
    {"id": 1, "title": "Book One", "created": "2024-01-15T10:30:00Z"},
    {"id": 2, "title": "Book Two", "created": "2024-01-16T08:00:00Z"}
  ]
}
```

Pagination request params (all optional):

| Param | Alias | Default | Description |
|---|---|---|---|
| `size` | `limit` | `10` | Number of items per page |
| `start` | `offset` | `0` | Starting index |
| `graph` | | `"list"` | Which `GRAPHS` shape to use |

```
GET /api/myapp/book?start=20&size=10&graph=list
```

A negative `size` or `start`, or one above `9223372036854775807`, is a 400
that names the parameter. A value that is not a whole number uses the default.

### Default list filters

`RestMeta.LIST_DEFAULT_FILTERS` narrows a list endpoint by default:

```python
class RestMeta:
    LIST_DEFAULT_FILTERS = {"is_published": True}
```

It is a **baseline, not a cage**. Precedence, highest first:

1. **`?_no_defaults=1`** — drops every default for that request. For admin
   surfaces that must see the full set.
2. **A request param naming the same base field** — replaces the default for
   that field. `?is_published=false`, `?is_published__not=true`,
   `?is_published__in=true,false` and `?author.id=3` all suppress a default
   keyed on that field. Suppression is per *field*, not per key, so the
   exclusion forms (`__not` / `__not_in`) count too.
3. **The declared default** — applied when the request says nothing about
   that field.

Defaults AND onto the permission-scoped queryset, so they can only narrow a
list, never widen it. They apply to **list requests only** — `GET /api/x/<pk>`
is unaffected, and so are save and delete. The `_mode` aggregation surface
reads the same filtered queryset, so a count always matches the list it
describes.

**When to declare one.** Only when the hidden rows are noise for the
endpoint's primary consumer *and* the hidden state is managed somewhere else.
Never on a list that is itself the management surface for the flag being
filtered — hiding disabled users from `/api/user` is how an admin loses the
ability to find one and re-enable it. Framework-wide there is exactly one
declaration, `account.Notification` (`{"is_unread": True}`): read
notifications are noise for the bell, and `mark_read` is a by-pk POST action.

### Extra search matches: `on_rest_search_term`

`?search=` matches each word against the model's search fields. A model can
add one more way a word matches by overriding a classmethod:

```python
@classmethod
def on_rest_search_term(cls, request, term):
    # Scope it as tightly as the list itself: here, live links only, and
    # only tags of the file's own group.
    return dm.Q(dm.Exists(FileTagLink.objects.filter(
        file_id=dm.OuterRef("pk"),
        state__in=["suggested", "kept"],
        tag__group_id=dm.OuterRef("group_id"),
        tag__key__icontains=term.casefold())))
```

The rows searched are still the caller's list, but the returned `Q` decides
what a word is matched against. Scope the subquery to data the caller may see
with that row: one that ignores the group would let a word match another
group's tag names, and so reveal them.

`on_rest_list_search` ORs the returned `Q` into the match for a plain word,
so AND across words still holds, and into the exclusion for a `-word`.
`field:value` searches never call it. Return something that cannot duplicate
rows, such as an `Exists` subquery; a join through a reverse relation would.
The default returns `None` and changes nothing. A model whose search fields
are all removed by the sensitive-field guards still returns no rows before the
hook is asked. `fileman.File` uses it to find a file by a tag's name
(see [fileman/tags.md](../fileman/tags.md)).

### Filter value normalization

`MojoModel.build_rest_filters` converts every filter value to its field's type
before `filter()` sees it. The list path, `_mode=count` and `_stats` share it.

- **Per element.** An `__in` / `__not_in` value is split (query string) or
  wrapped (JSON scalar) into a list, and each element is converted on its own;
  the list stays a list.
- **One strict boolean parser.** `true 1 t y yes on` / `false 0 f n no off`
  in any case, a real bool, or int 0/1. Anything else raises
  `ValueException` (400) naming the key. `__isnull` uses the same parser.
  `?flag=null` on a Boolean still means False.
- **Dates** go through `dates.parse_datetime`; an unparseable value, including
  an epoch number too large for a date, is a 400. Date-component lookups
  (`__month`, `__year`, ...) are coerced to int, as before. **Integers:** under
  exact, `__in` and the comparisons a numeric string becomes an int; anything
  else reaches the ORM unchanged, which answers 400. Under a text lookup
  (`__startswith`, `__icontains`, ...) the value is passed as sent, so
  `?id__startswith=026` is the pattern "026", not 26.
- **Relation paths** (`?user__is_active=true`) are converted through the field
  the path ends on, for exact, `__in`, `__not`, `__not_in`, comparisons and
  date components only. A path ending on the relation itself (pk compare), a
  text lookup and an explicit null are left as sent. The conversion runs only
  after the sensitive-field and viewer-restricted guards have passed the key,
  reads only `_meta`, and changes only the value's type: never the key, the
  queryset or the caller's access.

`normalize_rest_value(cls, request, field_name, value, lookup=None)` keeps its
signature and stays the per-model override point for top-level fields; it now
returns a list for a list. A consumer override whose only job was mapping
Boolean strings (for example a garbage-to-False shim on a member or device
list) is redundant and can be removed. Note the framework answers a malformed
Boolean with a 400 rather than False.

### Aggregation modes

Every list endpoint also accepts a `_mode` query parameter that
swaps the paged-records response for an aggregation. Aggregation
runs over the **same permission-scoped, group-scoped, and
filter-scoped queryset** that `_mode=list` would produce — there is
no separate code path for permissions or scoping.

| `_mode` | Returns |
|---|---|
| `list` (default — equivalent to omitting the param) | Paged records (above) |
| `count` | `{count: N}` only |
| `top` | Top-N grouped by `_field`, sorted by `value` desc |
| `distinct` | All distinct values of `_field`, sorted alpha by key (server cap 1000) |
| `summary` | Scalar `{value, min, max, n}` for an aggregate over `_agg_field` |
| `histogram` | Time-bucketed counts `[{ts, value}]` over a datetime `_field` |

The full client-facing contract — every parameter, every response
shape, every error — is documented in
[../../web_developer/core/aggregation.md](../../web_developer/core/aggregation.md).

#### Batched named counts (`_mode=count` `_stats`)

`_mode=count` additionally accepts `_stats` — a JSON object mapping
caller-chosen bundle names to filter bundles, each counted **AND-ed
onto the same scoped, filtered queryset** the base count runs on:

```
?_mode=count&_stats={"open":{"status":"open"},"high":{"priority__gt":7}}
→ {"count": 151, "stats": {"open": 12, "high": 3}, "took_ms": 10}
```

Bundles are parsed by the very same helper as list query params —
`MojoModel.build_rest_filters(request, params)` returns the
`(filters, excludes)` a `queryset.filter/exclude` pair consumes — so a
bundle's semantics are identical to the equivalent URL filter and a chip's
count equals what clicking it would show. That helper is the extension
point: it is shared by `on_rest_list_filter` (the `_mode=list` path) and
`rest_aggregation._count_bundles`, and accepts JSON-native values
(list / int / bool / null) as well as raw query strings.

Design contract (see `mojo/models/rest_aggregation.py`):

- Structural errors (`_stats` not an object, a bundle value that isn't an
  object, a name that's empty or over 64 chars, or more than
  `MOJO_REST_AGG_STATS_CAP` bundles) raise `ValueException` → **400**.
- A single bundle that fails to build or evaluate yields **`null`** for that
  key (the others still count); the request stays **200**. One broken chip
  never fails the strip.
- No `_stats` → no `stats` key in the response (the capability signal the
  frontend keys on). `_stats` is inert outside `_mode=count` — the
  `_`-prefixed key is skipped by the field-filter parser like any other.
- No per-model opt-in: `_stats` adds no field exposure the plain list path
  (which already returns `count` for arbitrary filters) doesn't already have,
  so it needs no `AGGREGATION_FIELDS`-style gate.

#### Reserved query-param prefix

The `_*` namespace is reserved by the framework. Any query
parameter starting with `_` is consumed by the aggregation surface
(or other framework features) and skipped by the list-endpoint
field-filter parser. Models with a column named `mode`, `field`, or
`size` remain filterable through the bare param; only the
aggregation params take the `_` prefix.

The existing reserved bare params (`size`, `start`, `sort`,
`dr_start`, `dr_end`, `graph`, `search`, `download_format`,
`limit`, `offset`, `timezone`) keep their current names — only the
new aggregation surface uses `_`.

`dr_start` / `dr_end` and the bare exact-match on a date field accept partial
dates (`YYYY`, `YYYY-MM`, `YYYY-MM-DD`) and expand them to tz-aware
`__gte` / `__lte` bounds. Django's `__year` / `__month` / `__quarter` / etc.
component lookups are also passed through (with int coercion). See
[web_developer/core/filtering.md](../../web_developer/core/filtering.md#date-component-filters)
for the consumer-facing reference.

#### Field validation guards

The aggregation layer rejects `_field` values that would leak data
or break the database (HTTP 400):

| Reject | Reason |
|---|---|
| Relation FK without `__id` (e.g. `_field=group`) | Forces explicit `<relation>__id` to disambiguate. |
| Non-relation field with `__` (e.g. `_field=metadata__rule_id`) | Blocks JSON-path drilling. |
| `TextField`, `JSONField`, `EmailField` | Unbounded cardinality / PII risk. |
| Field listed in `RestMeta.SENSITIVE_FIELDS` | Honors the model author's existing convention. |
| Field outside `RestMeta.AGGREGATION_FIELDS` (when defined) | Opt-in stricter allow-list per model. |

#### Sensitive fields

`RestMeta.SENSITIVE_FIELDS` names columns that must never be reachable through
a query surface — credentials, tokens, hashes, and encrypted blobs. It is a
**two-surface** declaration, and the two surfaces deliberately behave
differently:

| Surface | Behavior |
|---|---|
| Aggregation (`_field=`) | **400, loud.** The caller asked for values directly; there is nothing to hide by being quiet. |
| Filter / search / sort | **Silently dropped.** |

The filter path drops rather than rejects for two reasons. First, the parser
already skips unknown and reserved keys silently, so a sensitive field and a
nonexistent one stay indistinguishable — rejecting would convert a value oracle
into a (weaker) schema oracle. Second, `_stats` bundles catch `ValueException`
by design and null the bundle, so a raise could not behave identically across
the plain list, `_mode=count`, and `_stats`; dropping makes all three act as if
the key were never sent.

The guard lives in `MojoModel.build_rest_filters`, the single parser all three
surfaces share, and it **walks the whole lookup path** rather than checking the
first segment:

```python
class RestMeta:
    SENSITIVE_FIELDS = ["auth_key", "password", "onetime_code"]
```

- Relation traversal is covered at every hop — `?author__auth_key__startswith=x`
  is caught on the *related* model's declaration, so a model that declares
  nothing itself cannot be used as a route to one that does. Reverse relations
  count too (`?api_keys__token_hash__startswith=`), because
  `__rest_field_names__` is built from `_meta.get_fields()`.
- `__` drilling into a `JSONField` terminates the walk as sensitive, matching
  the aggregation layer. A model storing secrets in a JSON column must name the
  column itself.
- A foreign key is refused under both spellings, and as `pk` when it is the
  primary key. Declaring `"user"` refuses `user_id` too, and declaring
  `"user_id"` refuses `user` and `user__<field>`. Each segment is tested as
  written, then by the field it resolves to.
- A reverse relation through a sensitive foreign key is refused for every path
  through it, `__isnull` included: from `User`, `?vault_data__id=` and
  `?vault_data__isnull=false` both read the hidden column. It is judged by the
  declaration on the model that holds the foreign key.
- A hidden relation (`related_name="+"`) is never filterable. Django still
  registers it under the literal name `+`, which a caller can send as `%2B`,
  so any segment that resolves to one is refused, whatever its foreign key
  declares.
- `not` / `not_in` are operators only as the last segment of a key. Anywhere
  else (`?avatar__not__%2B__id__not=`) the key is refused, and the parser
  strips only the trailing suffix, so the key that runs is the key that was
  judged.
- Lookup suffixes (`startswith`, `in`, `isnull`, `month`) can never produce a
  false positive: a suffix is not a field, so the walk has already stopped at
  the field before it, and the suffix is never compared with a field name.

**`mojo_secrets` is always sensitive on every model**, with no declaration
needed. It lives on an abstract base shared by ~16 concrete models, several of
which have no list endpoint of their own but are still reachable through a
related model's filter — listing it per subclass would be an invitation to
forget one.

A dropped filter raises a security event: filtering on a secret column is by
definition a credential-enumeration attempt, and it is the highest-signal event
on the list surface.

**Caveat.** For anything other than `mojo_secrets` the guard is opt-in, so a
new model with a secret column is unprotected until it declares one. A
name-substring heuristic was considered and rejected — it produces false
positives on legitimate columns like `token_expires_at`, silently breaking
working filters.

#### Related-model walks

A filter, `_mode=count`, `_stats`, `?search=`, `?sort=` or `_field=` path that
walks **into** a related model is the same count oracle one hop further: the
count answers questions about rows the caller cannot read. Since #8680 every
such path goes through one rule, `mojo.models.rest.walk_verdict(model, key,
request)` (`walk_denied` is its boolean form). It runs after the
sensitive-field and private-lookup guards, on the key as sent.

A segment **hops** into a related model when it is a reverse or many-to-many
relation (with anything after it, `__id`, `__in` and `__isnull` included, or
nothing: a many-to-many has no column on the model), or a forward foreign key
or one-to-one followed by a field that is not its own column. `user`, `user_id`,
`user__id`, `user__pk`, `user__in` and `user__isnull` compare the local column
and are not hops. A hidden relation (`related_name="+"`) is always refused,
for every caller, and raises a security event. `not` / `not_in` are
operators only as the last segment (`user__email__not`); anywhere else in a
key (`user__not__email`) the key is dropped, and the parser strips only that
trailing suffix. Both of those are caught first by the sensitive-field guard
(#6446), so they are still dropped silently.

A key that hops passes only when one of these holds. Otherwise, since #10675
(1.43), a filter is refused: `build_rest_filters` raises `ValueException`
(400, `filter '<key as sent>' is not available on <Model>`). That one raise
covers the list, `_mode=count`, the filters of every `_agg` mode and CSV,
which all parse before the mode dispatch. A `_stats` bundle turns it into
`null`. A filter on a nested User's private lookup (#8648) gets the same 400.
A targeted `?search=field:value` on a declared search field the guards remove
is a 400 too (`on_rest_list_refuse_unavailable_search`, REST list only); free
text search leaves such fields out, sort ignores the walk, and `_field=` is a
400 as before:

1. **It is the model's own `RestMeta.GROUP_FIELD` path** (trailing lookups
   removed), e.g. Certificate `domain__group`. The server already scopes by
   it. `OWNER_FIELD` is **not** an exemption: it defaults to `user`, and on a
   group-scoped model such as File it would let a tenant manager filter by
   uploaders' email.
2. **The model declares it** in `RestMeta.FILTER_RELATED` (for `?search=`,
   declared `SEARCH_FIELDS` count too):

   ```python
   class RestMeta:
       FILTER_RELATED = ["user__username", "user__email", "user__display_name", "group__name"]
   ```

   A declared walk shows that related field to **every** list caller of the
   model, so declare only what the model's graphs already show them.
3. **The caller could list every row of each model it hops into**:
   `MojoModel.rest_viewer_can_list_all(request)`. It reads the related
   model's `VIEW_PERMS` without `owner` and `member`; `all` and
   `authenticated` count only on a model that is not group-scoped. An ApiKey
   passes only with that model's `ALLOW_API_KEY_GLOBAL`; a group token never
   does; a model with no `VIEW_PERMS` fails closed. User overrides it with its
   account-view rule (#8648). A related model that is not a MojoModel passes
   only for a signed-in superuser.

Sorting by a relation orders by its own column (`<fk>_id`); a reverse or
many-to-many sort is ignored. The Assistant's model tools apply the same rule
to `ordering` (refused rather than ignored) and to an aggregation's `field`. A path that does not resolve is left to the ORM,
which refuses it as before. No request (a job or the shell building filters)
leaves the key alone.

**Consumers:** a scoped caller (a tenant manager, a group-level permission, an
ApiKey) loses every undeclared walk into a model they cannot list in full,
and since 1.43 gets a 400 for it instead of an unfiltered list. Declare the
walks your screens need in `FILTER_RELATED`.

**Compatibility switch:** `MOJO_REST_REFUSE_UNAVAILABLE_FILTERS = False` in a
deployment's settings brings back the pre-1.43 drop (a log warning, and the
incident for a hidden link) while its screens are fixed. It is read once with
`settings.get_static`, never from a database Setting, so a tenant cannot turn
the refusal off. It is deprecated now and will be removed in a later minor.

Models can opt into a stricter allow-list by setting
`AGGREGATION_FIELDS` on `RestMeta`:

```python
class Event(models.Model, MojoModel):
    class RestMeta:
        VIEW_PERMS = ["view_security", "security"]
        # Restrict aggregation to these columns regardless of type.
        AGGREGATION_FIELDS = ["category", "source_ip", "level", "country_code"]
```

Without `AGGREGATION_FIELDS`, every column passing the type-based
guards above is aggregatable.

#### Index-friendliness

Aggregation generates `GROUP BY` queries against the model table.
Group on indexed columns whenever possible — `category`,
`source_ip`, `status`, `is_blocked` etc. are typically `db_index=True`.
Aggregating on an unindexed column on a large table is the same
risk as filtering on one: a full scan. Document indexed fields in
the model so dashboard authors know what to pick.

#### Response timing

Every aggregation response includes `took_ms` (rounded to the
nearest 10ms) for performance budgets. The rounding is intentional:
exposing wall-clock time at sub-10ms resolution can act as a
timing oracle for filter-match counts.

#### Server-side caps

Four settings cap aggregation work to keep the database safe:

| Setting | Default | Mode |
|---|---|---|
| `MOJO_REST_AGG_TOP_CAP` | `100` | `top` `_size` clamps to this |
| `MOJO_REST_AGG_DISTINCT_CAP` | `1000` | `distinct` cardinality > cap → 400 |
| `MOJO_REST_AGG_HISTOGRAM_CAP` | `10000` | `histogram` bucket count > cap → 400 |
| `MOJO_REST_AGG_STATS_CAP` | `12` | `count` `_stats` bundle count > cap → 400 |

Override via Django settings if a deployment needs different
ceilings.

### Single object response

`GET /api/myapp/book/1` returns:

```json
{
  "status": true,
  "data": {
    "id": 1,
    "title": "Book One",
    "created": "2024-01-15T10:30:00Z",
    "modified": "2024-01-15T10:30:00Z"
  }
}
```

### Create / update response

`POST /api/myapp/book` (create) and `POST /api/myapp/book/1` (update) both return the serialized instance:

```json
{
  "status": true,
  "data": {
    "id": 1,
    "title": "Updated Title",
    "created": "2024-01-15T10:30:00Z",
    "modified": "2024-01-20T09:00:00Z"
  }
}
```

### Error response

```json
{
  "status": false,
  "code": 403,
  "error": "GET permission denied: Book"
}
```

## Return Values — Always Plain Dicts

**Never import or use `JsonResponse` in a view function.** Return a plain dict or list — the framework wraps it automatically.

| Return value | What the client receives |
|---|---|
| `{"id": 1, "name": "Joe"}` | `{"status": true, "code": 200, "data": {"id": 1, "name": "Joe"}}` |
| `[{"id": 1}, {"id": 2}]` | `{"status": true, "code": 200, "data": [...], "size": 2}` |
| `{"status": False, "error": "not found"}` | passed through as-is |
| `{"status": True, "data": {...}}` | passed through as-is |
| `raise ValueError("bad input")` | `{"status": false, "error": "bad input", "code": 400}` |
| `raise PermissionError("denied")` | `{"status": false, "error": "denied", "code": 403}` |

PostgreSQL cannot store a NUL character (`\u0000`) or a lone surrogate (half of a
pair, such as `\ud800`). When it refuses one that came with the request, the client
gets a 400. The incident the framework files for an error drops the character
instead, so it is still kept.

A number too large for a float (`1e309`) is parsed as infinity, and the words
`Infinity` and `NaN` are parsed as numbers too. One sent for a model field is a 400
that names the field: `"priority must be a finite number"`. A `set_<field>` method gets
the number as it was sent and must check it itself. One inside a JSON field, or an
infinity that a view or setter passes to `int()`, is the 400 `"Numbers must be finite"`.
The incident keeps it as text. An infinite number your own code computed is not
blamed on the caller: a JSON or integer column refuses it, which is a 500, but a
float column stores it.

Text sent for a `CharField`, `SlugField` or `FileField` that is longer than its
`max_length` is a 400 that names the field: `"name cannot be longer than 200 characters"`.
This is decided only after the database refuses the save, so a setter,
`on_rest_pre_save` or `save()` may still shorten the text first.

The id of a related record that does not exist is a 400 that names the field:
`"parent is not the id of an existing record"`. See
[FK Assignment During Save](../rest/permissions.md#fk-assignment-during-save) for a
record the caller may not view.

A number sent for an integer or decimal column that is past the column's range is a
400 that names the field and the range:
`"order_priority must be between -2147483648 and 2147483647"`, or for a decimal
`"price cannot have more than 7 digits before the decimal point"`. Like the text length,
this is decided only after the database refuses the save, so a setter,
`on_rest_pre_save` or `save()` may still cap the number first. A value such a column
cannot read as a number at all (a list, an object, or text like `"abc"`) is likewise
refused only once the save has failed, so the same places may convert it:
`"order_priority must be a whole number"`, or `"latitude must be a number"` for a float
or decimal column. A value sent for a date
field that is not a date, or is past the range of a date, is the 400
`"last_activity is not a valid date"`.

Any other `DataError` is still a 500: a value your own code wrote that does not fit its
column, and one that a view, a setter, a hook or an action saves itself instead of
leaving it to the REST save.

Lists and objects may nest 200 levels deep in each value of a request
(`mojo.helpers.safe_text.MAX_DEPTH`). A request with a deeper value is a 400 before the
view runs: `"JSON cannot be nested more than 200 levels deep"`. So is one with a JSON
number of more than 4300 digits: `"A number has too many digits"`. `request.DATA` is then
emptied, so the incident holds nothing of the body. A route marked
`@md.handles_invalid_group` still runs, with that empty data. So does a plain Django view
that is not a MOJO route; it can read the reason from `request._data_refused`.

The depth limit holds for JSON sent as text too, when the REST save or your setter hands
it to `on_rest_update_jsonfield`; without it such a row was saved and could then not be
read. A view or a setter that unpacks such text and stores it itself should call
`mojo.helpers.request_parser.parse_json_text(text)` in place of `json.loads`.

```python
# Return just the data — framework wraps it
@md.GET('book/stats')
@md.requires_auth()
def on_book_stats(request):
    return {"total": Book.objects.count()}
    # client gets: {"status": true, "data": {"total": 42}}

# Return an explicit error envelope
@md.GET('book/<int:pk>')
def on_book(request, pk=None):
    book = Book.objects.filter(pk=pk).first()
    if not book:
        return {"status": False, "error": "Book not found"}
    return Book.on_rest_request(request, pk)

# Raise for errors — auto-converted to 400/403
@md.POST('book/publish')
@md.requires_auth()
def on_publish(request):
    book = Book.objects.get(pk=request.DATA.book_id)
    if not request.user.has_permission("publish_books"):
        raise PermissionError("Publish permission required")
    book.publish()
    return {"status": True}
```

`JsonResponse` is only for middleware and custom decorators — never inside a routed view function.

## Permission Flow

`rest_check_permission` is a **pure boolean predicate** — it evaluates permissions and returns `True` or `False` with no side effects (no event emission):

1. If `"all"` in perms → allow unauthenticated
2. If user is not authenticated → return False
3. If an instance is provided, the operation is classified from the RestMeta keys of the call — a **write** carries a write key (`CREATE`/`SAVE`/`DELETE_PERMS`), a **read** carries only `VIEW_PERMS`:
   - **read** → if the instance defines `check_view_permission`, delegate to it (else fall through)
   - **write** → **skip** the view hook (a read affordance must not authorize a write); if the instance defines `check_edit_permission`, delegate to it (else fall through)
   - a model with only `check_edit_permission` (e.g. `User`) uses it for reads too — there is no view hook to prefer
4. If `"owner"` in perms and `instance.{OWNER_FIELD}.id == request.user.id` → allow
5. If an instance is provided and the model is group-scoped, `request.group` is re-bound to **the row's** owning tenant — **unconditionally, including to `None`** — so a caller-supplied `?group=` can never widen access. A null tenant is a real answer: it clears the binding, skips step 6, and falls through to step 7 (global perms only). Direct `group` FK and `GROUP_FIELD` behave identically here.
6. If `request.group` is set and the model is group-scoped (direct `group` FK **or** a `RestMeta.GROUP_FIELD`) → check group membership perms
7. Otherwise → check `request.user.has_permission(perms)`

Use `rest_check_permission` directly when you need a boolean test with no action on denial (for example, list fallbacks that return a scoped result instead of a 403).

### `rest_check_permission_or_raise`

For framework handlers that must respond with 401 or 403 on denial, use `rest_check_permission_or_raise(request, permission_keys, instance=None)`. It runs the same evaluation logic and raises `PermissionDeniedException` on any False branch, carrying structured metadata for the dispatcher:

```python
# raises PermissionDeniedException on denial — never returns False
MyModel.rest_check_permission_or_raise(request, MyModel.RestMeta.VIEW_PERMS, instance)
```

### `PermissionDeniedException` metadata

`PermissionDeniedException` carries optional kwargs that the REST dispatcher reads to build the incident:

| Kwarg | Description |
|---|---|
| `branch` | Which check failed (e.g., `user.has_permission`, `instance.check_view_permission`) |
| `perms` | Resolved permission list |
| `permission_keys` | Raw `VIEW_PERMS` / `SAVE_PERMS` keys |
| `model_name` | Model class name |
| `instance` | The specific instance that denied (if any) |
| `event_type` | Incident category string (default: `"user_permission_denied"`) |
| `status` | HTTP response code (default 403; pass 401 for unauthenticated) |

The REST dispatcher in `mojo/decorators/http.py` is the **single emission site** for all denial events. It catches `PermissionDeniedException`, builds the incident from the exception's metadata, and honors `MOJO_APP_STATUS_200_ON_ERROR` uniformly. Application code should raise instead of calling `class_report_incident` manually on denial paths.

### Event categories emitted

| Category | HTTP | Trigger |
|---|---|---|
| `unauthenticated` | 401 | Unauth request hit a perm-gated endpoint |
| `user_permission_denied` | 403 | User lacks system-level perms |
| `view_permission_denied` | 403 | `instance.check_view_permission` rejected |
| `edit_permission_denied` | 403 | `instance.check_edit_permission` rejected |
| `group_member_permission_denied` | 403 | Group-scoped perm check failed |
| `feature_disabled` | 403 | `CAN_UPDATE/CAN_DELETE/CAN_CREATE/CAN_BATCH = False`. Per-row batch drops (`CAN_UPDATE`/`CAN_CREATE` false on an individual batch row) are the n/a exception — no HTTP error, batch response still 200 (see [Batch Operations](#batch-operations)) |
| `fk_attach_denied` | n/a | FK save silently skipped — field unchanged, no HTTP error |
| `batch_row_denied` | n/a | Batch row dropped by per-row instance permission check — no HTTP error (see [Batch Operations](#batch-operations)) |

**Recovery paths emit no events.** When a list endpoint returns HTTP 200 with a scoped or empty result (Group list fallback, owner/group-filtered list, `MOJO_REST_LIST_PERM_DENY=False`), no denial event is recorded — the request succeeded.

## Lifecycle Hooks

Override these on your model to inject custom logic:

```python
def on_rest_pre_save(self, changed_fields, created):
    # Called before save. changed_fields = dict of {field: old_value}
    # created = True if new instance
    if created:
        self.slug = slugify(self.title)

def on_rest_saved(self, changed_fields, created):
    # Called after save
    if "status" in changed_fields:
        notify_status_change(self)

def on_rest_created(self):
    # Called only on creation
    send_welcome_email(self)

def on_rest_pre_delete(self):
    # Called before deletion. Raise an exception to abort.
    if self.is_locked:
        raise ValueError("Cannot delete locked records")
```

## Save Field Customization

Define `set_<fieldname>` on the model to intercept field saves:

```python
def set_status(self, value):
    # Called automatically when 'status' key is in request.DATA
    if value not in ["active", "inactive"]:
        raise ValueError("Invalid status")
    self.status = value
```

A `set_<key>` setter is called with exactly **one** value, the body's value for
that key. Before any key is applied, the save checks each setter's signature: a
key whose setter cannot take one value (for example a two-argument
`set_secret(key, value)` or `set_protected_metadata(key, value)` reached by a
body key `secret`) is refused with a 400 that names the key, and nothing in the
body is saved. Setters with defaults or `*args` are unaffected. Don't name a
two-argument helper `set_<field>` for a field clients send, unless that key is
in `NO_SAVE_FIELDS`.

## POST_SAVE_ACTIONS

`POST_SAVE_ACTIONS` lets you define request fields that trigger arbitrary methods **after** the model is saved, without being treated as model field updates. This is the standard pattern for operations that act on a saved instance — things like testing a connection, sending a notification, cloning a record, or kicking off a job.

### How it works

1. Any key in `POST_SAVE_ACTIONS` found in `request.DATA` is held aside — it is **never written to the model**.
2. If the request carries other field data, or creates the row, the model is saved first with all of it. A request with **only** action keys on an existing row skips this save.
3. After that, the framework calls `self.on_action_<key>(value)` for each held-aside key.
4. If the handler returns a non-`None` dict, that dict is used as the API response instead of the normal serialized instance. Return a plain dict — the framework wraps it automatically (see [Return Values](decorators.md#return-values)).

The default value is `["action"]`, meaning a field named `action` in any POST request is automatically treated as a post-save trigger.

**Transport keys are not field data.** The request parser merges the query string into `request.DATA`, so `graph`, `group`, `group_uuid` and `_mtab` reach the save. On an existing row they do not count as fields when they would write nothing: the model has no field of that name, or `group` is the id the row already holds. So `POST /api/group/5?graph=basic&group=5` with `{"realtime_message": {...}}` runs the action without the generic pre-save. This is about `on_rest_save` only: the request dispatcher still calls `Group.touch()` on a group named by `group` or `group_uuid`, which saves that group when its last-activity time is due. A different `group` id still re-parents the row through its normal permission check, and a model's own `set_<key>` setter still runs.

**The pre-save uses the row as it was loaded.** A body that mixes fields with an action saves the whole loaded row first, then runs the action, so it can write back values someone else changed in between. An action that needs a consistent row must lock and re-read it itself (`select_for_update()` inside `transaction.atomic()`) and save only the fields it changes.

### Setup

```python
class RestMeta:
    POST_SAVE_ACTIONS = ["action", "test_connection", "clone"]
```

### Handler signature

```python
def on_action_<name>(self, value):
    # value = whatever the client sent for that field
    # return None              → normal response (serialized instance)
    # return {"key": "val"}   → wrapped as {"status": True, "data": {"key": "val"}}
    # return {"status": False, "error": "..."} → passed through as error response
```

### Accessing the request inside a handler

Use `self.active_request` to get the current HTTP request and `self.active_request.DATA` to read any additional params the client sent:

```python
def on_action_send_report(self, value):
    request = self.active_request
    email = request.DATA.get("email")
    fmt = request.DATA.get("format", "pdf")
    send_report(self, email=email, format=fmt)
    return {"sent_to": email}
    # → {"status": True, "data": {"sent_to": "user@example.com"}}
```

### Examples

**Simple action flag** — client POSTs `{"action": "archive"}` to update and archive in one request:

```python
class RestMeta:
    POST_SAVE_ACTIONS = ["action"]

def on_action_action(self, value):
    if value == "archive":
        self.status = "archived"
        self.save()
        return {"archived": True}
        # → {"status": True, "data": {"archived": True}}
    if value == "publish":
        self.published = True
        self.save()
        return {"status": True}
        # → passed through as-is
```

**Named action** — test a connection after saving credentials:

```python
class RestMeta:
    POST_SAVE_ACTIONS = ["action", "test_connection"]

def on_action_test_connection(self, value):
    try:
        self.backend.test_connection()
        return {"status": True}
    except Exception as e:
        return {"status": False, "error": str(e)}
```

**Clone** — create a copy of the current record:

```python
def on_action_clone(self, value):
    new = MyModel(user=self.user, group=self.group, name=f"Copy of {self.name}")
    new.save()
    return {"id": new.id}
    # → {"status": True, "data": {"id": 42}}
```

**Using extra request params** — read additional data beyond the action field:

```python
def on_action_invite(self, value):
    request = self.active_request
    email = request.DATA.get("email")
    role = request.DATA.get("role", "member")
    if not email:
        return {"status": False, "error": "email required"}
    send_invite(self, email=email, role=role)
    return {"invited": email}
```

### Client usage

```
POST /api/myapp/integration/42
{"test_connection": true}

POST /api/myapp/integration/42
{"name": "Updated Name", "action": "archive"}

POST /api/myapp/integration/42
{"action": "invite", "email": "user@example.com", "role": "admin"}
```

Actions can be combined with normal field updates in a single POST — the model fields are saved first, then the action handler runs.

## Batch Operations

Enable with `CAN_BATCH = True` in RestMeta. POST to the list endpoint with a `batched` array:

```json
{"batched": [{"title": "New"}, {"id": 5, "title": "Updated"}]}
```

Items with `id`/`pk` are updated; items without are created.

Every row is permission-checked individually, with the same evaluation as the
single-instance paths: update rows run `["SAVE_PERMS", "VIEW_PERMS"]` against
the instance (owner match, group/`GROUP_FIELD` tenant binding,
`check_view/edit_permission` hooks), create rows run `["CREATE_PERMS",
"SAVE_PERMS", "VIEW_PERMS"]`. A denied row is dropped — it appears in the
response `errors` list as `{"index": N, "error": "permission denied"}` and
emits a `batch_row_denied` incident (level 2, branch `batch_update` or
`batch_create`) — while the rest of the batch proceeds. Rows are written
sequentially with no transaction, so a denial never rolls back earlier rows;
`count` reflects successful rows only.

Rows are also gated by the per-verb feature flags, checked before the
per-row permission check: update rows are dropped when `CAN_UPDATE` is
`False` (deprecated `CAN_SAVE` alias honored the same as the single-instance
path), create rows when `CAN_CREATE` is `False`. This is per row, not
whole-batch — e.g. a `CAN_UPDATE = False` ledger with `CAN_BATCH = True`
still batches its creates. A dropped row gets an `errors` entry
(`"UPDATE not allowed"` / `"CREATE not allowed"`) and a `feature_disabled`
incident, branch `batch_can_update_false` / `batch_can_create_false`. See
[Batch Save Permissions](../rest/permissions.md#batch-save-permissions) for
the full reference.

## Programmatic (Non-HTTP) Usage

```python
# Create from dict (service layer / management commands)
book = Book.create_from_dict({"title": "My Book"})

# Update from dict
book.update_from_dict({"title": "Updated Title"})

# Serialize
data = book.to_dict(graph="default")
data_list = Book.queryset_to_dict(Book.objects.all(), graph="list")
```

### The system request

Outside an HTTP request there is no `ACTIVE_REQUEST`, so `create_from_dict` and
`update_from_dict` fall back to `system_request()` — a pseudo-request whose user
is authenticated, is named `system`, and holds every permission.

**It is built fresh on every call, and that matters.** The REST machinery writes
to whatever request it is given: `_evaluate_permission` rebinds `request.group`
to a row's owning tenant on every FK attach, and `on_rest_save` reads that value
back to stamp the group on a newly created row. A request object reused across
two unrelated saves therefore carries the first one's tenant into the second.

```python
from mojo.models.rest import system_request

request = system_request()      # correct — one per logical operation
```

`SYSTEM_REQUEST` still exists as a module-level instance so older imports keep
working, but it is **deprecated**: it is a single shared object, so passing it
into a save path more than once reintroduces exactly that leak. Call
`system_request()` instead.

If a background caller needs writes attributed to a **real** user rather than to
the system pseudo-user, bind a request for the duration of the work — this is
also the only way to influence `update_from_dict`, which takes no `request`
argument:

```python
from mojo.models.rest import ACTIVE_REQUEST

token = ACTIVE_REQUEST.set(my_request)
try:
    book.update_from_dict({"title": "Updated Title"})
finally:
    ACTIVE_REQUEST.reset(token)
```

Without one, the owner fields (`CREATED_BY_OWNER_FIELD` /
`UPDATED_BY_OWNER_FIELD`) are left untouched — see
[Create-time owner stamping](../rest/permissions.md#create-time-owner-stamping).

## Protected JSON Fields

Any `JSONField` on a MojoModel supports a reserved root key `"protected"`. Writes to `metadata["protected"]` (or any other JSONField's `"protected"` key) are blocked at the framework level unless the requesting user is a superuser or holds a permission listed in `PROTECTED_JSON_PERMS`.

### Setup

```python
class RestMeta:
    PROTECTED_JSON_PERMS = ["admin_compliance"]  # who can write the "protected" key
    LOG_META_CHANGES = True                      # optional — audit all JSONField changes
```

### Behavior

- Any save attempt that includes `"protected"` in a JSONField value will raise a `403 PermissionDeniedException` if the user lacks the required permission.
- The guard covers **every** write path: merges (the default), full replaces (`"__replace": true` or `JSON_REPLACE_FIELDS`), and non-dict overwrites (e.g. posting a list or string over a dict). A replace or overwrite that would **clobber an existing** `"protected"` subtree is denied the same as one that writes it — even if the incoming value doesn't contain a `"protected"` key.
- A top-level key spelled as a path into it, `"protected.<key>"`, counts as writing `"protected"` too. When the stored value is an `objict`, item assignment follows the dots, so a merge would otherwise reach the subtree past the guard.
- Changes to the `"protected"` key are **always** written to the audit log (`kind="meta:protected_changed"`) regardless of `LOG_CHANGES` or `LOG_META_CHANGES` — it is an unconditional security audit trail. On a replace, the logged changed-keys include keys that were removed.
- When `LOG_META_CHANGES = True`, all root-level key changes to any JSONField are logged (`kind="meta:changed"`).

### Example — storing protected config

```python
# Only superusers or users with "admin_compliance" can set this via the API
group.metadata = {
    "timezone": "America/New_York",      # normal — any editor can change
    "protected": {
        "stripe_account_id": "acct_123", # guarded — requires PROTECTED_JSON_PERMS
        "webhook_secret": "whsec_abc",
    }
}
```

### Audit log entries

| `kind` | When fired | Contents |
|---|---|---|
| `meta:protected_changed` | Any successful write to `"protected"` | Username, field name, changed keys, pk |
| `meta:changed` | Any JSONField key change (requires `LOG_META_CHANGES=True`) | Username, field name, changed keys, pk |

### Programmatic bypass

When calling `on_rest_update_jsonfield` directly outside a request context (e.g. from a management command or service), pass `request=None`. In that case `_can_edit_protected_json` returns `False`, so protected writes will still raise.

To make the write intentional, pass a real request whose user is a superuser. A `system_request()` is **not** reliably enough on its own: `_can_edit_protected_json` tests `getattr(user, "is_superuser", False)`, and the system pseudo-user is an `objict` — `objict.__getattr__` answers every attribute with `None`, so the default never applies and the superuser branch never fires. It does succeed on a model that declares `PROTECTED_JSON_PERMS`, because the check then falls through to the pseudo-user's permission function, which grants everything. Do not "fix" this by adding `is_superuser` to the system request — that would silently open protected writes to every system-context save.

## Logging

```python
# Instance-level log (writes to logit.Log model)
self.log(log="Something happened", kind="book:event")

# Class-level log
Book.class_logit(request, "bulk action", kind="book:bulk", model_id=0)
```

## Incident Reporting

```python
# Instance-level
self.report_incident("Suspicious edit attempt", event_type="security_alert", level=2)

# Class-level
Book.class_report_incident("Unauthorized list attempt", event_type="permission_denied", request=request)
```

### Group auto-stamping

All three incident-reporting methods automatically resolve `group` context so events and incidents carry the right group FK without any extra code:

| Method | Group source |
|---|---|
| `instance.report_incident(...)` | `self.group` when the instance has a `.group` attribute that is a `Group` instance |
| `MyModel.class_report_incident(...)` | `request.group` |
| `MyModel.class_report_incident_for_user(...)` | `request.group` |

`setdefault` semantics are used — passing `group=None` explicitly in the kwargs suppresses the auto-stamp and overrides any derived value. This preserves the caller's intent when the event should deliberately carry no group.

## MojoSecrets

For models requiring encrypted storage:

```python
from mojo.models import MojoSecrets, MojoModel

class Integration(MojoSecrets, MojoModel):
    name = models.CharField(max_length=255)
    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    class RestMeta:
        NO_SHOW_FIELDS = ["mojo_secrets"]  # never expose in API
        GRAPHS = {"default": {"fields": ["id", "name"]}}
```

```python
# Set/get secrets (encrypted in DB as single JSON field)
integration.set_secret("api_key", "sk-abc123")
key = integration.get_secret("api_key", default=None)

# Access all secrets as objict
secrets = integration.secrets
```

Encryption is AES-based, keyed per-instance using the record's `created` timestamp and class name. Never create individual encrypted fields — always use the secrets system.

By default the key is derived from the row's own non-secret columns, so
`MojoSecrets` protects against a leaked REST graph, **not** against someone
holding the database. A site can opt in to a server-held key (below), or use
`KSMSecrets` for KMS-backed custody.

**Saving with `update_fields`** (`MojoSecrets` and `KSMSecrets`):

- An empty `update_fields` (`save(update_fields=[])`) writes nothing, for a new
  row or an existing one, as in plain Django. A new row stays unsaved, and a
  pending secrets change stays pending.
- A non-empty `update_fields` narrows the write. A changed secret is stored
  only when `mojo_secrets` is in the list, or when no `update_fields` is given:
  `obj.save(update_fields=["mojo_secrets", "modified"])`.

### Server-held key (`MOJO_SECRETS_KEY`, opt-in)

Setting `MOJO_SECRETS_KEY` is the whole opt-in. Without it every release
behaves exactly as before: legacy writes, legacy reads, nothing re-encrypted.

```python
# settings / var/django.conf — file-based only, never a DB setting
MOJO_SECRETS_KEY = "<at least 32 random characters, same on every host>"
MOJO_SECRETS_KEY_FALLBACKS = []   # older keys, still accepted for reads
```

With the key set:

- New or changed secrets are stored as `v2:` blobs: AES-256-GCM with a key
  derived (HKDF-SHA256) from `MOJO_SECRETS_KEY`, bound to the model label and
  pk. The row's own columns cannot decrypt them, and a blob copied to another
  row or model is refused on read.
- Existing (legacy) rows keep reading as they are and become `v2:` only when
  their secrets are next changed, or when an operator runs `rewrap_secrets`.
  Upgrading never re-encrypts anything.
- A key shorter than 32 characters raises `ImproperlyConfigured` on write; it
  never falls back silently to a legacy write.
- It does **not** use or fall back to `SECRET_KEY`, so rotating `SECRET_KEY`
  never touches stored secrets.
- A model that overrides `_get_secrets_password()` keeps its own scheme and
  stays legacy.

**Back up the key separately from the database.** Losing it, or removing it
while `v2:` rows exist, makes those secrets unreadable. The context includes
the model label (`app_label.modelname`), so renaming a model or app also
breaks reads of its `v2:` rows; rewrap to legacy first.

**`rewrap_secrets`** (management command; dry run by default):

```bash
manage.py rewrap_secrets                       # per-model counts, writes nothing
manage.py rewrap_secrets --apply               # legacy / fallback-key rows -> current key
manage.py rewrap_secrets --to-legacy --apply   # v2 rows -> legacy (rollback)
#   --model account.User (repeatable)   --pk 42   --batch-size 200
```

It prints a fingerprint of the current key (never the key) so you can check
every host has the same one, and per model: `total`, `v2_primary`,
`v2_fallback`, `legacy`, `empty_marker`, `rewrapped`. Each row is locked and
swapped only if unchanged, without `save()`. It stops at the first row it
cannot decrypt, naming the model and pk, without writing that row; a rerun
resumes. `--apply` is refused with no key; `--to-legacy --apply` is refused
while `MOJO_SECRETS_KEY` is set.

**Turn on:** set the key on every host; optionally dry-run, then `--apply`.
**Rotate:** set the new key, move the old one into
`MOJO_SECRETS_KEY_FALLBACKS`, run `--apply`, drop the fallback once a dry run
shows `v2_fallback=0`. **Roll back** (or before installing an older
django-mojo, which cannot read `v2:`): move the key into the fallbacks (writes
are legacy again, `v2:` rows still read), run `--to-legacy --apply`, remove
the key once a dry run shows no `v2` rows.

Re-encrypting does not protect database backups taken before the switch;
only rotating the credentials stored in them does.

## KSMSecrets

Same API as `MojoSecrets` — `set_secret`, `get_secret`, `.secrets` — but the
blob is AWS KMS envelope-encrypted rather than derived from the row, so
decryption needs the database **and** KMS access. Used for material that must
survive a database compromise, such as `dnsman`'s `AcmeAccount` private key.

```python
from mojo.models import KSMSecrets, MojoModel

class Integration(KSMSecrets, MojoModel):
    ...
```

Both `MojoSecrets` and `KSMSecrets` raise on decryption failure rather than
treating an unreadable store as empty. For `KSMSecrets`, an unreadable
encrypted blob raises `SecretsUnavailableError` (a
`RuntimeError` subclass, imported from `mojo.models.secrets`) from `.secrets`,
`get_secret`, or a setter that needs the existing mapping. It does not return
an empty mapping or the requested default. Failed reads preserve the ciphertext and do not cache an empty mapping,
so the same instance can retry after KMS recovers.
An unrelated save preserves the existing ciphertext; dirty secret state
without a loaded mapping raises instead of clearing it. Use `clear_secrets()`
only for an intentional deletion. `refresh_from_db()` discards the cached
mapping and pending secret changes.

Two settings are required, both read with `get_static` (file settings only —
never the DB-backed store, which would recurse through the very secrets this
client decrypts):

| Setting | Purpose |
|---|---|
| `KMS_KEY_ID` | Key ARN, key id, or an **alias** such as `alias/app-prod`. An alias that does not exist yet is created on first use, with rotation enabled. |
| `AWS_KEY` / `AWS_SECRET` | Credentials for the KMS client. When unset, boto3 falls back to its own chain (env vars, instance profile), so instance-role deployments need neither. |

`AWS_REGION` selects the region, defaulting to `AWS_DEFAULT_REGION` then
`us-east-1`. Reading existing ciphertext without usable KMS configuration
raises `SecretsUnavailableError`. Encryption requires `KMS_KEY_ID`; a missing
key raises `RuntimeError: KMS_KEY_ID must be configured to use KSMSecrets`.

## Key Properties

| Property | Description |
|---|---|
| `self.active_request` | Current HTTP request (via ContextVar) — available in any model method called during a request |
| `self.active_request.DATA` | Unified dict of all request data (POST body + GET params) |
| `self.active_user` | Current authenticated user (`self.active_request.user`) |

`self.active_request` is set automatically by the framework at the start of every REST request and is accessible from any model method — lifecycle hooks, `set_<field>` methods, `on_action_<name>` handlers, etc. Use it instead of threading request through every method call:

```python
def on_rest_saved(self, changed_fields, created):
    request = self.active_request
    if request and "status" in changed_fields:
        notify_status_change(self, user=request.user)

def on_action_resend(self, value):
    lang = self.active_request.DATA.get("lang", "en")
    send_notification(self, lang=lang)
    return {"status": True}
```

## Settings

| Setting | Default | Description |
|---|---|---|
| `MOJO_APP_STATUS_200_ON_ERROR` | `False` | Return HTTP 200 even on errors (for legacy clients) |
| `MOJO_REST_LIST_PERM_DENY` | `True` | Return 403 (vs empty list) when list perm denied |
