"""
Email trust per provider (#12571, covers #8971).

Google, Apple and GitHub profiles report ``email_verified`` from the
provider's own signal. An unverified email never links to an existing account
and never marks one verified; a new sign-up with one is held for an emailed
code (#12255) and creates nothing here. A custom provider whose profile leaves
the key out keeps today's trust.

The flow tests build each profile through the provider's own mapping
(profile_from_userinfo, get_profile on an unsigned id_token, profile_from_api)
so the trust decision is exercised end to end without network calls.
"""
import uuid as _uuid

from testit import helpers as th

TESTIT_TIER = "extended"


def _suffix():
    return _uuid.uuid4().hex[:10]


def _apple_token(sub, email, verified):
    import jwt
    payload = {"sub": sub, "email": email, "aud": "com.example.web"}
    if verified is not None:
        payload["email_verified"] = verified
    return jwt.encode(payload, "test-secret", algorithm="HS256")


def _profile(provider, uid, email, verified):
    """A profile built by the provider's own mapping.

    ``verified`` is the provider's raw signal: Google's and Apple's claim
    (None = absent), or for GitHub whether the address is the primary
    verified entry rather than only the public profile email.
    """
    if provider == "google":
        from mojo.apps.account.services.oauth.google import GoogleOAuthProvider
        data = {"sub": uid, "email": email, "name": "Trust Test"}
        if verified is not None:
            data["email_verified"] = verified
        return GoogleOAuthProvider.profile_from_userinfo(data)
    if provider == "apple":
        from mojo.apps.account.services.oauth.apple import AppleOAuthProvider
        return AppleOAuthProvider().get_profile({"id_token": _apple_token(uid, email, verified)})
    if provider == "github":
        from mojo.apps.account.services.oauth.github import GitHubOAuthProvider
        # The public profile email is `email`; the primary verified address is
        # `email` only when verified, otherwise a different address.
        primary = email if verified else f"gh-primary-{_suffix()}@example.com"
        return GitHubOAuthProvider.profile_from_api(
            {"id": uid, "login": "trust", "email": email},
            [{"email": primary, "primary": True, "verified": True}])
    raise AssertionError(provider)


def _make_user(email, verified):
    from mojo.apps.account.models import User
    user = User(email=email)
    user.username = user.generate_username_from_email()
    user.is_email_verified = verified
    user.save()
    return user


def _cleanup(emails, uids):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    OAuthConnection.objects.filter(provider_uid__in=[str(u) for u in uids]).delete()
    OAuthConnection.objects.filter(email__in=emails).delete()
    User.objects.filter(email__in=emails).delete()


# -----------------------------------------------------------------
# claim_is_true and Google's mapping
# -----------------------------------------------------------------

@th.django_unit_test("oauth trust: claim_is_true accepts True and 'true' only")
def test_claim_is_true(opts):
    from mojo.apps.account.services.oauth.base import claim_is_true

    for value in (True, "true", "TRUE", " True "):
        assert claim_is_true(value) is True, f"{value!r} should be verified"
    for value in (False, "false", None, "", 1, "1", "yes", {}, []):
        assert claim_is_true(value) is False, f"{value!r} should be unverified"


@th.django_unit_test("oauth trust: Google email_verified follows the userinfo claim; missing is unverified")
def test_google_email_verified_claim(opts):
    from mojo.apps.account.services.oauth.google import GoogleOAuthProvider

    for claim, expected in ((True, True), ("true", True), (False, False),
                            ("false", False), (None, False)):
        data = {"sub": "g-trust", "email": "g@example.com"}
        if claim is not None:
            data["email_verified"] = claim
        profile = GoogleOAuthProvider.profile_from_userinfo(data)
        assert profile["email_verified"] is expected, (
            f"Google email_verified for claim {claim!r}: expected {expected}, got {profile!r}")


# -----------------------------------------------------------------
# Flow: _find_or_create_user per provider
# -----------------------------------------------------------------

@th.django_unit_test("oauth trust: a verified email links the existing account and marks it verified")
def test_verified_email_links(opts):
    from mojo.apps.account.rest.oauth import _find_or_create_user

    for provider in ("google", "apple", "github"):
        email = f"trust-link-{provider}-{_suffix()}@example.com"
        uid = f"{provider}-link-{_suffix()}"
        if provider == "github":
            uid = int(_uuid.uuid4().int % 10**9)
        try:
            user = _make_user(email, verified=False)
            profile = _profile(provider, uid, email, True)
            assert profile["email_verified"] is True, f"{provider}: profile should be verified"
            linked, conn, created = _find_or_create_user(provider, profile)
            assert linked.id == user.id, f"{provider}: a verified email should link the account"
            assert created is False, f"{provider}: linking is not a new user"
            assert conn.provider == provider
            user.refresh_from_db()
            assert user.is_email_verified is True, f"{provider}: a verified link marks the email verified"
        finally:
            _cleanup([email], [uid])


@th.django_unit_test("oauth trust: an unverified email never links or verifies an existing account (#8971)")
def test_unverified_email_matching_refused(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user, EMAIL_IN_USE_MESSAGE

    for provider in ("google", "apple"):
        email = f"trust-match-{provider}-{_suffix()}@example.com"
        uid = f"{provider}-match-{_suffix()}"
        try:
            user = _make_user(email, verified=False)
            profile = _profile(provider, uid, email, False)
            try:
                _find_or_create_user(provider, profile)
            except merrors.PermissionDeniedException as exc:
                assert exc.status == 403, f"{provider}: expected 403, got {exc.status}"
                assert exc.reason == EMAIL_IN_USE_MESSAGE, f"{provider}: got {exc.reason!r}"
            else:
                assert False, f"{provider}: an unverified email matching an account must be refused"
            assert not OAuthConnection.objects.filter(provider=provider, provider_uid=str(uid)).exists(), (
                f"{provider}: nothing may be linked")
            user.refresh_from_db()
            assert user.is_email_verified is False, f"{provider}: the account's email must stay unverified"
        finally:
            _cleanup([email], [uid])


@th.django_unit_test("oauth trust: a GitHub public email never links or verifies the account that holds it")
def test_github_public_email_not_linked(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.rest.oauth import _find_or_create_user

    public = f"trust-gh-public-{_suffix()}@example.com"
    uid = int(_uuid.uuid4().int % 10**9)
    profile = _profile("github", uid, public, False)
    emails = [public, profile["email"]]
    try:
        holder = _make_user(public, verified=False)
        assert profile["email"] != public, "GitHub must take the primary verified address"
        user, conn, created = _find_or_create_user("github", profile)
        assert user.id != holder.id, "the public email's account must not be linked"
        assert user.email == profile["email"], "the sign-in uses the primary verified address"
        holder.refresh_from_db()
        assert holder.is_email_verified is False, "the public email's account stays unverified"
    finally:
        _cleanup(emails, [uid])


@th.django_unit_test("oauth trust: a missing Google/Apple claim is unverified and cannot link")
def test_missing_claim_matching_refused(opts):
    from mojo import errors as merrors
    from mojo.apps.account.rest.oauth import _find_or_create_user

    for provider in ("google", "apple"):
        email = f"trust-noclaim-{provider}-{_suffix()}@example.com"
        uid = f"{provider}-noclaim-{_suffix()}"
        try:
            user = _make_user(email, verified=False)
            try:
                _find_or_create_user(provider, _profile(provider, uid, email, None))
            except merrors.PermissionDeniedException as exc:
                assert exc.status == 403, f"{provider}: expected 403, got {exc.status}"
            else:
                assert False, f"{provider}: a missing claim must not link"
            user.refresh_from_db()
            assert user.is_email_verified is False
        finally:
            _cleanup([email], [uid])


@th.django_unit_test("oauth trust: an unverified new sign-up creates nothing and is held for a code")
def test_unverified_new_signup_held(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user, _EmailProofRequired

    for provider in ("google", "apple"):
        email = f"trust-new-{provider}-{_suffix()}@example.com"
        uid = f"{provider}-new-{_suffix()}"
        try:
            profile = _profile(provider, uid, email, False)
            try:
                _find_or_create_user(provider, profile)
            except _EmailProofRequired:
                pass
            else:
                assert False, f"{provider}: an unverified new sign-up must be held for a code"
            assert not User.objects.filter(email=email).exists(), f"{provider}: no user may be created"
            assert not OAuthConnection.objects.filter(provider=provider, provider_uid=uid).exists(), (
                f"{provider}: no connection may be created")
        finally:
            _cleanup([email], [uid])


@th.django_unit_test("oauth trust: closed registration wins over the code hold for an unverified sign-up")
def test_registration_closed_wins(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import Group, User
    from mojo.apps.account.rest.oauth import _find_or_create_user

    group = Group.objects.create(
        name=f"test-12571-closed-{_suffix()}", uuid=_uuid.uuid4().hex, is_active=True,
        metadata={"auth_config": {"registration": {"enabled": False,
                                                   "methods": ["password", "google", "apple"]}}})
    emails = []
    try:
        for provider in ("google", "apple"):
            email = f"trust-closed-{provider}-{_suffix()}@example.com"
            emails.append(email)
            profile = _profile(provider, f"{provider}-closed-{_suffix()}", email, False)
            try:
                _find_or_create_user(provider, profile, state_data={"group_uuid": group.uuid})
            except merrors.PermissionDeniedException as exc:
                assert "registration" in str(exc.reason).lower(), (
                    f"{provider}: the registration message should win, got {exc.reason!r}")
            else:
                assert False, f"{provider}: closed registration must refuse"
            assert not User.objects.filter(email=email).exists()
    finally:
        _cleanup(emails, [])
        group.delete()


@th.django_unit_test("oauth trust: a custom provider without email_verified keeps today's trust")
def test_custom_provider_trusted(opts):
    from mojo.apps.account.rest.oauth import _find_or_create_user

    email = f"trust-custom-{_suffix()}@example.com"
    uid = f"acme-{_suffix()}"
    try:
        user = _make_user(email, verified=False)
        linked, conn, created = _find_or_create_user(
            "acme_custom", {"uid": uid, "email": email, "display_name": "Custom"})
        assert linked.id == user.id, "a custom provider's email still links"
        user.refresh_from_db()
        assert user.is_email_verified is True, "and still marks the email verified"
    finally:
        _cleanup([email], [uid])
