# Request & Response Format — REST API Reference

## Sending Data

All endpoints accept data as:

- **Query string** for GET requests: `?name=value`
- **JSON body** for POST/PUT: `Content-Type: application/json`. JSON nested more than about 200 levels deep is refused.
- **Form data** for POST: `Content-Type: application/x-www-form-urlencoded`

All three are merged into a single payload. If the same key appears in more
than one source, the later source wins, replacing the value whole: **query
string < form body < JSON body**. So a JSON body key always beats the same key
in the query string (e.g. `POST /api/thread/1?group=5` with body
`{"group": 7}` resolves `group` to `7`). Repeating a key *within* the query
string (`?tag=a&tag=b`) still produces an array.

On a save to an existing record, the transport keys `graph`, `group`,
`group_uuid` and `_mtab` are not treated as field changes when they would
change nothing. So a request that only runs an action (for example
`POST /api/group/5?graph=basic&group=5` with `{"realtime_message": {...}}`)
runs the action without the generic REST save re-saving the record. This
covers only that REST save: naming a group (`group` or `group_uuid`) can still
update that group's last-activity time, which writes the group row at most
once per activity interval. Sending a different `group` id moves the record,
and needs save permission in the group it moves to. Without it the request
returns `403` and nothing is saved.

On a create, the same applies to where the record ends up. If the body puts it
in a different group from the one the request names (for example `?group=5` with
`{"group_id": 7}`, or a parent record that belongs to group 7), you need create
permission in that group too. Without it the request returns `403` and nothing
is saved.

When a save links a record by id, an id you can't see and an id that doesn't
exist get the same answer: the id is ignored, the save succeeds and the link is
unchanged. Moving a record to such a group is refused with `403`. A new record
that gets its group from a parent record (a docit page and its book, for
example) is refused with `403` if you name a group in the request, the parent
is ignored and you don't have platform-wide create permission. A field you
aren't allowed to change (`org` on your own profile, for example) is refused
with `403` for either kind of id. Check the returned record if you need to confirm the link.

```bash
# GET with query params
curl -H "Authorization: Bearer <token>" \
     "https://api.example.com/api/myapp/book?status=published"

# POST with JSON body
curl -X POST \
     -H "Authorization: Bearer <token>" \
     -H "Content-Type: application/json" \
     -d '{"title": "My Book", "status": "draft"}' \
     https://api.example.com/api/myapp/book
```

## Response Envelope

Every response is wrapped in a standard envelope.

### Success — Single Object

```json
{
  "status": true,
  "data": {
    "id": 1,
    "title": "My Book",
    "created": "2024-01-15T10:30:00Z"
  }
}
```

### Success — List

```json
{
  "status": true,
  "count": 42,
  "start": 0,
  "size": 10,
  "data": [
    {"id": 1, "title": "Book One"},
    {"id": 2, "title": "Book Two"}
  ]
}
```

### Error

```json
{
  "status": false,
  "code": 403,
  "error": "Permission denied",
  "is_authenticated": true
}
```

A nested object sent for a related record that does not exist yet on the reverse side of a one-to-one — for example `{"push_config": {"name": "x"}}` on a group with no push config — is refused with `400` and an `error` that names the field (`"push_config has no record to update"`); the record you addressed is not saved, though nested fields processed earlier in the same request may be. Create the related record through its own endpoint first.

## HTTP Status Codes

| Code | Meaning |
|---|---|
| 200 | Success |
| 400 | Bad request / validation error |
| 401 | Not authenticated — request reached a permission-gated endpoint with no valid session |
| 403 | Authenticated but permission denied |
| 404 | Resource not found |
| 500 | Server error |
| 503 | The database is busy — the request may have done some or all of its work. See [Before you resend after a 503](#before-you-resend-after-a-503) |

### Before you resend after a 503

Any API call can answer 503 when the database has no free connection. The request may already have done some or all of its work: a call can save a record and then find the database busy.

1. Wait the number of seconds in the `Retry-After` header first (also `retry_after` in the body).
2. Resend automatically only if one of these is true:
   - Repeating the call is harmless, such as a read.
   - The endpoint documents that it removes duplicates by a key, and you send the same key again.
3. Otherwise, check whether the first call worked before you send it again. Resending a create without checking can create the record twice.

Some HTTP libraries retry on `Retry-After` by themselves. Set yours up to follow the same rule.

It is always a real 503, even on a deployment that folds other errors to HTTP 200.

```json
{
  "status": false,
  "code": 503,
  "error": "Service is busy, retry shortly",
  "retry_after": 3
}
```

**401 vs 403:** Permission-gated endpoints return **401** for unauthenticated requests and **403** for authenticated requests that lack the required permission. Both include `"is_authenticated": false` or `true` respectively in the error envelope. Clients should redirect to login on 401 and show a "not authorized" message on 403.

**Malformed `Authorization` header never 500s.** If the header value isn't exactly
`<scheme> <token>` (e.g. a bare token with no scheme, an empty header, or extra
whitespace-separated parts), the server treats the request as unauthenticated rather than
erroring — a permission-gated endpoint responds normally with **401**, and a public endpoint
still succeeds.

## HTML Error Pages — and why they will not reach you

The server ships styled HTML pages for 400, 403, 404, 500, 503 and the unconfigured
root, so a person who mistypes a URL sees a readable page instead of a JSON blob.

**Nothing about the JSON API changed.** The error envelope above, its fields, its
status codes and its exact bytes are the same as before those pages existed. The
server decides purely from your `Accept` header, and errs toward JSON in every
ambiguous case:

| `Accept` you send | What you get |
|---|---|
| *(no header)* | JSON |
| `*/*` | JSON |
| `application/json` (or any `*+json`) | JSON — **decisive, even alongside `text/html`** |
| `application/json, text/plain, */*` (axios/fetch defaults) | JSON |
| `text/html,*/*` (equal quality) | JSON |
| `text/html,application/xhtml+xml,…,*/*;q=0.8` (a browser address bar) | HTML page |

In short: you get an HTML page only when you ask for `text/html` **specifically** and
name no JSON type. Every HTTP client that sends `*/*` — curl, `requests`, Go's
`http`, most uptime monitors — keeps getting JSON. If you want to be certain, send
`Accept: application/json`.

Two consequences worth knowing:

- **A browser tab pointed at an API URL now renders a page**, not raw JSON. That is
  expected; it does not mean the endpoint changed.
- **HTML pages always carry the true HTTP status**, even on deployments running
  `MOJO_APP_STATUS_200_ON_ERROR` (which folds JSON error responses to HTTP 200 for
  clients that can't handle error statuses). That shim still applies to your JSON
  responses exactly as before.

The 500 page shows a reference like `REF · 48213`. That is the incident id — quote it
when reporting a failure. It is the only detail the page carries; the stack trace and
request data live on the access-controlled incident record, not in the response.

## Dates

All datetimes are returned in ISO 8601 UTC format: `"2024-01-15T10:30:00Z"`

When sending dates, ISO 8601 format is accepted: `"2024-01-15"` or `"2024-01-15T10:30:00Z"`

## Null Values

Use `null` in JSON for empty/unset values. Empty string `""` for numeric fields is treated as `0`.

## Foreign Key Fields

To set a foreign key, send the integer ID:

```json
{"author": 5}
```

To clear a foreign key:

```json
{"author": null}
```

## Batch Create/Update

Some list endpoints accept a `batched` array to create/update several rows in one POST — check the endpoint's docs for whether it supports this. Each item without an `id`/`pk` is created; each item with one is updated:

```json
{"batched": [{"title": "New"}, {"id": 5, "title": "Updated"}]}
```

The response wraps successes under `data.items` (`data.count` = number saved) and any per-row failures — including a row you don't have permission to write (`"error": "permission denied"`), or a row whose verb the model has disabled (`"error": "UPDATE not allowed"` / `"CREATE not allowed"`) — under `data.errors`, e.g. `{"index": 1, "error": "permission denied"}`. A denied, disabled, or invalid row is skipped, not fatal to the rest of the batch. See the framework reference for the full permission model: [Batch Save Permissions](../../django_developer/rest/permissions.md#batch-save-permissions).

## Owner Assignment on Create

When creating a record (POST without a pk), the framework automatically stamps the `user` field with the authenticated caller if the body omits it. If you include `user` in the body, that value is used instead — provided you have view access to the target user account. This lets callers with sufficient permissions create records on behalf of another user:

```json
{"user": 7, "code": "abc"}
```

If the body sends `null` or `0` for `user`, the framework treats it as omitted and falls back to the authenticated caller. Omitting the field entirely is the normal self-signup path. See the framework reference for per-model opt-out options.

## Client IP

The server records your IP address for rate limiting, geofencing, API-key `allowed_ips`
checks, audit logs, and login-anomaly detection. The recorded IP comes from the
`X-Real-IP` header set by the reverse proxy — **not** from `X-Forwarded-For`. Sending a
forged `X-Forwarded-For` header has no effect on the IP the server sees.
