# settings — Django Developer Reference

## Import

```python
from mojo.helpers.settings import settings
```

## Reading Settings

```python
# With default
value = settings.get("MY_SETTING", "default_value")
value = settings.get("TIMEOUT_SECONDS", 30)

# Without default (returns None if missing)
value = settings.get("MY_SETTING")

# Dict-style access
value = settings["MY_SETTING"]

# Attribute-style access
value = settings.MY_SETTING
```

## Checking for Apps

```python
if settings.is_app_installed("mojo.apps.fileman"):
    from mojo.apps.fileman.models import File
```

## App-Specific Settings

Load settings scoped to a specific app:

```python
app_settings = settings.get_app_settings("myapp")
value = app_settings.get("MYAPP_API_KEY", "")
```

## Settings Profile

Load a profile-specific settings module (useful for dev/staging/prod):

```python
from mojo.helpers.settings import load_settings_profile
load_settings_profile(context)
```

`load_settings_profile` loads `settings.defaults`, then `settings.<profile>`.
The profile comes from `resolve_profile(VAR_ROOT)` in
`mojo.helpers.settings.helper`: the stripped contents of `var/profile`, or
`local` when that file does not exist. Every process imports settings this
way: ASGI, the job engine, `manage.py` (and so `migrate`) and `bin/cron.py`.
Stage 1 and the skeleton's `ec2_deploy.sh` write `prod` before the app
starts; a golden-image clone missing the marker gets it on first boot, after
which `mojo-asgi` and the job engines are restarted onto it.

### Requiring a profile (opt-in)

A deployment can make a missing or wrong marker fatal by adding one line to
its own `var/django.conf`:

```
MOJO_REQUIRED_PROFILE = prod
```

- With the key, a `var/profile` that is missing, empty or different raises
  `ImproperlyConfigured("django-mojo refused to start: ...")`, naming both
  files, what was found and the fix (write the profile, `chown ec2-user:www`,
  `chmod 640`, restart `mojo-asgi`).
- Without the key (every install until its operator adds it), behaviour is
  exactly as before: `local` when the marker is missing, with no output.
- The key is read with one anchored regex, never through the conf parser
  (which evaluates f-string values). The last matching line wins, one pair of
  quotes is stripped, and a commented line is ignored. A value that is not a
  plain profile name (`[A-Za-z0-9_-]+`) writes one warning line to stderr and
  leaves the guard off.
- An unreadable `django.conf` counts as no key. Admin config overrides cannot
  set this key.

Before adding it to a fleet, check every node first; see
[Requiring the production profile](../deploy/README.md#requiring-the-production-profile).

## Defining Settings in Django settings.py

```python
# settings.py
MY_APP_API_KEY = "abc123"
MY_APP_TIMEOUT = 30
MY_APP_FEATURE_FLAG = True
```

Then access via:

```python
settings.get("MY_APP_API_KEY", "")
```

## Quoted strings in `django.conf`

Quoted string values decode Python literal escapes, matching `repr(value)`:
`PRIVATE_KEY = 'first line\nsecond line\n'` loads with real newlines, and
`LOCAL_PATH = 'C:\\new\\file'` loads with literal backslashes. Escape literal
backslashes as `\\`; quotes and Unicode also round-trip. Legacy quoted values
that are not valid Python literals retain the old surrounding-quote stripping.
For multiline secrets, the [fleet CLI](../deploy/README.md#fleet--operate-the-fleet-from-an-operators-machine)
accepts `KEY=@file` and handles the serialization.

## `kind=` Coercion

`settings.get(name, default, kind=...)` coerces the resolved value (`"int"`,
`"float"`, `"bool"`, `"dict"`, `"list"`):

```python
enabled = settings.get("MY_FLAG", False, kind="bool")
scopes = settings.get("MY_SCOPES", [], kind="list")   # JSON list or "a, b" CSV
rules = settings.get("MY_RULES", {}, kind="dict")     # JSON object
```

**A present-but-uncoercible value degrades to the DECLARED default and logs a
`settings` warning** (`logit.warning("settings", ...)`) — garbage is treated as
*unset-but-loud*, never silently absorbed:

- An unrecognized `bool` string (not one of `true/1/yes/on/y` /
  `false/0/no/off/n/""`) returns the declared default — it does **not**
  truthy-coerce to `True` (the old behavior failed open for allow-flavored
  flags).
- An unparsable `dict` returns the declared default (or `{}`).
- A bracket-wrapped but unparsable `list` (e.g. `'["payments",]'`) returns the
  declared default — it is **not** comma-split into nonsense entries. Plain
  comma strings (`"a, b"`) still split.
- Garbage `int`/`float` returns the declared default.

Because the default is what a garbage value degrades to, pass the same default
at every read site of a key (the framework's geofence reads already do).

## Lookup Order and the Miss Cache

`settings.get(name, default, group=None)` returns the first of:

1. a `Setting` row on `group`, then on each parent (nearest first, at most 10
   levels) — only when `group` is passed;
2. a global `Setting` row;
3. the Django settings file (`django.conf`);
4. `default`.

Every `Setting` scope in steps 1–2 is read from its Redis hash
(`settings:global`, `settings:g:<group_id>`) first and from the database only
when the hash holds nothing for the key. The database's answer is cached
**either way**: the value, or a miss marker (`Setting` module constant
`CACHE_MISS`) meaning "this scope has no row". After the first read, an unset
key costs one Redis `HGET` per scope and **no SQL** — the per-request reads
(`API_METRICS`, `EVENTS_ON_ERRORS`, …) no longer hit the database when nobody
has set them.

- **Writes are visible on the next read, with no restart.** `Setting.save()`,
  `Setting.set()`, `Setting.remove()`, `delete()` and the `/api/settings` REST
  surface overwrite or delete the cached field, miss marker included.
- **A miss is per scope.** Setting a key on a parent, or globally, is visible
  at once to a child group that cached its own miss: the child's miss is still
  true and the walk continues to the parent.
- **An empty `update_fields` is a no-op.** `Setting.save(update_fields=[])`
  (any empty collection or generator, or the fourth positional argument)
  returns before anything else: nothing is written, nothing is published to
  the cache, and a new row is not inserted. Django writes nothing for an empty
  `update_fields`, so publishing the in-memory value would put an unsaved
  draft in the cache (#7739).
- **Readers never overwrite writers.** A read backfills with `HSETNX`, so a
  reader whose `SELECT` raced a save cannot replace the value the save pushed.
- **Backstop.** Each hash expires one hour (`CACHE_TTL`) after it is first
  written and is rebuilt on demand, so a missed invalidation heals itself.
- **Redis down** means the database answers every scope, uncached — never an
  exception. A database error is never cached as a miss.

Writes that bypass `Setting.save()` — `QuerySet.update()`, `bulk_create()`,
raw SQL — must refresh the cache themselves, as the dedicated writers in
`mojo/apps/account/services/` do: `transaction.on_commit(row.push_to_cache)`
after a write, `hdel(Setting._redis_key(group_id), key)` after a delete.
Otherwise a cached miss hides the new row for up to an hour. Code that reads
the hash directly must treat `CACHE_MISS` as "no value"; `Setting.get_cached()`
already does.

The parent chain is walked through `group.parent`, so the first group-scoped
read on a freshly loaded `Group` fetches each ancestor once; Django caches it
on that instance for later reads.

### A setting's group is fixed at creation

A `Setting` row never changes scope. `Setting.save()` and the `/api/settings`
REST surface both refuse a write that changes `group` on an existing row —
clearing it, or pointing it at another group — with a `ValueException` (`400`
over REST), for every caller including a superuser. Over REST a caller without
save permission on the destination scope is refused first by the framework's
group-move check, with `403` (#12924); either way nothing changes. A global row overrides the
settings file for every tenant and a row on a parent group governs its
children, so a move would let a writer authorized in one scope publish into
another.

- To move a setting, create it in the new scope and remove the old row with
  `Setting.remove(key, group=old_group)`. A secret setting has to be entered
  again: its value is never returned.
- A REST create that is authorized through a group (`group` or `group_uuid` on
  the request) can only produce a row in that group; naming a second group in
  the body (`group_id`) is refused with `403`. A create with no group needs the
  platform-wide permission, as before.
- `QuerySet.update()` and raw SQL bypass `save()` and are not covered. Neither
  is reachable from a request.
- Rows moved before this rule existed are not found or repaired. Review the
  global rows with
  `Setting.objects.filter(group=None).values_list("key", "modified")`.

### One row per key in each scope

Each key has at most one row in each scope: one in each group, and one
platform-wide row (`group = None`). The database enforces it for every writer,
including the `bulk_create` service writers that skip `save()`. Group rows use
`unique_together = ("key", "group")`. Platform-wide rows use the partial unique
constraint `account_setting_global_key_uniq`, added by migration
`account 0055`, because PostgreSQL never treats two NULL groups as equal.

- **REST:** `POST /api/settings` for a key that already exists in that scope,
  or a `POST /api/settings/<id>` that renames `key` onto a taken one, returns
  `400` with a readable message. The platform-wide message is "A platform-wide
  setting named KEY already exists; edit that setting instead of creating
  another". The group message is "This group already has a setting named KEY;
  …". The protected-key and group checks run first, so their `403` still wins.
- **Python:** a direct `save()`, `objects.create()` or `bulk_create()` of a
  second row raises `django.db.IntegrityError`. Use `Setting.set()`, which
  updates the existing row, and is safe under a race: a writer that loses waits
  for the winner, then updates its row.
- **Upgrading to migration 0055:** the migration never stops a deploy. For
  each key with more than one platform-wide row it keeps the **oldest** row
  (the lowest id) and deletes the others.
  - Identical copies (same value and secret flag) change nothing visible.
  - Copies with **different** values are logged to the migrate output and
    `mojo.log`: the key, the row kept and the rows deleted, never a value.
    Before 0055 a reader could be served either copy, so check that each kept
    value is the one you want. Secret copies always count as different,
    because each is encrypted separately.
  - After the migration commits, each repaired key is removed from the
    `settings:global` Redis hash, so no reader keeps a deleted copy cached. If
    Redis is unreachable the migration still succeeds and says so; the hash's
    one-hour TTL clears it.
  - While it runs, the migration holds every settings write until it commits,
    so no copy can change or be added between the read, the delete and the new
    unique index. Reads continue.

To choose the surviving value yourself, check a database before upgrading and
delete the unwanted copies:

```python
from django.db.models import Count
from mojo.apps.account.models import Setting

Setting.objects.filter(group=None).values("key").annotate(
    n=Count("pk")).filter(n__gt=1)
```

## `settings.get_static()` — Conf-File-Only Reads

`settings.get()` is DB/Redis-aware: it checks the `Setting` model (Redis cache →
DB, group parent chain → global) before falling back to the Django settings
file. That's the right default for most keys, but it also means **any key read
with `settings.get()` can be overridden by a global `Setting` row** — writable
via the generic `POST /api/settings` REST (with `manage_settings`) or direct
Redis access — even if the key has no registered validator, no group scoping
rule, and no cache-invalidation or audit trail of its own.

`settings.get_static(name, default=None, kind=None)` skips the DB/Redis lookup
entirely and reads **only** the Django settings file (same `kind=` coercion as
`get()`). Use it for:

- Settings that gate test/dev plumbing and must never be remotely armable
  (e.g. `MOJO_TEST_MODE`, `GEOFENCE_TEST_OVERRIDE`) — a DB row must not be able
  to flip a behavior that was only ever meant to be a deploy-time flag.
  See [testit Overview](../testit/Overview.md#security-gate) and
  [Geofencing](../account/geofence.md#settings-reference).
- Key material. `SECRET_KEY` is the worked example: filevault once read it via
  `settings.get()`, which meant a `Setting` row named `SECRET_KEY` — writable
  over REST with `manage_settings` — silently re-keyed per-file wrapping while
  everything else stayed on the file-based key. It now goes through
  `mojo.helpers.crypto.keys.secret_keys()` (a `get_static` read), like every
  other `SECRET_KEY` consumer. `SECRET_KEY_FALLBACKS` follows the same rule: a
  DB-settable fallback list would be a runtime-injectable key-acceptance list.
- Settings read before Django (or the DB) is ready, e.g. `REDIS_URL` /
  `REDIS_SERVER` in `mojo/helpers/redis/client.py` — the DB-backed path itself
  depends on Redis, so reading it via `get()` would be circular.
- Process-boot constants read once at import time (URL prefixes, middleware
  toggles) where DB-backed override was never intended.

If a setting is meant to be admin-tunable at runtime, use `settings.get()` and
register a validator (see below) instead of reaching for `get_static()`.

## Protected Settings Live on Two Planes

A *protected* setting (see
[System Setup](../account/system_setup.md#protected-system-settings)) can be
configured in two independent places, and the two behave differently depending
on which reader you use:

| Reader | Reads | Used by |
|---|---|---|
| `settings.get(key, ..., kind=...)` | database row → **whole value** wins, otherwise the `django.conf` file | runtime consumers, e.g. the SNS alarm receiver |
| `system_settings.get_value(key, default)` | `Setting.get_from_db` **only** | System Setup and the Admin catalog |

That asymmetry has one sharp edge. A database row does not *merge* with the
file value, it **replaces** it. So code that reads with `get_value`, appends
its own entry, and writes the result back turns a file-configured value into a
row that no longer contains it — and because `settings.get` now prefers the
row, the file entry silently leaves the effective value. Nothing errors; the
setting just quietly gets smaller.

**Any code that merges into a protected LIST setting must use
`system_settings.merge_protected_list(actor, key, additions)`**, which unions
the database row, the `django.conf` value, and the additions, drops entries the
registered validator rejects (never raising — an operator's typo must not fail
the whole reconciliation), and persists the result through `set_value`. It
returns `(merged_value, recovered)`, where `recovered` names the file entries
the row was missing, so an installation already shadowed by an earlier write
heals on the next run rather than staying broken forever.

Its scope is deliberately narrow: only keys in
`system_settings.MERGEABLE_LIST_KEYS` (today just
`AWS_CLOUDWATCH_ALARM_TOPIC_ARNS`) are accepted. It validates one candidate at
a time, which is meaningful only for a list-valued key — it is **not** a
general protected-setting merge.

## Write-Time Validation (Registered Keys)

Enforcement-bearing DB settings should be **validated at write time** so
garbage can never persist. Register a validator on the `Setting` model:

```python
from mojo.apps.account.models.setting import Setting

def _validate_my_rules(key, parsed):
    # parsed is the JSON-decoded value; raise ValueError on a bad one
    if not isinstance(parsed, dict):
        raise ValueError(f"{key} must be a JSON object")

Setting.register_validator("MYAPP_RULES", _validate_my_rules)  # global_only=True
```

A registered key is validated on **every** write path — the generic
`POST /api/settings` REST (readable `400`) and `Setting.set()` / direct
`.save()` (raises `ValueException`). The value must be valid JSON;
`global_only=True` (the default) also rejects group-scoped rows, and
registered keys refuse `is_secret` rows (validators need the plaintext, and a
masked value would hide enforcement config from admins). All
`GEOFENCE_*` keys are registered this way (see
[Geofencing](../account/geofence.md)); downstream apps register their own keys
at import time (e.g. mverify's `PAYMENTS_GEOFENCE_RULES`).

## Notes

- Always go through the settings helper (`settings.get()` for DB-tunable keys, `settings.get_static()` for conf-file-only keys — see above) rather than importing directly from `django.conf`; the helper provides defaults and avoids `AttributeError` on missing keys.
- App-specific settings are cached after first load.

## Framework Keys

For the framework-recognized setting names (without values), see:

- [settings_reference.md](settings_reference.md)

Health snapshots read the existing frozen installation identity and file-only
`MOJO_ENVIRONMENT` (or explicit `HEALTH_SNAPSHOT_ENVIRONMENT_ID`). They never
initialize identity. `MOJO_HEALTH_PUBLICATION_STATE` is an internal protected
generation/configuration counter, unavailable through generic Settings/Setup
writes; no snapshot history is stored in it. See [health snapshots](../account/health_snapshot.md).
