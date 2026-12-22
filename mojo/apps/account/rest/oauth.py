"""
OAuth REST endpoints.

Flow:
  GET  /api/auth/oauth/<provider>/begin    -> returns authorization URL
  GET|POST /api/auth/oauth/<provider>/callback -> provider redirects here, bounces to frontend
  POST /api/auth/oauth/<provider>/complete -> exchange code, auto-link user, issue JWT
  POST /api/auth/oauth/<provider>/verify_email -> finish a sign-up held for an
       unconfirmed email (#12255): the emailed code creates the account, issue JWT
  POST /api/auth/oauth/<provider>/verify_email/resend -> a fresh code for it

All providers redirect to a backend callback endpoint. The authorization code
never appears in the frontend URL bar. The callback bounces the browser to the
frontend with code + state as query params, where the JS calls /complete.

Supported providers: google, apple (more can be added to services/oauth/__init__.py)
"""
from urllib.parse import urlencode, quote, urlsplit, urlunsplit, parse_qsl

from django.core.exceptions import DisallowedRedirect
from django.db import IntegrityError, transaction
from django.http import HttpResponseRedirect

from mojo import decorators as md
from mojo import errors as merrors
from mojo.apps.account.models import User
from mojo.apps.account.models.oauth import OAuthConnection
from mojo.apps.account.rest.user import jwt_login
from mojo.apps.account.services import extensions as account_extensions
from mojo.apps.account.services import auth_config
from mojo.apps.account.services import email_delivery
from mojo.apps.account.services import oauth_pending
from mojo.apps.account.services import redirect_allowlist
from mojo.apps.account.services.oauth import get_provider
from mojo.helpers import logit
from mojo.helpers.response import JsonResponse
from mojo.helpers.settings import settings

def _get_origin(request):
    """Derive the origin (scheme + host) from the request."""
    origin = request.META.get("HTTP_ORIGIN", "").rstrip("/")
    if not origin:
        host = request.META.get("HTTP_HOST", "")
        scheme = "https" if request.is_secure() else "http"
        origin = f"{scheme}://{host}"
    return origin


def _get_redirect_uri(request, provider_name):
    """Use configured redirect URI or build one from the request origin."""
    oauth_redirect_uri = settings.get("OAUTH_REDIRECT_URI", "")
    if oauth_redirect_uri:
        return oauth_redirect_uri
    origin = _get_origin(request)
    return f"{origin}/auth/oauth/{provider_name}/complete"


# Sentinel: "read the deployment allowlist from settings" — None is a real
# injected value (no allowlist configured), so absence needs its own marker.
_DEPLOYMENT_FROM_SETTINGS = object()


def _validate_redirect_uri(request, redirect_uri, *,
                           deployment_entries=_DEPLOYMENT_FROM_SETTINGS):
    """
    Validate redirect_uri against the allowlist, matched as a URL.

    TWO sources, matched SEPARATELY (not concatenated into one list):
      - the ALLOWED_REDIRECT_URLS setting — deployment configuration;
      - `group.metadata["allowed_redirect_urls"]` for the group this request
        resolved to, read with `get_metadata_value`, which walks the parent
        chain so a child group inherits an ancestor's entries.

    They are matched under DISTINCT sources (`ALLOWED_REDIRECT_URLS` vs
    `group:<pk>`) so an unusable entry is attributed to the right party: a broken
    deployment entry files an operator incident, while a tenant's broken
    `metadata["allowed_redirect_urls"]` files a lower-severity, budgeted,
    fail-closed TENANT incident. The two lists carry very different trust — the
    tenant one is `manage_group`-writable and `request.group` is anonymously
    selectable via `?group=` / `?group_uuid=` on this public endpoint — so
    collapsing them into one source (as the old `allowed.extend(...)` did) would
    let a tenant's junk drive the operator's incident category. A match in EITHER
    source admits the URL. See `redirect_allowlist.matches_allowlist`.

    The per-group source is tenant-writable and caller-selectable, and that is a
    deliberate, accepted decision — not an oversight. Plain `metadata` is
    writable by any holder of `manage_group` on that group, and `request.group`
    is chosen by the caller via `?group=<id>` / `?group_uuid=<uuid>` on this
    public endpoint. It is kept because django-mojo is a REST platform third
    parties integrate with: a white-label tenant has to be able to self-serve
    the origin its own login page lands on, without a deploy of the platform.
    What bounds the residual risk is the matcher below — an entry authorizes the
    exact host it names and nothing else, so a tenant can bless an origin it
    already controls and cannot reach any other. Domain verification, moving the
    key under `metadata["protected"]`, and scoping the read to group members
    were each considered and declined (the last is impossible anyway on a public
    endpoint whose whole purpose is a signed-out white-label login page).

    Matching is `redirect_allowlist.matches_allowlist` — the same parsed-URL
    matcher the handoff destination allowlist uses, and it applies to BOTH
    sources. It replaced a bare `redirect_uri.startswith(entry)`, which
    terminated on nothing: an entry of `https://app.example.com` admitted
    `https://app.example.com.evil.tld/`, a host the attacker registers, and this
    endpoint is public, so the resulting token-theft chain needed no credential
    to start. Wildcard (`*.`) entries are NOT honored here — see the module
    docstring in the service.

    `kind="list"` is load-bearing, not cosmetic. This key resolves through
    `settings.get`, which reads a DB-backed `Setting` row BEFORE the file
    setting, and `Setting.value` is a `TextField` — so a deployment configuring
    the key that way holds a STRING. The old `list(...)` shattered it into
    single characters, leaving `startswith('h')` true for every `http(s)://` URL
    on earth; the coercion turns both the JSON-array and bare-string forms into
    the list they spell.

    The `list(...)` copy is load-bearing too. `settings.get(kind="list")` hands
    back the live settings list object when the value is already a list, so
    extending it in place would append the group's entries to the deployment's
    global setting — permanently, and growing on every request.

    The per-group source now gets the SAME coercion, via
    `redirect_allowlist.coerce_entries`. `group.metadata["allowed_redirect_urls"]`
    is a free-form JSONField that never passes through `settings.get`, so before
    it was read with a bare `list(value)`: a bare string char-exploded (each
    character an unusable entry the matcher dropped — a silently-dead allowlist)
    and a truthy non-iterable (`5`, `True`) raised `TypeError`, which surfaced as
    a 500 on this public, anonymously-selectable endpoint. `coerce_entries`
    applies the `kind="list"` rules instead — string-as-one-entry, JSON array,
    comma list — and DROPS any non-coercible value (int/bool/float/dict) as an
    unusable source, which is what removes the 500. A dict value's keys no longer
    act as entries. The outer `if value:` guard is kept, so a falsy value
    (`None`/`""`/`[]`/`{}`) never reaches the coercion and never signals.

    Raises ValueException (400) if the URI is not on the allowlist or if no
    allowlist is configured at all.
    """
    if deployment_entries is _DEPLOYMENT_FROM_SETTINGS:
        deployment = list(settings.get("ALLOWED_REDIRECT_URLS", [], kind="list") or [])
    else:
        # Injected raw value (tests): apply the SAME kind="list" coercion the
        # settings read performs, so a bare string or JSON-array string behaves
        # identically to a deployment configuring the key that way.
        deployment = list(redirect_allowlist.coerce_entries(
            deployment_entries, source="ALLOWED_REDIRECT_URLS") or []) \
            if deployment_entries is not None else []
    # getattr + truthiness, never hasattr: request.group may be an objict-shaped
    # stand-in, and objict answers hasattr True for every name.
    group = getattr(request, "group", None)
    group_entries = []
    if group:
        value = group.get_metadata_value("allowed_redirect_urls")
        if value:
            # Coerce the free-form JSONField value with the SAME `kind="list"`
            # semantics the deployment list gets from `settings.get`: a bare
            # string becomes the single entry it spells (a comma string → the
            # list it spells), a JSON-array string becomes that array, and any
            # non-list value (int/bool/float/dict) is dropped as an unusable
            # source. Dropping the non-list case is what removes the old
            # `list(5)` `TypeError` that 500'd this public endpoint, and the
            # coercion is what stops a bare string char-shattering into dead
            # single-character entries. See `redirect_allowlist.coerce_entries`.
            group_entries = redirect_allowlist.coerce_entries(
                value, source=f"group:{getattr(group, 'pk', None)}")

    if not deployment and not group_entries:
        raise merrors.ValueException(
            "redirect_uri is not permitted: no ALLOWED_REDIRECT_URLS configured"
        )

    if redirect_allowlist.matches_allowlist(
            redirect_uri, deployment, source="ALLOWED_REDIRECT_URLS", request=request):
        return
    # `group.pk` is reached only inside this guard, so `group` is truthy here.
    if group_entries and redirect_allowlist.matches_allowlist(
            redirect_uri, group_entries, source=f"group:{group.pk}",
            request=request, tenant=True):
        return

    # A Redis-suppressed, budgeted, host-keyed incident replaces the per-request
    # log line: /begin is public and unauthenticated, so an unbounded per-request
    # line (or a raw event) is free amplification an anonymous caller drives.
    redirect_allowlist.report_refused_redirect_uri(redirect_uri, request=request)
    raise merrors.ValueException("redirect_uri is not on the allowlist")


def _refuse_gated_destination(request, url):
    """Refuse an OAuth landing URL that sits on a GATED destination host.

    Two gated surfaces, two answers. The handoff leg DELIVERS a group-scoped
    token to a gated destination; this leg REFUSES, because it cannot safely
    deliver one. `on_oauth_complete` ends at `jwt_login` and hands a full
    access+refresh pair to whichever origin posted to it, and routing it
    through a scoped delivery instead is not available: `_find_or_create_user`
    can create a brand-new account, add a GroupMember from the client-supplied
    `state.group_uuid`, fire USER_REGISTERED_HANDLER and persist provider
    tokens BEFORE a membership pre-flight could fail — a 403 after four side
    effects — and auto-joining the visitor to avoid that would be a membership
    grant driven by a URL.

    So under `enforce` a gated site that runs its OWN OAuth callback page loses
    OAuth login and must move that flow to the hosted auth pages, where OAuth
    already works and already routes through the gated handoff. `monitor` files
    an incident and proceeds, so a deployment learns which destinations that
    hits BEFORE it binds.

    Same-host is exempt: the hosted auth pages' OAuth buttons set the landing
    URL to the page's own URL, and those pages are served white-label on the
    tenant's own host — so with a zone-wide gating entry this would otherwise
    refuse a tenant's own Google button. A JWT landing in the auth origin's own
    storage is exactly the outcome the refusal reasons is safe.

    The refusal message is the string `/begin` ALREADY emits for an unlisted
    URI, so gated-versus-unlisted is not an oracle.
    """
    from mojo.apps.account.services import handoff_group
    mode = handoff_group.get_mode()
    if mode == handoff_group.MODE_OFF:
        return
    enforcing = mode == handoff_group.MODE_ENFORCE

    if handoff_group.is_own_host(request, url):
        ok, group = handoff_group.resolve_group(url, request=request)
        if ok and group is not None:
            reason = (
                f"AUTH_HANDOFF_GROUP_TOKEN_HOSTS gates {url!r}, which is the "
                f"auth origin serving this very request. An auth-page origin "
                f"must never be gated — the OAuth flow that lands there is the "
                f"hosted one, and the visitor's tokens already live in this "
                f"origin's storage. Remove the entry.")
            logit.error("oauth", reason)
            handoff_group.report_misconfigured(
                reason, "own_host", destination=url, request=request)
        return

    ok, group = handoff_group.resolve_group(url, request=request)
    if ok and group is None:
        return
    if ok:
        handoff_group.report_oauth(url, group, request=request, enforced=enforcing)
    else:
        handoff_group.report_refusal(url, request=request, enforced=enforcing)
    if enforcing:
        raise merrors.ValueException("redirect_uri is not on the allowlist")


def _resolve_state_group(state_data):
    """Look up an active Group from state_data['group_uuid'].

    Returns the Group if active, or None if absent / unknown / inactive.
    Logs a warning for unknown/inactive — the OAuth callback already passed,
    failing the whole login attempt to enforce group membership would lose it.
    """
    group_uuid = (state_data or {}).get("group_uuid")
    if not group_uuid:
        return None
    from mojo.apps.account.models.group import Group
    group = Group.objects.filter(uuid=group_uuid).first()
    if group is None:
        logit.warn("oauth", f"OAuth state references unknown group_uuid={group_uuid}")
        return None
    # Effective activeness (DM-048): a deactivated ancestor darkens the group too.
    if not group.is_effectively_active():
        logit.warn("oauth", f"OAuth state references inactive group_uuid={group_uuid}")
        return None
    return group


def _lookup_known_user(provider_name, profile):
    """Lookup-only resolution of the local user an OAuth profile maps to.

    Mirrors steps 1-2 of _find_or_create_user WITHOUT any side effect — no
    connection/user creation, no email-verified flip. Used by the
    post-credential geofence check (DM-043) so an existing user's
    bypass_geofence is honored while an unknown identity is enforced
    anonymously BEFORE any account provisioning happens. Step 1's inactive
    connection refusal (#12573) and email check (#12569) are not repeated here: it only feeds the geofence decision, and a
    refused sign-in is stopped inside _find_or_create_user before any write.
    """
    conn = OAuthConnection.objects.filter(
        provider=provider_name, provider_uid=profile["uid"]
    ).select_related("user").first()
    if conn:
        return conn.user
    # An email the provider did not verify must not borrow another account's
    # bypass_geofence (profiles without the key keep today's lookup).
    if not profile.get("email_verified", True):
        return None
    return User.lookup(email=profile["email"])


# Shown when a first Microsoft sign-in carries no email (#10926). Always
# refused (#12255, Ian's D1): there is no setting that creates an email-less
# account. When link-while-signed-in exists (#10925) it gains "...and link
# Microsoft from your account settings".
MICROSOFT_NO_EMAIL_MESSAGE = (
    "Your Microsoft account has no email address, so we can't sign you in with it. "
    "Ask your administrator to add an email address to your Microsoft account, "
    "then try again, or sign in another way.")

# Shown when any provider other than Microsoft gives us no email (#12570).
# Microsoft keeps its own policy and message above.
OAUTH_NO_EMAIL_MESSAGE = (
    "Your sign-in provider did not give us an email address, so we can't sign "
    "you in with it. Sign in another way.")

# Shown when an unconfirmed provider email already belongs to an account, at
# /complete and again at verify_email.
EMAIL_IN_USE_MESSAGE = "An account already uses this email. Sign in with your existing method."

# Shown when a sign-in through a linked provider carries an email that is
# missing, different from the account's, or confirmed by nobody (#12569). One
# message for every case; it names neither email. The incident says which.
LINKED_EMAIL_MISMATCH_MESSAGE = (
    "The email on your sign-in provider account doesn't match the email on your "
    "account here, so we can't sign you in with it. Sign in another way, or ask "
    "your administrator for help.")


# Shown when an administrator switched off the connection used to sign in
# (#12573), and to an owner who tries to unlink such a connection.
OAUTH_CONNECTION_INACTIVE_MESSAGE = (
    "This sign-in method has been turned off for your account. Sign in "
    "another way, or ask your administrator for help.")
OAUTH_CONNECTION_INACTIVE_UNLINK_MESSAGE = (
    "This sign-in method was turned off by an administrator. Ask your "
    "administrator to remove it.")


def _normal_email(value):
    return (value or "").strip().lower()


def _refuse_linked(user, provider_name, reason, request):
    # Names the account by id: a username may itself be an email address.
    user.report_incident(
        f"User {user.pk} OAuth sign-in refused: {provider_name} email does not "
        f"match the account ({reason})",
        "oauth:email_mismatch",
        level=5,
        request=request)
    raise merrors.PermissionDeniedException(LINKED_EMAIL_MISMATCH_MESSAGE, 403, 403)


def _adopt_linked_email(user, provider_name, provided, request):
    """Save `provided` on an email-less account, decided on a locked, fresh row.

    ``conn.user`` was read before this sign-in started, so another request may
    have given the account an email since. The row is locked and re-read: if it
    now has an email, nothing is written and that email is returned for the
    usual comparison. If another account holds `provided`, the sign-in is
    refused. The incident is written after the transaction, so a refusal
    keeps it.
    """
    taken = False
    try:
        with transaction.atomic():
            locked = User.objects.select_for_update().get(pk=user.pk)
            current = _normal_email(locked.email)
            if not current:
                if User.objects.filter(email__iexact=provided).exclude(pk=user.pk).exists():
                    taken = True
                else:
                    locked.email = provided
                    locked.is_email_verified = True
                    locked.save(update_fields=["email", "is_email_verified", "modified"])
    except IntegrityError:
        taken = True
    if taken:
        _refuse_linked(user, provider_name, "account has no email; provider email belongs to another account", request)
    user.email = locked.email
    user.is_email_verified = locked.is_email_verified
    if not current:
        logit.info("oauth", f"User {user.pk} adopted the {provider_name} email on linked sign-in")
    return _normal_email(user.email)


def _assert_linked_email(provider_name, conn, profile, request=None):
    """Ian's rule for a sign-in through an existing connection (#12569).

    The provider must send an email equal to the account's (trimmed,
    lowercased), confirmed by the provider (``email_verified`` True or absent)
    or by us (``User.is_email_verified``). Otherwise this records one
    ``oauth:email_mismatch`` incident and raises 403 before any write.

    An account with no email adopts a provider-confirmed email that no other
    account uses, marked verified (Ian's D1, the plan default "Adopt"), under a
    row lock (_adopt_linked_email); anything else is refused. A disabled
    account adopts nothing: the caller refuses it next. An allowed sign-in
    refreshes ``conn.email``, which the caller's ``conn.save()`` persists.
    """
    user = conn.user
    provided = _normal_email(profile.get("email"))
    provider_trusted = bool(profile.get("email_verified", True))
    account = _normal_email(user.email)

    if not account:
        if not provided:
            _refuse_linked(user, provider_name, "no email on either side", request)
        if not provider_trusted:
            # Adopting an unconfirmed address would reopen the pre-hijack that
            # step 3 guards (#12255).
            _refuse_linked(user, provider_name, "account has no email; provider email unconfirmed", request)
        if not user.is_active:
            # on_oauth_complete refuses a disabled account; write nothing for it.
            return
        account = _adopt_linked_email(user, provider_name, provided, request)

    if not provided:
        _refuse_linked(user, provider_name, "provider sent no email", request)
    elif provided != account:
        _refuse_linked(user, provider_name, "different email", request)
    elif not provider_trusted and not user.is_email_verified:
        _refuse_linked(user, provider_name, "email unconfirmed", request)

    if _normal_email(conn.email) != provided:
        conn.email = provided


class _EmailProofRequired(Exception):
    """A new account's provider email is not confirmed (#12255).

    Raised by _find_or_create_user before any side effect. on_oauth_complete
    holds the sign-up in oauth_pending and emails a code instead of creating
    the account.
    """


def _assert_oauth_registration_allowed(provider_name, state_data):
    """Refuse a new OAuth account when registration is closed.

    OAUTH_ALLOW_REGISTRATION off closes it everywhere. A group named in
    state_data closes it when its auth config turns registration off
    (registration.enabled, as password signup honours) or leaves this provider
    out of registration.methods. The group gate only applies to the toggleable
    providers (auth_config.REGISTRATION_METHODS) and when a group is resolved.
    """
    if not settings.get("OAUTH_ALLOW_REGISTRATION", True):
        raise merrors.PermissionDeniedException("Account registration via OAuth is not permitted")
    if provider_name in auth_config.REGISTRATION_METHODS:
        reg_group = _resolve_state_group(state_data)
        if reg_group is not None:
            reg_cfg = auth_config.resolve_auth_config(group=reg_group)
            if (not reg_cfg.registration.enabled
                    or provider_name not in (reg_cfg.registration.methods or [])):
                raise merrors.PermissionDeniedException(
                    "Account registration via this provider is not permitted")


def _create_oauth_user(provider_name, profile, *, email, verified, state_data, request):
    """Create the User and OAuthConnection for a new OAuth sign-up.

    Returns (user, conn). Every new account carries an email. When
    state_data carries an active group_uuid the user joins that group, and
    USER_REGISTERED_HANDLER fires with source="oauth".
    """
    user = User(email=email)
    user.username = user.generate_username_from_email()
    display_name = profile.get("display_name")
    if display_name:
        user.display_name = display_name
    user.is_email_verified = bool(verified)
    user.set_unusable_password()
    user.save()
    logit.info("oauth", f"Created new user {user.username} via {provider_name}")
    conn = OAuthConnection.objects.create(
        user=user,
        provider=provider_name,
        provider_uid=profile["uid"],
        email=email,
    )

    # GroupMember from state.group_uuid (if present + active)
    resolved_group = _resolve_state_group(state_data)
    if resolved_group is not None:
        from mojo.apps.account.models.member import GroupMember
        GroupMember.objects.get_or_create(user=user, group=resolved_group)

    # USER_REGISTERED_HANDLER — runtime errors propagate. On /complete there
    # is no atomic here (the user + conn are already committed, so the
    # consumer is expected to handle its own partial-state cleanup if it
    # raises); verify_email runs this inside its transaction.
    account_extensions.fire_user_registered(
        user=user, request=request, group=resolved_group,
        source="oauth", extra={"provider": provider_name})
    return user, conn


def _find_or_create_user(provider_name, profile, state_data=None, request=None):
    """
    Auto-link logic:
    1. Existing OAuthConnection  -> return (user, conn, False)
    2. Matching email on User    -> create OAuthConnection, return (user, conn, False)
    3. Neither                   -> create User + OAuthConnection, return (user, conn, True)

    Path 1 first refuses a connection an administrator switched off
    (is_active False) with 403 and an oauth:connection_inactive incident,
    without falling through to paths 2 and 3 (#12573). It then checks the
    email (#12569, _assert_linked_email): the provider
    email must equal the account's and be confirmed by the provider or by us,
    or the sign-in is refused with 403 and an oauth:email_mismatch incident.
    An account with no email adopts a provider-confirmed email nobody else
    uses.

    Path 3 raises PermissionDeniedException if OAUTH_ALLOW_REGISTRATION is False,
    or when state_data names a group whose auth config closes registration
    (registration.enabled false) or leaves this provider out of
    registration.methods.

    Every built-in provider sets ``email_verified`` from its own signal
    (Google's and Apple's claim, Microsoft's xms_edov, GitHub's primary
    verified address; #12571), and the email is trusted only when it is True.
    An unverified email that matches a User is refused before any side effect,
    so it neither links nor marks that User's email verified. An unverified
    email with no match creates nothing here: path 3 raises
    _EmailProofRequired, and on_oauth_complete holds the sign-up until a code
    sent to that address comes back (#12255). The address is never written to
    a User before that proof, so magic link or a password reset to it can
    never reach an account whose provider identity belongs to someone else. A
    custom provider whose profile leaves the key out is trusted, as before.

    A profile with no email, from any provider except Microsoft, is refused
    with 401 after path 1 and before paths 2 and 3, so nothing is looked up,
    linked or created (#12570). A Microsoft profile with no email is always
    refused in path 3, after the registration gates (#10926, #12255). Path 3
    therefore never creates an account without an email.

    When path 3 runs and state_data carries an active group_uuid, the new user
    is also added to that group as a GroupMember and USER_REGISTERED_HANDLER
    is fired with source="oauth".

    state_data and request are optional (default None) so existing direct
    callers (notably tests that exercise the auto-link logic in isolation)
    continue to work without needing to construct a fake state/request.
    """
    uid = profile["uid"]
    email = profile["email"]
    email_trusted = profile.get("email_verified", True)

    # 1. Existing connection
    conn = OAuthConnection.objects.filter(
        provider=provider_name, provider_uid=uid
    ).select_related("user").first()
    if conn:
        if not conn.is_active:
            # An administrator switched this connection off (#12573). Refuse
            # before the email check, so nothing is adopted or refreshed, and
            # never fall through to steps 2 and 3.
            conn.user.report_incident(
                f"User {conn.user.pk} OAuth sign-in refused: the {provider_name} "
                f"connection is switched off",
                "oauth:connection_inactive",
                level=5,
                request=request)
            raise merrors.PermissionDeniedException(OAUTH_CONNECTION_INACTIVE_MESSAGE, 403, 403)
        _assert_linked_email(provider_name, conn, profile, request)
        return conn.user, conn, False

    # No email: refuse on purpose for every provider but Microsoft, before any
    # lookup or create (#12570). Microsoft applies its own policy in step 3.
    if not email and provider_name != "microsoft":
        raise merrors.PermissionDeniedException(OAUTH_NO_EMAIL_MESSAGE, 401, 401)

    # 2. Existing user by email — trusted only when the provider verified it
    user = User.lookup(email=email)
    if user and not email_trusted:
        raise merrors.PermissionDeniedException(EMAIL_IN_USE_MESSAGE, 403, 403)
    if user and not user.is_email_verified:
        user.is_email_verified = True
        user.save(update_fields=["is_email_verified", "modified"])
        logit.info("oauth", f"Marked email verified for {user.username} via {provider_name} OAuth")

    # 3. Create new user
    if not user:
        _assert_oauth_registration_allowed(provider_name, state_data)
        # A Microsoft profile with no email can never match an existing
        # account (step 2), so creating one here would silently give the
        # person a second, empty account. Always refused (#10926; Ian's D1 on
        # #12255 removed the MICROSOFT_REQUIRE_EMAIL switch).
        if provider_name == "microsoft" and not email:
            raise merrors.PermissionDeniedException(MICROSOFT_NO_EMAIL_MESSAGE)
        # An email the provider did not confirm is proven by our own code
        # before the account exists (#12255).
        if email and not email_trusted:
            raise _EmailProofRequired()
        user, conn = _create_oauth_user(
            provider_name, profile, email=email, verified=True,
            state_data=state_data, request=request)
        return user, conn, True

    conn = OAuthConnection.objects.create(
        user=user,
        provider=provider_name,
        provider_uid=uid,
        email=email,
    )
    return user, conn, False


# The two schemes the callback bounce always permits. A custom deep-link scheme
# is added on top, per request, only when it was vetted at mint time.
_BOUNCE_SCHEMES = ("http", "https")


def _vetted_bounce_scheme(frontend_uri, allowlisted):
    """Return the custom scheme the callback bounce may widen to, or "".

    A scheme is trustworthy only from a provenance vetted here, at mint time,
    where the allowlist decision and `request.group` are in scope. Two qualify:

      * `allowlisted` — the caller's `redirect_uri` cleared
        `_validate_redirect_uri` against ALLOWED_REDIRECT_URLS (plus the group
        source), so the allowlist vetted that exact URL, scheme included;
      * a byte-equal match to this deployment's own `OAUTH_REDIRECT_URI` — an
        operator-configured value, trusted like an allowlist entry (it may
        itself be a deep link).

    Everything else is untrusted — above all the else-branch of
    `on_oauth_begin`, which builds `frontend_uri` from the UNVALIDATED
    `HTTP_ORIGIN` header. A scheme sourced there never widens the bounce.

    An http(s) scheme also returns "": those never need widening (the stock
    HttpResponseRedirect already admits them), so an http(s) flow stamps no
    `frontend_scheme` and its state stays byte-identical to before this change.
    A non-empty return is therefore always exactly one vetted custom scheme.
    """
    if not (allowlisted or frontend_uri == settings.get("OAUTH_REDIRECT_URI", "")):
        return ""
    scheme = redirect_allowlist.matchable_scheme(frontend_uri)
    return "" if scheme in _BOUNCE_SCHEMES else scheme


# -----------------------------------------------------------------
# Begin
# -----------------------------------------------------------------

def _uses_state_data(svc):
    """True when the provider overrides begin_state (PKCE / nonce providers)."""
    from mojo.apps.account.services.oauth.base import OAuthProvider
    return type(svc).begin_state is not OAuthProvider.begin_state


def _call_provider(svc, method, state_data, *args, **kwargs):
    """Call a provider method, passing state_data only to providers that use it.

    Google, Apple and GitHub keep exactly today's call shape.
    """
    if _uses_state_data(svc):
        kwargs["state_data"] = state_data
    return getattr(svc, method)(*args, **kwargs)


@md.GET("auth/oauth/<str:provider>/begin")
@md.public_endpoint()
@md.requires_geofence(scope="auth")
def on_oauth_begin(request, provider):
    """Return the provider's authorization URL.

    Optional query parameter:
      redirect_uri — frontend URL the browser should land on after the OAuth
                     callback completes. Matched as a URL (scheme, host, port
                     and a segment-bounded path prefix) against the allowlist:
                     the ALLOWED_REDIRECT_URLS setting, plus — when this request
                     resolved a group — that group's
                     metadata["allowed_redirect_urls"], inherited up the parent
                     chain. A shared string prefix is not enough (see
                     _validate_redirect_uri).
                     Defaults to _get_redirect_uri().

    All providers redirect to the backend callback endpoint
    (/api/auth/oauth/<provider>/callback). The frontend_uri is stored in
    state so the callback knows where to bounce the browser.
    """
    try:
        svc = get_provider(provider)
    except ValueError:
        raise merrors.ValueException(f"Unknown provider: {provider}")

    # UX-only per-group method gate — applies to any provider that is a
    # toggleable login method (google/apple/github); providers outside
    # LOGIN_METHODS are never gated here.
    if provider in auth_config.LOGIN_METHODS:
        group = auth_config.resolve_group_from_request(request)
        auth_config.assert_login_method(provider, group)
        # With no group, a provider that is off by default (microsoft) is
        # still refused unless the system config switches it on: that switch
        # is the admin's only way to turn it off. Default-on providers stay
        # ungated here, as before.
        if group is None and provider not in auth_config.DEFAULT_LOGIN_METHODS:
            methods = auth_config.resolve_auth_config(None, request=request).login.methods or []
            if provider not in methods:
                raise merrors.PermissionDeniedException(
                    "This sign-in method is not available for this app", 403, 403)

    # frontend_uri = where the browser lands after the callback bounce
    custom_frontend_uri = request.DATA.get("redirect_uri", "")
    if custom_frontend_uri:
        _validate_redirect_uri(request, custom_frontend_uri)
        frontend_uri = custom_frontend_uri
    else:
        frontend_uri = _get_redirect_uri(request, provider)
    # `allowlisted` = the caller's redirect_uri cleared _validate_redirect_uri.
    # It is the load-bearing signal for _vetted_bounce_scheme below: only an
    # allowlisted (or OAUTH_REDIRECT_URI-matching) frontend_uri may widen the
    # callback's redirect scheme, never the origin-derived else branch.
    allowlisted = bool(custom_frontend_uri)
    # Covers BOTH branches deliberately. The `else` one is the load-bearing
    # case: it derives the landing URL from the UNVALIDATED HTTP_ORIGIN header
    # and never calls _validate_redirect_uri, so a caller with no redirect_uri
    # param picks the destination with a request header.
    _refuse_gated_destination(request, frontend_uri)
    # A custom-scheme landing (mobile deep link) needs the callback to widen its
    # Django redirect scheme allowlist to exactly that scheme. Derive it HERE, at
    # mint time, where the allowlist verdict is in scope, and stamp it into state
    # for the callback to re-check against the final URL. "" for an http(s) or
    # untrusted frontend_uri, and stamped below only when non-empty.
    frontend_scheme = _vetted_bounce_scheme(frontend_uri, allowlisted)

    # callback_uri = where the provider redirects (always our backend)
    origin = _get_origin(request)
    callback_uri = f"{origin}/api/auth/oauth/{provider}/callback"

    state_extra = {
        "redirect_uri": callback_uri,
        "frontend_uri": frontend_uri,
    }
    # Record that this visitor already passed Bouncer. The provider's return
    # (Apple's cross-site form POST) arrives without the SameSite=Lax pass, so
    # the gated login page admits the return on this record instead.
    from mojo.apps.account.services.bouncer import hosted_gate
    if hosted_gate.has_pass(request):
        state_extra["bouncer_pass"] = hosted_gate.ip_prefix(request.ip)
    # Stamp the vetted deep-link scheme only when there is one, so the http(s)
    # state shape is byte-identical to before this change.
    if frontend_scheme:
        state_extra["frontend_scheme"] = frontend_scheme
    # Preserve group context through the OAuth round-trip for white-label
    # branding. Only accept `group_uuid` — the framework dispatcher reserves
    # `?group=` for integer IDs and any UUID passed there is rejected upstream
    # before this view runs (so silently falling back to it would just mask
    # client bugs).
    group_uuid = request.DATA.get("group_uuid", "")
    if group_uuid:
        state_extra["group_uuid"] = group_uuid

    # Per-sign-in secrets (PKCE verifier, nonce) stay in the server-side state
    # record; only the opaque state key reaches the browser.
    if _uses_state_data(svc):
        for key, value in svc.begin_state().items():
            state_extra.setdefault(key, value)
    state = svc.create_state(extra=state_extra)
    auth_url = _call_provider(svc, "get_auth_url", state_extra,
                              state=state, redirect_uri=callback_uri)

    return JsonResponse({
        "status": True,
        "data": {
            "auth_url": auth_url,
            "state": state,
        },
    })


# -----------------------------------------------------------------
# Provider callback — receives redirect from provider, bounces to frontend
# -----------------------------------------------------------------

class _SchemeAwareRedirect(HttpResponseRedirect):
    """An HttpResponseRedirect whose allowed URL schemes are per-instance.

    Django's HttpResponseRedirectBase reads `self.allowed_schemes` (class
    default `["http", "https", "ftp"]`) AFTER its own `super().__init__`, so
    setting the instance attribute BEFORE calling super here shadows the class
    attribute cleanly — for this instance only. The class attribute is left
    untouched, so only redirects built through this class are widened; every
    other HttpResponseRedirect in the process keeps Django's stock default.
    """

    def __init__(self, redirect_to, *args, allowed_schemes=None, **kwargs):
        self.allowed_schemes = list(allowed_schemes)
        super().__init__(redirect_to, *args, **kwargs)


def _bounce_to_frontend(location, state_data):
    """302 the browser to `location`, widening to at most one vetted custom scheme.

    `location` is the FINAL merged URL — code/state already appended. The bounce
    always permits http(s); it additionally permits the custom scheme recorded in
    state at mint time (`frontend_scheme`) IFF re-parsing this exact final URL
    yields the same scheme. Re-parsing `location` (not the stored frontend_uri)
    re-applies every `_split` refusal — dot segment, backslash, opaque/bare shape
    — to the precise bytes about to go in the Location header, and derives the
    scheme already lowercased.

    Anything Django still refuses — a pre-#1102 state carrying no
    `frontend_scheme`, a scheme that no longer matches the final URL, an
    over-long or malformed target — floors to a 400 rather than the 500 a raw
    DisallowedRedirect would raise out of the generic error handler.
    """
    schemes = list(_BOUNCE_SCHEMES)
    vetted = (state_data or {}).get("frontend_scheme") or ""
    if vetted and vetted == redirect_allowlist.matchable_scheme(location):
        schemes.append(vetted)
    try:
        return _SchemeAwareRedirect(location, allowed_schemes=schemes)
    except DisallowedRedirect:
        raise merrors.ValueException(
            "Cannot return to the redirect_uri in this OAuth state")


@md.GET("auth/oauth/<str:provider>/callback")
@md.POST("auth/oauth/<str:provider>/callback")
@md.public_endpoint()
def on_oauth_callback(request, provider):
    """
    Receives the redirect from the OAuth provider after user authorization.

    Google: GET with code + state as query params.
    Apple:  POST (form_post) with code + state in body.

    Peeks at state to find the frontend_uri, then bounces the browser there
    with code + state as query params. The frontend JS then calls /complete.

    Deliberately NOT gated (see `_refuse_gated_destination`), and stated here
    so it does not read as an oversight: this only 302s the browser with the
    provider's authorization code, which is useless without our client secret.
    The only actor who can spend it is our own /complete, which refuses. A
    check here would replace a navigation with a raw JSON error for no
    security gain.
    """
    # Google sends GET query params, Apple sends POST form data
    code = request.GET.get("code") or request.POST.get("code", "")
    state = request.GET.get("state") or request.POST.get("state", "")

    if not code or not state:
        raise merrors.ValueException("Missing code or state in OAuth callback")

    try:
        svc = get_provider(provider)
    except ValueError:
        raise merrors.ValueException(f"Unknown provider: {provider}")

    # Peek at state (without consuming) to find the frontend URI to bounce to.
    # The state is consumed later by on_oauth_complete.
    state_data = svc.peek_state(state)
    if not state_data:
        raise merrors.PermissionDeniedException("Invalid or expired OAuth state", 401, 401)

    frontend_uri = state_data.get("frontend_uri", "")
    if not frontend_uri:
        raise merrors.ValueException("No frontend_uri in OAuth state")

    redirect_params = {"code": code, "state": state}
    # Preserve group context so branding survives the OAuth round-trip.
    # Use `group_uuid` (not `group`) because the framework dispatcher reserves
    # `?group=` for integer IDs and rejects UUID values with 400, which would
    # break the next request from the frontend.
    group_uuid = state_data.get("group_uuid", "")
    if group_uuid:
        redirect_params["group_uuid"] = group_uuid

    # frontend_uri may already carry a query (e.g. the app's ?redirect=), so
    # merge rather than naively concatenating a second "?". Preserving that
    # query is what lets the post-login redirect target survive the OAuth
    # round-trip. Drop any caller-supplied copies of the keys we set here: the
    # allowlist match ignores the query entirely (it compares scheme, host,
    # port and path), so an attacker can smuggle e.g. ?code=EVIL into an
    # otherwise allowed URL; since URLSearchParams.get() returns the first
    # match, a duplicate placed before the real value would shadow it and
    # sabotage the victim's login. Stripping them makes the server-set values
    # the only ones present. Still load-bearing after the matcher was
    # tightened — do not remove it.
    parts = urlsplit(frontend_uri)
    preserved = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                 if k not in redirect_params]
    query = urlencode(preserved + list(redirect_params.items()), quote_via=quote)
    location = urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
    # Apple returns with a cross-site form POST (response_mode=form_post). A 302
    # answering that POST lands on the frontend WITHOUT its SameSite=Lax
    # cookies, so a Bouncer-gated /auth sees a stranger and challenges — and
    # the challenge drops code/state. Navigating from a page on our own origin
    # makes the landing same-site, so the cookies ride along. GET returns
    # (Google, GitHub) and custom-scheme deep links keep the plain 302.
    if (request.method == "POST" and
            redirect_allowlist.matchable_scheme(location) in ("http", "https")):
        return _same_site_bounce(location)
    return _bounce_to_frontend(location, state_data)


def _same_site_bounce(location):
    """A no-script page on our origin that forwards to `location`."""
    from django.http import HttpResponse
    from django.utils.html import escape
    target = escape(location)
    response = HttpResponse(
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<meta http-equiv=\"refresh\" content=\"0;url={target}\">"
        "<title>Signing in…</title></head><body>"
        f"<p>Signing in… <a href=\"{target}\">Continue</a></p></body></html>",
        content_type="text/html; charset=utf-8")
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    response["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    return response


# -----------------------------------------------------------------
# Complete
# -----------------------------------------------------------------

@md.POST("auth/oauth/<str:provider>/complete")
@md.POST("oauth/<str:provider>/complete")
@md.requires_params("code", "state")
@md.public_endpoint()
@md.requires_geofence(scope="auth", after_auth=True)
def on_oauth_complete(request, provider, *, send=None):
    """Exchange authorization code for tokens, resolve user, issue JWT.

    A new account on an email the provider did not confirm answers
    {"email_verification_required": true, "pending_token", ...} instead of
    tokens and emails a code (#12255); verify_email finishes it.

    `send` is a test seam, not part of the wire contract.
    """
    try:
        svc = get_provider(provider)
    except ValueError:
        raise merrors.ValueException(f"Unknown provider: {provider}")

    state = request.DATA.get("state")
    state_data = svc.consume_state(state)
    if state_data is None:
        raise merrors.PermissionDeniedException("Invalid or expired OAuth state", 401, 401)

    # The AUTHORITATIVE gating check, and it runs BEFORE any provider call.
    # It survives a mode flip inside the state's TTL, covers a legacy state
    # with no frontend_uri, and re-checks the caller's own origin — which is
    # where the response body physically goes.
    _refuse_gated_destination(request, state_data.get("frontend_uri"))
    _refuse_gated_destination(request, _get_origin(request))

    code = request.DATA.get("code")
    # redirect_uri is bound to the state — use it for the token exchange.
    # Falls back to the default if a legacy state has no stored URI.
    redirect_uri = state_data.get("redirect_uri") or _get_redirect_uri(request, provider)

    try:
        tokens = _call_provider(svc, "exchange_code", state_data,
                                code=code, redirect_uri=redirect_uri)
        profile = _call_provider(svc, "get_profile", state_data, tokens)
    except ValueError as exc:
        raise merrors.PermissionDeniedException(str(exc), 401, 401)

    if not profile.get("uid"):
        raise merrors.PermissionDeniedException("Could not retrieve user identity from provider")

    # Post-credential geofence (DM-043): the provider exchange has proven the
    # identity — enforce BEFORE _find_or_create_user so a blocked-geo caller
    # can never provision an account, join a group, fire the registration
    # webhook, or persist provider tokens. Existing users resolve lookup-only
    # (bypass_geofence honored); an unknown identity enforces anonymously —
    # the same posture as the old pre-view block. jwt_login re-checks below
    # (cached no-op / bypass short-circuit).
    from mojo.apps.account.services.geofence import enforcement
    blocked = enforcement.enforce(
        request, scope="auth", user=_lookup_known_user(provider, profile))
    if blocked is not None:
        return blocked

    try:
        user, conn, created = _find_or_create_user(provider, profile, state_data, request)
    except _EmailProofRequired:
        # A new account on an email the provider did not confirm: nothing is
        # created, no provider token is stored and no session is issued. The
        # sign-up is held until the emailed code comes back (#12255).
        return _start_email_proof(request, provider, profile, state_data, send=send)

    if not user.is_active:
        raise merrors.PermissionDeniedException("Account is disabled")

    # Store fresh tokens on the connection
    conn.set_secret("access_token", tokens.get("access_token"))
    if tokens.get("refresh_token"):
        conn.set_secret("refresh_token", tokens.get("refresh_token"))
    conn.save()

    logit.info("oauth", f"User {user.username} logged in via {provider}")
    extra = {"is_new_user": True} if created else None
    return jwt_login(request, user, source="oauth", extra=extra, is_new_user=created)


# -----------------------------------------------------------------
# Unconfirmed email: hold the sign-up until an emailed code proves it (#12255)
# -----------------------------------------------------------------

_PROVIDER_LABELS = {"google": "Google", "apple": "Apple", "github": "GitHub", "microsoft": "Microsoft"}


def _send_oauth_email_code(email, code, provider, ttl, *, send=None):
    """Send the held sign-up's code to `email`.

    No account exists yet, so this sends the way the email-change flow sends
    to an address with no user: the system default mailbox, with
    allow_unverified. RETURNS the transport result (a SentMessage, or None
    when nothing could be sent); the caller judges it with
    email_delivery.was_accepted(). A raising transport is logged and becomes
    None.

    `send` is a test seam, not part of any wire contract: it stands in for the
    mailbox's sender, because the test project ships no mailbox.
    """
    sender = send
    if sender is None:
        from mojo.apps.aws.models import Mailbox
        mailbox = Mailbox.get_system_default()
        if mailbox is None:
            logit.error("oauth", "No system default mailbox to send an OAuth sign-up code")
            return None
        sender = mailbox.send_template_email
    context = {
        "code": code,
        "email": email,
        "provider": _PROVIDER_LABELS.get(provider, provider),
        "expires_minutes": max(1, int(ttl) // 60),
    }
    try:
        return sender(
            to=email,
            template_name="oauth_email_verify_code",
            context=context,
            allow_unverified=True,
        )
    except Exception as e:
        logit.error("oauth", f"sign-up code send failed: {e}")
        return None


def _email_proof_response(token, email, ttl, provider):
    """The pending answer: no tokens yet, a code is on its way.

    Shaped like mfa_required_response so a client branches on one flag.
    """
    return JsonResponse({
        "status": True,
        "data": {
            "email_verification_required": True,
            "pending_token": token,
            "email": oauth_pending.mask_email(email),
            "expires_in": ttl,
            "provider": provider,
        },
    })


def _start_email_proof(request, provider, profile, state_data, *, send=None):
    """Hold the sign-up, email its code and return the pending answer.

    A send the provider did not accept discards the held sign-up and answers
    send-unavailable (503): the person is never told to check an email that
    was not sent.
    """
    token, code, ttl = oauth_pending.start(
        provider, profile, state_data, ip=getattr(request, "ip", None))
    sent = _send_oauth_email_code(profile["email"], code, provider, ttl, send=send)
    if not email_delivery.was_accepted(sent):
        oauth_pending.discard(token)
        return email_delivery.send_unavailable_response()
    logit.info("oauth", f"Held a {provider} sign-up for email proof")
    return _email_proof_response(token, profile["email"], ttl, provider)


@md.POST("auth/oauth/<str:provider>/verify_email")
@md.public_endpoint()
@md.strict_rate_limit("oauth_email_verify", ip_limit=10, ip_window=60)
@md.requires_geofence(scope="auth")
@md.requires_params("pending_token", "code")
def on_oauth_verify_email(request, provider):
    """Finish a held OAuth sign-up with the code emailed to its address.

    Body: { pending_token, code }. On the right code the account is created
    with that email marked verified, plus the provider connection and any
    group membership from the original sign-in, and the answer is the normal
    JWT login. The held sign-up is single use.

    Refusals: 400 for a wrong, expired, superseded or used code (or a token
    from another provider's path); 429 once the address's tries are used up;
    403 when registration closed or the email gained an account while the code
    was out; 409 when the provider identity was linked meanwhile.
    """
    # Same tokens as /complete, so the same gated-destination refusal first.
    _refuse_gated_destination(request, _get_origin(request))

    record = oauth_pending.verify(
        request.DATA.get("pending_token", ""), request.DATA.get("code", ""), request=request)
    if record.get("provider") != provider:
        raise merrors.ValueException("This sign-up code belongs to another sign-in method.")
    _refuse_gated_destination(request, record.get("frontend_uri"))

    email = record["email"]
    state_data = {"group_uuid": record.get("group_uuid")} if record.get("group_uuid") else {}
    profile = {
        "uid": record["uid"],
        "email": email,
        "display_name": record.get("display_name"),
        "given_name": record.get("given_name"),
        "family_name": record.get("family_name"),
    }
    with transaction.atomic():
        # The world may have moved while the code was out: re-run every gate
        # /complete ran, and refuse rather than link.
        _assert_oauth_registration_allowed(provider, state_data)
        if OAuthConnection.objects.filter(provider=provider, provider_uid=record["uid"]).exists():
            raise merrors.PermissionDeniedException(
                "This sign-in is already linked to an account. Sign in again.", 409, 409)
        if User.lookup(email=email):
            raise merrors.PermissionDeniedException(EMAIL_IN_USE_MESSAGE, 403, 403)
        user, _conn = _create_oauth_user(
            provider, profile, email=email, verified=True,
            state_data=state_data, request=request)

    logit.info("oauth", f"User {user.username} signed up via {provider} after email proof")
    return jwt_login(request, user, source="oauth", extra={"is_new_user": True}, is_new_user=True)


@md.POST("auth/oauth/<str:provider>/verify_email/resend")
@md.public_endpoint()
@md.strict_rate_limit("oauth_email_resend", ip_limit=10, ip_window=300)
@md.requires_geofence(scope="auth")
@md.requires_params("pending_token")
def on_oauth_verify_email_resend(request, provider, *, send=None):
    """Send a fresh code for a held OAuth sign-up.

    Body: { pending_token }. The answer is the same generic success whether or
    not the token is live, belongs to this provider, or the address has had
    its CODE_SEND_LIMIT sends: nothing is sent then. The old code stops
    working once a new one is sent. Answers 503 only when a live sign-up's new
    code was not accepted by the mail provider.

    `send` is a test seam, not part of the wire contract.
    """
    from mojo.decorators.limits import allow_code_send

    token = request.DATA.get("pending_token", "")
    record = oauth_pending.peek(token)
    if (record is not None and record.get("provider") == provider
            and allow_code_send(oauth_pending.CODE_KIND, record["email"], request,
                                ttl=oauth_pending.code_ttl())):
        refreshed = oauth_pending.resend(token)
        if refreshed is not None:
            email, code, ttl = refreshed
            sent = _send_oauth_email_code(email, code, provider, ttl, send=send)
            if not email_delivery.was_accepted(sent):
                return email_delivery.send_unavailable_response()
    return JsonResponse({
        "status": True,
        "message": "If this sign-up is still waiting, a new code is on its way.",
    })


# -----------------------------------------------------------------
# OAuth Connection Management
# -----------------------------------------------------------------

@md.URL("account/oauth_connection")
@md.URL("account/oauth_connection/<int:pk>")
@md.denies_key_backed_session(methods=("POST", "PUT", "PATCH", "DELETE"), deny_user_api_keys=True)
@md.requires_auth()
def on_oauth_connection(request, pk=None):
    """Standard CRUD for OAuth connections (GET list, GET detail, POST update).
    DELETE is handled by the custom endpoint below with lockout protection."""
    if request.method == "DELETE" and pk is not None:
        return on_oauth_connection_delete(request, pk)
    return OAuthConnection.on_rest_request(request, pk)


def on_oauth_connection_delete(request, pk):
    """Unlink an OAuth connection with lockout protection."""
    from mojo.apps.account.services import billing_access
    # Admin bypass — manage_users can delete any connection
    if request.user.has_permission("manage_users"):
        conn = OAuthConnection.objects.filter(pk=pk).first()
        if not conn:
            raise merrors.PermissionDeniedException("Not found", 404, 404)
        billing_access.require_login_change(conn.user, request.user)
        conn.delete()
        return JsonResponse({"status": True})

    # Owner path — must be own connection
    conn = OAuthConnection.objects.filter(pk=pk, user=request.user).first()
    if not conn:
        raise merrors.PermissionDeniedException("Not found", 404, 404)

    # A connection an administrator switched off stays off (#12573): deleting
    # it would let the next sign-in re-link the identity as a fresh, active
    # row. Only an administrator removes it.
    if not conn.is_active:
        raise merrors.PermissionDeniedException(OAUTH_CONNECTION_INACTIVE_UNLINK_MESSAGE, 403, 403)

    # Lockout guard: if no usable password and this is the last active connection, block
    try:
        has_password = request.user.has_usable_password()
        active_count = OAuthConnection.objects.filter(user=request.user, is_active=True).count()
        if not has_password and active_count <= 1:
            raise merrors.ValueException("Cannot unlink your only login method. Set a password first.")
    except merrors.ValueException:
        raise
    except Exception:
        # Fail-closed: if guard check itself errors, deny the delete
        request.user.report_incident("OAuth unlink guard check failed", "oauth:unlink_guard_error")
        raise merrors.PermissionDeniedException("Unable to process request")

    conn.delete()
    return JsonResponse({"status": True})
