# Admin Portal API Guide — REST API Reference

This guide covers django-mojo's built-in Admin portal and the same APIs for web
developers building a custom internal console.

## Built-in portal

Legacy Admin remains the default configured route. Its **Open Portal** link
opens the packaged portal-mojo application in the same tab at the configured
Admin root plus `v2/` (normally `/admin/v2/`). Portal uses same-origin
`/api/...` requests; neither the mount nor legacy Admin config supplies an API
origin. Django ships the exact compiled artifact and needs no frontend build.
For the pinned manifest hash, ownership, offline recovery and archive proof,
see [the backend packaging guide](../../django_developer/account/admin.md).

The bundled release is **portal-mojo 0.2.35**. A request that returns HTTP 440
`reauth_required` opens an in-place **Confirm it's you** modal that offers only
the account's own methods (passkey, password, active sign-in providers). Provider
and sign-in-page confirmation run the hosted `/auth?force_reauth=1` page in a
pop-up that returns to `/admin/v2/?mojo_stepup=<nonce>`; a same-account
confirmation keeps the session and the pressed action finishes (see
[Step-up authentication](step_up_auth.md)). Sign-out goes through the hosted
`signed_out` landing, the **Groups** page opens for global `manage_groups`, and the
**Sign-in** page lists every callback URL and domain.

From 0.2.22, admin navigation and Domains flows
are simplified. **Assistant → Setup** separates **AI Assistant** configuration
from **MCP connections**; MCP does not require an AI provider key or model.
Conversations, Skills and Memory use focused dialogs, contextual help and clear
ownership or audience controls. Group memory can be readable without a write
grant. The Admin Dashboard is unchanged.

The **Sign-in** page lists
**Microsoft** with its icon and shows any `notices` the server sends for a
provider card (see [OAuth](oauth.md)). It also includes the operations pages:
GeoLocation, Fleet, Serving, Domains, Deployments and Maintenance. A group's
**Sub-Groups** section has an **Administrators can create sub-groups** switch for system admins
(global `groups`/`manage_groups`), backed by the Group action
`allow_member_subgroups` (see [Groups](group.md)). **Users → Security** and a
user’s action menu include **Set temporary password**, with a one-time copyable
reveal and required replacement through hosted sign-in.

The source-session response adds two integer fields while preserving `path`:

```json
{"status":true,"data":{"path":"/admin/","source_session_expires_in":300,"source_session_expires_at":2000000300}}
```

One deadline, bounded by configured source TTL and access-token expiry, drives
both fields, cache expiry and cookie lifetime. No source-session identifier is
returned. Portal renews before expiry, also rechecking on focus/resume; a
source-cookie grant never substitutes for REST permissions.

All issuers and logout share the exclusive `mojo:admin-source-session:v1` Web
Lock and BroadcastChannel. The nonsecret `mojo:admin-source-generation:v1`
record in localStorage is authoritative; each tab binds its accepted generation
in sessionStorage. Logout tombstones/broadcasts before clearing credentials and
waiting for the lock, then completes `DELETE /<admin>/_session`. Only an explicit
fresh login can activate a new generation. Missing browser coordination fails
visibly. The gate and legacy adapter are public protocol code served no-store;
private source and provenance remain behind their separate delivery boundary.

The packaged CSP retains the restrictive Admin policy, with `blob:` allowed
only for image and media previews as demonstrated by the protected Chrome rider.
Inline scripts, eval and foreign connections remain denied. Same-origin realtime,
sandboxed email-frame and credential-free upload fixtures pass without further
policy extensions; external provider origins still require deployment-specific
allowlists and browser verification. Never forward API bearer credentials to
capability/provider destinations.

The built-in portal defaults to `/admin/` and uses the hosted Bouncer auth
pages. It provides System Setup/readiness, a system overview, User and Group
management, permanent Domains/Credentials/DNS/Certificates/Upstreams/Vhosts/
Routes pages, a curated [Settings catalog](admin_portal/settings.md), an
Activity center for Incidents, Events, Logs, and Tickets, and
WebApp `MOJO_DEPLOY_KEY` management with light, dark, and system themes.
Domains & DNS is a first-class navigation destination beside Deployments:
operators can register an existing domain or buy a new one before selecting it
during WebApp onboarding.

System Setup is a stricter surface than ordinary Admin pages: only an active
literal superuser with an interactive JWT can use it. See the
[System Setup API](system_setup.md) for its report, late-choice, resume,
fresh-auth, and Origin contracts.

Anonymous document requests receive only a small auth handoff. Private HTML,
JavaScript, and CSS require a short-lived path-scoped source cookie; anonymous
asset requests return `404`. That prevents unauthenticated HTTP browsing of the
implementation, but does not replace API authorization or hide source from an
authorized operator or artifact holder.

The browser obtains its source cookie with:

```http
POST /api/account/admin/session
Authorization: Bearer <interactive-user-jwt>
```

The caller needs a global `view_admin`, `manage_users`, `manage_settings`, or
`admin` grant. API
keys and group-scoped tokens are refused. Normal portal data calls continue to
send the JWT and are authorized by each endpoint's own permissions.

The permanent network pages consume the public APIs documented by dnsman and
edge; there are no Admin-only write endpoints. DNS changes operate on complete
record sets, never retry a provider write after transport ambiguity, then read
the authoritative provider inventory. Until that proof matches, the affected
set is visibly refresh-required and further writes are blocked. Domain purchase
keeps the quote token in the confirmation modal only and requires the operator
to type the exact domain and price. Provider credentials are write-only and
cleared from the form after verification.

**Creating a new WebApp is name-first when the group has an apps domain.**
`GET /api/edge/webapp/onboarding/options` reports a non-null `apps_domain` —
a writable domain the group or an ancestor owns, wildcard-covered with zero
per-app DNS work — and when it does, the wizard asks for exactly one thing: a
name. Availability of `<slug>.<apps domain>` is checked live via `precheck` as
the operator types; workspace, environment, and release storage sit under
**Advanced** with sensible defaults. Pressing **Create app** seeds the run
exactly as if that address had been chosen explicitly, and the run then
**completes itself**: the `address` choice is auto-submitted against the
resolved apps domain, `github` auto-submits `{"skip": true}` (deploys are set
up afterward, from the app's own page), and `verify` auto-submits `{}` — the
final "is it serving?" probe needs no input, since the app's address already
answers with the [placeholder page](../../django_developer/edge/webapps.md#the-release-less-placeholder-page)
the moment its vhost is enabled. The operator sees each of those as a busy
state, not a form. A group with `apps_domain: null` (`apps_domain_error`
explains why), or the change-address/repair flow for an existing app, still
walks the full **address → domain choice → records (only if the domain lives
elsewhere) → name → deploy setup → go live** path: a stateless pre-check
normalizes the typed address and steers gently — a path like
`example.com/myapp` becomes `myapp.example.com`, a bare apex becomes `www`,
`http` becomes `https` — returning a `verdict` before any operation is
created. Either path shares the same underlying mechanics: an installation
with no serving destination configured yet (System Setup incomplete) gets a
`configuration_required` verdict and a link into System Setup instead of a
domain choice; the domain step (when shown) lets the operator keep DNS where
it is (the wizard shows the exact records to publish and verifies them — no
provider credentials handed over, nothing purchased), move the domain under
platform management, or buy a new one with typed domain/price confirmation; a
domain whose DNS lives at an outside host works end to end through the
delegated-ACME flow, with one apex-plus-wildcard certificate covering every
app on it. Choosing a managed domain shows a confirmation of what will happen
— the required CNAME (or, for the apps domain, the one-time wildcard) is
created and HTTPS issued automatically — while the permanent Domains & DNS
page handles adding, adopting, purchasing, and inspecting names. Users need
both WebApp and DNS authority to own an existing WebApp group; adding a
managed domain remains a DNS administrator action. HTTPS issuance and renewal
are automatic and do not appear as onboarding decisions.

A **name-only run has one decision in it, so it neither counts steps nor stops
to congratulate**: the four-step progress bar is not rendered at all (the
address-first repair and change-address runs still render it, unchanged), and
when the operation completes the wizard clears its durable draft, closes
itself, and lands on `#/deployments?webapp=<id>&tab=setup` — the app's own
**Set up deploys** tab, whose live-now banner says what the congratulations
screen used to. The landing is guarded once per run, so the run panel's polling
cannot fire it twice. The adopt/repair path keeps the explicit **Set up
deploys** / **Done** buttons: that run was not about a new app.

After a site is live, each app has its own **full page**
(`#/deployments?webapp=<id>`, not a modal — a link anyone can follow or
share) with six tabs:
**Overview** (address + domain, health, and current release, via
`GET /api/edge/webapp/summary` and on-demand `GET /api/edge/webapp/health`,
plus — once the app has an address at all — an **Addresses** card listing every
address it answers on from `GET /api/edge/webapp/aliases`: the app's own first,
badged as such, then each extra ("alias") address with its certificate state.
With `manage_webapps` those extra rows carry **Remove**
(`POST /api/edge/webapp/detach_domain`, confirmed first) and the card offers
**Add a custom domain**, a dialog driving `POST /api/edge/webapp/attach_domain`
that renders whatever the server returned and nothing it decided itself: the
`records` to publish with Copy buttons and an "I've added them — check now"
button, a certificate in flight, a failed certificate with a separate explicit
**Try again** (the only path that sets `retry_certificate`, so a Check can
never mint an ACME order), or a `needs_domain` steer to the Domains page. Check
re-issues the same `attach_domain` call, and a refusal is shown as the server
worded it, never reworded client-side. The "we handle the records and HTTPS for
you" copy keys on the response's `dns` field, not on the shape of the
hostname. **Before Add is pressed**, the dialog debounces the typed address by
350 ms (and answers immediately on blur) against
`GET /api/edge/webapp/attach_preview`, painting the same verdict the write
would give: `ready` says whether this domain is managed here or its DNS is at
the operator's own host, while `needs_domain` and `unusable` reuse the write
painter's own nodes so each sentence exists once. One sequence counter covers
the hint and the submit, so a late preview can never paint over a real result;
the hint fires no `runAction` and swallows its own failures — it triggers
nothing, so there is no pending state to pin. A **Cancel** button sits first in
the action row and is removed once the address is attached. The records table
now leads with a **What it does** column carrying the wizard's own
`recordPurpose` sentences, so two near-identical CNAMEs are never a guess),
**Deploys** (deployment history from `GET /api/edge/webapp/deployment` with
one-click `POST /api/edge/webapp/rollback`), **Set up deploys** (three honest
sub-tabs — **GitHub Actions** re-shows the generated workflow and can mint a
fresh key; **Upload a build** hashes a picked or dropped build folder in the
browser (`crypto.subtle`, SHA-256) and PUTs it straight to storage through the
same `POST /api/edge/release` → PUT → `POST /api/edge/release/complete` flow
CI uses, authenticated by the operator's own interactive session rather than
`MOJO_DEPLOY_KEY` — see [Releasing a site build § An interactive session works too](../edge/releases.md#an-interactive-session-works-too);
**Any other CI / API** names the three calls any pipeline can make — and, for an
app with an address but no release yet, the tab **opens with a live-now
banner**: the app is already serving the welcome page it came with, deploying
only replaces that page, and there is nothing to fix first. The HTTPS clause is
the certificate's own state via `certState` — a pending certificate drops the
clause and gains "still being issued — that finishes on its own" — and the
banner carries the app's `https_origin` as an **Open** link),
**Serving** (below), **Deploy
key** (rotate `MOJO_DEPLOY_KEY`), and a **Danger** area (take
offline via `POST /api/edge/webapp/detach_address`, and safe-delete the app —
**change address moved to Serving**, beside the address it changes; Danger is
destructive actions only).
Take-offline handles either supported serving shape (`site` or `site_api`) and,
like delete, removes every alias address in the same transaction — an app that
is offline must not still answer on a customer's own domain. A malformed link
to a non-site vhost or an invalid alias kind is refused without unlinking or
deleting anything. Custom path routes are retained as app desired state and
rematerialized when the primary address is restored; hosted-auth routes remain
derived. `manage_webapp` on the app is not enough to attach an
address under a **parent** workspace's domain: writing that record or
requesting its certificate needs manage authority in the workspace that owns
the domain.

The **Serving** tab is one read, `GET /api/edge/webapp/serving`, painted as
four cards — Address, Certificate, How it's served, Routes:

- **Address** repeats the hostname with a live badge from
  `GET /api/edge/webapp/health`, says when a wildcard already covers the name
  (only when the response's `wildcard.covered` **and** `dns === 'managed'` —
  never inferred from the hostname), and carries **Change address** plus the
  same Addresses card and **Add a custom domain** as Overview.
- **Certificate** names the certificate serving this app with its status,
  renewal date and days remaining, says whether it is shared with every app on
  the domain or used only by this one, links through to the domain page, and
  offers **Use a dedicated certificate…** (`POST /api/edge/webapp/certificate`)
  *only* when the server's `dedicated_supported` is true — otherwise it renders
  the server's `dedicated_reason` where the button would have been, rather than
  a control the issuer would refuse. Ordering and switching are two steps: the
  **Switch to it** action (`POST /api/edge/webapp/serving {certificate}`)
  appears only once `certificate.dedicated.ready` is true.
- **How it's served** shows the serving shape read-only with the reason it is
  fixed, plus a serving-pool select and the unknown-path fallback checkbox
  behind one **Save** (`POST /api/edge/webapp/serving {pool, spa}`). `kind` is
  ignored on the wire, not merely hidden.
- **Routes** lists each path with its destination. Platform-managed paths (the
  resolved sign-in and account prefixes) are badged **Managed for you** and
  carry no Remove; the rest have **Add route**
  (`POST /api/edge/webapp/add_route`) and a confirmed **Remove**
  (`POST /api/edge/webapp/remove_route`). `/path` and a legacy stored `/path/`
  are one identity: a lone legacy row heals to canonical on add, either single
  spelling is removable, and a duplicate pair is refused as ambiguous.

Every write on this tab applies to the app's own address **and** every extra
address it answers on, in one transaction. Attaching an extra address copies
this same complete route contract, including application routes as well as the
platform-managed auth paths, and refuses any conflicting alias route rather
than silently repointing it. A caller who may read but not save
gets the same four cards with values and no controls: the read evaluates
`SAVE_PERMS` non-raisingly and returns `serving.pools: null` and
`upstreams: null`, so the deployment's fleet inventory is never handed to a
viewer. With `manage_network` the tab also links to the control-plane
**Serving** and **Routes** pages.

The list's row states are honest rather than always routing to "Open": an
addressless app (setup abandoned before an address was chosen) reads "Setup
never finished — not reachable" with inline **Finish setup** / **Delete**
actions; an addressed app with no release yet reads "live with a welcome page
— nothing deployed yet" with a **Deploy something** link straight to Set up
deploys. The user-facing tour is the
[Put your web app online](../edge/deploy_your_webapp.md) walkthrough; the
endpoint-by-endpoint reference is
[edge/README § WebApp onboarding and day-2 API](../edge/README.md#webapp-onboarding-and-day-2-api).

`GET /api/account/admin/bootstrap` includes additive `webapp_groups` and
`can_create_webapp_group` fields. `webapp_groups` contains every effectively
active group covered by global authority, or only exact/inherited member
authority for a scoped operator; each row carries `can_manage_dns`, which the
address step uses instead of the flat global network capability. Existing-group authority is superuser,
`security`, or both `manage_webapp` and `manage_dns`. Create New Group also
requires global `manage_groups`/`groups` for a non-superuser. Literal `admin`,
Admin admission, API keys, group tokens, and returned capability booleans do
not grant backend access. The browser retains one nonsecret UUID draft in
origin-scoped session storage across modal close, navigation, and reload. First
submission freezes the exact payload. Reopen first queries detail for that UUID
and mounts the authoritative operation when it exists; otherwise the UI permits
only exact replay with every identity field disabled. **Start over** is the
explicit abandonment boundary before any edits or a new UUID.

One domain is its own page (`#/domains?domain=<id>`), and it now says what the
domain is **for** and what is already **on** it — both read-only, both from
reads the portal already makes:

- A **role line** under the header. When the domain belongs to a workspace and
  the operator holds `manage_webapps`, the page reads
  `GET /api/edge/webapp/onboarding/options?group=<id>` and, if that workspace's
  `apps_domain` is this domain, badges it **Apps domain** with the plain reason:
  new apps in this workspace go live under it, and one wildcard record plus one
  certificate cover every one of them. A platform-scoped domain makes no call;
  a DNS-only operator makes no call and sees no badge, which is deliberate — a
  permission error on a page about DNS would be worse than silence.
- A **What's on this domain** panel: the `*.<domain>` CNAME and why a new app
  needs no record of its own; every address on the domain joined by **exact
  domain id** from `GET /api/edge/vhost?graph=default&size=200` and linked to
  its app through `GET /api/edge/webapp?graph=default&size=200` (an address no
  app claims as its own is shown honestly as an extra address rather than
  hidden); and the MX/TXT records with the sentence that matters — putting an
  app live never adds, changes, or removes anything there. The zone read
  (`GET /api/dnsman/dns?domain=<id>`) is **skipped outright** when the domain's
  provider is `mojo` or its status is not `active`: there is no zone here to
  read, and asking anyway is a guaranteed provider error rendered as a broken
  domain. Each read is caught on its own, so one failure still leaves the other
  blocks standing.

Certificates poll list/detail metadata only. Upstreams are declared or retired,
never repointed. The Vhost wizard exposes only the four structured edge shapes;
Routes are created sequentially and a partial failure offers repair of only the
missing rows. Deployments is the sole UI that receives the reveal-once
deployment token for create/rotate and offers revoke; System Setup only links
there.

The Vhosts page also shows the responding node's read-only certificate serving
posture from the bootstrap payload: whether its generated public HTTP vhosts
are enabled and that DNSMAN issuance uses DNS-01. Missing fields during a
mixed-version rollout, or an installation without Edge, render as `unknown`;
the browser never invents a healthy default. This is operator evidence, not a
browser toggle or fleet-convergence proof. The listener posture is a file-only
fleet setting and infrastructure port-80 exposure is managed separately.

### Modular browser contract

Framework developers can QA the packaged Admin source against a real
installation without deploying it:

```bash
bin/admin_preview --port 8766 --upstream https://api.example.com
```

Open `http://localhost:8766/admin/` and use normal password sign-in. The bridge
accepts no token/API-key argument and logs no traffic. It is limited to the
fixed public HTTPS origin, validates every DNS answer, and pins TLS connections.
Each preview browser receives an unguessable HttpOnly token that gates requests
with same-origin browser metadata and owns an isolated, scoped, expiring
upstream cookie jar inside the preview process. Upstream cookies are never set
on localhost. External OAuth callbacks are not supported. Deterministic fixture
mode remains the correct way to exercise write, busy, 440, error, and
ambiguous-response states without mutating a live installation.

Alongside those lanes the portal carries one **shell-level panel**: the
Assistant. It is docked to the right of every page, has no route and no
navigation entry, and survives route changes because the shell replaces only the
page content node. It is gated by `features.assistant`, never by a lane.

The packaged portal is divided into seven fixed, capability-gated feature lanes.
Primary navigation is Dashboard, Deployments, Domains & DNS, Serving, People,
Activity, Metrics, Maintenance, and Settings, then literal-superuser System
Setup in its own **System** group at the bottom. Domains & DNS appears only
with DNS read/manage authority. **Serving** (`#/vhosts`, also matching
`#/routes` and `#/upstreams`) appears only with `manage_network` — the pages
behind it create, retire and repoint serving rows fleet-wide, so a read grant
does not open them. Activity owns the bounded Incidents, Events, Logs, and
Tickets operator journey.

There is **no Platform destination and no Advanced diagnostics destination**.
Both were evidence grids; that evidence is summarized on the Dashboard rows,
with each row's raw collector payload behind its own Details drill-in. A nav
entry may carry a numeric `order` (stable-sorted, default 0) and a `badge` dot;
System Setup uses both — it sits last, and it is badged when
`capabilities.setup_attention` is true.

Deployments (`#/deployments` — the `webapps` feature; `#/webapps` still
resolves and canonicalizes via `history.replaceState`) is the one page for
everything running on the fleet. Its API section renders only for platform
viewers (no platform capability means no request, not a 403) from
`GET /api/account/admin/platform?sections=deployments,api` and
`GET /api/account/admin/platform/framework`: an API service row whose drill-in
carries the deploy history and the per-attempt Retry-same-SHA / Verify /
Converge controls (`manage_platform`; read-only viewers get history without
actions), and a django-mojo row whose Update calls
`POST /api/account/admin/platform/framework/update` with the typed
`confirm_version` echo, with Hold/Resume surfacing the advanced-settings
`framework_pin` writer at the owner tier. The Web apps section reads
`GET /api/edge/webapp/summaries`; each row leads with the address (a missing
address is amber "Setup never finished — not reachable" with inline **Finish
setup** / **Delete**, a present address with no release yet is amber "live
with a welcome page — nothing deployed yet" with **Deploy something**), SSL
state, last deploy, and how that build arrived — "via GitHub push", "via CLI
or API", "via upload", or "source not recorded" — with the release id as short
muted metadata. A latest deployment of `failed` **or `rolled_back`** turns the
row red; reading only `failed` rendered a cheerful "deployed &lt;date&gt;" over
the normal terminal state of a failed deploy. The section carries a subhead
from the response's `fleet` block (how many are live, the domain they answer
on, the certificate behind them); a truncated list drops those claims and
carries "showing the first N apps by name" instead.

The page headline **names the failing thing** rather than saying something
needs attention: the API service's own failed deploy first (its node counts,
what is still converged, **See what failed** and — with platform manage —
**Retry same SHA**, which is the existing `platform/deploy/retry` call), then a
web app whose latest deployment failed (**See what failed** links its Deploys
tab; there is no banner retry, because rolling back needs fresh auth and a
written reason), then any other red or amber row, quoted verbatim from the row
itself. Every row opens the app's own page at `#/deployments?webapp=<id>`. Deep links
`#/deployments?inspector=<id>` type-dispatch for backward compatibility — an
integer redirects to that web app's own page (`?webapp=<id>`), a deployment
UUID opens the API drill-in — so pre-merge Activity links keep working. The
Platform lane is now System Setup, Metrics and
Maintenance only; its public/local health and fleet evidence read from the
Dashboard rows and their drill-ins. Advanced owns the Domains & DNS and
Serving destinations plus the raw Domains, Credentials, DNS, Certificates,
Upstreams, Vhosts, and Routes pages — its own evidence endpoint is still served
but has no page. The Vhosts page is titled **Serving**; it and Routes had no
navigation entry at all before, and are now the `manage_network`-gated Serving
destination.
Bootstrap returns both the stable flat `capabilities` object and a namespaced
`features` object:

```json
{
  "capabilities": {"people": true, "network": true, "settings": true,
                   "infrastructure_managed": true},
  "infrastructure": {"mode": "managed", "managed": true},
  "features": {
    "people": {"id": "people", "enabled": true,
               "capabilities": {"users": true, "groups": true}},
    "platform": {"id": "platform", "enabled": true,
                 "capabilities": {"setup": true,
                                  "infrastructure_managed": true}},
    "advanced": {"id": "advanced", "enabled": true,
                 "capabilities": {"view": true, "manage": true}},
    "settings": {"id": "settings", "enabled": true,
                 "capabilities": {"view": true, "catalog_write": true,
                                  "owner_display": true, "owner_edit": true}},
    "activity": {"id": "activity", "enabled": true,
                 "capabilities": {"view_logs": true,
                                  "view_security": true,
                                  "manage_security": false}},
    "assistant": {"id": "assistant", "enabled": true,
                  "capabilities": {"view": true, "ready": true,
                                   "setup": true, "mcp": true}}
  }
}
```

The `assistant` namespace is **not a navigation lane** — it has no route and no
sidebar entry. `view` decides whether the Assistant panel is mounted at all
(`view_admin` alone, because the assistant WebSocket handler admits nothing
else); `ready` says the feature is switched on and a credential resolves, so a
false `ready` means render the not-configured state instead of a composer;
`setup` says the caller may open the owner-only setup view
([Assistant setup API](admin_portal/assistant.md)); and `mcp` says remote agent
access is switched on **and** reachable — the assistant application is installed
and a public address resolves — which is what the panel's "Remote access on"
chip renders. `enabled` follows `view` alone: `ready` and `mcp` are facts about
the installation, and folding either in would offer a chat panel whose every
message the server refuses.

Unknown namespaces are not loaded. Malformed server provider output disables
that namespace. The browser registry likewise imports a fixed set of local
descriptors; no URL, package name, or module path comes from user or deployment
settings.

`infrastructure` and `infrastructure_managed` describe the **installation**, not
the caller: whether this portal is the thing that changes AWS resources here, or
whether an external IaC pipeline is. `infrastructure_managed` is mirrored into
the `platform` and `webapps` lanes (the mode *string* never rides in a feature —
feature capabilities are named booleans only). Two client rules: a **missing**
flag means managed, so test `!== false` rather than truthiness; and never derive
lane visibility from it, since it is `true` on every managed installation. The
gated endpoints and the 403 body are in
[aws/infrastructure_mode](../aws/infrastructure_mode.md).

Dashboard consumes `GET /api/account/admin/dashboard`, never Setup readiness.
It is a status page: one availability sentence that turns red only when a
source proves a failure, aligned infrastructure/software rows, and an attention
backlog that stays muted. Its per-source authorities, the schema-2 payload, and
the availability-vs-attention split are documented in the
[Dashboard API](admin_portal/dashboard.md).

Feature renderers receive `{ctx, route, navigate, signal}` and return one DOM
node. Honor the abort signal for fetches and attach a `dispose()` function to
the returned node when the feature owns timers, observers, or document-level
listeners. Route changes abort stale work, discard late nodes, close all nested
overlays, and focus the new page heading.

For searchable foreign-key inputs, the shared relationship control consumes
ordinary REST list and detail endpoints. Configure its endpoint, value/label
paths, optional `graph`, fixed filters, and capability boolean. It sends
encoded `search`, `start`, and `size` query parameters, preserves the REST
envelope's count and paging metadata, and submits the selected id through its
named hidden input. Treat endpoint permissions as authoritative: hiding or
disabling a control is only presentation, never authorization.

### Activity center contract

Activity uses the ordinary public REST lists; it never calls the legacy
`/api/incident/stats` aggregate. Each request sends `graph=activity`, an
explicit bounded `size`, `start`, and an allowlisted `sort`. The four sources
remain permission-separated:

| Tab | Endpoint | Capability |
|---|---|---|
| Incidents | `GET /api/incident/incident` | `view_security` |
| Events | `GET /api/incident/event` | `view_security` |
| Logs | `GET /api/logs` | `view_logs` |
| Tickets | `GET /api/incident/ticket` | `view_security` |

Incident and Ticket status controls appear only with `manage_security` and
write through their existing model REST save paths. Those paths remain the
authority for IncidentHistory and TicketNote audit records; Activity defines no
parallel mutation endpoint.

The table presents one persistent search field. Secondary filters and sorting
are collapsed behind a Filters button, which shows an active-filter count and
can be closed without clearing the query. Clear resets the visible query while
preserving subject context from a deep link.

The frozen hash vocabulary is:

```text
#/activity?tab=events&search=login&start=0&size=25&sort=-created
            &status=open&category=auth&level=9&kind=request
            &date_from=2026-08-01&date_to=2026-08-10
            &subject_type=group&subject_id=9
```

Allowed subject types are `incident`, `user`, `group`, and `model`; model links
also require `subject_model`. A subject is translated only when that source has
a stored scalar relationship (`incident`, `uid`/`user`, `group`/`gid`, or
`model_name` plus `model_id`). An unsupported combination displays an explicit
unsupported state and issues no list request, so a narrow deep link can never
silently become a global query.

The `activity` graphs avoid nested User/Group graphs. Ticket provides scalar
relation ids and minimal labels owned by the Ticket view; Event excludes
`geo_ip`, preventing a lookup per list row. Free-text search is restricted to
each model's explicit `SEARCH_FIELDS`; JSON metadata, request payloads, device
ids, credentials, and user-agent strings are not search columns. Structured
evidence is recursively masked for sensitive key names and bounded by depth,
item count, and string length before display or copy. This display protection
does not weaken the endpoint permission requirement.

Counts come from each permission-scoped list envelope. A successful empty list
shows `0`; a denied or failed source shows `Unavailable`. Search is debounced,
in-flight requests are aborted on replacement/navigation, and a stale page
offset is clamped to the last real page after the authoritative count arrives.

## What "Admin Portal" Means in Mojo

An admin portal is a frontend that calls privileged REST endpoints. Access is controlled by permissions stored on each user. Always design UI and API calls around explicit permission checks. A logged-in user is not automatically an admin.

## Base Pattern

1. Authenticate user (`POST /api/login`).
2. Store JWT securely and send `Authorization: Bearer <token>`.
3. Pass `group=<id>` when operating on group-scoped resources.
4. Handle `403` as "authenticated but missing permission".

## Permissions

### Category Permissions (Use These in Your UI)

Category permissions are the **recommended way** to assign access. Each category grants full read+write access to an entire domain. Display these as toggles in your admin portal's user/member permission editor.

| Permission | Label | What it unlocks |
|---|---|---|
| `users` | User Management | Users, passkeys, MFA, API keys, OAuth, devices, locations |
| `groups` | Group Management | Groups, members, group API keys, settings |
| `security` | Security & Logs | Incidents, events, rules, tickets, IP blocks, bouncer, GeoIP, system logs, geofence config |
| `comms` | Communications | Email, phone, SMS, push notifications, chat rooms, messages |
| `jobs` | Job System | Jobs, job events, job logs, runners, queue control |
| `metrics` | Metrics | All metrics — recording, fetching, categories, permissions |
| `files` | File Management | File managers, files, renditions, vault files, vault data |

**Superusers** (`is_superuser=true`) bypass all permission checks automatically. No category permissions needed.

Permissions outside these categories, such as `manage_shortlinks`, must be granted
by name. `admin` is not a wildcard on the server: every framework check that
accepts it is platform-wide, so granting it on a member opens nothing in that group.

### How to Display Permissions

Build your permission editor as a simple list of category toggles:

```
User Management     [on/off]
Group Management    [on/off]
Security & Logs     [on/off]
Communications      [on/off]
Job System          [on/off]
Metrics             [on/off]
File Management     [on/off]
```

This replaces the need to show 30+ individual permission toggles. Seven toggles cover the entire platform.

### Assigning Permissions via API

**Update a user's permissions:**

```
POST /api/user/<id>
```

```json
{
  "permissions": {
    "users": true,
    "groups": true,
    "security": true,
    "comms": true
  }
}
```

Requires `manage_users` or `users` permission.

**Changing a group's parent** in the group form follows the rule in
[Hierarchical Groups](group.md#hierarchical-groups): a move inside a tree needs
a member grant on both parents, anything else needs global
`manage_groups`/`groups`, and a refused save returns a `403`.

**Update a group member's permissions:**

```
POST /api/group/member/<id>
```

```json
{
  "permissions": {
    "files": true,
    "comms": true,
    "jobs": true
  }
}
```

Requires `manage_groups`, `manage_group`, or `groups` permission.

**Invite a user with permissions:**

```
POST /api/group/member/invite
```

```json
{
  "email": "alice@example.com",
  "group": 7,
  "permissions": {
    "security": true,
    "files": true,
    "metrics": true
  }
}
```

The person must accept before they are a member, and the reply shows only the
invite's `id` and `status`. Someone who has never signed in gets an account setup
email; anyone else is asked to sign in and answer. Requires authentication — an unauthenticated call
returns a clean `403`, never a `500`. See [Invite a User](group.md#invite-a-user) for the full permission
list and error-response detail.

### Reading Current Permissions

Permissions are returned in the user and group member responses as a JSON object:

```json
{
  "id": 42,
  "username": "alice",
  "permissions": {
    "security": true,
    "files": true,
    "users": true,
    "comms": true,
    "jobs": true
  }
}
```

Use this to set the initial state of your toggle UI. Any key not present or set to `false` means the user does not have that permission.

### Fine-Grained Permissions (Advanced)

Category permissions cover most use cases. Fine-grained permissions exist for when you need read-only access or scoped access within a domain. You do **not** need to show these in a standard admin UI — they are for special cases.

Protected machine grants are not ordinary fine-grained toggles. `geoip_sync`,
`dnsman_acme_federation`, `edge_node`, `mojosec_ingest`, `admin_compliance`,
and `admin_verify` are protected from group administrators; provision them only
in a platform key-management workflow. Their normal member assignment paths require matching global `sys.*`
grants, and a global `manage_users` / `manage_groups` administrator can also
assign them. The first four authorize fleet federation, private edge
material, or host-security ingestion; `admin_compliance` and `admin_verify` let
a key write a group's protected settings. In particular, the
[ACME hub](../dnsman/README.md#acme-delegation-hub-optional) is machine-only:
even a JWT user holding similarly named permissions cannot call its
`/api/dnsman/acme/*` routes.

| Fine-Grained | Category | Use case |
|---|---|---|
| `view_security` | `security` | Read-only security dashboard (no edit access) |
| `view_geofence` | `security` | Read-only geofence admin section — rules, allowlist, simulate, bypass holders (no edit access) |
| `manage_geofence` | `security` | Manage geofence system rules and IP allowlist without full `security` |
| `view_users` | `users` | Read-only user directory |
| `view_groups` | `groups` | Read-only group listing |
| `view_fileman` | `files` | Read-only file browser |
| `view_logs` | `security` | Read-only log viewer (logs are part of `security`) |
| `view_jobs` | `jobs` | Read-only job monitoring |
| `view_metrics` | `metrics` | Read-only metrics dashboard |
| `manage_group` | `groups` | Manage only the user's own group (not all groups) |

If your portal needs a "read-only security viewer" role, assign `view_security` instead of `security`. But for most admin roles, the category permission is all you need.

### Protected Permissions

Some permission changes require the assigning user to have `manage_users` or `users`:

- `manage_users`, `manage_groups`, `view_logs`, `view_admin`, `manage_notifications`, `manage_files`, `manage_aws`
- All category permissions (`users`, `groups`, `security`, `comms`, `jobs`, `metrics`, `files`)

This prevents non-admin users from escalating their own access.

## Common Admin Endpoints

| Area | Endpoint(s) | Category Permission |
|---|---|---|
| User administration | `GET/POST /api/user`, `GET/POST /api/user/<id>` | `users` |
| Group administration | `GET/POST /api/group`, `GET/POST /api/group/<id>` | `groups` |
| Group membership | `POST /api/group/member`, `POST /api/group/member/<id>` | `groups` |
| Admin reset link | `POST /api/account/admin/user/password/reset` | Global `users`/`manage_users`, interactive JWT authenticated in the last 600 seconds |
| Admin temporary password | `POST /api/account/admin/user/password/temporary` | Same; plaintext appears once and forces replacement |
| Permission bundles | `GET/POST /api/account/admin/people/permission-bundles` | Global User view/manage; writes require interactive auth in the last 600 seconds |
| API-key lifecycle | `POST /api/account/admin/apikey/action` | Object edit authority, non-key session, interactive auth in the last 600 seconds |
| Secure settings | `GET/POST /api/settings`, `POST /api/settings/<id>` | `groups` |
| System Setup | `/api/account/admin/setup/*` | Literal active superuser only |
| Platform evidence/deploy recovery | `/api/account/admin/platform` (read it through the `?sections=` allowlist — the portal sends `deployments,api`, `fleet`, or `security`), `/api/account/admin/platform/deploy/*` | Dedicated global Platform grants, checked per section; writes require fresh non-key auth |
| Web-app deployment rows | `GET /api/edge/webapp/summaries` — each item carries `current_release.source` and `latest_deployment.release`, and the envelope carries a `fleet` block scoped to the listed apps ([shape](../edge/README.md#the-summaries-envelope)) | Human-only (key-backed sessions refused); WebApp `VIEW_PERMS` globally or in at least one group, always intersected with `?group=` |
| Framework version / update | `/api/account/admin/platform/framework[/update]` | `view_platform` to read; `manage_platform` or `admin` to update, fresh non-key auth. Clearing a pin is literal-superuser only |
| Managed-service maintenance | `/api/aws/maintenance/versions`, `/api/aws/maintenance/status`, `/api/aws/maintenance/apply` | `manage_aws` to read; the apply needs `manage_aws` **and** superuser / `manage_platform` / `admin`, fresh non-key auth. See [aws/maintenance](../aws/maintenance.md) |
| Advanced evidence/settings | `/api/account/admin/advanced` (served, but no packaged portal page reads it), `/api/account/admin/advanced/settings` | Dedicated global Advanced grants; settings additionally require literal superuser |
| Security dashboard | `GET /api/incident/incident`, `GET /api/incident/event` | `security` |
| Firewall / IP blocks | `GET/POST /api/incident/ipset` — see [IPSet Bulk Blocking](../security/README.md#ipset-bulk-blocking) | `security` |
| Geofence admin | `GET/POST /api/geo/rules`, `GET/POST /api/geo/allowlist` — see [Geofence Admin](geofence.md) | `security` (or `view_geofence`/`manage_geofence`) |
| Bouncer devices | `GET /api/account/bouncer/device` | `security` or `users` |
| Bot signatures | `GET/POST /api/account/bouncer/bot_signature` | `security` or `users` |
| System logs | `GET /api/logs` | `security` |
| Email / SES | `GET/POST /api/aws/mailbox`, `GET/POST /api/aws/email_template` | `comms` |
| Phone numbers | `GET/POST /api/phonehub/phone` | `comms` |
| SMS | `GET/POST /api/phonehub/sms` | `comms` |
| Push notifications | `GET/POST /api/account/push/config` | `comms` |
| Chat rooms | `GET/POST /api/chat/room` | `comms` |
| Job system | `GET /api/jobs/status`, `GET /api/jobs/health` | `jobs` |
| Job control | `POST /api/jobs/control/*` | `jobs` |
| Metrics | `GET /api/metrics/fetch`, `POST /api/metrics/record` | `metrics` |
| Metrics permissions | `GET/POST /api/metrics/permissions` | `metrics` |
| File management | `GET/POST /api/fileman/manager`, `GET/POST /api/fileman/file` | `files` |
| WebApp key status | `GET /api/edge/webapp/key_status?webapp=<id>` | `view_dns`, `manage_dns`, or `security`, plus object access |
| WebApp key create/rotate | `POST /api/edge/webapp/link_key` | `manage_webapp`, recent interactive auth, plus object access |
| WebApp key revoke | `POST /api/edge/webapp/revoke_key` | `manage_webapp`, recent interactive auth, plus object access |
| WebApp onboarding pre-check | `GET /api/edge/webapp/onboarding/precheck?url=<address>` | Same onboarding authority; interactive only, read-only (no fresh-auth) |
| WebApp onboarding | `/api/edge/webapp/onboarding/{options,create,detail,choose,cancel,workflow}` | `security` or both `manage_webapp` and `manage_dns`, global or exact/inherited group; new group also needs global `manage_groups`/`groups`; actor/origin bound and interactive only |
| WebApp summary v1 | `GET /api/edge/webapp/summary?webapp=<id>` | `view_dns`, `manage_dns`, or `security`, plus object access |
| WebApp deployment history | `GET /api/edge/webapp/deployment?webapp=<id>` | `view_dns`, `manage_dns`, or `security` |
| WebApp rollback | `POST /api/edge/webapp/rollback` | `manage_webapp` plus object access; human-only (CI keys denied), recent interactive auth |
| WebApp take offline | `POST /api/edge/webapp/detach_address` | `manage_webapp` plus object access; human-only, recent interactive auth |
| WebApp health | `GET /api/edge/webapp/health?webapp=<id>` | `view_dns`, `manage_dns`, or `security`, plus object access |
| WebApp serving (read) | `GET /api/edge/webapp/serving?webapp=<id>` | `view_dns`, `manage_dns`, or `security`, plus object access. `serving.pools` and `upstreams` are returned only to a caller who also passes `SAVE_PERMS`; a viewer gets `null` |
| WebApp serving (save) | `POST /api/edge/webapp/serving` | `manage_webapp` plus object access; human-only, recent interactive auth. Body `{webapp, pool?, spa?, certificate?}` — everything else is ignored |
| WebApp dedicated certificate | `POST /api/edge/webapp/certificate` | As above, **plus** manage authority in the group that owns the domain when the address sits on a parent workspace's domain |
| WebApp add/remove route | `POST /api/edge/webapp/add_route`, `POST /api/edge/webapp/remove_route` | As WebApp serving (save). Platform-managed sign-in prefixes are refused |
| Domains and live DNS | `/api/dnsman/domain`, `/api/dnsman/dns*`, `/api/dnsman/registrar/*` | `view_dns` / `manage_dns`; adopt/discover are literal superuser only |
| DNS provider credentials | `/api/dnsman/credential`, `/api/dnsman/credential/link` | `view_dns` / `manage_dns`; secrets are write-only |
| Certificates | `/api/dnsman/certificate`, `/api/dnsman/certificate/request`, `/api/dnsman/certificate/remove-failed` | `view_dns` / `manage_dns`; failed-attempt cleanup is status-gated and the portal never calls material |
| Upstreams | `/api/edge/upstream`, `/api/edge/upstream/declare`, `/api/edge/upstream/retire` | Read by DNS grants; declare/retire are literal platform-admin actions |
| Vhosts and Routes | `/api/edge/vhost`, `/api/edge/route` | `view_dns` / `manage_dns` / `security` |

> **Global grants required for platform-wide endpoints.** Job control/status,
> AWS ops and email admin (`cloudwatch/*`, `s3/bucket`, `email/send`,
> `email/domain[/<id>/onboard|audit|reconcile]`, `email/mailbox`,
> `email/template`, `email/incoming`, `email/sent` — these AWS/SES models are
> platform-global, not per-group), metrics permissions, geofence config
> (`/api/geo/*`), incident health, and cross-tenant user admin
> (`/api/auth/manage/*`, device lookup, device location, login-event reads,
> push send/config-test) are gated on the user's **global** permission grant. A
> permission held only at the group/member level — **or an API key** — does
> **not** authorize them (passing a `group` param does not change this, and a
> group API key cannot substitute a global grant). Grant these on the User, not
> the GroupMember. Genuinely group-scoped endpoints (group/member management,
> per-group webhook secret, ApiKey-federated SMS send) still accept a
> group-scoped grant as before.
>
> **This extends past the decorator-gated list above.** Any plain CRUD
> endpoint backed by a model with no per-group ownership — `/api/user`,
> `/api/system/geoip`, `/api/jobs/job`, `/api/jobs/event`, `/api/jobs/logs`,
> `/api/account/logins`, `/api/account/bouncer/*`, `/api/fileman/rendition` —
> also rejects a group API key by default, even if the key's `permissions`
> dict has the exact permission the model requires. There's no group to
> confine the key's access to, so the model-security layer denies it up
> front. See [API Keys](api_keys.md).

## Secure Settings API (Admin)

The secure settings API is intended for admin portals and configuration consoles.

`BASE_URL`, `MOJO_INSTALLATION_UUID`, `MOJO_INSTALLATION_SLUG`,
`AWS_CLOUDWATCH_ALARM_TOPIC_ARNS`, and `EDGE_EXPECTED_TOPOLOGY` are protected
system keys. Generic settings create/update/rename/delete requests refuse their
rows in every scope for every caller, including superusers. Configure them
through their dedicated owner.

`AWS_CLOUDWATCH_ALARM_TOPIC_ARNS` is the one protected key the runtime also
reads from the deployment file, so the catalog reports
`source: "deployment"` for it when it is configured there with no database row
behind it. The other protected keys stay database-only: a deployment-file value
for them is never effective and is never reported.

The curated
[Admin Settings API](admin_portal/settings.md) adds global-row-only protection
for its five allowlisted overrides, checks both original and target scope during
moves, and preserves the generic endpoint's supported group-scoped rows.

### Endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/settings` | List settings (requires `groups` or `manage_settings`) |
| `POST` | `/api/settings` | Create setting |
| `GET` | `/api/settings/<id>` | Get one setting |
| `POST` | `/api/settings/<id>` | Update setting (its `group` cannot be changed) |
| `DELETE` | `/api/settings/<id>` | Not enabled — returns `403` |

**A setting's group is fixed when it is created.** `POST /api/settings/<id>`
with a `group` or `group_id` that differs from the row's own — null, blank,
zero or another group — is refused and changes nothing, for every caller:
`403` when the caller has no save permission on the destination (including
platform-wide), else `400`.
To move a setting, create it in the new scope; a secret value has to be
entered again because the API never returns it. A create sent with `group`
(or `group_uuid`) lands in that group only: a body that also names a different
`group_id` is refused with `403`.

**One setting per key in each scope.** A `POST /api/settings` for a key that
already exists in that scope returns `400`, and so does a
`POST /api/settings/<id>` that renames `key` onto a taken one. The error says
what to do: "A platform-wide setting named KEY already exists; edit that
setting instead of creating another", or "This group already has a setting
named KEY; …" for a group. Look the setting up with
`GET /api/settings?search=KEY` and update it by id instead.

Legacy holders of these model permissions can read every non-secret Setting
row returned by their scope. The curated catalog adds no confidential mutable
values and does not make this generic read surface more private.

Enforcement-bearing keys registered with a write validator (most `GEOFENCE_*`
keys, plus app-registered keys) reject malformed values with a readable `400`
and are global-only — a group-scoped row for such a key is refused with
`"...is a global-only setting"`, and `is_secret: true` is refused too (a
validated setting cannot be masked). Other keys accept arbitrary values as
before.

`GEOFENCE_TEST_OVERRIDE` and `MOJO_TEST_MODE` are the exception: they are
**conf-file-only** (read from the Django settings file via `get_static`, never
from this API's backing store). `POST /api/settings` will still accept a row
for either key — there's no validator refusing the write — but it has **no
effect**: geofence enforcement and the `X-Mojo-Test-*` header plane never read
it. Don't expose these two as admin-console toggles; they are deploy-time
settings-file values only.

### Create a global setting

```json
POST /api/settings
{
  "key": "WEBHOOK_SECRET",
  "value": "super-secret-value",
  "is_secret": true
}
```

### Create a group-scoped setting

```json
POST /api/settings
{
  "group": 42,
  "key": "WEBAPP_BASE_URL",
  "value": "https://portal.example.com",
  "is_secret": false
}
```

### Response behavior for secrets

When `is_secret=true`, API responses include masked `display_value` (`"******"`). Build UIs to treat secret values as write-only unless the user explicitly replaces them.

### Listing with search

```http
GET /api/settings?search=WEBAPP&sort=key
```

## User MFA Status

The user default graph includes `requires_mfa` and `has_passkey`, so admin portals can display MFA status per user (and per group member, since member lists nest the user object):

```json
{
  "id": 42,
  "username": "alice@example.com",
  "requires_mfa": true,
  "has_passkey": true
}
```

- `requires_mfa` — whether this user must complete MFA at login (superuser-only writable)
- `has_passkey` — whether this user has at least one registered passkey

To enable MFA for a user (superuser only):

```
POST /api/user/<id>
{"requires_mfa": true}
```

## Admin Password Reset

Admins with `manage_users` can reset any user's password without knowing the current one:

```
POST /api/user/<target_id>
{"new_password": "NewPass##123"}
```

No forgot-password email is sent — the password is changed immediately. Password strength validation still applies.

The target is signed out on every device. When an admin sets **their own** password this way, the response carries a `tokens` object beside `data`, and the portal must store that pair or the admin is sent to the sign-in page. See [A new password ends other sessions](authentication.md#a-new-password-ends-other-sessions).

---

## Example: Permission-Aware Frontend

```js
const headers = { Authorization: `Bearer ${token}` };

// Fetch current user to check their permissions
const me = await fetch('/api/user/me', { headers }).then(r => r.json());
const perms = me.data.permissions || {};

// Show/hide admin sections based on category permissions
if (perms.users)    showSection('user-admin');
if (perms.groups)   showSection('group-admin');
if (perms.security) showSection('security-dashboard');
if (perms.comms)    showSection('communications');
if (perms.jobs)     showSection('job-system');
if (perms.metrics)  showSection('metrics-dashboard');
if (perms.files)    showSection('file-manager');

// API calls — the server enforces permissions regardless of UI state
await fetch('/api/user?size=20&sort=-created', { headers });
await fetch('/api/group?size=50&sort=name', { headers });
await fetch('/api/settings?size=100&sort=key', { headers });
```

## Error Handling Contract

Use `status`, `code`, and `error` from the response envelope:

- `401`: not authenticated (login required / expired token)
- `403`: authenticated but missing required permission
- `404`: resource not found

Do not infer permission from UI state alone. Always trust API responses.

## Related References

- [Core Authentication](../core/authentication.md)
- [User API](user.md)
- [Group API](group.md)
- [Account Overview](README.md)
- [Security Dashboard](../security/README.md)
