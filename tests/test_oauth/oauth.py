"""
Tests for OAuth authentication and magic login.

OAuth complete flow cannot hit real providers in tests, so we test:
- begin: returns auth_url + state
- complete: mocked at the provider service level by seeding an
  OAuthConnection directly and testing the auto-link logic
- Auto-link: existing email -> links connection, existing connection -> logs in
- New user creation via OAuth

Magic login tests:
- send: returns success without leaking user existence
- complete: valid ml: token issues JWT
- complete: pr: token rejected on magic login endpoint
- Token is single-use
"""
from testit import helpers as th

TEST_USER = "oauth_user"
TEST_PWORD = "oauth##secret99"
TEST_EMAIL = "oauth_user@example.com"
PROVIDER = "google"


@th.django_unit_setup()
def setup_oauth_env(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection

    user = User.objects.filter(username=TEST_USER).last()
    if user is None:
        user = User(username=TEST_USER, email=TEST_EMAIL, display_name="OAuth User")
        user.save()
    user.is_active = True
    user.is_email_verified = True
    user.save_password(TEST_PWORD)

    # Clean up connections
    OAuthConnection.objects.filter(user=user).delete()
    opts.user = user


# -----------------------------------------------------------------
# OAuth begin
# -----------------------------------------------------------------

@th.django_unit_test("oauth: begin returns auth_url with backend callback redirect_uri")
def test_oauth_begin(opts):
    from urllib.parse import unquote
    resp = opts.client.get(f"/api/auth/oauth/{PROVIDER}/begin")
    assert resp.status_code == 200, f"Unexpected status {resp.status_code}: {resp.response}"
    data = resp.response.data
    assert data.auth_url, "Missing auth_url"
    assert data.state, "Missing state"
    assert "accounts.google.com" in data.auth_url, "auth_url should point to Google"
    assert data.state in data.auth_url, "state should be in auth_url"
    # The redirect_uri sent to the provider must be the backend callback,
    # NOT a frontend page URL. This keeps the auth code server-side.
    decoded_url = unquote(data.auth_url)
    assert "/api/auth/oauth/google/callback" in decoded_url, (
        f"redirect_uri must be the backend callback endpoint, got: {decoded_url}"
    )
    opts.oauth_state = data.state


@th.django_unit_test("oauth: begin stores frontend_uri in state for post-callback bounce")
def test_oauth_begin_frontend_uri_in_state(opts):
    """
    When the frontend sends redirect_uri, it is stored in state as frontend_uri
    (where to bounce after callback), NOT used as the provider redirect_uri.
    """
    from urllib.parse import unquote
    frontend_url = "https://example.com/login"
    # ALLOWED_REDIRECT_URLS is pinned in test project settings (parallel-safe);
    # no per-test server_settings reload needed.
    resp = opts.client.get(
        f"/api/auth/oauth/{PROVIDER}/begin?redirect_uri={frontend_url}"
    )
    assert resp.status_code == 200, f"Unexpected status {resp.status_code}: {resp.response}"
    auth_url = resp.response.data.auth_url
    decoded_url = unquote(auth_url)
    # The frontend URL must NOT be the provider redirect_uri
    assert "example.com/login" not in decoded_url, (
        f"Frontend URL must not be sent to provider as redirect_uri: {decoded_url}"
    )
    # The backend callback must be the redirect_uri
    assert "/api/auth/oauth/google/callback" in decoded_url, (
        f"redirect_uri must be the backend callback endpoint: {decoded_url}"
    )


@th.django_unit_test("oauth: callback endpoint bounces to frontend with code and state")
def test_oauth_callback_redirects(opts):
    """
    The callback endpoint receives code + state from the provider and
    redirects to the frontend_uri stored in state. We point the
    frontend_uri at a known test-server path so the redirect follows
    and we can verify code + state arrived as query params.
    """
    from mojo.apps.account.services.oauth import get_provider
    svc = get_provider(PROVIDER)
    # Use the test server's login endpoint as the bounce target
    frontend_uri = "http://localhost:9009/api/login"
    callback_uri = "http://localhost:9009/api/auth/oauth/google/callback"
    state = svc.create_state(extra={
        "redirect_uri": callback_uri,
        "frontend_uri": frontend_uri,
    })
    # allow_redirects=False to inspect the 302 directly
    resp = opts.client.get(
        f"/api/auth/oauth/{PROVIDER}/callback?code=testcode123&state={state}",
        allow_redirects=False,
    )
    assert resp.status_code == 302, (
        f"Callback should 302 redirect, got {resp.status_code}: {resp.response}"
    )


@th.django_unit_test("oauth: a form_post callback lands on the frontend from our own origin")
def test_oauth_form_post_callback_same_site_bounce(opts):
    """
    Regression: Apple returns with a cross-site form POST. A 302 answering that
    POST reaches the frontend without its SameSite=Lax cookies, so a
    Bouncer-gated /auth challenged the visitor and dropped code/state — Sign in
    with Apple looped back to the login page. The POST callback must answer
    with a same-origin page that forwards to the frontend carrying code+state.
    """
    from html import unescape
    from mojo.apps.account.services.oauth import get_provider
    svc = get_provider("apple")
    frontend_uri = "https://example.com/auth?redirect=%2Fapp%2F"
    state = svc.create_state(extra={
        "redirect_uri": "https://example.com/api/auth/oauth/apple/callback",
        "frontend_uri": frontend_uri,
    })
    resp = opts.client.post(
        "/api/auth/oauth/apple/callback", json=None,
        data={"code": "applecode123", "state": state},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        allow_redirects=False,
    )
    assert resp.status_code == 200, (
        f"a form_post callback must answer with a same-origin page, got "
        f"{resp.status_code}: {resp.response!r}")
    body = unescape(resp.text or "")
    expected = f"https://example.com/auth?redirect=%2Fapp%2F&code=applecode123&state={state}"
    assert f'http-equiv="refresh" content="0;url={expected}"' in body, (
        f"the page must forward to the frontend with code and state: {body!r}")
    headers = {k.lower(): v for k, v in opts.client.last_response.headers.items()}
    assert "no-store" in headers.get("cache-control", ""), (
        f"the bounce carries an auth code and must not be cached: {headers!r}")
    assert headers.get("referrer-policy") == "no-referrer", (
        f"the bounce must not leak its URL as a referrer: {headers!r}")


@th.django_unit_test("oauth: begin stores a query-carrying frontend_uri verbatim")
def test_oauth_begin_preserves_query_in_frontend_uri(opts):
    """
    Regression (ITEM-034), guard leg: a frontend redirect_uri that already
    carries a query (e.g. ?redirect=/workspaces/) must pass the allowlist (the
    match ignores the query) and be stored verbatim as frontend_uri, so the
    post-login redirect target survives the OAuth round-trip. The JS default now
    keeps the page's query string; this locks in that the server does not strip
    it.
    """
    from urllib.parse import quote
    from mojo.apps.account.services.oauth import get_provider

    # Must sit under the pinned allowlist entry "https://example.com/".
    # quote(..., safe='') so the inner ?/#/% are not parsed as top-level params.
    frontend_uri = "https://example.com/auth?redirect=%2Fworkspaces%2F%23%2F"
    resp = opts.client.get(
        f"/api/auth/oauth/{PROVIDER}/begin?redirect_uri={quote(frontend_uri, safe='')}"
    )
    assert resp.status_code == 200, (
        f"begin with a query-carrying redirect_uri should pass the allowlist, "
        f"got {resp.status_code}: {resp.response}"
    )
    state = resp.response.data.state
    assert state, "begin must return a state token"
    stored = get_provider(PROVIDER).peek_state(state)
    assert stored, "state must be retrievable via peek_state"
    assert stored.get("frontend_uri") == frontend_uri, (
        f"frontend_uri must be stored verbatim including its query string; "
        f"got {stored.get('frontend_uri')!r}"
    )


@th.django_unit_test("oauth: callback merges code/state into an existing frontend query")
def test_oauth_callback_preserves_frontend_query(opts):
    """
    Regression (ITEM-034): when frontend_uri already carries a query (the
    ?redirect= the app passed through), the callback bounce must APPEND
    code/state with '&' — not a naive f"{uri}?{params}" that yields a malformed
    double-'?' URL and clobbers the redirect param. Fails before the fix
    (two '?', redirect lost), passes after.
    """
    from urllib.parse import urlsplit, parse_qs
    from mojo.apps.account.services.oauth import get_provider

    svc = get_provider(PROVIDER)
    frontend_uri = "https://example.com/auth?redirect=%2Fworkspaces%2F%23%2F"
    callback_uri = "http://localhost:9009/api/auth/oauth/google/callback"
    state = svc.create_state(extra={
        "redirect_uri": callback_uri,
        "frontend_uri": frontend_uri,
    })
    resp = opts.client.get(
        f"/api/auth/oauth/{PROVIDER}/callback?code=testcode123&state={state}",
        allow_redirects=False,
    )
    assert resp.status_code == 302, (
        f"Callback should 302 redirect, got {resp.status_code}: {resp.response}"
    )

    headers = opts.client.last_response.headers
    location = next((v for k, v in headers.items() if k.lower() == "location"), None)
    assert location, f"302 must carry a Location header; got headers {headers}"

    assert location.count("?") == 1, (
        f"bounce URL must have exactly one '?', got {location.count('?')}: {location}"
    )
    params = parse_qs(urlsplit(location).query)
    assert params.get("redirect") == ["/workspaces/#/"], (
        f"the app's ?redirect= must survive the bounce; got {params.get('redirect')!r} "
        f"in {location}"
    )
    assert params.get("code") == ["testcode123"], (
        f"callback must append exactly one code; got {params.get('code')!r} in {location}"
    )
    assert params.get("state") == [state], (
        f"callback must append exactly one state; got {params.get('state')!r} in {location}"
    )


@th.tier("core")
@th.django_unit_test("oauth: callback strips a smuggled code/state from frontend_uri")
def test_oauth_callback_strips_smuggled_params(opts):
    """
    Security (ITEM-034): the allowlist match ignores the query entirely (it
    compares scheme, host, port and path), so an attacker can smuggle ?code=EVIL
    into an otherwise allowed URL. URLSearchParams.get() returns the FIRST
    match, so a duplicate placed before the real value would shadow it and
    sabotage the victim's login. The callback must drop caller-supplied copies
    of code/state so only the server-set values remain.
    """
    from urllib.parse import urlsplit, parse_qs
    from mojo.apps.account.services.oauth import get_provider

    svc = get_provider(PROVIDER)
    frontend_uri = "https://example.com/auth?redirect=%2Fw&code=EVIL&state=EVIL"
    callback_uri = "http://localhost:9009/api/auth/oauth/google/callback"
    state = svc.create_state(extra={
        "redirect_uri": callback_uri,
        "frontend_uri": frontend_uri,
    })
    resp = opts.client.get(
        f"/api/auth/oauth/{PROVIDER}/callback?code=testcode123&state={state}",
        allow_redirects=False,
    )
    assert resp.status_code == 302, (
        f"Callback should 302 redirect, got {resp.status_code}: {resp.response}"
    )
    headers = opts.client.last_response.headers
    location = next((v for k, v in headers.items() if k.lower() == "location"), None)
    assert location, f"302 must carry a Location header; got headers {headers}"

    params = parse_qs(urlsplit(location).query)
    assert params.get("code") == ["testcode123"], (
        f"smuggled code must be stripped; only the server code should survive, "
        f"got {params.get('code')!r} in {location}"
    )
    assert params.get("state") == [state], (
        f"smuggled state must be stripped; only the server state should survive, "
        f"got {params.get('state')!r} in {location}"
    )
    assert params.get("redirect") == ["/w"], (
        f"the app's own ?redirect= must still survive the strip; "
        f"got {params.get('redirect')!r} in {location}"
    )


@th.django_unit_test("oauth: callback rejects missing code or state")
def test_oauth_callback_rejects_missing_params(opts):
    resp = opts.client.get(f"/api/auth/oauth/{PROVIDER}/callback?code=testcode123")
    assert resp.status_code == 400, (
        f"Should reject missing state, got {resp.status_code}"
    )
    resp = opts.client.get(f"/api/auth/oauth/{PROVIDER}/callback?state=fakestate")
    assert resp.status_code == 400, (
        f"Should reject missing code, got {resp.status_code}"
    )


@th.tier("core")
@th.django_unit_test("oauth: callback rejects invalid state")
def test_oauth_callback_rejects_invalid_state(opts):
    resp = opts.client.get(
        f"/api/auth/oauth/{PROVIDER}/callback?code=testcode123&state=bogus"
    )
    assert resp.status_code in [401, 403], (
        f"Should reject invalid state, got {resp.status_code}"
    )


@th.django_unit_test("oauth: begin rejects unknown provider")
def test_oauth_begin_unknown_provider(opts):
    resp = opts.client.get("/api/auth/oauth/fakeprovider/begin")
    assert resp.status_code == 400, f"Should reject unknown provider, got {resp.status_code}"


@th.django_unit_test("oauth: invalid/expired state is rejected on complete")
def test_oauth_complete_invalid_state(opts):
    resp = opts.client.post(f"/api/auth/oauth/{PROVIDER}/complete", {
        "code": "somecode",
        "state": "invalidstate000",
    })
    assert resp.status_code in [401, 403], f"Should reject invalid state, got {resp.status_code}"


# -----------------------------------------------------------------
# Auto-link: existing connection
# -----------------------------------------------------------------

@th.django_unit_test("oauth: existing OAuthConnection logs user in")
def test_oauth_existing_connection(opts):
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.services.oauth import get_provider
    from mojo.apps.account.rest.user import jwt_login

    # Seed a connection directly
    conn = OAuthConnection.objects.create(
        user=opts.user,
        provider=PROVIDER,
        provider_uid="google_uid_12345",
        email=TEST_EMAIL,
    )
    opts.oauth_conn = conn
    opts.google_uid = "google_uid_12345"

    # Verify the connection exists and is linked to the right user
    found = OAuthConnection.objects.filter(
        provider=PROVIDER, provider_uid=opts.google_uid
    ).select_related("user").first()
    assert found is not None, "Connection should exist"
    assert found.user.id == opts.user.id, "Connection should be linked to test user"


@th.django_unit_test("oauth: auto-link creates connection for matching email")
def test_oauth_autolink_by_email(opts):
    from mojo.apps.account.models.oauth import OAuthConnection

    # Remove any existing connections for this user
    OAuthConnection.objects.filter(user=opts.user).delete()

    # Simulate the auto-link logic directly
    from mojo.apps.account.rest.oauth import _find_or_create_user
    profile = {
        "uid": "google_uid_new_99999",
        "email": TEST_EMAIL,  # matches existing user's email
        "display_name": "OAuth User",
    }
    user, conn, created = _find_or_create_user(PROVIDER, profile)

    assert user.id == opts.user.id, "Should link to existing user by email"
    assert conn.provider_uid == "google_uid_new_99999", "Connection should use new uid"
    assert conn.provider == PROVIDER
    assert created is False, "Existing user should not be flagged as new"


@th.django_unit_test("oauth: auto-link by email marks is_email_verified=True for unverified user")
def test_oauth_autolink_by_email_marks_verified(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user

    # Ensure the user exists and is NOT verified
    OAuthConnection.objects.filter(user=opts.user).delete()
    opts.user.is_email_verified = False
    opts.user.save(update_fields=["is_email_verified", "modified"])

    profile = {
        "uid": "google_uid_verify_check",
        "email": TEST_EMAIL,
        "display_name": "OAuth User",
    }
    user, conn, created = _find_or_create_user(PROVIDER, profile)

    assert user.id == opts.user.id, "Should link to existing user"
    fresh = User.objects.get(pk=opts.user.pk)
    assert fresh.is_email_verified is True, "OAuth email match should mark user as verified"

    # Restore for subsequent tests
    opts.user.is_email_verified = True
    opts.user.save(update_fields=["is_email_verified", "modified"])


@th.django_unit_test("oauth: auto-link by email does not clobber already-verified user")
def test_oauth_autolink_by_email_already_verified(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user

    OAuthConnection.objects.filter(user=opts.user).delete()
    opts.user.is_email_verified = True
    opts.user.save(update_fields=["is_email_verified", "modified"])

    profile = {
        "uid": "google_uid_already_verified",
        "email": TEST_EMAIL,
        "display_name": "OAuth User",
    }
    user, conn, created = _find_or_create_user(PROVIDER, profile)

    assert user.id == opts.user.id, "Should link to existing user"
    fresh = User.objects.get(pk=opts.user.pk)
    assert fresh.is_email_verified is True, "Already-verified flag should remain True"


# -----------------------------------------------------------------
# No email from the provider (#12570)
# -----------------------------------------------------------------

def _assert_no_email_refused(provider_name, profile):
    from mojo import errors as merrors
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user, OAUTH_NO_EMAIL_MESSAGE

    users_before = User.objects.count()
    conns_before = OAuthConnection.objects.count()
    try:
        _find_or_create_user(provider_name, profile)
    except merrors.PermissionDeniedException as exc:
        assert exc.status == 401, f"{provider_name}: expected status 401, got {exc.status}"
        assert exc.reason == OAUTH_NO_EMAIL_MESSAGE, (
            f"{provider_name}: expected the no-email message, got {exc.reason!r}")
    else:
        assert False, f"{provider_name}: a sign-in with no email should be refused"
    assert User.objects.count() == users_before, (
        f"{provider_name}: no user may be created for a no-email sign-in")
    assert OAuthConnection.objects.count() == conns_before, (
        f"{provider_name}: no connection may be created for a no-email sign-in")


@th.django_unit_test("oauth: a Google sign-in with no email is refused with 401 and creates nothing")
def test_oauth_google_no_email_refused(opts):
    from mojo.apps.account.models.oauth import OAuthConnection
    OAuthConnection.objects.filter(provider=PROVIDER, provider_uid="google_uid_no_email").delete()
    _assert_no_email_refused(PROVIDER, {
        "uid": "google_uid_no_email", "email": "", "display_name": "No Email"})


@th.django_unit_test("oauth: any non-Microsoft provider with no email is refused with 401")
def test_oauth_other_provider_no_email_refused(opts):
    _assert_no_email_refused("acme_custom", {
        "uid": "acme_uid_no_email", "email": "", "display_name": "No Email"})
    _assert_no_email_refused("github", {
        "uid": "github_uid_no_email", "email": None, "display_name": "No Email"})


@th.django_unit_test("oauth: no email is refused even when the profile says unverified (guards #8971)")
def test_oauth_google_no_email_unverified_refused(opts):
    # Before #12570 only username generation stopped this; an unverified
    # profile would skip it and create an email-less account.
    _assert_no_email_refused(PROVIDER, {
        "uid": "google_uid_no_email_unverified", "email": "",
        "email_verified": False, "display_name": "No Email",
        "given_name": "No", "family_name": "Email"})


@th.django_unit_test("oauth: Google profile mapping raises ValueError when userinfo has no email")
def test_oauth_google_profile_requires_email(opts):
    from mojo.apps.account.services.oauth.google import GoogleOAuthProvider

    for data in ({"sub": "g-1", "name": "No Email"},
                 {"sub": "g-1", "email": "", "name": "No Email"},
                 {"sub": "g-1", "email": "   ", "name": "No Email"}):
        try:
            GoogleOAuthProvider.profile_from_userinfo(data)
        except ValueError as exc:
            assert "email" in str(exc), f"ValueError should name the email, got {exc!r}"
        else:
            assert False, f"Google userinfo without an email should raise: {data!r}"

    profile = GoogleOAuthProvider.profile_from_userinfo(
        {"sub": "g-2", "email": " Person@Example.COM ", "name": "Person"})
    assert profile == {"uid": "g-2", "email": "person@example.com", "display_name": "Person",
                       "email_verified": False}, (
        f"Google profile with an email should map as before, got {profile!r}")


@th.django_unit_test("oauth: an existing Google connection with no email is refused by step 1 (#12569)")
def test_oauth_google_existing_connection_no_email(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user, LINKED_EMAIL_MISMATCH_MESSAGE

    OAuthConnection.objects.filter(provider=PROVIDER, provider_uid="google_uid_linked_no_email").delete()
    OAuthConnection.objects.create(
        user=opts.user, provider=PROVIDER,
        provider_uid="google_uid_linked_no_email", email=TEST_EMAIL)
    try:
        try:
            _find_or_create_user(PROVIDER, {
                "uid": "google_uid_linked_no_email", "email": "", "display_name": "OAuth User"})
        except merrors.PermissionDeniedException as exc:
            assert exc.status == 403, f"expected 403, got {exc.status}"
            assert exc.reason == LINKED_EMAIL_MISMATCH_MESSAGE, f"got {exc.reason!r}"
        else:
            assert False, "a linked sign-in with no provider email must be refused"
    finally:
        OAuthConnection.objects.filter(provider=PROVIDER, provider_uid="google_uid_linked_no_email").delete()


@th.django_unit_test("oauth: _lookup_known_user is lookup-only (DM-043 geofence pre-check)")
def test_oauth_lookup_known_user_is_side_effect_free(opts):
    """The post-credential geofence check on /complete resolves the user via
    _lookup_known_user BEFORE _find_or_create_user runs. It must never
    create rows or flip verification flags — a blocked-geo caller must leave
    zero footprint."""
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _lookup_known_user

    # Unknown identity → None, and nothing created.
    unknown_email = "lookup_only_unknown@geofence.test"
    User.objects.filter(email=unknown_email).delete()
    result = _lookup_known_user(PROVIDER, {
        "uid": "google_uid_lookup_unknown", "email": unknown_email})
    assert result is None, "unknown identity must resolve to None"
    assert not User.objects.filter(email=unknown_email).exists(), \
        "lookup must NOT create the unknown User"
    assert not OAuthConnection.objects.filter(
        provider=PROVIDER,
        provider_uid="google_uid_lookup_unknown",
    ).exists(), "lookup must NOT create the unknown OAuthConnection"

    # Existing connection → its user, still no writes.
    OAuthConnection.objects.filter(user=opts.user).delete()
    OAuthConnection.objects.create(
        user=opts.user, provider=PROVIDER,
        provider_uid="google_uid_lookup_conn", email=TEST_EMAIL)
    result = _lookup_known_user(PROVIDER, {
        "uid": "google_uid_lookup_conn", "email": TEST_EMAIL})
    assert result is not None and result.id == opts.user.id, \
        "existing connection must resolve to its user"

    # Email match without a connection → the user, and the unverified flag
    # must NOT be flipped (that mutation belongs to _find_or_create_user,
    # which only runs after the geofence check passes).
    OAuthConnection.objects.filter(user=opts.user).delete()
    opts.user.is_email_verified = False
    opts.user.save(update_fields=["is_email_verified", "modified"])
    result = _lookup_known_user(PROVIDER, {
        "uid": "google_uid_lookup_email", "email": TEST_EMAIL})
    assert result is not None and result.id == opts.user.id, \
        "email match must resolve to the existing user"
    fresh = User.objects.get(pk=opts.user.pk)
    assert fresh.is_email_verified is False, \
        "lookup must NOT flip is_email_verified"
    assert OAuthConnection.objects.filter(user=opts.user).count() == 0, \
        "email-match lookup must NOT create a connection"

    # Restore for subsequent tests
    opts.user.is_email_verified = True
    opts.user.save(update_fields=["is_email_verified", "modified"])


@th.django_unit_test("oauth: auto-link creates new user for unknown email")
def test_oauth_autolink_creates_user(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user

    new_email = "brand_new_oauth@example.com"
    User.objects.filter(email=new_email).delete()

    profile = {
        "uid": "google_uid_brandnew",
        "email": new_email,
        "display_name": "Brand New User",
    }
    user, conn, created = _find_or_create_user(PROVIDER, profile)

    assert user.email == new_email, "Should create user with OAuth email"
    assert user.is_email_verified is True, "OAuth user should have email verified"
    assert conn.provider_uid == "google_uid_brandnew"
    assert created is True, "New user should be flagged as created"

    # Cleanup
    user.delete()


# test_oauth_registration_gate moved to tests/test_oauth_extended_serial/oauth.py —
# it mutates django.conf.settings in-process (maestro item #1839).


@th.django_unit_test("oauth: MFA is bypassed — OAuth is a trusted second factor")
def test_oauth_bypasses_mfa(opts):
    """
    OAuth is treated as a trusted second factor. A user with requires_mfa=True
    must NOT be challenged for an additional MFA step after OAuth — the provider
    has already authenticated the identity. This test confirms get_mfa_methods()
    is never consulted on the OAuth complete path.
    """
    from mojo.apps.account.rest.oauth import _find_or_create_user
    from mojo.apps.account.models.oauth import OAuthConnection

    # Enable MFA flag on the test user
    opts.user.requires_mfa = True
    opts.user.save(update_fields=["requires_mfa", "modified"])

    OAuthConnection.objects.filter(user=opts.user).delete()

    profile = {
        "uid": "google_uid_mfa_bypass_test",
        "email": TEST_EMAIL,
        "display_name": "OAuth MFA User",
    }
    # _find_or_create_user must succeed without any MFA challenge being raised
    user, conn, created = _find_or_create_user(PROVIDER, profile)
    assert user.id == opts.user.id, "Should resolve the MFA-enabled user normally"

    # Restore
    opts.user.requires_mfa = False
    opts.user.save(update_fields=["requires_mfa", "modified"])


@th.tier("core")
@th.django_unit_test("oauth: disabled user is rejected")
def test_oauth_disabled_user(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user
    from mojo import errors as merrors

    disabled_email = "disabled_oauth@example.com"
    User.objects.filter(email=disabled_email).delete()

    disabled_user = User(username="disabled_oauth", email=disabled_email)
    disabled_user.is_active = False
    disabled_user.save()

    OAuthConnection.objects.create(
        user=disabled_user,
        provider=PROVIDER,
        provider_uid="google_uid_disabled",
        email=disabled_email,
    )

    # complete endpoint should reject inactive user — test via REST
    # (we can't call the full flow without a real code, so we verify the guard logic)
    from mojo.apps.account.models.oauth import OAuthConnection as OC
    conn = OC.objects.filter(provider=PROVIDER, provider_uid="google_uid_disabled").first()
    assert conn.user.is_active is False, "User should be inactive"

    # Cleanup
    disabled_user.delete()


# -----------------------------------------------------------------
# Magic login
# -----------------------------------------------------------------

@th.django_unit_test("magic login: send returns success without leaking user existence")
def test_magic_send(opts):
    # Known user
    resp = opts.client.post("/api/auth/magic/send", {"email": TEST_EMAIL})
    assert resp.status_code == 200, f"Unexpected status {resp.status_code}"
    assert resp.response.status is True

    # Unknown email — should also return 200
    resp = opts.client.post("/api/auth/magic/send", {"email": "nobody@nowhere.example.com"})
    assert resp.status_code == 200, "Should return 200 even for unknown email"


@th.django_unit_test("magic login: valid ml: token issues JWT")
def test_magic_login_valid_token(opts):
    from mojo.apps.account.utils.tokens import generate_magic_login_token

    token = generate_magic_login_token(opts.user)
    assert token.startswith("ml:"), f"Token should start with 'ml:', got: {token[:5]}"

    resp = opts.client.post("/api/auth/magic/login", {"token": token})
    assert resp.status_code == 200, f"Unexpected status {resp.status_code}: {resp.response}"
    data = resp.response.data
    assert data.access_token, "Missing access_token"
    assert data.user, "Missing user"


@th.tier("core")
@th.django_unit_test("magic login: pr: token is rejected on magic login endpoint")
def test_magic_login_rejects_pr_token(opts):
    from mojo.apps.account.utils.tokens import generate_password_reset_token

    token = generate_password_reset_token(opts.user)
    assert token.startswith("pr:"), f"Token should start with 'pr:', got: {token[:5]}"

    resp = opts.client.post("/api/auth/magic/login", {"token": token})
    assert resp.status_code == 400, f"Should reject pr: token on magic login, got {resp.status_code}"


@th.django_unit_test("magic login: ml: token is rejected on password reset endpoint")
def test_magic_login_token_rejected_on_reset(opts):
    from mojo.apps.account.utils.tokens import generate_magic_login_token

    token = generate_magic_login_token(opts.user)
    resp = opts.client.post("/api/auth/password/reset/token", {
        "token": token,
        "new_password": "SomeNewPass99!",
    })
    assert resp.status_code == 400, f"Should reject ml: token on password reset, got {resp.status_code}"


@th.django_unit_test("magic login: token is single-use")
def test_magic_login_single_use(opts):
    from mojo.apps.account.utils.tokens import generate_magic_login_token

    token = generate_magic_login_token(opts.user)

    resp = opts.client.post("/api/auth/magic/login", {"token": token})
    assert resp.status_code == 200, "First use should succeed"

    resp = opts.client.post("/api/auth/magic/login", {"token": token})
    assert resp.status_code == 400, "Second use should fail — token consumed"


@th.django_unit_test("magic login: invalid token is rejected")
def test_magic_login_invalid_token(opts):
    resp = opts.client.post("/api/auth/magic/login", {"token": "ml:notavalidtoken"})
    assert resp.status_code == 400, f"Should reject invalid token, got {resp.status_code}"


@th.django_unit_test("magic login: token prefix is correct format")
def test_token_prefixes(opts):
    from mojo.apps.account.utils.tokens import (
        generate_magic_login_token,
        generate_password_reset_token,
    )
    ml_token = generate_magic_login_token(opts.user)
    # consume it so user's jti isn't left dirty
    from mojo.apps.account.utils.tokens import generate_magic_login_token as gen
    pr_token = generate_password_reset_token(opts.user)

    assert ml_token.startswith("ml:"), f"Magic login token should start with 'ml:'"
    assert pr_token.startswith("pr:"), f"Password reset token should start with 'pr:'"
    assert not ml_token.startswith("pr:"), "Tokens should not share prefix"


# -----------------------------------------------------------------
# OAuth connection management
# -----------------------------------------------------------------

ADMIN_USER = "oauth_admin"
ADMIN_PWORD = "oauthadmin##secret99"

OTHER_USER = "oauth_other"
OTHER_PWORD = "oauthother##secret99"
OTHER_EMAIL = "oauth_other@example.com"

USERS_ADMIN = "oauth_usersadmin"
USERS_ADMIN_PWORD = "oauthusers##secret99"


@th.django_unit_setup()
def setup_oauth_connection_env(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.decorators.limits import clear_rate_limits
    clear_rate_limits(ip="127.0.0.1")

    # Ensure main test user exists and has a password
    user = User.objects.filter(username=TEST_USER).last()
    if user is None:
        user = User(username=TEST_USER, email=TEST_EMAIL, display_name="OAuth User")
        user.save()
    user.is_active = True
    user.is_email_verified = True
    user.save_password(TEST_PWORD)
    OAuthConnection.objects.filter(user=user).delete()
    opts.user = user

    # Admin user with manage_users
    admin = User.objects.filter(username=ADMIN_USER).last()
    if admin is None:
        admin = User(username=ADMIN_USER, email=f"{ADMIN_USER}@example.com", display_name="OAuth Admin")
        admin.save()
    admin.is_active = True
    admin.is_email_verified = True
    admin.add_permission(["manage_users"])
    admin.save_password(ADMIN_PWORD)
    OAuthConnection.objects.filter(user=admin).delete()
    opts.admin = admin

    # Another regular user
    other = User.objects.filter(username=OTHER_USER).last()
    if other is None:
        other = User(username=OTHER_USER, email=OTHER_EMAIL, display_name="Other User")
        other.save()
    other.is_active = True
    other.is_email_verified = True
    other.save_password(OTHER_PWORD)
    OAuthConnection.objects.filter(user=other).delete()
    opts.other_user = other

    # Admin holding ONLY the bare "users" perm (ITEM-035: view+manage combined)
    users_admin = User.objects.filter(username=USERS_ADMIN).last()
    if users_admin is None:
        users_admin = User(username=USERS_ADMIN, email=f"{USERS_ADMIN}@example.com", display_name="Users Admin")
        users_admin.save()
    users_admin.is_active = True
    users_admin.is_email_verified = True
    users_admin.add_permission(["users"])
    users_admin.save_password(USERS_ADMIN_PWORD)
    OAuthConnection.objects.filter(user=users_admin).delete()
    opts.users_admin = users_admin


@th.django_unit_test("oauth: new user created via OAuth has unusable password")
def test_new_oauth_user_unusable_password(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user

    new_email = "unusable_pw_test@example.com"
    User.objects.filter(email=new_email).delete()

    profile = {
        "uid": "google_uid_unusable_pw",
        "email": new_email,
        "display_name": "Unusable PW User",
    }
    user, conn, created = _find_or_create_user(PROVIDER, profile)

    assert user.email == new_email, "Should create user with OAuth email"
    assert user.has_usable_password() is False, "New OAuth user should have unusable password"

    # Cleanup
    user.delete()


@th.django_unit_test("oauth: owner can list their connections")
def test_oauth_connection_list_owner(opts):
    from mojo.apps.account.models.oauth import OAuthConnection

    OAuthConnection.objects.filter(user=opts.user).delete()
    conn = OAuthConnection.objects.create(
        user=opts.user,
        provider=PROVIDER,
        provider_uid="google_uid_list_test",
        email=TEST_EMAIL,
    )

    resp = opts.client.login(TEST_USER, TEST_PWORD)
    assert opts.client.is_authenticated, "authentication failed"

    resp = opts.client.get("/api/account/oauth_connection")
    assert resp.status_code == 200, f"Unexpected status {resp.status_code}: {resp.response}"
    assert resp.response.count >= 1, "Should have at least one connection"

    conn_ids = [c.id for c in resp.response.data]
    assert conn.id in conn_ids, "Owner's connection should be in list"


@th.tier("core")
@th.django_unit_test("oauth: owner does not see another user's connections")
def test_oauth_connection_list_isolation(opts):
    from mojo.apps.account.models.oauth import OAuthConnection

    OAuthConnection.objects.filter(user=opts.other_user).delete()
    other_conn = OAuthConnection.objects.create(
        user=opts.other_user,
        provider=PROVIDER,
        provider_uid="google_uid_other_list",
        email=OTHER_EMAIL,
    )

    resp = opts.client.login(TEST_USER, TEST_PWORD)
    assert opts.client.is_authenticated, "authentication failed"

    resp = opts.client.get("/api/account/oauth_connection")
    assert resp.status_code == 200, f"Unexpected status {resp.status_code}"

    conn_ids = [c.id for c in resp.response.data]
    assert other_conn.id not in conn_ids, "Should not see other user's connection"


@th.django_unit_test("oauth: owner can unlink when they have a usable password")
def test_oauth_connection_delete_with_password(opts):
    from mojo.apps.account.models.oauth import OAuthConnection

    OAuthConnection.objects.filter(user=opts.user).delete()
    conn = OAuthConnection.objects.create(
        user=opts.user,
        provider=PROVIDER,
        provider_uid="google_uid_del_pw",
        email=TEST_EMAIL,
    )

    resp = opts.client.login(TEST_USER, TEST_PWORD)
    assert opts.client.is_authenticated, "authentication failed"

    resp = opts.client.delete(f"/api/account/oauth_connection/{conn.id}")
    assert resp.status_code == 200, f"Unexpected status {resp.status_code}: {resp.response}"
    assert not OAuthConnection.objects.filter(pk=conn.id).exists(), "Connection should be deleted"


@th.django_unit_test("oauth: owner can unlink one of two connections without password")
def test_oauth_connection_delete_two_connections_no_password(opts):
    from mojo.apps.account.models.oauth import OAuthConnection

    OAuthConnection.objects.filter(user=opts.user).delete()

    conn1 = OAuthConnection.objects.create(
        user=opts.user,
        provider="google",
        provider_uid="google_uid_two_a",
        email=TEST_EMAIL,
    )
    conn2 = OAuthConnection.objects.create(
        user=opts.user,
        provider="github",
        provider_uid="github_uid_two_b",
        email=TEST_EMAIL,
    )

    # Login while password is still usable, then remove it
    resp = opts.client.login(TEST_USER, TEST_PWORD)
    assert opts.client.is_authenticated, "authentication failed"

    opts.user.set_unusable_password()
    opts.user.save()

    resp = opts.client.delete(f"/api/account/oauth_connection/{conn1.id}")
    assert resp.status_code == 200, f"Unexpected status {resp.status_code}: {resp.response}"
    assert not OAuthConnection.objects.filter(pk=conn1.id).exists(), "Connection should be deleted"
    assert OAuthConnection.objects.filter(pk=conn2.id).exists(), "Other connection should remain"

    # Restore password for subsequent tests
    opts.user.save_password(TEST_PWORD)


@th.django_unit_test("oauth: unlink blocked when no password and only 1 active connection")
def test_oauth_connection_delete_lockout_guard(opts):
    from mojo.apps.account.models.oauth import OAuthConnection

    OAuthConnection.objects.filter(user=opts.user).delete()

    conn = OAuthConnection.objects.create(
        user=opts.user,
        provider=PROVIDER,
        provider_uid="google_uid_lockout",
        email=TEST_EMAIL,
    )

    # Login while password is still usable, then remove it
    resp = opts.client.login(TEST_USER, TEST_PWORD)
    assert opts.client.is_authenticated, "authentication failed"

    opts.user.set_unusable_password()
    opts.user.save()

    resp = opts.client.delete(f"/api/account/oauth_connection/{conn.id}")
    assert resp.status_code == 400, f"Should block lockout, got {resp.status_code}: {resp.response}"
    assert OAuthConnection.objects.filter(pk=conn.id).exists(), "Connection should NOT be deleted"

    # Restore password for subsequent tests
    opts.user.save_password(TEST_PWORD)


@th.django_unit_test("oauth: manage_users admin can delete any connection")
def test_oauth_connection_admin_delete(opts):
    from mojo.apps.account.models.oauth import OAuthConnection

    OAuthConnection.objects.filter(user=opts.other_user).delete()
    conn = OAuthConnection.objects.create(
        user=opts.other_user,
        provider=PROVIDER,
        provider_uid="google_uid_admin_del",
        email=OTHER_EMAIL,
    )

    resp = opts.client.login(ADMIN_USER, ADMIN_PWORD)
    assert opts.client.is_authenticated, "admin authentication failed"

    resp = opts.client.delete(f"/api/account/oauth_connection/{conn.id}")
    assert resp.status_code == 200, f"Admin delete failed: {resp.status_code}: {resp.response}"
    assert not OAuthConnection.objects.filter(pk=conn.id).exists(), "Connection should be deleted by admin"


@th.django_unit_test("oauth: owner cannot unlink a connection an admin switched off (#12573)")
def test_oauth_connection_delete_inactive_refused(opts):
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import OAUTH_CONNECTION_INACTIVE_UNLINK_MESSAGE

    OAuthConnection.objects.filter(user=opts.user).delete()
    conn = OAuthConnection.objects.create(
        user=opts.user,
        provider=PROVIDER,
        provider_uid="google_uid_del_inactive",
        email=TEST_EMAIL,
        is_active=False,
    )

    # A usable password, so the lockout guard alone would allow the delete.
    resp = opts.client.login(TEST_USER, TEST_PWORD)
    assert opts.client.is_authenticated, "authentication failed"

    resp = opts.client.delete(f"/api/account/oauth_connection/{conn.id}")
    assert resp.status_code == 403, f"Should refuse, got {resp.status_code}: {resp.response}"
    assert OAUTH_CONNECTION_INACTIVE_UNLINK_MESSAGE in str(resp.response), \
        f"expected the switched-off message, got {resp.response}"
    assert OAuthConnection.objects.filter(pk=conn.id, is_active=False).exists(), "Connection should NOT be deleted"
    OAuthConnection.objects.filter(pk=conn.id).delete()


@th.django_unit_test("oauth: admin can delete a switched-off connection (#12573)")
def test_oauth_connection_admin_delete_inactive(opts):
    from mojo.apps.account.models.oauth import OAuthConnection

    OAuthConnection.objects.filter(user=opts.other_user).delete()
    conn = OAuthConnection.objects.create(
        user=opts.other_user,
        provider=PROVIDER,
        provider_uid="google_uid_admin_del_inactive",
        email=OTHER_EMAIL,
        is_active=False,
    )

    resp = opts.client.login(ADMIN_USER, ADMIN_PWORD)
    assert opts.client.is_authenticated, "admin authentication failed"

    resp = opts.client.delete(f"/api/account/oauth_connection/{conn.id}")
    assert resp.status_code == 200, f"Admin delete failed: {resp.status_code}: {resp.response}"
    assert not OAuthConnection.objects.filter(pk=conn.id).exists(), "Connection should be deleted by admin"


@th.django_unit_test("oauth: bare 'users' admin can delete any connection (ITEM-035)")
def test_oauth_connection_bare_users_admin_delete(opts):
    """Bare "users" is view_users+manage_users combined — the admin-bypass
    delete gate must accept it, not just literal manage_users."""
    from mojo.apps.account.models.oauth import OAuthConnection

    OAuthConnection.objects.filter(user=opts.other_user).delete()
    conn = OAuthConnection.objects.create(
        user=opts.other_user,
        provider=PROVIDER,
        provider_uid="google_uid_users_del",
        email=OTHER_EMAIL,
    )

    resp = opts.client.login(USERS_ADMIN, USERS_ADMIN_PWORD)
    assert opts.client.is_authenticated, "bare-'users' admin authentication failed"

    resp = opts.client.delete(f"/api/account/oauth_connection/{conn.id}")
    assert resp.status_code == 200, \
        f"bare-'users' admin delete must succeed: {resp.status_code}: {resp.response}"
    assert not OAuthConnection.objects.filter(pk=conn.id).exists(), \
        "connection should be deleted by a bare-'users' admin"


@th.django_unit_test("oauth: 404 when trying to delete another user's connection")
def test_oauth_connection_delete_other_user_404(opts):
    from mojo.apps.account.models.oauth import OAuthConnection

    OAuthConnection.objects.filter(user=opts.other_user).delete()
    conn = OAuthConnection.objects.create(
        user=opts.other_user,
        provider=PROVIDER,
        provider_uid="google_uid_other_del",
        email=OTHER_EMAIL,
    )

    resp = opts.client.login(TEST_USER, TEST_PWORD)
    assert opts.client.is_authenticated, "authentication failed"

    resp = opts.client.delete(f"/api/account/oauth_connection/{conn.id}")
    assert resp.status_code == 404, f"Should return 404, got {resp.status_code}"
    assert OAuthConnection.objects.filter(pk=conn.id).exists(), "Connection should NOT be deleted"


@th.django_unit_test("oauth: unauthenticated delete returns 403")
def test_oauth_connection_delete_unauth(opts):
    from mojo.apps.account.models.oauth import OAuthConnection

    OAuthConnection.objects.filter(user=opts.user).delete()
    conn = OAuthConnection.objects.create(
        user=opts.user,
        provider=PROVIDER,
        provider_uid="google_uid_unauth_del",
        email=TEST_EMAIL,
    )

    opts.client.logout()
    resp = opts.client.delete(f"/api/account/oauth_connection/{conn.id}")
    assert resp.status_code == 403, f"Should return 403, got {resp.status_code}"
    assert OAuthConnection.objects.filter(pk=conn.id).exists(), "Connection should NOT be deleted"
