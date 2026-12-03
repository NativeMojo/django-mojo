# OAuth / Social Login — Django Developer Reference

> **Configure in the Admin:** provider credentials and on/off can be set on the Admin Sign-in page instead of `django.conf` — see [Sign-in Setup](signin_setup.md). A value saved there overrides the deployment file with no restart.

## Overview

OAuth2 social login is built into the framework. The full flow — CSRF state management, provider token exchange, user resolution, and JWT issuance — is handled by the framework. Your project only needs to configure credentials and (optionally) register additional providers.

**Current providers:** `google`, `apple`, `github`, `microsoft`

All four are toggleable auth-config methods (`LOGIN_METHODS` /
`REGISTRATION_METHODS` in `services/auth_config.py`), and the hosted auth pages
render a button for each enabled provider — see [Auth Pages](auth_pages.md).
Google, Apple and GitHub are on by default (`DEFAULT_LOGIN_METHODS` /
`DEFAULT_REGISTRATION_METHODS`); disable them per group via `login.methods` /
`registration.methods`. **Microsoft is off by default**: switch it on from the
Admin Sign-in page, or add `microsoft` to the methods yourself. A group that
sets its own `login.methods` replaces the inherited list wholesale, so such a
group must list `microsoft` itself.

---

## Architecture

```
GET  /api/auth/oauth/<provider>/begin    ->  OAuthProvider.create_state()
                                             OAuthProvider.get_auth_url()

POST /api/auth/oauth/<provider>/complete ->  OAuthProvider.consume_state()    (CSRF check)
                                             OAuthProvider.exchange_code()    (token exchange)
                                             OAuthProvider.get_profile()      (uid + email)
                                             _find_or_create_user()           (auto-link)
                                             jwt_login(request, user)         (issue JWT)
                                             -- or, for a new account on an unconfirmed
                                                email: oauth_pending.start() + emailed code

POST /api/auth/oauth/<provider>/verify_email        -> oauth_pending.verify()   (code check)
                                                       _create_oauth_user()     (create)
                                                       jwt_login(request, user)
POST /api/auth/oauth/<provider>/verify_email/resend -> oauth_pending.resend()   (fresh code)
```

Key files:

| File | Purpose |
|---|---|
| `mojo/apps/account/rest/oauth.py` | REST endpoints + auto-link logic |
| `mojo/apps/account/models/oauth.py` | `OAuthConnection` model |
| `mojo/apps/account/services/oauth/base.py` | `OAuthProvider` base class |
| `mojo/apps/account/services/oauth/google.py` | Google implementation |
| `mojo/apps/account/services/oauth/apple.py` | Apple implementation |
| `mojo/apps/account/services/oauth/github.py` | GitHub implementation |
| `mojo/apps/account/services/oauth/microsoft.py` | Microsoft (Entra ID) implementation |
| `mojo/apps/account/services/oauth/__init__.py` | Provider registry |
| `mojo/apps/account/services/oauth_pending.py` | Sign-ups held for an emailed code (unconfirmed provider email) |

---

## Required Settings

```python
# settings.py

GOOGLE_CLIENT_ID     = "your-client-id.apps.googleusercontent.com"
GOOGLE_CLIENT_SECRET = "your-client-secret"

# Optional: the frontend page the browser lands on after sign-in.
# This is NOT the URL you register with the provider (see below).
OAUTH_REDIRECT_URI = "https://your-app.example.com/auth/oauth/google/complete"
```

Every provider redirects back to the backend, never straight to your page.
Register `https://<login host>/api/auth/oauth/<provider>/callback` in the
provider's console, once for each host your login page is served from. The
callback then sends the browser on to `OAUTH_REDIRECT_URI` (or the
`redirect_uri` the page passed to `/begin`). The Admin Sign-in page lists the
exact callback URLs to register: see [Sign-in Setup](signin_setup.md#provider-consoles).

### Apple Settings

```python
APPLE_CLIENT_ID    = "com.example.web"           # Service ID from Apple Developer portal
APPLE_TEAM_ID      = "ABCD1234EF"                # 10-character Team ID
APPLE_KEY_ID       = "ABCD123456"                # Key ID from the .p8 file
APPLE_PRIVATE_KEY  = "-----BEGIN PRIVATE KEY-----\n..."  # Full PEM content of the .p8 file
```

Apple does not use a static client secret. The framework generates a short-lived ES256 JWT from these four values on every token exchange. The `.p8` private key content should be stored as a multiline string (or loaded from an environment variable) — never committed to source control.

If `OAUTH_REDIRECT_URI` is not set, the server builds it from the request `Origin` header as `<origin>/auth/oauth/<provider>/complete`. This works for single-origin SPAs but is less reliable for server-rendered or multi-origin setups — prefer the explicit setting in production. `OAUTH_REDIRECT_URI` may itself be a custom-scheme deep link; because it is an operator-configured value it is treated as vetted, so the [callback bounce](#the-callback-bounce) will emit its scheme even without an `ALLOWED_REDIRECT_URLS` entry.

### GitHub Settings

```python
GITHUB_CLIENT_ID     = "your-github-oauth-app-client-id"
GITHUB_CLIENT_SECRET = "your-github-oauth-app-client-secret"
```

The email always comes from `GET /user/emails`: the provider takes the primary, verified address. The `email` on `/user` is the public profile address, which GitHub does not mark verified, so it is never used (#12571). The list is paginated, so the provider asks for 100 per page and follows GitHub's `Link` "next" pages on `api.github.com` (up to 10) until it finds that address; a failed page refuses the sign-in. Reading the list needs the `user:email` scope (or the broader `user` scope), and the default `read:user user:email` includes it. **A site that sets `GITHUB_SCOPES` with neither `user:email` nor `user` has every GitHub sign-in refused**, as is a GitHub account with no primary verified address.

| Setting | Default | Purpose |
|---|---|---|
| `GITHUB_CLIENT_ID` | — | OAuth App client ID from GitHub Developer Settings |
| `GITHUB_CLIENT_SECRET` | — | OAuth App client secret |
| `GITHUB_SCOPES` | `"read:user user:email"` | OAuth scopes requested from GitHub; must keep `user:email` (or `user`) |

### Microsoft Settings

```python
MICROSOFT_CLIENT_ID     = "6731de76-14a6-49ae-97bc-6eba6914391e"  # Application (client) ID
MICROSOFT_CLIENT_SECRET = "your-client-secret-value"              # the secret's Value, not its ID
MICROSOFT_TENANT        = "common"                                # see below
```

| Setting | Default | Purpose |
|---|---|---|
| `MICROSOFT_CLIENT_ID` | — | Application (client) ID of the Entra app registration (a GUID) |
| `MICROSOFT_CLIENT_SECRET` | — | Client secret **Value** |
| `MICROSOFT_TENANT` | `"common"` | Who may sign in: `common` (personal and work or school accounts), `organizations` (work or school only), `consumers` (personal only), or one tenant's GUID |
| `MICROSOFT_SCOPES` | `"openid profile email"` | Scopes; no `offline_access` and no Graph scope are needed |
| `MICROSOFT_CLIENT_SECRET_EXPIRES` | — | `YYYY-MM-DD`; only feeds the Sign-in card's expiry notices |

A first Microsoft sign-in with no email at all is always refused (see
[Email trust for Microsoft](#email-trust)). The old
`MICROSOFT_REQUIRE_EMAIL` setting was removed in #12255: a leftover value,
`False` included, is ignored.

Register the app in the [Microsoft Entra admin center](https://entra.microsoft.com/)
(App registrations):

- choose the supported account types to match `MICROSOFT_TENANT`;
- add a **Web** platform redirect URI for each callback URL the Sign-in card
  shows (`https://<login host>/api/auth/oauth/microsoft/callback`);
- under Token configuration add the optional ID-token claims `email` and
  `xms_edov`;
- create a client secret and copy its Value. Microsoft caps a secret at 24
  months and recommends under 12 ([add credentials](https://learn.microsoft.com/en-us/entra/identity-platform/how-to-add-credentials));
  record the expiry date on the card so it can warn you, and rotate it before
  then.

The callback host is the origin of the page that starts sign-in
(`rest/oauth.py` `_get_origin`). Behind a TLS-terminating proxy set
`SECURE_PROXY_SSL_HEADER`, or the callback is built as `http://` and Entra
rejects it.

How the provider works:

- Authorization code flow on the v2.0 endpoints of
  `https://login.microsoftonline.com/<tenant>`, with PKCE (S256), an OIDC
  `nonce`, `response_mode=query` and `prompt=select_account`. The PKCE
  verifier and the nonce live only in the server-side state record; the
  browser sees only the opaque `state`.
- **Identity is the ID token, validated in full** before anything is trusted:
  RS256 only, signature against the tenant's published keys (cached in Redis
  for 24 hours, re-fetched at most once per 5 minutes for an unknown `kid`),
  `aud`, `exp`, `nbf` and `iat` with 60 seconds of leeway, the `nonce`, a
  lower-case GUID `tid`, `iss` equal to
  `https://login.microsoftonline.com/<tid>/v2.0`, the signing key's own
  `issuer` matching that `iss`, and the tenant policy above. Any failure is a
  `401` with "Microsoft sign-in could not be verified"; the reason goes to the
  log only. There is no Graph or UserInfo call.
- `provider_uid` is `<tid>:<oid>`, not `sub` (`sub` is pairwise per client ID,
  so a new app registration would orphan every connection). A guest in another
  tenant is a separate identity by design.
- Certificate credentials are not supported yet; use a client secret.

### Optional Settings

| Setting | Default | Purpose |
|---|---|---|
| `GOOGLE_SCOPES` | `"openid email profile"` | OAuth scopes requested from Google. Keep `email`: without it Google sends no email and every Google sign-in is refused (`401`) |
| `OAUTH_STATE_TTL` | `600` | Seconds a CSRF state token is valid (Redis-backed) |
| `ALLOWED_REDIRECT_URLS` | `[]` | Allowlist for per-request `redirect_uri` (see below) |

---

## Per-Request redirect_uri

For multi-app deployments (a portal and a marketing site, say) where each frontend has its own callback URL, the `begin` endpoint accepts an optional `redirect_uri` query parameter.

```
GET /api/auth/oauth/google/begin?redirect_uri=https://portal.example.com/auth/callback
```

### Allowlist Configuration

A `redirect_uri` is matched as a **URL**, not as a string prefix. If no allowlist is configured and a `redirect_uri` is provided, the request returns `400`.

The allowlist has **two** sources, matched **separately** at validation time (a
match in either admits the URL). They are matched under distinct sources so an
unusable entry is attributed to the right party — see
[Redirect allowlist incidents](#redirect-allowlist-incidents).

**Project-wide allowlist** (`settings.py`):

```python
ALLOWED_REDIRECT_URLS = [
    "https://portal.example.com/",
    "https://tenant-a.example.com/",
]
```

**Per-group allowlist** (`Group.metadata["allowed_redirect_urls"]`):

```python
group.metadata["allowed_redirect_urls"] = [
    "https://tenant-b.example.com/",
]
group.save()
```

The group list is read with `get_metadata_value()`, which traverses the parent
chain — so a child group inherits whatever its ancestors registered, and a
tenant with a group tree configures its landing origin once, at the top. The
group consulted is the one this request resolved (`?group=<id>` /
`?group_uuid=<uuid>`); with no group context, only the project-wide list
applies. See [The per-group source](#the-per-group-source) for what that means
and why it is kept.

### Matching rules

An `http(s)` entry admits a `redirect_uri` when **all four** hold. This is the
same matcher the auth-handoff destination allowlist uses
(`mojo/apps/account/services/redirect_allowlist.py`), with wildcards turned off.
Custom schemes — mobile deep links — have their own narrower rules; see
[Custom URL schemes](#custom-url-schemes-mobile-deep-links) below.

1. **Scheme** — `http` or `https` on both, and the *same* one. An `https://`
   entry never admits an `http://` landing URL; the OAuth `code` and `state`
   would otherwise travel in cleartext.
2. **Host** — equal after case-folding. `https://APP.Example.com/x` matches an
   entry of `https://app.example.com` (hosts are case-insensitive per RFC 3986);
   `https://app.example.com.evil.tld/` does not.
3. **Port** — equal, with the scheme default filled in when absent. So
   `https://app.example.com` and `https://app.example.com:443` are the same
   origin, and `https://app.example.com:8443` is a different one.
4. **Path** — the entry path, or a path underneath it terminating on a segment
   boundary. `/app` admits `/app` and `/app/inner`, and refuses `/application`.
   An entry ending in `/` admits every path on that host.
5. **No dot segments** — a `redirect_uri` (or an entry) whose path carries a `.`
   or `..` segment, in any `%2e` spelling, is **refused outright** rather than
   normalized. A browser resolves those segments before it issues the request,
   so admitting `…/callback/../../x` under an entry of `…/callback` would land
   the OAuth `code` off the prefix — degrading the segment-bounded rule above to
   host-only matching. `%2f`-encoded slashes and double-encoded `%252e` are
   deliberately *not* dot segments (a browser resolves neither) and still match.

Query and fragment are ignored on **both** sides. A `redirect_uri` may therefore
carry its own query (e.g. an app passing `?redirect=/workspaces/` through the
login page) — and so, less usefully, may an entry, where it is simply dead
weight. The full URI — query included — is stored as `frontend_uri` and
reproduced when the callback bounces the browser back: the callback merges its
`code`/`state` (and any `group_uuid`) into the existing query with `&` rather
than appending a second `?`. This is what lets a `?redirect=` target survive the
OAuth round-trip. (The bundled `mojo-auth.js` cooperates: when no explicit
callback URL is given, its default return URL keeps the current page's query
string — minus any stale `code`/`state` — and strips only the hash.)

Against an entry of `https://app.example.com`:

| `redirect_uri` | Result |
|---|---|
| `https://app.example.com/callback` | admitted |
| `https://APP.Example.com/callback` | admitted — hosts are case-insensitive |
| `https://app.example.com:443/x` | admitted — explicit default port |
| `https://app.example.com/x?to=%2Fhome` | admitted — the query is not matched |
| `https://app.example.com/v1.2/callback` | admitted — dots inside a label are not a `.`/`..` segment |
| `https://app.example.com/callback/../../x` | **refused** — a `..` path segment resolves out of the prefix before the request |
| `https://app.example.com.evil.tld/` | **refused** — a different host that merely begins with the entry |
| `https://app.example.com@evil.tld/` | **refused** — userinfo; the real host is `evil.tld` |
| `https://evil.tld\@app.example.com/` | **refused** — backslash; a browser reads the host as `evil.tld` |
| `https://app.example.com%2Eevil.tld/` | **refused** — percent-encoded host separator |
| `https://app.example.com./` | **refused** — the trailing dot is not normalized away |
| `https://app.example.com:8443/x` | **refused** — different port |
| `http://app.example.com/x` | **refused** — no scheme downgrade |
| `//app.example.com/x` | **refused** — no scheme to compare |

Two further rules:

- **List IDN hosts in punycode** (`https://xn--80ak6aa92e.example/`). A unicode
  host is refused rather than guessed at, along with bracketed IPv6 literals —
  a host this deployment cannot read the same way a browser does is not a host
  it should be sending tokens to.
- **Wildcards are not supported here.** A `*.example.com` entry is skipped as
  unusable, with a log line naming it. (`AUTH_HANDOFF_ALLOWED_URLS` *does*
  support `*.`; this list deliberately does not — see the CHANGELOG entry.)

Entries that cannot be parsed as an absolute URL — `""`, `"h"`, `"/relative"` —
are skipped with a warning and can never match anything. Under the prefix test
they replaced, an entry of `"h"` admitted every `http(s)://` URL in existence. An
entry whose own path carries a `.`/`..` segment is dropped the same way, so
`https://app.example.com/oauth/callback/../..` matches nothing (it would
otherwise degrade to host-only matching once a browser resolved it).

### Custom URL schemes (mobile deep links)

An entry may name a custom scheme, so a native app can complete OAuth on its own
deep link:

```python
ALLOWED_REDIRECT_URLS = [
    "https://portal.example.com/",
    "myapp://callback",              # the app's registered deep link
    "com.example.app:/oauth",        # the reverse-DNS form, empty authority
]
```

A custom-scheme URL is **not** a web origin, so none of the four rules above
apply to it. It matches when all three hold:

1. **Scheme** — equal after case-folding, and *not* `http`/`https`. Schemes are
   compared before anything else, so a custom-scheme entry can never admit an
   `http(s)` URL and an `http(s)` entry can never admit a deep link.
2. **Authority** — equal after case-folding, compared **byte-for-byte**. There
   is no default-port logic (a custom scheme has no default port) and no
   hostname rules (the authority is a label the app registered with the OS, not
   a DNS name). Byte comparison is also what makes the web confusables inert
   here: `myapp://evil@callback` is simply a *different authority*, not a
   rewriting of `callback`.
3. **Path** — the same segment-bounded prefix rule as above. `myapp://callback`
   (path `/`) admits every path under that authority; `myapp://callback/oauth`
   admits `/oauth` and `/oauth/done` but not `/oauthdone`.

Query and fragment are ignored, exactly as for `http(s)`, and the backslash
guard applies to every scheme.

`com.example.app:/oauth` and `com.example.app:///oauth` are the **same value** —
both parse to an empty authority with the path `/oauth`. An empty authority is a
real value, not a wildcard: it never equals `callback`.

Refused, fail-closed:

| Entry or `redirect_uri` | Why |
|---|---|
| `myapp:callback`, `mailto:a@b` | the opaque form — no `//` and no leading `/`, so there is no way to tell an authority from a path |
| `myapp:`, `myapp://` | neither authority nor path; as an entry it would authorize a whole scheme |
| `javascript:…`, `data:…`, `vbscript:…` | a navigation sink, never a destination — refused even if an operator lists one |
| `myapp://callback/../..`, `myapp://callback/%2e%2e/x` | a `.`/`..` path segment (any `%2e` spelling) — refused on every scheme, and a dot-segment deep-link entry is unusable |
| `myapp://*.callback` | `*.` is not a wildcard here; it is an authority nothing equals |

The same rules apply to `AUTH_HANDOFF_ALLOWED_URLS`, since the two lists share
one matcher. That is intended — a per-list scheme policy is exactly the drift
the shared implementation exists to prevent. A handoff code is a bearer
credential, so treat a deep-link handoff entry with the same care as a web one:
the OS decides which installed app receives that scheme.

#### The callback bounce

**Bouncer admits the provider's return on the OAuth state.** Browsers drop the
`SameSite=Lax` Bouncer pass across Apple's cross-site POST even when the last hop
starts from our own page, so `/begin` — called by the visitor's own login page,
a same-origin request that carries the pass — records `bouncer_pass` (the
caller's /24 IP prefix) in the OAuth state. The gated `/auth?code=…&state=…`
landing is admitted when that live, unconsumed state carries a pass from the
same network (`hosted_gate.oauth_return_passed`); a state minted without a pass
is challenged as before, and the challenge keeps `code`/`state` so passing it
still completes the sign-in. Bouncer restrictions (blocked/recovery) still apply.

**A form_post return (Apple) is bounced from our own origin, not 302'd.** Apple
comes back with a cross-site form POST. A 302 answering that POST lands on the
frontend without its `SameSite=Lax` cookies (Lax rides cross-site GETs, not
POSTs), so a Bouncer-gated `/auth` treated the visitor as new, challenged, and
dropped `code`/`state`. A POST `/callback` whose landing is `http(s)` therefore
returns a tiny no-script page (`meta refresh`, `no-store`, `no-referrer`,
`default-src 'none'`) that forwards to the same URL — a same-site navigation,
so the cookies ride along. GET returns (Google, GitHub) and custom-scheme deep
links keep the plain 302 below.


Admitting a deep link at `/begin` is only half the flow — the browser still has
to *land* on it. After the provider redirects to `/callback`, the server 302s the
browser to the `frontend_uri` with `code`/`state` appended, and that redirect
must carry the custom scheme. Django's stock redirect refuses any scheme outside
`http`/`https`/`ftp`, so the bounce is widened deliberately and narrowly:

- The bounce always permits `http(s)`. It permits **exactly one** custom scheme
  on top — the one recorded in the OAuth state at `/begin` time, and only when
  re-parsing the final `Location` URL yields that same scheme.
- The recorded scheme is trusted only when it came from a vetted provenance: the
  caller's `redirect_uri` cleared the allowlist (`ALLOWED_REDIRECT_URLS` plus the
  group source), **or** the `frontend_uri` byte-equals the deployment's own
  `OAUTH_REDIRECT_URI`. An **Origin-derived** landing — the default when no
  `redirect_uri` is passed, built from the unvalidated `Origin` header — is never
  trusted, so its scheme never widens the bounce.
- A **pre-upgrade state** (minted before this behavior existed, so carrying no
  recorded scheme) bounces `http(s)`-only. Deep-link logins in flight at upgrade
  time fail for at most `OAUTH_STATE_TTL` (default 600s), after which every state
  is a new one that carries the scheme.
- Anything else — an unrecorded or mismatched scheme, a URL Django still refuses —
  returns a **400 `Cannot return to the redirect_uri in this OAuth state`**
  rather than the 500 a raw `DisallowedRedirect` would produce. `http(s)` landings
  are byte-for-byte unaffected: they record no scheme and bounce exactly as before.

### The per-group source

`Group.metadata["allowed_redirect_urls"]` exists so a white-label tenant can
self-serve the origin its own login page lands on, without a deploy of the
platform. Two properties of it are worth stating plainly, because they are
deliberate and were decided with eyes open:

- Plain `metadata` is writable by any holder of `manage_group` on that group
  (only `metadata["protected"]` is gated by `PROTECTED_JSON_PERMS`), so the
  value is **tenant-writable**.
- `begin` is a public endpoint, and the caller — including an anonymous one —
  picks which group applies by passing `?group=<id>` / `?group_uuid=<uuid>`, so
  the list that applies is **caller-selectable**.

Together those mean a tenant can authorize an OAuth landing origin and any
caller can select that tenant's list. That residual risk is accepted. What
bounds it is the matcher: entries from *both* sources go through the same
parsed-URL match, so an entry authorizes the **exact host it names** and nothing
that merely begins with it. A tenant blesses an origin it already controls; it
cannot reach a neighbour's. Domain verification, moving the key under
`metadata["protected"]`, and scoping the read to group members were each
considered and declined — the last is not even available on a public endpoint
whose whole purpose is a signed-out white-label login page.

The two sources are matched separately, never substituted: the project-wide list
is checked first, and the group's entries are checked on their own when a group
resolved and the deployment list did not match. Matching them apart (rather than
concatenating into one list) is what lets a broken deployment entry and a broken
tenant entry file *different* incident categories — the tenant list is
low-trust, so its junk must not drive the operator's category.
`ALLOWED_REDIRECT_URLS` itself is read through `settings.get`, so it may be set
in `settings.py` **or** as a global `Setting` row:

```python
from mojo.apps.account.models.setting import Setting
Setting.set("ALLOWED_REDIRECT_URLS",
            '["https://portal.example.com/", "https://tenant-a.example.com/"]')
```

A `Setting` row holds text, so the value is read with `kind="list"`: a JSON
array (above) and a comma-separated string (`"https://a.example/,https://b.example/"`)
both work. A **group-scoped** `Setting` row is never consulted for this key —
per-group entries live in group metadata, not in a scoped setting.

The group value is coerced with the SAME `kind="list"` rules the deployment
setting gets, through `redirect_allowlist.coerce_entries` — `metadata` is a
free-form JSONField, so it may hold any of these shapes, but a **JSON array is
the only one worth writing**:

| `metadata["allowed_redirect_urls"]` | Coerces to | Note |
|---|---|---|
| `["https://a.example/", "https://b.example/"]` | those two entries | write this |
| `"https://a.example/"` | the one entry it spells | a bare string is accepted |
| `"https://a.example/,https://b.example/"` | both entries | comma-split; use an array if a URL itself contains a comma |
| `'["https://a.example/"]'` (a JSON-array *string*) | that array | a text value is parsed as JSON |
| `5`, `true`, `1.5` | *nothing* — dropped as an unusable source | files a level-1 tenant incident |
| `{"https://a.example/": true}` | *nothing* — an object's KEYS are **not** entries | the narrowing; write a list |
| `null`, `""`, `[]`, `{}` | *nothing*, silently | indistinguishable from unset |

Two consequences are worth stating, because both were live bugs before the
coercion:

- **A dict no longer leaks its keys.** The value used to be read with a bare
  `list(value)`, which on an object yields its KEYS — so
  `{"https://a.example/": true}` accidentally allowlisted that host. It now
  contributes nothing; write a JSON array.
- **A non-list value no longer 500s `begin`.** A number or bool used to reach
  `list(value)` and raise `TypeError` on this public endpoint (a 500 drivable by
  one anonymous request); it is now dropped as an unusable source and the request
  validates against the deployment list as if no group were named.

Because `get_metadata_value()` returns the **first** hit walking UP the parent
chain, a child group's own `allowed_redirect_urls` **shadows** an ancestor's — a
broken value on the child hides a good list on the parent. Fix the value on the
group that actually carries it, not an ancestor.

The bundled hosted auth pages do not exercise this path: `mojo-auth.js` folds
the page's query string *inside* the encoded `redirect_uri`, so `group_uuid`
never becomes a top-level parameter on `begin` and no group is resolved there.
The per-group list is for a custom frontend that deliberately passes group
context.

### Security

- The validated `redirect_uri` is stored in the Redis state token (single-use, TTL-bound).
- The `complete` endpoint retrieves it from the state — the client never re-sends it.
- This prevents an attacker from substituting a different `redirect_uri` in the callback.
- The match compares scheme, host, port and path, so the query part of a
  `frontend_uri` is **not** validated. That is why the callback strips any
  `code`/`state`/`group_uuid` the caller smuggled into that query before
  appending the server's own — otherwise a duplicate `?code=` placed first would
  shadow the real value (`URLSearchParams.get()` returns the first match) and
  sabotage the victim's login. Tightening the host match did not retire that
  strip; an allowlisted URL can still carry any query at all.

### Redirect allowlist incidents

The allowlist check runs on the public, unauthenticated `/begin`. Its two
diagnostics — an unusable allowlist entry, and a refused `redirect_uri` — used to
be `logit.warning` lines. Both were **attacker-amplifiable**: the tenant list is
`manage_group`-writable and `request.group` is anonymously selectable, and every
refused request wrote a line. They now file through
[`incident.report_event_suppressed`](../logging/incidents.md#rate-limited-reporting--report_event_suppressed)
— Redis-suppressed, budgeted, never-raising.

| Category | Level | Suppression key | Window | Budget | On Redis outage | When |
|---|---|---|---|---|---|---|
| `auth:redirect_allowlist_unusable_entry` | 3 | source name (`ALLOWED_REDIRECT_URLS`, `AUTH_HANDOFF_ALLOWED_URLS`) | 1h | none | **fail-open** (file unsuppressed) | A **deployment** allowlist entry can never match — an operator config bug. |
| `auth:redirect_allowlist_tenant_entry_unusable` | 1 | `group:<pk>` | 1h | 25 groups/h | **fail-closed** (drop) | A **tenant** `metadata["allowed_redirect_urls"]` entry can never match. Low-trust provenance, so budgeted and fail-closed. |
| `auth:oauth_redirect_refused` | 3 | refused host | 1h | 50 hosts/h | **fail-closed** (drop) | A `redirect_uri` matched no source — a probe or a misconfigured client. The host is the unit an operator would allowlist or block. |

The unusable-entry category is **shared** with the auth-handoff allowlist: because
one matcher backs both `ALLOWED_REDIRECT_URLS` and `AUTH_HANDOFF_ALLOWED_URLS`, a
broken `AUTH_HANDOFF_ALLOWED_URLS` entry files the same operator category — an
unusable handoff entry is equally a deployment bug.

**Tuning the noise with a RuleSet.** These are `report_event`-backed events, so a
`RuleSet` with `handler="ignore"` on the category stops them from becoming
incidents or notifications:

```python
from mojo.apps.incident.models import RuleSet
RuleSet.objects.create(
    name="Ignore tenant redirect junk",
    category="auth:redirect_allowlist_tenant_entry_unusable",
    handler="ignore")
```

> `handler="ignore"` stops incident creation and notifications, but **not** the
> Event row itself — the row is saved *before* `publish()` runs the rule engine.
> What actually bounds the number of rows is the in-code `window`/`budget` above,
> not the RuleSet. Use `ignore` to quiet a category you have decided to tolerate,
> not as the mechanism that stops a flood.

---

## OAuthConnection Model

```python
# mojo/apps/account/models/oauth.py

class OAuthConnection(MojoSecrets, MojoModel):
    user         = ForeignKey(User, related_name="oauth_connections")
    provider     = CharField(max_length=32)      # e.g. "google"
    provider_uid = CharField(max_length=255)     # provider's stable user ID (e.g. Google "sub")
    email        = EmailField(null=True)         # email as reported by provider at link time
    is_active    = BooleanField(default=True)
    created      = DateTimeField(auto_now_add=True)
    modified     = DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("provider", "provider_uid")]
```

Access/refresh tokens from the provider are stored encrypted in `mojo_secrets` (via `MojoSecrets`). They are refreshed on every successful OAuth login. They are never exposed in REST graphs.

**One connection per (user, provider) pair.** A user who has connected Google once will always reuse that connection on subsequent logins.

**`is_active=False` means an administrator switched the connection off**
(#12573). Only a `manage_users` / `users` admin can set it, through the REST
save; no framework code writes it. A switched-off connection never signs anyone
in (path 1 below), and its owner cannot unlink it: the owner's `DELETE` gets
`403` with "This sign-in method was turned off by an administrator. Ask your
administrator to remove it." (`OAUTH_CONNECTION_INACTIVE_UNLINK_MESSAGE`).
Otherwise the owner could delete it and the next sign-in would re-link the
identity through path 2 as a fresh, active row. An admin switches it back on or
deletes it. Unlink and account anonymisation delete
the row rather than switching it off.

### REST Permissions

`OAuthConnection` exposes a REST endpoint via `MojoModel`:

- **View:** `owner` (the connected user), `manage_users`, or the combined `users` term
- **Save/Delete:** `manage_users` or the combined `users` term (it includes `manage_users` by definition). `is_active` is the one field an admin may save; the identity fields and tokens are `NO_SAVE_FIELDS`.
- `mojo_secrets` is always excluded from REST output (`NO_SHOW_FIELDS`)

---

## Auto-Link Logic

`_find_or_create_user(provider_name, profile)` resolves which account to use, in priority order:

1. **Existing `OAuthConnection`** for this `(provider, provider_uid)` → return that user, **if the connection is switched on and the email matches** (see [Linked sign-in: the email must match](#linked-sign-in-the-email-must-match)). A switched-off connection (`is_active=False`) is refused here and never falls through to paths 2 and 3, so no second connection is made for the same identity.
2. **Existing `User` with matching email** → create a new `OAuthConnection` linking this provider to that user
3. **No match** → create a new `User` + `OAuthConnection`

Path 3 is refused when `OAUTH_ALLOW_REGISTRATION` is off, or when the state
names a group (`begin` was called with `group_uuid`) whose resolved auth config
has `registration.enabled` false or leaves the provider out of
`registration.methods` — the same rules password sign-up follows. When it runs
under a group, the new user is added to that group and `USER_REGISTERED_HANDLER`
receives it as `group` (with no group, `group=None` and no membership). Paths 1
and 2 are never gated, so an existing account or an invited person (who already
has a `User`) still signs in. The hosted auth pages always pass their group to
`begin`.

A sign-in with **no email** is refused for every provider except Microsoft,
at two layers:

- **The provider.** Google, Apple and GitHub raise in `get_profile` when the
  profile has no email, and `complete` turns that into `401` with the
  provider's own message (for example "Google did not return an email
  address"). This runs before account resolution, so it refuses an
  already-linked identity too.
- **Account resolution.** `_find_or_create_user` refuses an empty email after
  path 1 and before paths 2 and 3, so nothing is looked up, linked or created:
  `401` with "Your sign-in provider did not give us an email address, so we
  can't sign you in with it. Sign in another way." (`OAUTH_NO_EMAIL_MESSAGE`).
  This covers a provider (for example a project's own) that does not refuse
  itself. An already-linked identity with no email is refused in path 1
  instead, with `403` (below).

### Linked sign-in: the email must match

Path 1 does not trust the connection alone (#12569, Ian's rule: OAuth must
supply the email, and it must match the account's email).
`_assert_linked_email` runs before the linked user is returned, so a refusal
writes nothing: no session, no provider tokens, no change to the account or
connection.

| Case | Result |
|---|---|
| The connection is switched off (`is_active=False`), whatever the email | **Refused** first, with its own message (below), before any email check, so nothing is adopted or refreshed |
| Provider email equals `User.email` (trimmed, lowercased), confirmed by the provider (`email_verified` True or absent) **or** by us (`User.is_email_verified`) | Signs in; `OAuthConnection.email` is refreshed to the provider email |
| Provider sends no email | **Refused** |
| Provider email differs from `User.email` | **Refused** |
| Same email, the provider says unverified, and `is_email_verified` is False | **Refused** |
| The account has no email; the provider email is confirmed by the provider and no other account uses it | **Adopted**: saved on the account as verified, then signs in (Ian's D1, "Adopt") |
| The account has no email; the provider email is missing, unconfirmed, or another account's | **Refused** |
| The account has no email and is disabled | Nothing is adopted; `/complete` then refuses it as disabled |

Adoption locks the account row and re-reads it before saving
(`_adopt_linked_email`). If another request gave the account an email since
the connection was loaded, nothing is written and the sign-in is checked
against that email like any other.

A switched-off connection gets `403` with "This sign-in method has been turned
off for your account. Sign in another way, or ask your administrator for help."
(`OAUTH_CONNECTION_INACTIVE_MESSAGE`) and one `oauth:connection_inactive`
incident (level 5). It runs before `/complete`'s disabled-account check, so a
switched-off connection on a disabled account gets this message (#12573).

Every email refusal is `403` with one message that names neither email
(`LINKED_EMAIL_MISMATCH_MESSAGE`): "The email on your sign-in provider account
doesn't match the email on your account here, so we can't sign you in with it.
Sign in another way, or ask your administrator for help." It also records one
`oauth:email_mismatch` incident (level 5) on the user, naming the account by
id, the provider and the case, but no address (a username may be an email). It is not in `AUTH_FAILURE_CATEGORIES`. There is no
setting to turn the check off.

Our own proof counts so that accounts whose email we verified (for example a
Microsoft sign-up finished with the emailed code under #12255, which Microsoft
keeps reporting as unverified) still sign in. The connection's `provider_uid`
already binds the identity, so this opens nothing new. A person who changed
their email at the provider or here is refused until the two match again;
they sign in another way and align the emails.

Microsoft's no-email case is refused in path 3 with its own message (see
[Email trust for Microsoft](#email-trust)).

How far the email is trusted depends on the provider's own verified signal;
see [Email trust](#email-trust). An unverified email never links to an
existing account and never marks one verified.

### Email Verification on Auto-Link

When the provider verified the email (see [Email trust](#email-trust)), the framework guarantees `is_email_verified=True` on the resolved user:

- **Path 1 (existing connection):** no change to `is_email_verified` — the user was already verified when they first connected
- **Path 2 (email match):** if `is_email_verified` is currently `False`, it is set to `True` and saved — the provider has confirmed ownership of the address
- **Path 3 (new user):** `is_email_verified` is set to `True` at account creation time

This means a user who has never clicked a verification email will be automatically marked verified the first time they log in via OAuth with a provider-verified email. This is intentional: the provider's confirmation is considered equivalent to email link verification. An email the provider did **not** verify never reaches path 2 or a direct path 3: a match is refused, and a new sign-up is held for our own emailed code (see [Held sign-up](#held-sign-up-unconfirmed-email)).

**`is_email_verified` is a `SUPERUSER_ONLY_FIELDS` write.** It cannot be cleared by a normal REST update. The only code paths that set it are internal (token flows, OAuth, magic login).

### Email trust

Every built-in provider sets the profile's `email_verified` from its own signal
(#12571; #8971 for Google). `claim_is_true()` in `services/oauth/base.py` reads
a claim: `true` or the string `"true"` is verified; `false`, `"false"` or an
absent claim is not.

| Provider | Signal | Verified when |
|---|---|---|
| Google | userinfo `email_verified` | the claim is `true` or `"true"` |
| Apple | ID token `email_verified` | the claim is `true` or `"true"` (Apple's private relay addresses included) |
| GitHub | `GET /user/emails` | always: only the primary, verified address is used; with none, the sign-in is refused |
| Microsoft | ID token `xms_edov` | the claim is `true` |
| A project's own provider | `email_verified` in its profile, if set | the key is absent (old rule: trusted), or `True` |

Microsoft can report an email it never verified (a work tenant's admin can type
any address on a user), so its email is trusted only when the validated ID
token says `xms_edov: true`. Google's own guide notes that a verified Google
address may since have changed hands; it is still the best signal Google gives,
and nothing treats it as more than that.

The same rules apply to every built-in provider. The no-email row is
Microsoft's; the other providers refuse a missing email earlier, with `401`
(see [Auto-Link Logic](#auto-link-logic)).

| Case | Result |
|---|---|
| Existing connection (Microsoft: `tid:oid`) | Signs in only when the email matches the account (see [Linked sign-in](#linked-sign-in-the-email-must-match)) |
| Verified email matches a user | Links to it and sets `is_email_verified=True` |
| Verified email, no match | New user with that email, `is_email_verified=True` |
| Unverified email matches a user | **Refused** (`403`, "An account already uses this email. Sign in with your existing method.") — nothing is created |
| Unverified email, no match | **Held for our own email code** — nothing is created; `complete` answers `email_verification_required` and emails a 6-digit code (see [Held sign-up](#held-sign-up-unconfirmed-email)) |
| No email, no match | **Refused** (`403`, "Your Microsoft account has no email address, so we can't sign you in with it. Ask your administrator to add an email address to your Microsoft account, then try again, or sign in another way.", `MICROSOFT_NO_EMAIL_MESSAGE`) — nothing is created |

Why an unverified address is never written to a user before proof: magic login
and forgot-password find users by email. If a new account held an unverified
`victim@example.com`, the real owner could later reach an account whose
provider connection belongs to someone else. So the sign-up is held until a
code sent to that address comes back, and only then is the account created,
with the address marked verified.

Why no email is always refused: a profile with no email can never match an
existing account, so a person whose Entra user has an empty **Email** property
would land in a brand-new, empty account with none of their groups, and that
account would hold the Microsoft link for every later sign-in. The registration
refusals (`OAUTH_ALLOW_REGISTRATION`, the group's `registration.enabled` and
`registration.methods`) are
checked first. A returning user with an existing connection is decided by
[the linked-sign-in email check](#linked-sign-in-the-email-must-match).
**Admin fix:** set the user's **Email** property in the Microsoft Entra admin
center (Users → the user → Properties → Contact information), then sign in
again; a verified email then links to the existing account. There is no
setting for email-less accounts: Ian's decision on #12255 removed
`MICROSOFT_REQUIRE_EMAIL`, and a leftover value (in the settings file or as a
global `Setting` row) is ignored. A deployment that had set it to `False` now
refuses those sign-ups. Existing email-less Microsoft accounts made before
#12255 adopt a Microsoft-verified email on their next sign-in if nobody else
uses it, and are refused otherwise (#12569). The
post-credential geofence check (`_lookup_known_user`) also ignores an
unverified email, so it cannot borrow another account's `bypass_geofence`.

Whether personal Microsoft accounts carry `xms_edov` is not documented by
Microsoft. If they do not, a personal user's first sign-in goes through the
held sign-up below, and they cannot link to an existing local account by email.

### Held sign-up (unconfirmed email)

`_find_or_create_user` raises the module-private `_EmailProofRequired` in path 3
when the email is present but unverified, after the registration gates and the
no-email refusal. `on_oauth_complete` catches it and calls `_start_email_proof`:

1. `oauth_pending.start(provider, profile, state_data, ip)` holds the sign-up
   in Redis under the identity key `oauth:pending:uid:<provider>:<uid>`
   (`token`, `provider`, `uid`, `email`, the names, `group_uuid`,
   `frontend_uri`, `ip`, `ts`, `code`), with the lifetime
   `EMAIL_VERIFY_CODE_TTL` (600 s). `oauth:pending:<token>` only points to the
   identity. A token is live only while the identity's record still names it,
   so there is one live sign-up per identity: a new start overwrites the record
   and the older token stops resolving. Every change to the record is one
   atomic step on that single key (a `SET`, or a compare-and-set or
   compare-and-delete script on the exact value the request read), so a
   request that lost a race changes nothing, and it works on Redis Cluster.
   Provider access and refresh tokens are not held; the next sign-in stores
   them.
2. The code goes to the address with the `oauth_email_verify_code` template,
   from the system default mailbox with `allow_unverified=True` (no user exists
   yet). The email says someone is creating an account with the provider
   (Google, Apple, GitHub or Microsoft) using this address, and never to share
   the code.
3. `complete` answers without tokens:

```json
{"status": true, "data": {"email_verification_required": true,
  "pending_token": "<32 hex>", "email": "j***@example.com",
  "expires_in": 600, "provider": "microsoft"}}
```

No user, connection, membership or session exists yet, and no provider token
is stored. If the mail provider does not accept the message, the record is
discarded and `complete` answers the send-unavailable `503`
(`email_delivery.send_unavailable_response()`).

`POST /api/auth/oauth/<provider>/verify_email` (`pending_token`, `code`) is
public, rate-limited per IP (`oauth_email_verify`, 10 per 60 s), geofenced
(`scope="auth"`) and runs the same gated-destination refusal as `complete`
(the caller's origin, then the held `frontend_uri`). Then:

- `oauth_pending.verify` counts the try with
  `check_code_attempt("oauth_email", email)` before the compare (5 per 15
  minutes across every held sign-up for that address, then `429`), compares
  with `crypto.codes_match`, and on a match consumes the record with a
  compare-and-delete on the value it checked. If a resend or a newer start
  replaced the record in between, nothing is consumed and the answer is the
  expired `400`.
  A wrong code (`400`) leaves the record for a retry; an unknown, expired,
  superseded or used token is a `400`.
- The record's provider must match the path (`400` otherwise).
- Inside `transaction.atomic()`: the registration gates run again
  (`_assert_oauth_registration_allowed`, `403`); a connection that now exists
  for the identity answers `409`; an email that now belongs to a user answers
  the collision `403` ("An account already uses this email…"). Then
  `_create_oauth_user` creates the user with the email marked verified, the
  connection, any group membership, and fires `USER_REGISTERED_HANDLER`
  (a raising handler rolls the account back).
- The answer is the normal `jwt_login` with `is_new_user=True`.

`POST /api/auth/oauth/<provider>/verify_email/resend` (`pending_token`) issues
a fresh code and lifetime for the same record and emails it; the old code stops
working. The new code is written with a compare-and-set, so a resend that
raced a newer start or a successful verify restores nothing and sends nothing.
It is capped per address with `allow_code_send("oauth_email", email)`
(5 per 15 minutes, none while the address's tries are locked) and per IP
(`oauth_email_resend`, 10 per 300 s). The answer is the same generic success
for a live token, an unknown or expired one, another provider's path, or a
capped address. Only a live sign-up whose new code the mail provider refused
gets the `503`.

Why a code and not a link: finishing needs both the pending token (only in the
browser or app that started) and the code (only in the mailbox). With a link, a
victim clicking an unexpected email would finish an attacker's sign-up on the
victim's address.

The hosted sign-in pages handle the answer: `MojoAuth.completeOAuthLogin`
returns it unsaved, and `auth_base.html` shows a code view (Verify, Resend,
"Use a different sign-in method") that calls `MojoAuth.verifyOAuthEmail` and
`MojoAuth.resendOAuthEmail`, keeping the pending token in memory only. Any
other client that calls `complete` itself must handle the new answer.

---

## MFA Behaviour

**OAuth logins bypass MFA.** A user with `requires_mfa=True` (TOTP/SMS enrolled) is not presented with an MFA challenge after completing an OAuth login. The JWT is issued directly.

### Rationale

OAuth is a trusted second factor in its own right:

- The user has already authenticated to a third-party identity provider (Google, etc.)
- The provider may have enforced its own MFA (Google Advanced Protection, Workspace policies, etc.)
- The CSRF `state` token (Redis-backed, single-use, 10-minute TTL) prevents replay and CSRF attacks
- The authorization `code` is exchanged server-side — it never passes through the browser unprotected

Requiring an *additional* TOTP or SMS step after a successful OAuth assertion would be redundant and would harm UX without meaningfully improving security. If your project has a strict policy requiring a local second factor regardless of OAuth, you can override `on_oauth_complete` in a project-level URL handler.

---

## Adding a New Provider

Two optional hooks on `OAuthProvider`:

- `begin_state()` returns per-sign-in secrets (a PKCE verifier, a nonce) to keep
  in the server-side state record. A provider that overrides it is called as
  `get_auth_url(state, redirect_uri, state_data=...)`,
  `exchange_code(code, redirect_uri, state_data=...)` and
  `get_profile(tokens, state_data=...)`; other providers keep the plain call
  shape. `microsoft.py` is the example.
- Set `email_verified` (bool) in the profile from the provider's own signal,
  read with `claim_is_true()` (see [Email trust](#email-trust)). A profile
  without the key is trusted, so leave it out only when the provider verifies
  every address it returns.

1. Create `mojo/apps/account/services/oauth/<provider>.py` subclassing `OAuthProvider`:

```python
# services/oauth/myprovider.py
import requests
from urllib.parse import urlencode, quote

from mojo.helpers import logit
from mojo.helpers.settings import settings
from .base import OAuthProvider

AUTH_URL  = "https://provider.example.com/oauth/authorize"
TOKEN_URL = "https://provider.example.com/oauth/token"
USER_URL  = "https://api.provider.example.com/user"


class MyOAuthProvider(OAuthProvider):

    name = "myprovider"

    def get_auth_url(self, state, redirect_uri):
        params = {
            "client_id": settings.get("MYPROVIDER_CLIENT_ID"),
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": "user email",
        }
        return f"{AUTH_URL}?{urlencode(params, quote_via=quote)}"

    def exchange_code(self, code, redirect_uri):
        resp = requests.post(TOKEN_URL, json={
            "client_id": settings.get("MYPROVIDER_CLIENT_ID"),
            "client_secret": settings.get("MYPROVIDER_CLIENT_SECRET"),
            "code": code,
        }, headers={"Accept": "application/json"}, timeout=10)
        if not resp.ok:
            logit.error("oauth.myprovider", f"Token exchange failed: {resp.status_code}")
            raise ValueError("Failed to exchange code")
        return resp.json()

    def get_profile(self, tokens):
        resp = requests.get(USER_URL, headers={
            "Authorization": f"Bearer {tokens['access_token']}",
            "Accept": "application/json",
        }, timeout=10)
        if not resp.ok:
            logit.error("oauth.myprovider", f"Profile fetch failed: {resp.status_code}")
            raise ValueError("Failed to fetch profile")
        data = resp.json()
        email = (data.get("email") or "").lower().strip()
        # Some providers don't return email directly — add a fallback here if needed
        if not email:
            raise ValueError("Could not retrieve verified email from provider")
        return {
            "uid": str(data["id"]),
            "email": email,
            "display_name": data.get("name"),
        }
```

> **Note on the `/user/emails` fallback:** GitHub may not return an email on the `/user` endpoint when the user's email is set to private. The built-in `GitHubOAuthProvider` handles this by falling back to `GET /user/emails` and picking the entry where `primary=True` and `verified=True`. If your provider has a similar pattern, add an equivalent fallback in `get_profile()` before raising.

2. Register it in `services/oauth/__init__.py`:

```python
from .myprovider import MyOAuthProvider

PROVIDERS = {
    "google": GoogleOAuthProvider,
    "apple": AppleOAuthProvider,
    "github": GitHubOAuthProvider,
    "myprovider": MyOAuthProvider,
}
```

3. Add settings:

```python
MYPROVIDER_CLIENT_ID     = "your-client-id"
MYPROVIDER_CLIENT_SECRET = "your-client-secret"
```

The new provider is immediately available at:
- `GET /api/auth/oauth/myprovider/begin`
- `POST /api/auth/oauth/myprovider/complete`

No URL registration or model changes are required.

---

## CSRF State Token

Each OAuth flow begins with a `state` token stored in Redis (key prefix `oauth:state:`). The token is:

- Generated as a random UUID hex string
- Stored in Redis with a TTL of `OAUTH_STATE_TTL` seconds (default 600)
- Consumed (deleted) immediately on use — single-use

If `consume_state()` returns `None` (expired, already used, or forged), the complete endpoint raises a `401`. This protects against CSRF and replay attacks regardless of provider.

Switching a provider off removes its button from the hosted pages. `begin`
refuses a disabled provider (`403`) when the request names a group
(`group_uuid`) whose resolved `login.methods` omit it (see
`auth_config.assert_login_method`). Without a group, a provider that is on by
default (Google, Apple, GitHub) is not gated, but a provider that is off by
default (`LOGIN_METHODS` minus `DEFAULT_LOGIN_METHODS`, today only Microsoft)
is refused unless the system-wide `login.methods` lists it. So once switched
off, Microsoft is refused at `begin` whether or not a group is named.
`/complete` does not re-check the method,
so a sign-in already in flight finishes within `OAUTH_STATE_TTL`. To stop a
provider outright, also clear its credentials. This holds for every provider.

Redis is a hard dependency for the OAuth flow. If Redis is unavailable, `begin` will raise and no state token will be issued.

---

## Incident Logging

All OAuth events are logged via `logit` under the `"oauth"` category:

| Event | Level |
|---|---|
| New user created via OAuth | `info` |
| Existing user email marked verified via OAuth | `info` |
| Successful login | `info` |
| Token exchange failure (provider error) | `error` |
| Profile fetch failure (provider error) | `error` |
| Email-less account adopted a provider email on linked sign-in | `info` |

A refused linked sign-in (the email does not match) also records an
`oauth:email_mismatch` incident, level 5, on the user (see
[Linked sign-in](#linked-sign-in-the-email-must-match)). A sign-in through a
connection an admin switched off records `oauth:connection_inactive`, level 5,
naming the account by id and the provider, but no address (#12573). Neither is
in `AUTH_FAILURE_CATEGORIES`.

These appear in your standard Mojo log output. Failed logins (invalid state, disabled account) raise `PermissionDeniedException` which is surfaced to the client as `401`/`403` and also recorded automatically by the framework's incident system.

---

## Security Design Notes

- **No password is created** for OAuth-only users. If a user registers via OAuth and later wants password login, they must use the "forgot password" / reset flow to set one.
- **`provider_uid` finds the account; the email must still match it.** A user who changes their Google email address is matched to the existing `OAuthConnection`, but the sign-in is refused until the provider email and the account email match again (#12569).
- **Access and refresh tokens are stored encrypted** in `mojo_secrets` and updated on every login. They are available for server-side API calls on behalf of the user if needed, but are never exposed in REST responses.
- **`is_email_verified` cannot be downgraded** via REST by a non-superuser. Once set by OAuth (or any other trusted flow), it stays set.

---

## See Also

- [OAuth REST API](../../web_developer/account/oauth.md) — client-facing flow, JavaScript examples, error table
- [Authentication Flow](auth.md) — JWT tokens, MFA, password reset
- [User Model](user.md) — `is_email_verified`, `requires_mfa`, `SUPERUSER_ONLY_FIELDS`
