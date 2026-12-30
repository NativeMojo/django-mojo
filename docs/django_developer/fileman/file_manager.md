# FileManager Model — Django Developer Reference

## Overview

`FileManager` is the storage backend configuration. Each `File` belongs to a `FileManager` that determines where and how files are stored (local disk, AWS S3, etc.).

## Key Concepts

- One or more `FileManager` instances exist per deployment
- A `FileManager` can be scoped to a `User`, a `Group`, or neither (system-wide default)
- Backends are pluggable: local, S3, and others

## Ownership and Scoping

`FileManager` supports three scopes: user-owned, group-scoped, and system-wide. Because of this, `FileManager.RestMeta` sets `CREATED_BY_OWNER_FIELD = None` — the framework's create-time auto-stamping of the `user` field is **disabled**.

Behavior on REST create (`POST /api/fileman/manager`):

| Request body | `user` on created record |
|---|---|
| `user` omitted | `None` — group- or system-scoped manager |
| `user: null` | `None` |
| `user: <id>` | That user's id — user-scoped manager |

`group` auto-fill from `request.group` is **not** affected and works normally.

### System-scoped creation is superuser-only

A manager created with **no `user` and no `group`** is system-scoped — it is eligible to become the system default that `get_for_user` / `get_for_group` derive every other manager from. `FileManager.on_rest_pre_save` rejects this via REST unless the requester is a superuser, raising `PermissionDeniedException` (HTTP 403). Direct ORM creation (`FileManager.objects.create(...)`, bootstrap code, the internal `get_for_*` provisioning helpers) does not go through `on_rest_pre_save` and bypasses this guard.

### Managers on borrowed keys stay inside their group's folder

`SAVE_PERMS` is `["manage_files", "files"]`, so a group-level grant can create
and edit managers. `FileManager._require_contained_storage(created)`, called
from `on_rest_pre_save` after the role rule and before the CDN steps, limits
where such a manager may point. With no active request (server code calling
the hook directly; the middleware sets one on every HTTP call) it does
nothing. Otherwise the first match wins:

1. **Platform file grant: allowed.** A superuser, or a `User` request holding
   `manage_files` or `files` on the user record (`_has_platform_file_grant`).
   A key that assumes a member (`override_user` ApiKey, group token) never
   counts here: it carries only the member's in-group grant, as in `rest.py`.
   A reference-mode key gets its group-level answer.
2. **Create, or `group` changed:** the final row must pass
   `rest_check_permission(request, "SAVE_PERMS", self)`; `request.group` is
   restored afterwards.
3. **Update changing none of the watched fields: allowed.** Watched:
   `backend_type`, `backend_url`, `parent`, `group`, `is_public`, and the
   settings `base_path`, `temp_upload_path`, `endpoint_url`, `aws_key`,
   `aws_secret`, compared with the stored row.
4. A `backend_url` path with an empty, `.` or `..` segment or a backslash is
   refused.
5. **Own key: allowed.** `_runs_on_own_key()`: the row is its own top parent,
   is S3, holds a key and secret, and `uses_platform_credentials()` is false.
   A filesystem row is never "own key".
6. **S3 child of a same-group parent on its own S3 key: allowed.** The
   exemption covers S3 children only: a `file://` (or other) child never uses
   that key, so it goes on to step 8 at its effective location.
7. A top parent in another group, or a user's manager, is refused.
8. **Platform keys:** the row's `_location()` must lie inside one of the
   group's storage roots, else 403 with branch `fileman_storage_outside_group`.

Between steps 4 and 5, a changed effective `temp_upload_path` on a filesystem
row (the top parent's setting; the filesystem backend creates and prunes
folders there) must resolve inside the filesystem folder of one of the
group's anchors. Unset keeps the backend's default.

An update that passes these steps then walks the row's descendants (bounded
at 16 levels, cycle-safe), with the edited, unsaved row in their parent
chain. Edits that change a descendant's reach are checked too: a descendant
whose credentials, key source (the top parent that holds the keys, and that
row's group and user), location or temp folder this save changes must pass
steps 4 to 8 in its new state, or the save is refused with the same 403: the
refused manager and its descendants are not written. A related record posted
as a nested object is saved first, under its own permission and storage
checks, and is not rolled back (framework-wide). Descendants the save leaves
unchanged are not judged, so a parent of an existing out-of-folder row can
still be edited, and rotating the key pair on the same own-key parent does
not re-judge its children.

`_location()` reads the way the backend reads: backend type and URL from the
row, settings from the top parent (`primary_settings`). S3 is `(bucket,
endpoint_url, path)`; filesystem is `(resolved base_path, path)`, ignoring the
URL's host part. Inside means same backend, bucket or base path and endpoint,
and a path equal to the root's or under it.

**Anchors.** A group's roots are the locations of its **anchors**: group rows
with no user whose parent is system-scoped — the shape `get_for_group`
provisions. Only server code or a platform grant can make one, because a
member cannot attach a system-scoped parent. Roots are read from the database
(an unsaved edit cannot move them) and never from `Group.uuid`, which is not
unique and a group admin can rewrite. A group with no anchor has no folder, so
a member-made manager there must use its own S3 key. On a flat `file://`
deployment every anchor has the empty path, so every group shares one folder
and nothing new is refused.

The parent walk (`_top_parent`) is bounded at 16 steps and a cycle raises
`ValueException`. The read-only `credentials` field (`own`, `parent`,
`platform`) is on the `default` graph only.

Direct ORM use — `get_for_*`, bootstrap, `on_action_clone`, `save()` — does not
come through `on_rest_pre_save` and is unchanged; a clone copies its source's
location. Existing rows are not migrated. From this release a group-level
holder can no longer repoint an out-of-folder row or make it public. To list
the rows on borrowed keys that sit outside their group's folder (read-only):

```python
from mojo.apps.fileman.models import FileManager

for fm in FileManager.objects.filter(group__isnull=False, user=None):
    if fm._runs_on_own_key():
        continue
    top = fm._top_parent()
    if top is not fm:
        if top.group_id == fm.group_id and top.user_id is None and top._runs_on_own_key():
            continue
        foreign = top.group_id is not None or top.user_id is not None
    else:
        foreign = False
    location = fm._location()
    if foreign or not any(fm._location_within(location, root) for root in fm._group_storage_roots()):
        print(fm.pk, fm.group_id, fm.name, fm.backend_url)
        # Opt in to switch it off:
        # fm.is_active = False; fm.save(update_fields=["is_active", "modified"])
```

## Getting the Right FileManager

```python
from mojo.apps.fileman.models import FileManager

# From the current request (resolves group, then system default)
fm = FileManager.get_from_request(request)

# For a specific user/group
fm = FileManager.get_for_user_group(user, group)
```

`get_from_request` honours a manager named in the body (`fileman`,
`filemanager`, `file_manager`, `manager`, `file_manager_id`) only when the
caller may use it, else a 403 whose reason comes from the check that refused:
`File manager is unavailable` for an unknown or malformed id, an inactive
manager or group, and any key or token refusal; otherwise the person check's
own reason, such as `File manager purpose does not match the request` or
`Active group membership is required`. A person needs what `authorize_for_upload` requires; with no
`group` in the body, a group manager is checked by active membership of its
group (with parents) or a global `manage_files`/`files` grant. An `ApiKey` or
group token may name a group manager in a group it covers (`is_group_allowed`,
no permission grant needed), and a key acting as a member that member's own
manager; never a system manager. With no id, it resolves the caller's
user/group manager as before, except that storage a group does not have yet is
created from a request only for an active member of that group (parents
walked) or a holder of a global `manage_files` or `files` grant. An `ApiKey`
or group token needs the `FileManager` SAVE_PERMS check there. Anyone else gets 403 (`File manager is unavailable`) before any row, or
the group's `uuid`, is written.

A purpose (`use`) must be a plain short name: 1-64 letters, digits, `_` or
`-`, starting with a letter or digit (`USE_RE`). Anything else is a 400, so a
purpose can never be a path such as `../x` or `/x`. `get_for_group()` checks
it for server callers too. `filevault` is reserved for the vault: a request
that selects it gets 403. Existing rows are not re-checked. To list stored
purposes that no longer match, run
`FileManager.objects.exclude(use="").exclude(use__regex=USE_RE.pattern)`.
They stay usable by id.

A group (or user) has at most one active manager per purpose. A save that
would add a second one is refused with `DuplicateUseError` (400, "An active
file manager already exists for this purpose"): see
[Multiple FileManagers per Group](#multiple-filemanagers-per-group).

Upload initiation must use `FileManager.resolve_for_upload(request)`, not a
bare primary-key lookup. The resolver applies the upload authorization truth
table before any `File` or upload capability is created:

- uploads require an ordinary authenticated `User` session; API keys,
  override-user API keys, and group-scoped tokens are rejected;
- inactive managers and managers in an effectively inactive group are rejected;
- a user-scoped manager requires the exact calling user;
- a group-scoped manager requires the exact active request group and an active
  direct or inherited membership;
- a manager with both scopes requires both constraints; and
- a system-scoped manager requires global `manage_files` or `files` authority.

Global file administrators may use any active manager, but explicit `group`
and `use` selectors must still agree with that manager. Client-supplied `user`
selectors are never accepted. Authorization failures happen before any
storage row is created and before storage targets are generated.

Writes that name no storage in the body follow the same rule through
`FileManager.require_write_right(request)`, checked before any row or byte is
written:

- an inline base64 value on a related `File` field (for example a Group
  `avatar` or incident `media`) that lands in group storage needs active
  membership of that group or a global `manage_files`/`files` grant (on this
  path a global `manage_groups`/`groups` grant also passes). An `ApiKey` or
  group token needs only to cover the group. Inline values that land in the
  caller's own user storage are unchanged;
- a multipart update of an existing `File` (`POST /api/fileman/file/<pk>` with
  a file part) needs the rule for that File's storage, so an owner who has left
  the group can no longer replace its bytes;
- `File.create_from_file(file, name, request=...)` and `on_rest_save_file`
  apply the rule to the storage the request resolves.

A REST create of a `File` (`POST /api/fileman/file`) uses
`FileManager.resolve_for_file_create(request)`. For user sessions it is
`resolve_for_upload` unchanged. An `ApiKey` or group token, which the upload rule
refuses, gets the same selectors (named manager, else `get_from_request`) and is
allowed only an active group-scoped manager with no user that
`FileManager.rest_check_permission(request, "SAVE_PERMS", manager)` passes: the
key's own group or a descendant, with `files` or `manage_files` there. Anything
else is `403 File manager is unavailable`. `request.group` is restored after the
check.

`upload_policy` is the safe graph for upload configuration. It contains only
`id`, `name`, `use`, `is_active`, `max_file_size`, `allowed_extensions`,
`allowed_mime_types`, and `supports_direct_upload`; backend locations,
credentials, and encrypted settings are deliberately absent.

## FileManager Settings

Each `FileManager` stores backend-specific settings through the encrypted
`MojoSecrets.mojo_secrets` text field. Use the model helpers rather than reading
or writing that encrypted blob directly:

```python
# Access a setting
expiry = fm.get_setting("urls_expire_in", 3600)  # URL expiry in seconds
is_pub = fm.is_public                             # Whether files are publicly accessible
root = fm.root_path                               # Storage root path/bucket
```

### Shortlink settings

Three optional keys control shortlink behavior for files and renditions in this manager:

| Key | Default | Description |
|---|---|---|
| `use_shortlinks` | `None` (inherit global) | Force-on (`True`) or force-off (`False`) shortlink wrapping for this manager. `None` defers to the global `FILEMAN_USE_SHORTLINKS` setting (default `True`). |
| `shortlink_track_clicks` | `False` | When `True`, tier-1 shortlinks (auto-generated display URLs) log each click as a `ShortLinkClick` record. |
| `shortlink_expire_days` | `0` (never) | Lifetime in days for tier-1 shortlinks. `0` means the shortlink never expires. |

These settings apply only to tier-1 (auto-generated) links. Tier-2 share links set their own `expire_days` and `track_clicks` per call and do not consult these settings.

```python
fm.set_setting("use_shortlinks", False)          # disable short URLs for this manager
fm.set_setting("shortlink_track_clicks", True)   # log clicks on display URLs
fm.set_setting("shortlink_expire_days", 90)      # expire tier-1 links after 90 days
fm.save()
```

See [shortlinks.md](shortlinks.md) for the full shortlink pipeline and opt-out behavior.

### Download policy setting

| Key | Default | Description |
|---|---|---|
| `force_download_unless_inline_safe` | `False` | When `True`, every upload whose type is not inline-safe is stored with `Content-Disposition: attachment; filename=...`, so it downloads from every link instead of rendering. Inherited from the top parent manager like other settings. |

Inline-safe types (`mojo.apps.fileman.utils.disposition.INLINE_SAFE_TYPES`) are
raster images (not SVG), common audio and video, `application/pdf` and
`text/plain`. Anything else — including an empty or unknown type — gets the
attachment header. An explicit `content_disposition` passed to
`File.request_upload_target()` always wins.

The header is signed into presigned uploads, so the client must send it as
returned in the upload target. A custom storage backend must accept the
`content_disposition=` keyword on `generate_upload_url()` and `save()` before
this setting is turned on; nothing is passed to a backend when the value is
unset, so existing backends are unaffected otherwise.

```python
fm.set_setting("force_download_unless_inline_safe", True)
fm.save()
```

Limits of the setting:

- **S3 only.** The local filesystem backend accepts the value and discards it;
  whatever serves its files picks the headers. Do not rely on this setting for
  a filesystem manager.
- **SigV4 only.** A presigned PUT pins the header only under the default
  `signature_version: "s3v4"`. SigV2 (`"s3"`) does not sign
  `Content-Disposition`, so a client could upload without it. The POST policy
  pins it either way. Completion does not re-check the stored header.
- **Files stored before the setting is turned on** keep whatever headers they
  were stored with.

## Storage Backends

### Local Backend

Files stored on local filesystem. No presigned URLs — uses the framework's upload endpoint.

### S3 Backend

Files stored in AWS S3. Supports:
- Presigned upload URLs (direct browser-to-S3 uploads)
- Presigned download URLs with configurable TTL
- Public bucket support

The manager's `supports_direct_upload` field does not govern S3: the S3
backend always reports direct upload as supported. With no server-side
encryption, the upload target is a presigned `PUT` URL. With server-side
encryption, it is a presigned `POST` form (`upload_url`, `fields`), and only
that form carries the content-type, size and encryption conditions.

`python manage.py aws-check --section s3 --check` audits the system-default S3
manager, bucket access/region, Public Access Block and CORS without persisting
audit state. `--apply --bucket-name <name>` can create a missing private bucket
and system manager. `--apply --section s3` also repairs missing direct-upload
CORS. The default is `AllowedOrigins: ["*"]`, matching legacy django-mojo: CORS
permits a browser origin to use a presigned URL but does not authorize uploads
or make the private bucket public. Set `allowed_origins` on the FileManager when
a deployment deliberately wants a narrower list. `--probe-s3` is separately
confirmed and uses only a unique sentinel key that is deleted in `finally`; it
never lists or deletes user objects. Existing policies and unrelated CORS rules
are preserved.

Bucket and prefix come from `backend_url` (`s3://my-bucket/some/prefix`).
Credentials come from the manager's own settings, falling back to these
`settings.py` keys when a manager is created through REST:

```python
AWS_KEY = "..."       # optional — leave unset to use the instance profile
AWS_SECRET = "..."
AWS_REGION = "us-east-1"
```

#### Bucket policy on a REST save

A REST create of an S3 manager with no CDN in front, or a REST update that
changes `is_public`, writes the bucket policy for the manager's prefix
(`make_path_public()` / `make_path_private()`) as the **last step of
`on_rest_pre_save`**, after every permission and storage check and before the
row is written. The order is: checks, bucket policy, row (with the
`is_default` switch), then the public-access audit in `on_rest_saved`. This
mirrors the CDN tighten below. If the provider fails, the save is refused and
nothing is stored (maestro #8460).

The bucket's current policy is read first. Only S3's `NoSuchBucketPolicy`
means the bucket has none. After any other failed read nothing is written to
the bucket and nothing is saved, for a private manager too: without the read
nobody can tell whether the folder is already public (maestro #15726). The
manager's credentials need these permissions on the bucket:

- `s3:GetBucketPolicy`: always, to create a manager or change `is_public`;
- `s3:PutBucketPolicy`: only when the public rule has to be added or removed.

A storage service with no bucket policies must answer `NoSuchBucketPolicy`,
or its managers can't be created over REST.

How a refusal is answered:

- unreachable, timed out or throttled (a retryable provider error) →
  `RestErrorException`, HTTP **502**;
- any other refusal (access denied, Block Public Access, missing bucket,
  credentials) → `ValueException`, HTTP **400**. When the policy read itself
  is refused with `AccessDenied`, the message also names `s3:GetBucketPolicy`;
- a policy the switch would damage by writing it back → `ValueException`, HTTP
  **400**, and the bucket is not touched. This is a policy that repeats a
  member or is not valid JSON, or one that has to be rewritten and holds a
  number Python cannot keep exactly, such as `1e400`, `9007199254740993.0`
  or an integer longer than Python's limit, 4,300 digits by default
  (maestro #7008). The message says to edit the policy text and retry.

For a provider error the message names only the bounded provider code, for example
`network_unavailable`; never the endpoint, the key or the raw AWS text. The
caller can retry the same request. Policy applied but the row then refused is
the one gap: a database error, or a concurrent save of another manager with
the same purpose that wins the locked check in `atomic_save` (the pre-save
purpose check is advisory). Only a REST save that already passed every
permission and storage check can reach it. A timeout after the policy write
was sent answers 502 though the write may have landed; retrying converges. Updates that leave `is_public` alone, CDN managers and
direct ORM use (`get_for_*`, clone, `save()`) write no bucket policy here.

#### Credential resolution

All S3 calls a manager makes — uploads, downloads, CORS, the public-access
audit — use the same credential session. S3 backends reuse up to 128
session/client pairs per worker, including across separately loaded ORM instances
of a manager. The cache distinguishes manager/database, bucket, credentials,
endpoint, region, signing/addressing options and AssumeRole settings. A newly
loaded manager with changed credentials gets a new entry; existing backend
instances retain their configuration snapshot.

Client construction is serialized across threads; requests use the shared client.
Resources remain local to each backend. Forked workers discard inherited clients,
and eviction does not close clients still used by live backends. Applications
must not close cached clients or mutate their event handlers/configuration.

IAM/STS refreshable credentials continue refreshing through botocore. Changes to
ambient environment variables or AWS profile files require a worker restart;
they are not manager-setting changes. See
[../aws/credentials.md](../aws/credentials.md) for the underlying factories.

| Setting | Meaning |
|---|---|
| `aws_key` | Static access key id. Optional. |
| `aws_secret` | Static secret. Required if `aws_key` is set, and vice versa. |
| `aws_region` | Region. Defaults to `us-east-1`. |
| `assume_role_arn` | Cross-account role to assume. When set, the settings above become only the *source* identity used to call `sts:AssumeRole`. See the role rule below. |
| `external_id` | `sts:ExternalId` for the trust policy. Omitted from the STS call when unset. Write-only — reads back as `has_external_id`. |
| `role_session_name` | STS session name. Defaults to `django-mojo-fileman-<manager pk>`. |
| `assume_role_duration` | Role session seconds. Defaults to 43200 (12 hours). |

**Leaving `aws_key`/`aws_secret` unset is a supported configuration**, not a
misconfiguration: the session falls through to botocore's default chain, which
ends at the EC2 instance profile or ECS task role. Setting exactly one of the
pair is an error and fails fast with a readable message rather than silently
acting as a different identity.

**Credential settings are read from the primary parent manager.** The backend
resolves them through `file_manager.primary_settings`, which walks up the
`parent` chain to the root. Setting `aws_key` or `assume_role_arn` on a child
manager has no effect on that child's storage calls — configure the root.

**Presigned URL lifetimes are clamped under an assumed role.** A URL signed with
STS temporary credentials stops working the moment those credentials expire,
regardless of its own `ExpiresIn`. botocore refreshes the role 10–15 minutes
ahead of expiry, so the backend caps `ExpiresIn` at whatever the live credential
has left. With the default 12-hour role duration this is never the binding
constraint for a 1-hour URL; with a short `assume_role_duration` it will be, and
the returned URL simply expires sooner than requested. The lifetime actually
requested for downloads is `urls_expire_in` (default 3600).

**Who may set a role over REST.** REST save dispatches a `set_<key>` method for
any key in the payload — the flat fields, `secrets` and `settings` all write the
same store — and `SAVE_PERMS` for FileManager is the group-level
`files`/`manage_files` permission. Without a check, anyone who can administer
files could point the platform's own credentials at a role they control — a
confused deputy. So `on_rest_pre_save` applies one rule to the store as the
request leaves it: a non-superuser may not leave `assume_role_arn` set on a
store for which `uses_platform_credentials()` is true, if the request changed
any of `FileManager.ROLE_SETTING_KEYS`, `aws_key` or `aws_secret` (on create,
every value counts as changed). It raises `PermissionDeniedException` (HTTP
403) before the `is_default` reshuffle or the save, so nothing from the object
that carries the refused change is stored, and the refused role value is stored
on no manager. The check does not make the request all-or-nothing: REST save
writes each object of a request separately (the addressed record's own fields,
then each nested object such as `parent: {...}`), so a change carried by a
different object may be kept when another object of the same request refuses,
on a different record or on the same one.

`uses_platform_credentials()` is true when the manager is system-scoped, when
its own secrets hold no `aws_key` or no `aws_secret` (a parent's key does not
count), or when its `aws_key` equals `settings.AWS_KEY` or the `aws_key` of any
system-scoped manager. Stores created over REST without a key, and the stores
`get_for_user` / `get_for_group` derive, are seeded with the platform's key, so
they stay in this group until given their own. On a store with its own key the
role is assumed with that key and reaches only what the key already reaches, so
the file permission is enough.

The rule reads each manager's own secrets. A child manager's own key and role
are stored but not used for storage calls (see above), and are judged the same
way.

Limits: the rule lives in the REST save hook only — direct ORM use (bootstrap,
`on_action_clone`, `get_for_*`) is not checked, and a role already stored is not
undone. A platform key that is in neither `settings.AWS_KEY` nor a system-scoped
manager cannot be recognised. `RestMeta.NO_SAVE_FIELDS` keeps `mojo_secrets`,
`secret` and `setting` out of a request body.

Changing `assume_role_arn` or `external_id` also changes the manager's
public-access config fingerprint, so cached audit evidence collected under the
old identity is invalidated.

#### S3 credential boundary

FileManager credentials are written with `set_aws_key()` and
`set_aws_secret()` and read by trusted backend code through the raw `aws_key`
and `aws_secret` properties. Those raw properties are internal-only and must
never be added to a REST graph.

The `default`, `list`, and `basic` REST graphs expose only
`aws_key_masked` and `aws_secret_masked`. A configured value longer than four
characters keeps only its last four characters visible; a non-empty value of
four characters or fewer is fully masked. An absent value is returned as an
empty string. File responses that nest a manager use the same safe `basic`
graph. An unmapped *common* graph name (e.g. `full`) falls back to the safe
`default` graph; an unmapped *special* name is refused with `400` rather than
served — see [Core → Graphs](../core/graphs.md#graph-resolution-fallback-refusal-and-the-whole-model-guard).

REST create and update requests still accept `aws_key` and `aws_secret` as
write-only inputs through the model's custom setters. The masked properties are
response-only: generic REST save ignores them. Clients should omit unchanged
credentials and must never echo a displayed mask as a replacement value.

This response-contract change does not rotate, rewrite, or migrate stored
credentials and does not change backend authentication. No data migration is
required.

#### CDN delivery (CloudFront)

An S3 file manager can deliver its files through CloudFront instead of S3
links (maestro #8250). This is what lets a long-running client (a kiosk, a
signage player) hold a link to a private, SSE-KMS bucket: a public manager
gets **unsigned CDN URLs that never expire**, a private manager gets
**CloudFront signed URLs** whose lifetime can exceed S3's 7-day presign cap.
The bucket stays private: CloudFront reads it through an Origin Access
Control, and an anonymous raw-S3 request still gets 403.

**Enable it:**

```bash
manage.py fileman_cdn --manager <id> enable            # provisions everything
manage.py fileman_cdn --manager <id> check             # read-only, prints exact fixes
manage.py fileman_cdn --manager <id> disable [--retire]
manage.py fileman_cdn rotate-key   /   revoke-key --key-id <K...>
```

or the FileManager actions `enable_cdn`, `check_cdn`, `disable_cdn`
(`POST /api/fileman/manager/<id>` with `{"action": "enable_cdn"}`); all three
need the **global** `manage_files` (or `files`) permission, which a superuser
implies: they read or change the account under the deployment identity and
report ARNs and policy documents, so the group-level grant that satisfies the
manager's `SAVE_PERMS` is not enough. `enable` runs under the deployment's AWS
identity (`AWS_KEY`/`AWS_SECRET` or the instance role), never a manager's
upload credentials; `--profile` runs under an operator's boto3 profile.

**What `enable` creates, and how it finds it again.** It converges
additively, like `mojo/deploy/provision`: create what is missing, never
delete, no waiters, no state file. A second run creates nothing; a run
interrupted anywhere is finished by the next one.
On an existing distribution, `enable` and the visibility sync keep the
distribution's own origin and behavior settings (custom headers, timeouts,
Origin Shield, other origins, functions, origin request policy, a BYO cache
policy and origin Id) and change only the keys fileman owns.
A behavior fileman adds where none is live (a new prefix, or a new distribution)
is sent with CloudFront's neutral values (`SmoothStreaming` false, no field-level
encryption, no Lambda@Edge or CloudFront functions); a live behavior keeps its own.

| Resource | Identity | Notes |
|---|---|---|
| Signing key (`CdnSigningKey`) | row saved first; CloudFront name `mojo-fm-key-<pk>` is the CallerReference | RSA-2048, private half in the KMS envelope (`KMS_KEY_ID` required) |
| Key group | one per deployment, `mojo-fm-<hash>` | CloudFront allows 10 per account, 5 keys each |
| Origin Access Control | `mojo-fm-oac-<hash of bucket>` | s3, sigv4, always |
| Distribution | tag `mojo:fileman-bucket=<bucket>` | signed default behavior; one behavior per manager prefix (public unsigned, private signed), longest prefix first; GET/HEAD; HTTPS; CachingOptimized; response headers policy `FILEMAN_CDN_RESPONSE_HEADERS_POLICY` (SimpleCORS by default, see **CORS**) on every behavior |
| Bucket policy | Sid `AllowCloudFrontServicePrincipalReadOnly_<id>` | merged with a SourceArn condition; a `Principal "*"` statement is reported, never removed |
| KMS key policy | Sid `AllowCloudFrontDecrypt_<id>` | `kms:Decrypt` only; read-merge-write |

**State is per bucket.** `CdnDistribution` is one row per bucket; every S3
manager on that bucket delivers through it, including the per-user and
per-group managers `get_for_user`/`get_for_group` create (they copy the
system manager's secrets, which is why CDN state is not a manager setting).
Disable, rotate and revoke are therefore one row and every manager follows.
A manager opts out with its own or top-parent setting `cdn = "off"`.

**Public means deliverable through the CDN.** In CDN mode `is_public` no
longer writes a bucket policy or runs the S3 audit (which would read the
private bucket and rewrite `is_public`). Any change that must protect a
prefix — a new private manager, a public→private flip, a moved
`backend_url` — converges the cache behaviors in `on_rest_pre_save`, under a
lock on the bucket's `CdnDistribution` row, and refuses the save if
CloudFront refuses, so the edge never serves a prefix unsigned while the row
says private. That holds even when the CDN row is disabled or the manager is
opted out, because the distribution still serves the bucket. Private→public
converges after the write. The sync rewrites cache behaviors only — never
`Enabled`, the origin or a BYO distribution's own settings.

Before it sends the update, the sync checks what CloudFront would otherwise
reject with a bare `InvalidArgument`: two behaviors with one path pattern, a
signed behavior that trusts no key group, or a recorded key group
(`CdnDistribution.key_group_id`, which the sync prefers over the live
default's) that is neither the default behavior's key group nor one
`ListKeyGroups` returns. Each is a MANUAL finding (`behaviors.invalid`,
`key_group.mismatch`) that refuses a tightening save like any CloudFront
refusal; run `enable` to converge the key group. Only a `ListKeyGroups`
listing read to its end proves a key group absent: one cut short (100 pages,
or a repeated marker) reports nothing, and the sync sends the update and lets
CloudFront judge. If CloudFront refuses anyway,
`fileman.log` carries AWS's scrubbed message and request id (see
[AWS provider calls](../aws/aws_check.md)).

**Behaviors are planned fail-closed.** Every S3 manager on the bucket counts
(active or not, opted out or not); where two share a prefix, signed wins;
a prefix containing `*`, `?` or any character CloudFront could not match
literally gets no behavior (it falls under the signed default) and such a
path is refused on save; a child with the same visibility as its nearest
ancestor is covered by the ancestor (which keeps the count under
CloudFront's 25-behavior quota); a **private manager under a public
manager's prefix is refused** — whether CloudFront matches the encoded or
the decoded path decides if the longer signed pattern could be sidestepped,
and until a live probe settles that the layout is not allowed. A clone keeps
its original's visibility. A manager at the **top of the bucket** (no path of
its own) gets no behavior either: a private one falls under the signed
default; a public one would get unsigned links the signed default refuses, so
it keeps its S3 links instead (`uses_cdn` is false). `check` and `enable`
name each active, not opted-out one as an advisory `DRIFT`
`prefix.root_public` that does not stop enablement; give it a path of its own
(`s3://<bucket>/<prefix>`) to deliver it through the CDN. Because it no
longer counts as CDN-delivered, the S3 public-access audit applies to it as
it does to an opted-out manager: a personal or group manager at the root that
`reconcile_fileman_public_access` (or the lazy personal-manager audit) finds
private behind Block Public Access is recorded `is_public = False`. It is
then a private manager at the root, so it falls under the signed default:
once reloaded it delivers through the CDN with signed links. The instance
that ran the audit keeps its cached S3 resolution until it is reloaded. The
system manager is never reconciled.

**Links.** `S3StorageBackend.get_url` is the one seam: `expires_in=None`
is unsigned, otherwise a canned-policy signed URL for
`min(expires_in, FILEMAN_CDN_MAX_EXPIRES_IN)` seconds (cap default 90 days,
a validator-registered Setting). The signed expiry is never later than
now + that lifetime: it is floored to a step of about a tenth of the lifetime
(60 s to an hour) so links are stable inside a step, and never earlier than
now + half the lifetime. `File`/`FileRendition` pass `cdn.link_lifetime(manager)`
for a private manager: `cdn_url_expires_in` (or 7 days when unset) is the
ceiling, and `urls_expire_in`, when set on the manager or its top parent, can
only shorten it. A manager that set neither keeps 7 days, a manager with
`urls_expire_in = 300` gets 5-minute CDN links, and `urls_expire_in = 30 days`
still gets 7. A fractional value is floored; zero, a negative or a
non-numeric value counts as unset. The token download route keeps its 3600 s; the
`download_url` cache is never used in CDN mode. For short-lived delivery a
manager sets `urls_expire_in` (or a global file admin sets a short
`cdn_url_expires_in`), or a global file admin sets `cdn = "off"` so every
generic path presigns S3 for `urls_expire_in`. Signing is local — the signer for a key is cached per process, so
a link costs one RSA signature, not a KMS decrypt. The `cdn` and
`cdn_url_expires_in` settings are writable by global file admins
(`manage_files` / `files`, or a superuser); anyone else sending them gets 403.

**CORS.** Every behavior of a distribution `enable` provisions carries the
response headers policy named by the global setting
`FILEMAN_CDN_RESPONSE_HEADERS_POLICY`: AWS's managed SimpleCORS
(`60669652-455b-4ae9-85a4-c4c02393f86c`) by default, another policy id, or
`"none"` for no policy (a validator-registered Setting; anything else is a
400). SimpleCORS answers a request that carries `Origin` with
`Access-Control-Allow-Origin: *`, so a page on another site (a kiosk) can
read CDN files with `fetch()`. On a provisioned distribution `check` reports
a different policy on the default behavior as `DRIFT`
`distribution.default_behavior.response_headers` and `enable` converges every
behavior; links keep working meanwhile. **After upgrading, re-run `enable`
once per bucket**: until then the policy is missing and that drift is
reported. A BYO distribution keeps whatever policy its own default behavior
has (no drift is reported for it), and its per-prefix behaviors copy it.
The visibility sync never reads the setting: it copies the live default
behavior's policy, so a bad setting can never refuse a manager save. Two
limits: SimpleCORS adds the header only when the request sends `Origin`, so
a browser that cached a copy loaded without it (a plain `<img>`) can reuse
that copy for a later `fetch()` and refuse it — pages that read files
cross-site must request every load with CORS (`crossorigin="anonymous"`), or
the deployment attaches its own policy that always sends the header.
Preflighted and credentialed requests are not covered: `OPTIONS` is not an
allowed method.

**Bring your own distribution.** `fileman_cdn --manager <id> byo
--distribution <id> --alias https://media.example.com` registers one you
created; `check` then validates origin, OAC, signed default, behaviors,
bucket policy, Block Public Access, Object Ownership and the KMS policy, and
prints each missing statement as the exact merged JSON. django-mojo never
adopts an untagged distribution on a bucket: that is a `MANUAL` finding.

**Limits worth knowing.**
- Objects under the AWS-managed `aws/s3` key cannot be served: its policy
  cannot be changed. `enable` reports `MANUAL` with the remedy — a
  dedicated media CMK (not `KMS_KEY_ID`, which wraps every secret the
  deployment holds) as the manager's `kms_key_id`, and re-encryption of
  existing objects.
- Block Public Access and Object Ownership are checked, not changed: turning
  them on bucket-wide breaks the raw-S3 public links of every manager opted
  out of the CDN, and of every public manager at the top of the bucket.
  `enable --harden` applies them after naming those managers.
- A signed link cannot be revoked before it expires except by revoking the
  key (`revoke-key`), which takes minutes to reach the edge and kills every
  link that key signed. Rotation (`rotate-key`) adds a key, switches signing
  to it and retires the old one once its last link has expired (the daily
  `retire_cdn_signing_keys` cron). Rotation refuses when the group already
  holds four keys.
- A CDN copy outlives a delete or a regenerated rendition until its TTL
  (24 h default); both call `backend.invalidate()` which queues a
  CloudFront invalidation (1,000 paths a month are free). Originals never
  change in place.
- `disable` reverts links immediately and leaves AWS as is; `--retire` sets
  the distribution disabled. Deleting it is a human step.
- `revoke-key` marks a key inactive only once CloudFront has confirmed the
  key group no longer trusts it; a refused update returns `status: false`.
- CloudFront public key names include the deployment slug; a name that
  already exists with a different public key is reported, never adopted.
- CloudFront is never granted the deployment's `KMS_KEY_ID`; a manager whose
  `kms_key_id` resolves to it is reported MANUAL.

**IAM, by mode** (exact action names; a denial reports the one to grant):
- links: `kms:Decrypt` on `KMS_KEY_ID`.
- `check`: `cloudfront:ListDistributions, GetDistribution, GetDistributionConfig, GetOriginAccessControl, ListOriginAccessControls, GetKeyGroup, ListKeyGroups, ListPublicKeys, ListTagsForResource`; `s3:GetBucketLocation, GetBucketPolicy, GetBucketPublicAccessBlock, GetEncryptionConfiguration, GetBucketOwnershipControls`; `kms:DescribeKey, GetKeyPolicy`; `sts:GetCallerIdentity`.
- `enable`: check + `cloudfront:CreateOriginAccessControl, CreatePublicKey, CreateKeyGroup, UpdateKeyGroup, CreateDistribution, TagResource, UpdateDistribution`; `s3:PutBucketPolicy`; `kms:PutKeyPolicy`; with `--harden` also `s3:PutBucketPublicAccessBlock, PutBucketOwnershipControls`. Attaching the response headers policy needs no further action: it is part of `CreateDistribution` / `UpdateDistribution`.
- cron and revoke: `cloudfront:GetKeyGroup, UpdateKeyGroup`; invalidation: `cloudfront:CreateInvalidation`; `--retire`: `cloudfront:GetDistributionConfig, UpdateDistribution`.

A fleet provisioned by `mojo.deploy.provision` carries all of this on its node
role: the `DjangoMojoFilemanCdn` statement grants the CloudFront actions, and
the setup statement's `s3:*` / `kms:*` cover the bucket and key policies. A
fleet whose node role was built elsewhere (OpenTofu, by hand) and then
narrowed needs the CloudFront actions added, plus `kms:GetKeyPolicy` and
`kms:PutKeyPolicy` on the media bucket's key; `check_cdn` names each missing
one as a denied IAM action.

Tests: `tests/test_fileman_cdn/26_test_cdn_links.py` and
`27_test_cdn_provision.py` (no AWS); the opt-in
`tests/test_fileman_cdn_live_slow_serial/` proves it on a real SSE-KMS bucket.

#### Public-access reconciliation

For a user-scoped S3 manager, `is_public` is a stored classification that must
agree with the storage service. FileManager performs a policy-level check when
`get_for_user()` provisions or retrieves a personal manager. The first real
file or rendition URL then supersedes policy-only evidence once with a stronger
object-level check. An existing manager can also enter directly through that
object-level path when one of its files is resolved after upgrade.

The internal `public_access_audit` field stores versioned evidence with one of
three statuses:

- `public` — anonymous access was conclusively established; `is_public` is repaired to `True` and unsigned URLs are allowed.
- `private` — anonymous access was conclusively denied; `is_public` is repaired to `False`.
- `unknown` — AWS could not establish either result. The stored `is_public` value is preserved. For a personal (user-scoped) manager, download behavior fails closed to a presigned URL. For a group or system manager, the stored `is_public` value alone decides whether links are signed.

The audit uses an anonymous HEAD probe after authenticated S3 access confirms a
real object exists. An anonymous 403 is enough to disprove manager-wide public
access. A successful probe proves only that one object is readable, so the
manager is classified public only when policy evidence also shows an
unconditional anonymous `s3:GetObject` allow covering the entire prefix, no
matching deny can override it, and effective bucket/account Public Access Block
settings do not restrict the existing policy. Before any object exists, that
same conservative policy evidence is used by itself. The audit never adds or
broadens bucket policy statements.

The evidence keeps the bucket policy as the exact text read from S3
(`details["policy"]`, a string), so a number in it is never changed. Evidence
saved before maestro #7008 holds the decoded object instead.

The policy evidence reads the bucket policy and the bucket and account Public
Access Block settings. It does not read object or bucket ACLs. These are the
policy shapes it classifies; anything not listed answers `unknown`:

| Bucket policy | Result |
|---|---|
| No policy | `private` |
| Transport-only Deny, no public Allow, HTTPS endpoint | `private` |
| Any other Deny that overlaps the prefix, with or without a public Allow | `unknown` |
| Public Allow covering the whole prefix | `public` |
| Whole-prefix public Allow and a transport-only Deny, HTTPS endpoint | `public` |
| Either of the two rows above with `RestrictPublicBuckets` on, bucket or account | `private` |
| Whole-prefix public Allow and a transport-only Deny, endpoint that is not HTTPS | `unknown` |
| Public Allow that is conditional or covers only part of the prefix | `unknown` |
| Allow written with `NotPrincipal`, `NotAction` or `NotResource` that may reach anonymous `s3:GetObject` on the prefix | `unknown` |
| Unreadable policy, a policy that is not valid JSON, a policy document or statement not in the standard form (see below) | `unknown` |
| Unreadable Public Access Block | `unknown` |

Valid JSON is not enough. The policy text is read strictly: a member written
twice in the same object, at any depth, answers `unknown`, because a JSON
reader keeps only the last one and the audit would then judge a different
document from the one stored. So does a number written as `NaN` or `Infinity`.
The document may hold only `Version`, `Id` and `Statement`, and `Statement`
must be there and not be an empty list.

Every statement must be an object in the standard policy form, and one
statement outside it makes the whole result `unknown`, whatever the other
statements say:

- only the elements `Sid`, `Effect`, `Principal`/`NotPrincipal`,
  `Action`/`NotAction`, `Resource`/`NotResource` and `Condition`;
- `Effect` exactly `Allow` or `Deny`;
- exactly one of each pair, where an action or resource is a string or a
  non-empty list of strings, and a principal is the string `*` or an object
  keyed by `AWS`, `Service`, `Federated` or `CanonicalUser` with a string or a
  non-empty list of strings;
- a `Condition`, when present, that is a non-empty object of operators, each a
  non-empty object of keys, each with a string, number or boolean or a
  non-empty list of them. An empty `Condition` object answers `unknown`.

A public Allow is `Principal` `*` (or `{"AWS": "*"}`) with an `Action` matching
`s3:GetObject`, no `Condition`, and a `Resource` ending in `*` whose literal
part is a prefix of the manager's own prefix.

The **transport-only Deny** is the one Deny that does not block a `public`
answer. It is a Deny whose `Condition` is exactly
`{"Bool": {"aws:SecureTransport": "false"}}`: one operator, named exactly
`Bool`, with that one key (its name compared without case) and the value
`false` as a string in any case, as the boolean `false`, or as a one-element
list of either. This is the statement storage provisioning
(`mojo/deploy/provision/storage.py`, `secure_transport_policy`) writes on every
bucket. It can refuse plain-HTTP requests only, so it cannot override anonymous
reads over HTTPS. The audit sets it aside only when the backend's own endpoint
is HTTPS, and records `transport_only_deny: true` in the stored evidence when
it does. `BoolIfExists`, a second key or operator, the value `true`, a minimum
TLS version rule, a source address rule and an unconditional Deny are all still
treated as able to override, and keep the result `unknown`.

Provisioning has its own looser matcher, `_has_secure_transport_deny`, which
only asks whether plain HTTP is denied at all. The audit does not use it: a
loose match is safe for that question and unsafe for this one, so the two are
kept separate on purpose.

Audit metadata carries a one-way fingerprint of the backend URL/type and
effective connection settings. Changing those FileManager inputs invalidates
the evidence. Normal reads do not use an hourly TTL and do not poll AWS after
the current evidence is established.

Bucket/account policy or Public Access Block changes made through AWS Console,
Terraform, or another path outside FileManager are not observable from the
model. Force a bulk policy refresh after such a change:

```bash
python manage.py reconcile_fileman_public_access
python manage.py reconcile_fileman_public_access --dry-run
python manage.py reconcile_fileman_public_access --groups
python manage.py reconcile_fileman_public_access --manager 12 --manager 40
```

The command audits each selected manager independently, reports
`public`/`private`/`unknown` totals, and continues if one manager fails. Dry-run
performs the read-only AWS inspection without changing `is_public` or audit
metadata. Which managers are selected depends on the arguments:

- No argument — active user-scoped S3 managers only. If active group-scoped S3
  managers exist, one line reports how many were not checked.
- `--groups` — also every active S3 manager that has a group, whether or not
  it also has a user.
- `--manager <pk>` (repeatable) — only the named managers, user-scoped or
  group-scoped. It overrides `--groups`.

Inactive managers and system managers (no user and no group) are never
checked. One named with `--manager` is reported as skipped with the reason, as
is a manager that is not S3 or does not exist. A reactivated group manager is
not re-checked on its own; run the command for it.

A user-scoped manager is corrected in both directions. A group-scoped manager
is only ever corrected from public to private. The command never turns a group
manager public, because a group manager's policy answer is never confirmed
against a real object, and a store kept private on purpose (a FileVault store,
or one under a world-readable prefix) would have its expiring signed links
replaced by permanent unsigned ones. Two notes mark the group managers the
command left for an operator:

- `(policy is public, is_public False kept)` — the policy allows anonymous
  reads but the manager is flagged private. Its links stay signed and keep
  working. Set `is_public` on the manager if it should be public.
- `(is_public True kept, not verified)` — the manager is flagged public and
  the check answered `unknown`. Its links stay unsigned and may be refused by
  the bucket. These are counted as `unverified_public` in the summary.

The summary line also reports `changed` (`would_change` in a dry run) and
`skipped`. On a bucket whose only Deny statement is the TLS-only one, the check
is conclusive only from the release that carries the TLS-only Deny fix; before
it, such group managers report `unknown`.

### Backend interface — `download(file_path, local_path)`

All backends used by the renderer pipeline (image, vector, video, audio, document) must implement:

```python
def download(self, file_path: str, local_path: str) -> None:
    """Copy the stored file at file_path to a local filesystem path."""
```

The renderers download the original file to a temp path before processing. The local backend (`FileSystemStorageBackend`) and the S3 backend both implement this. If you write a custom backend, implement `download()` or rendition generation will fail for that backend's files.

See `mojo/apps/fileman/backends/` — each backend inherits `BaseStorageBackend`.

## Initiated Upload Flow

With `source_url`, the endpoint requires private storage and queues an
[HTTPS import](file.md#import-from-https). The worker handles completion.
The following steps apply when the client supplies the bytes.

```python
# The REST endpoint resolves and authorizes the manager, validates policy,
# creates the File, and returns a normalized upload target.
POST /api/fileman/upload/initiate

# The client transfers to the returned target, then confirms exactly once
# (retries are safe):
POST /api/fileman/file/<id>  {"action": "mark_as_completed"}
```

Local and cloud transfers share this lifecycle. A successful transfer leaves
the `File` in `uploading`; only `mark_as_completed` validates the stored object,
sets `completed`, revokes the local upload token, and publishes rendition work.
Completion is lock-protected and side-effect-idempotent.

Initiation validates a normalized basename, a nonnegative integer size,
extension policy, and exact/top-level-wildcard MIME policy. Local uploads are
also bounded while streaming and checked against their actual byte count and
detected content type. Validation failure removes any partial storage object
and moves the row to `failed`.

An optional idempotency key may contain 1–128 ASCII letters, digits, `.`, `_`,
`:`, or `-`. The raw key is never stored: an internal `UploadInitiation` stores
only a digest, fingerprint, actor, and `File`. Same actor/key/fingerprint
replays the same file. For imports the fingerprint includes a digest of the
full source URL, including its query string. Only client uploads in
`uploading` receive a refreshed target. Omitting the key always creates a
distinct file.

## Multiple FileManagers per Group

A group can have multiple named FileManagers (e.g., `"avatars"`, `"documents"`). Specify by name:

```python
fm = FileManager.get_for_user_group(user, group, use="avatars")
```

REST clients pass `?use=avatars` to select a specific manager. The name must
match the purpose pattern above. An active member may create a new purpose
for their own group; non-members cannot.

**One active manager per purpose.** Saving an active manager for a group (or
user) and purpose that already has one is refused with `DuplicateUseError`
(400, "An active file manager already exists for this purpose"). Only a move
into a taken purpose is refused: a create, switching a manager on, or changing
its `use`, group or user. Editing, renaming or deactivating a manager that is
already a duplicate keeps working. The check locks the owning Group (or User)
row, so two concurrent saves cannot both pass. Purpose-less managers (`use=""`)
are not limited: a group may hold several, and only one is its default.

**Selection order.** When more than one manager matches, every lookup
(`get_for_group`, `get_for_user`, `get_from_request` and the auto-create race
fallback) picks the purpose's default first, then the oldest id
(`SELECTION_ORDER`). `is_default` is per purpose: making an `invoices` manager
the default does not demote the group's purpose-less default.

**Duplicates from before this rule** are left alone. List them, with the id
each scope now selects, with the read-only command:

```bash
python manage.py fileman_duplicate_uses          # text
python manage.py fileman_duplicate_uses --json   # one row per scope
```

After an upgrade, a scope with duplicates may get a different, now stable,
manager than before; no files move. Deactivate the extra rows once you have
decided which one to keep.

## Auto-Provisioning

If no `FileManager` exists for a group or user, the system-wide default is used
automatically. When another manager already holds the purpose (a concurrent
save, or one saved under another name), auto-create returns that manager
instead of raising, so an upload never fails on the one-per-purpose rule. Set `is_default=True` on one FileManager to designate it. A new
user manager inherits the system manager's public/private value and reconciles
its derived S3 prefix before it is returned.

A new group manager created by `get_for_group()` follows the same contract: it
inherits the system manager's public/private value and its S3 prefix is checked
once, at creation. A conclusive check repairs `is_public` in either direction.
An `unknown` check keeps the inherited value. An existing group manager is
returned as stored and is not re-checked on read. From a request, only a
member of the group or a global files holder can cause this creation (see
`get_from_request` above); members may upload to the group's storage, public
storage included. Deployments that do not want member content on public
storage should give members a private manager.

The inherited value is the operator's setting on the system default manager.
That setting is not itself checked automatically.
`reconcile_fileman_public_access` checks user-scoped managers by default and
group-scoped managers when run with `--groups` or `--manager <pk>`. It never
checks system managers.
