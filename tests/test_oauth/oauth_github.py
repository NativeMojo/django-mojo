"""
Tests for GitHub OAuth provider.

Tests the GitHubOAuthProvider implementation:
- Provider registration and discovery
- get_auth_url() returns correct GitHub authorize URL
- begin endpoint works for github provider
- Auto-link logic works with github connections (same as google/apple)
"""
from testit import helpers as th

TESTIT_TIER = "extended"

PROVIDER = "github"


@th.django_unit_test("github oauth: provider is registered and discoverable")
def test_github_provider_registered(opts):
    from mojo.apps.account.services.oauth import get_provider, PROVIDERS

    assert "github" in PROVIDERS, "github should be in PROVIDERS registry"
    svc = get_provider("github")
    assert svc.name == "github", f"Provider name should be 'github', got '{svc.name}'"


# test_github_get_auth_url moved to tests/test_oauth_extended_serial/oauth_github.py —
# it mutates django.conf.settings in-process (maestro item #1839).


@th.django_unit_test("github oauth: begin returns auth_url with backend callback redirect_uri")
def test_github_oauth_begin(opts):
    from urllib.parse import unquote

    # GITHUB_CLIENT_ID is pinned in test project settings (parallel-safe);
    # no per-test server_settings reload needed.
    resp = opts.client.get(f"/api/auth/oauth/{PROVIDER}/begin")

    assert resp.status_code == 200, f"Unexpected status {resp.status_code}: {resp.response}"
    data = resp.response.data
    assert data.auth_url, "Missing auth_url"
    assert data.state, "Missing state"
    assert "github.com" in data.auth_url, "auth_url should point to GitHub"
    decoded_url = unquote(data.auth_url)
    assert f"/api/auth/oauth/{PROVIDER}/callback" in decoded_url, (
        f"redirect_uri must be the backend callback endpoint, got: {decoded_url}"
    )


@th.django_unit_test("github oauth: profile uses the primary verified address, never the public one (#12571)")
def test_github_profile_primary_verified(opts):
    from mojo.apps.account.services.oauth.github import GitHubOAuthProvider

    user_data = {"id": 4242, "login": "octo", "name": "Octo Cat",
                 "email": "Public@Example.com"}
    emails = [
        {"email": "secondary@example.com", "primary": False, "verified": True},
        {"email": "public@example.com", "primary": False, "verified": False},
        {"email": " Primary@Example.com ", "primary": True, "verified": True},
    ]
    profile = GitHubOAuthProvider.profile_from_api(user_data, emails)
    assert profile == {"uid": "4242", "email": "primary@example.com",
                       "display_name": "Octo Cat", "email_verified": True}, (
        f"GitHub should take the primary verified address, got {profile!r}")


@th.django_unit_test("github oauth: no primary verified address, or no /user/emails answer, is refused")
def test_github_profile_requires_primary_verified(opts):
    from mojo.apps.account.services.oauth.github import GitHubOAuthProvider

    user_data = {"id": 4243, "login": "octo", "email": "public@example.com"}
    for emails in (
        None,  # /user/emails failed (or the user:email scope is missing)
        [],
        [{"email": "a@example.com", "primary": True, "verified": False}],
        [{"email": "b@example.com", "primary": False, "verified": True}],
    ):
        try:
            GitHubOAuthProvider.profile_from_api(user_data, emails)
        except ValueError:
            pass
        else:
            assert False, f"GitHub without a primary verified address should raise: {emails!r}"


@th.django_unit_test("github oauth: begin is gated by the group's login.methods (403 when disabled)")
def test_github_begin_group_gate(opts):
    from mojo.apps.account.models import Group

    gate_uuid = "ghg1234567890abcdef01234567890ab"
    open_uuid = "gho1234567890abcdef01234567890ab"
    Group.objects.filter(uuid__in=[gate_uuid, open_uuid]).delete()
    gated = Group.objects.create(
        name="test-gh-begin-gated", uuid=gate_uuid, is_active=True,
        metadata={"auth_config": {"login": {"methods": ["password"]}}})
    open_group = Group.objects.create(
        name="test-gh-begin-open", uuid=open_uuid, is_active=True)

    try:
        resp = opts.client.get(
            f"/api/auth/oauth/{PROVIDER}/begin?group_uuid={gate_uuid}")
        assert resp.status_code == 403, (
            f"begin must 403 when the group's login.methods excludes github, "
            f"got {resp.status_code}: {resp.response}")

        resp = opts.client.get(
            f"/api/auth/oauth/{PROVIDER}/begin?group_uuid={open_uuid}")
        assert resp.status_code == 200, (
            f"begin must succeed for a default-config group (github is "
            f"default-on), got {resp.status_code}: {resp.response}")
        assert resp.response.data.auth_url, "Missing auth_url for default-config group"

        # No group context -> no restriction (UX-only gate).
        resp = opts.client.get(f"/api/auth/oauth/{PROVIDER}/begin")
        assert resp.status_code == 200, (
            f"begin without group_uuid must stay ungated, "
            f"got {resp.status_code}: {resp.response}")
    finally:
        gated.delete()
        open_group.delete()


@th.django_unit_test("github oauth: new-user signup honors the group's registration.methods gate")
def test_github_registration_group_gate(opts):
    from mojo.apps.account.models import User, Group
    from mojo.apps.account.rest.oauth import _find_or_create_user
    from mojo import errors as merrors

    reg_uuid = "ghr1234567890abcdef01234567890ab"
    blocked_email = "github_reg_gate_blocked@example.com"
    User.objects.filter(email=blocked_email).delete()
    Group.objects.filter(uuid=reg_uuid).delete()
    group = Group.objects.create(
        name="test-gh-reg-gated", uuid=reg_uuid, is_active=True,
        metadata={"auth_config": {"registration": {"methods": ["password"]}}})

    profile = {
        "uid": "github_uid_reg_gate_1",
        "email": blocked_email,
        "display_name": "Gated GitHub User",
    }
    created_user = None
    try:
        raised = False
        try:
            _find_or_create_user(PROVIDER, profile,
                                 state_data={"group_uuid": reg_uuid})
        except merrors.PermissionDeniedException:
            raised = True
        assert raised, (
            "new-user github signup must raise PermissionDeniedException when "
            "the state group's registration.methods excludes github")
        assert not User.objects.filter(email=blocked_email).exists(), (
            "no user row may be created when the registration gate blocks the signup")

        # Same signup with the gate lifted (default methods) must create.
        group.metadata = {}
        group.save(update_fields=["metadata"])
        created_user, conn, created = _find_or_create_user(
            PROVIDER, profile, state_data={"group_uuid": reg_uuid})
        assert created is True, "signup must succeed once the group allows github registration"
        assert conn.provider == PROVIDER, f"connection provider must be github, got {conn.provider}"
    finally:
        if created_user is not None:
            created_user.delete()
        User.objects.filter(email=blocked_email).delete()
        group.delete()


@th.django_unit_test("github oauth: auto-link creates connection for github provider")
def test_github_autolink(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user

    test_email = "github_autolink_test@example.com"
    User.objects.filter(email=test_email).delete()
    OAuthConnection.objects.filter(provider="github").delete()

    # Create a user with this email
    user = User(username="gh_autolink_test", email=test_email)
    user.save()
    user.is_active = True
    user.save_password("testpass99##")

    profile = {
        "uid": "github_uid_autolink_42",
        "email": test_email,
        "display_name": "GitHub Test User",
    }
    linked_user, conn, created = _find_or_create_user("github", profile)

    assert linked_user.id == user.id, "Should link to existing user by email"
    assert conn.provider == "github", f"Provider should be 'github', got '{conn.provider}'"
    assert conn.provider_uid == "github_uid_autolink_42", "Connection should use GitHub uid"
    assert created is False, "Existing user should not be flagged as new"

    # Cleanup
    user.delete()


@th.django_unit_test("github oauth: new user created via github has correct fields")
def test_github_new_user(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user

    new_email = "brand_new_github@example.com"
    User.objects.filter(email=new_email).delete()

    profile = {
        "uid": "github_uid_brandnew_99",
        "email": new_email,
        "display_name": "New GitHub User",
    }
    user, conn, created = _find_or_create_user("github", profile)

    assert user.email == new_email, "Should create user with GitHub email"
    assert user.is_email_verified is True, "OAuth user should have email verified"
    assert conn.provider == "github", f"Provider should be 'github', got '{conn.provider}'"
    assert conn.provider_uid == "github_uid_brandnew_99", "Connection should use GitHub uid"
    assert created is True, "New user should be flagged as created"

    # Cleanup
    user.delete()
