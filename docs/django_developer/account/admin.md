# Packaged Portal and legacy Admin

The default configured Admin route (normally `/admin/`) remains legacy Admin.
Its **Open Portal** sidebar destination opens `/admin/v2/` in the same tab.
Superusers also have a **Fleet Configuration** link directly to the packaged
page at `/admin/v2/#/fleet-configuration`.
With `MOJO_ADMIN_PATH = "operations"`, these become `/operations/` and
`/operations/v2/`. The backend validates this configuration as one
letter/digit/underscore/hyphen segment. No credentials are included in the link.

Portal's UI source and build belong to **portal-mojo**. Django vendors the
complete canonical `dist/admin` artifact, not the ordinary Portal build.
The installed Python package requires no Node, npm or frontend build.
Compiled assets use a relative base; Portal API requests always use same-origin
`/api/...`, independent of the Admin mount and legacy bootstrap.

## Pinned identity and offline replacement

The current artifact is portal-mojo **0.2.35**, source revision
`7845589d3ce082f611fb028e7e48f2069c148a80` (tag `v0.2.35`),
built clean with Node **24.21.0** / npm **11.19.0** and lockfile SHA-256
`59af1740740fdf467a4e71063d8873d014d3ee7be511d7baf3ca65751a9f1c86`.
Its 168-file inventory includes the Vite manifest and lazy chunks.
The identity is the SHA-256 of the exact `admin-artifact.json` bytes:

`5e604513ed55b70439f2cd489600fb65092b8f28ada6d89475196c3f5cf62d7a`

This is the canonical `npm run build:admin -- --canonical` output of tag
`v0.2.35`, built locally on macOS arm64. The vendor tool checked the copy
against that digest. The runtime pin is
`services/admin_artifact.PINNED_MANIFEST_SHA256`.
portal-mojo promises identical bytes on one platform only, so another platform's
build of the same revision may carry a different hash.
The complete artifact includes hidden `.vite` content; verify the manifest
digest before vendoring it.

Stop processes serving/importing the checkout before replacing the artifact:

```bash
uv run python scripts/vendor_admin_portal.py \
  --source /absolute/path/to/verified/dist/admin \
  --expected-manifest-sha256 5e604513ed55b70439f2cd489600fb65092b8f28ada6d89475196c3f5cf62d7a
uv run python scripts/vendor_admin_portal.py --check
```

The tool is offline, rejects overlapping paths and symlinked ancestry, takes an
exclusive lock, verifies the source, stages only declared files plus metadata,
reverifies, and replaces only `mojo/apps/account/admin_portal_v2/`.
Identical bytes are a no-op. A failed promotion restores the previous tree.
A crash between the two renames can briefly leave no live tree: this is
recoverable offline replacement, not uninterrupted live deployment.

The deterministic checkout-root `.admin-portal-v2.backup/` is retained if
restoration fails. Re-run the vendor command to recover and install the pinned
source. If both the destination and backup exist but the destination fails
validation, stop and preserve both for diagnosis; restore that exact backup
with processes stopped before retrying. Lock, stage and backup paths are
gitignored and forbidden in archives. Interrupted orphan stages contain no
authoritative copy and may be removed after confirming no vendor process runs.

`services/admin_artifact.py` uses only the Python standard library. Repair
and package commands load it directly, so they work even when an invalid v2
tree prevents Django startup. The runtime loader proves the pinned bytes at
startup and delivers only its validated allowlist. Provenance and
`.vite/manifest.json` ship in the package but return HTTP 404.

## Included Portal behavior

Portal 0.2.29–0.2.35, included in this build:

- add **AWS costs** under Observability, for a global `manage_aws` holder: this
  month, the projection, last month, each service and a printable statement for
  every finished month. It shows what the server saved and stays empty until
  [the daily read](../aws/costs.md) is on;
- show, edit, filter and manage file tags in **Storage**;
- add **Media projects** under Storage;
- read dates and times sent as ISO text or as epoch numbers, and say when one is
  missing.

This build has no billing pages. portal-mojo exports them
(`portal-mojo/admin/billing`, `portal-mojo/billing`) for projects that build
their own portal.

Portal 0.2.28 confirms a sensitive action **in place**. When an endpoint
returns HTTP 440 `reauth_required`, a **Confirm it's you** modal opens over the
current screen and offers only what the account can use: **Passkey**,
**Password**, and **Continue with** a provider (for example **Continue with
Google**) for each active sign-in connection that the deployment also allows.
**Use the sign-in page** is the fallback. Provider and sign-in-page
confirmation run the normal hosted `/auth` page with `force_reauth=1` in a
pop-up. It returns to the same-origin Admin URL with a one-time `mojo_stepup`
marker (for example `/admin/v2/?mojo_stepup=<nonce>`), posts completion to the
opener and closes; tokens never travel by message. The opener accepts it only
for the same account and only with a newer `auth_time`. A blocked pop-up shows
an inline message; a browser that cuts the pop-up's link back or opens it in
the same tab still completes on the same screen. Confirming as the same account keeps the session, so open dialogs
and page state survive, and the pressed action finishes. Assistant setup
actions that carry no key are re-sent once; saves that carry a key ask for the
key again. A Domains purchase continues its identical quote exactly once.
Cancel reads "Not confirmed — nothing was changed." It relies on behavior the
backend already ships: hosted `/auth` honours `force_reauth=1`, a same-origin
`redirect` returns without a handoff code, the me graph carries `has_password`
and `has_passkey`, and `GET /api/account/oauth_connection?user=<id>` and the
public `GET /api/auth/config` list the methods. No backend change or migration
is needed.

Portal 0.2.23–0.2.27, included in this build, also:

- sign out through the hosted `signed_out` landing
  (`/auth?signed_out=1&force_reauth=1`), and let **Sign in** retry after a
  canceled sign-out;
- check an ambiguous session denial before sending the user to sign in;
- open the **Groups** page for the global `manage_groups` permission, matching
  the server;
- list every sign-in callback URL and domain on the **Sign-in** page's provider
  cards, each with its own Copy button;
- keep a table's selected preset filter out of the filter pills, so **Clear
  all** no longer flips the preset;
- show the tools each stored Assistant message called;
- retry the realtime connection after a server authentication timeout.

The earlier canonical build (portal-mojo 0.2.22) simplifies the Admin navigation and Domains flows. **Assistant →
Setup** separates the built-in AI Assistant from **MCP connections**, which do
not require an AI model or provider key. Configuration tasks open focused
dialogs. Conversations distinguish owned chat from read-only history; Skills
show readable steps and activation controls; Memory separates personal, global
and explicitly selected group audiences, with writes gated by their own grants.
The Admin Dashboard is unchanged.

The earlier canonical build (portal-mojo 0.2.21) shows **Microsoft** with its icon
wherever sign-in methods are listed. The **Sign-in** page's provider cards also
show any `notices` the server sends for a provider, for example a warning that
Microsoft's client secret is about to expire (#9104; see
[OAuth](oauth.md#microsoft-settings)). It also adds the operations pages built
for portal-mojo 0.2.21: GeoLocation provider setup, the operational Fleet
overview with reviewed capacity scaling, Serving hostnames, Domains,
Deployments and WebApp delivery, and global Maintenance.

The earlier canonical build (portal-mojo 0.2.20) added the system admin's
**Administrators can create sub-groups** switch to a group's **Sub-Groups**
section (#9127). It is shown only to callers with the global `groups` or
`manage_groups` permission and calls the Group action `allow_member_subgroups`
(#9126; see [Group](group.md#letting-a-parents-administrators-create-sub-groups)).
It also carried portal-mojo #9108: a Portal confirmation that needs a fresh
sign-in used the configured hosted sign-in page (0.2.28 replaces this with the
in-place modal above), and the MFA step is loaded only when a challenge asks
for it.

An earlier canonical build fixed the **Passkeys** view, which crashed for any user
holding a passkey: `Passkey.transports` is a JSON list on the wire, and Portal
now reads it as one. It also restores **Set temporary password** in the user
header menu and Security section, over the existing
`POST /api/account/admin/user/password/temporary` endpoint; no backend change
or new permission is involved.

The earlier canonical build added **Assistant → Setup**, an owner-only page for the
encrypted, write-only API key and Assistant enablement. It supports automatic
latest compatible Sonnet selection or a manual model pin, and shows the exact
resolved runtime model and catalogue freshness. Provider catalogue discovery
stays on the backend; see the [Assistant setup API](admin_portal/assistant.md).

portal-mojo 0.2.18 adds, over the previously packaged 0.2.8 build:

- **Users → Sys Perms** lists every system permission a user holds, including
  keys outside the built-in catalog, and can grant or remove such custom keys.
  Removal sends a falsy value, which `User.set_permissions` deletes.
- The user header avatar shows the attached image; administrators click it to
  replace or clear it.
- Detail-modal overview cards (users, groups, members, devices, GeoIP) are
  compact single-line KPIs.
- Members: the member panels export group-local write gates and invite role
  presets for a product's own tenant composition. They are opt-in APIs: the
  packaged Admin keeps its system-level member gates and offers no role presets.
- **Storage → Media rendering** edits rendition settings.
- Storage → Media rendering keeps Save and Reset disabled until the current override is read.
- The file-manager detail shows the manager's CDN status (not enabled, or its
  address, public or signed links, and deploying or ready). Storage managers
  get Check CDN, Enable CDN… and Disable CDN… actions; Check CDN runs directly,
  while Enable and Disable require a confirm that says what changes in AWS.
  Results show as a findings list.
- Member admission and member-detail saves are fenced to their owner: an
  account or active-group change ends the operation, and a late result cannot
  reach a later account's cache or notices.
- Charts handle sparse timestamp histories and long or formatted axis labels.
- Session, realtime and active-group handling survive transient token-refresh
  and read failures instead of signing out or dropping the group.

These are frontend updates against existing APIs; no database migration is
needed.

The earlier 0.2.8 build (revision `9eb3d5ee`) added, over its predecessor:

- **My account** in the avatar menu: password, email, passkeys and
  authenticator (TOTP) for the signed-in user. After an own password change the
  Portal stores the replacement tokens the save returns, stays signed in, and
  offers "Sign out everywhere else" (#6226).
- **Edge** pages: vhosts with a wizard and detail, routes, upstreams and the
  blocklist (#1616).
- **Personal API Keys** lists only the signed-in user's own keys (#7190).
- Fleet Configuration and the Sign-in page (Identity & Access → Sign-in,
  backed by `/api/account/admin/signin`) remain.

Two changes reach every screen:

- A flat reply with HTTP 200 whose top-level body says `success: false` is now
  treated as a refusal, not a success (#5922). A call that passes
  `refusal: 'return'` gets the body back instead. `status: false` was already a
  failure; a `success: false` nested under `data` stays ordinary data.
- Model record operations (read, update, delete and actions on
  `/api/<model>/<id>`) no longer inherit the active group. Scoped lists and
  creates, and custom calls on a record path, keep the scope they declare
  (#5923, #5918).

A group switch and the sign-in code scrub keep the browser history entry's
state (#5925). These are frontend updates against the existing APIs; no
database migration is needed. A browser tab left open across an upgrade asks
for the old hashed file names and gets 404; Admin replies are sent uncached,
so a reload fixes it.

The Portal keeps toast notifications visible and interactive above native
modal backdrops, including nested dialogs. Phone Hub connection tests use the
provider's `success` result: a successful REST envelope alone no longer means
the connection worked. Results remain visible in Overview and Connection,
test mode is shown as a warning, and configuration scope explicitly identifies
the system default or group. Editing is disabled while a test is pending;
saving credentials clears the previous result.

Confirmation dialogs now explain the effect of disabling an API key or
webhook, granting group/member management permissions, and removing metadata
keys before the write proceeds.

Portal 0.2.3 adds **Phone Hub → SMS → Send SMS** for a recipient and custom
message. The composer uses the existing `POST /api/phonehub/sms/send` endpoint
with only `to_number` and `body`, so sending uses the effective system
configuration and default sender. SMS visibility and the separate global
`sys.send_sms` or `sys.comms` grant are both required. It preserves drafts
after transport or malformed-response failures, displays the returned
SMS record's `data.status`, and refreshes the audit list after every attempted
send. A successful envelope can contain a `failed` or `undelivered` record;
only `delivered` confirms delivery. An uncertain result must be checked in the
audit before retrying. See the [Phone Hub REST contract](../phonehub/rest.md)
for the request and response formats.

The bundle also includes responsive detail dialogs and contextual lifecycle
actions, improved Phone Hub configuration, a direct Dashboard destination,
and expanded incident/event evidence. These are frontend updates against the
existing APIs; no database migration is needed.

## Private source sessions

Interactive global Admin admission remains required. API keys, group tokens,
ordinary authenticated users and anonymous clients cannot mint a source
session. A valid source cookie admits static source only; every REST endpoint
retains its own user/group/security permission checks. Legacy Security
bootstrap capabilities do not turn `admin` into a Security wildcard.

`POST /api/account/admin/session` returns:

```json
{"status":true,"data":{"path":"/admin/","source_session_expires_in":300,"source_session_expires_at":2000000300}}
```

The two integer fields derive from one issuance deadline, bounded by
`MOJO_ADMIN_SESSION_TTL` and access JWT expiry. The cache stores and explicitly
checks that deadline; cache timeout and cookie Max-Age cannot exceed it.
`issue(request)` retains its session-id-or-None Python return contract;
`issue_with_metadata(request)` is the internal richer API. The source-session
identifier never appears in the REST response.

The HttpOnly, SameSite=Strict cookie remains scoped to the configured Admin
root. Source delivery is no-store; anonymous documents contain only the public
auth gate, and anonymous private assets return 404. Cache failure, expired
grants, inactive users and changed authentication keys fail closed.

Portal, legacy Admin and the gate all hold the origin Web Lock
`mojo:admin-source-session:v1` across every issue/revoke response, including
body completion. The BroadcastChannel uses that same name. The authoritative
localStorage key `mojo:admin-source-generation:v1` stores only
`{version:1,generation:<UUID>,state:"active"|"revoked"}`; sessionStorage binds
each tab to its accepted generation. Messages contain only
`{type:"generation",version,generation,state}` and prompt a reread.

Logout writes/broadcasts a fresh tombstone and clears credentials before waiting
for the lock, then awaits `DELETE /<admin>/_session`. It never overwrites a
newer explicit-login generation. Refresh and resumed tabs cannot reactivate a
tombstone. Hosted auth activates a generation only after explicit credential
completion, and only for a validated same-origin Admin return destination.
The coordination-only public adapter is served no-store. Missing Web Locks,
BroadcastChannel, UUIDs or usable storage yields visible recovery without an
uncoordinated fallback.

## Preview, CSP and release proof

`bin/admin_preview` preserves legacy fixtures and the live proxy. Start at
`/admin/` and use Open Portal; `/v2/` redirects to the canonical
`/admin/v2/` fixture mount. Preview is a deterministic fixture, not evidence
of production authorization. Protected-browser acceptance uses a separate real
Django process and the committed artifact.

The packaged CSP retains same-origin scripts, styles, connections and resources,
data images, no base URI and no framing. The protected Chrome rider demonstrated
that blob image and audio previews require `blob:` in `img-src` and
`media-src`; only those two directives are extended, for v2 only.
Inline scripts, eval and foreign connections remain denied. Same-origin
WebSocket, sandboxed email-frame and credential-free upload fixtures need no
policy extension; these controlled fixtures do not prove external provider
compatibility. External origins still require exact deployment allowlists.
The rider explicitly disables CDP's unsafe-eval bypass and writes probe results
before asserting. Browser evidence is written under
`testproject/var/admin-browser-4060/` (identity, screenshots, CSP and race
records). Do not describe unexecuted fixtures as measured compatibility.

```bash
uv build --wheel
uv run python scripts/verify_admin_portal_package.py --dist dist --build-smoke
MOJO_ADMIN_CHROME=/absolute/path/to/chrome \
  bin/run_tests --agent --extra slow -t test_account
```

Package verification takes exactly one wheel and refuses a folder that also
holds a source archive: a release uploads the wheel alone, and no source
archive is built. It rejects duplicate, traversing and nonregular archive
members, validates exact bytes in the wheel, installs that wheel into a clean
environment and performs a dependency-free installed-asset smoke check.
`publish.py` validates the committed tree before building, builds the wheel in
a private temporary folder, and requires archive/build-smoke proof before any
push. Its dry-run builds and checks for real, in the same way, and stops before
the push, the upload and the tag.

## Protected health snapshot read

`GET /api/account/admin/health/snapshot` reads the five-minute schema2 publication
without collecting. Optional `evidence_cursor` traverses bounded durable failed/
expired job evidence. Entry requires current global platform permission; AWS and
jobs facts use independent source grants. See [the full health snapshot contract](health_snapshot.md)
for immutable identity/generation/digest, per-slot expiry, limits and denial behavior.
