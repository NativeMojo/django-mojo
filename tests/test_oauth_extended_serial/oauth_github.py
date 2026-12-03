"""
GitHub OAuth provider tests that mutate django.conf.settings in the test
process — moved out of tests/test_oauth/oauth_github.py into this opt-in
serial package (maestro item #1839). Process-global settings mutation races
parallel test threads even with a try/finally restore.
"""
from testit import helpers as th


@th.django_unit_test("github oauth: get_auth_url returns correct GitHub authorize URL")
def test_github_get_auth_url(opts):
    from django.conf import settings as django_settings
    from mojo.apps.account.services.oauth import get_provider

    original = getattr(django_settings, "GITHUB_CLIENT_ID", None)
    django_settings.GITHUB_CLIENT_ID = "test-client-id-123"
    try:
        svc = get_provider("github")
        url = svc.get_auth_url(state="teststate123", redirect_uri="https://example.com/callback")
    finally:
        if original is None:
            try:
                delattr(django_settings, "GITHUB_CLIENT_ID")
            except AttributeError:
                pass
        else:
            django_settings.GITHUB_CLIENT_ID = original

    assert "github.com/login/oauth/authorize" in url, f"URL should point to GitHub, got: {url}"
    assert "test-client-id-123" in url, f"URL should contain client_id, got: {url}"
    assert "teststate123" in url, f"URL should contain state, got: {url}"
    assert "user%3Aemail" in url or "user:email" in url, f"URL should contain user:email scope, got: {url}"


class _Resp:
    def __init__(self, ok, payload=None, status_code=200):
        self.ok = ok
        self._payload = payload
        self.status_code = status_code if ok else (status_code if status_code != 200 else 403)

    def json(self):
        return self._payload


def _github_get(user_payload, emails_resp):
    from mojo.apps.account.services.oauth import github as gh

    def fake_get(url, headers=None, timeout=None):
        if url == gh.GITHUB_USER_URL:
            return _Resp(True, user_payload)
        if url == gh.GITHUB_EMAILS_URL:
            return emails_resp
        raise AssertionError(f"unexpected GitHub call {url}")
    return fake_get


@th.django_unit_test("github oauth: get_profile always reads /user/emails and ignores the public email (#12571)")
def test_github_get_profile_uses_primary_verified(opts):
    from unittest import mock
    from mojo.apps.account.services.oauth import github as gh

    user_payload = {"id": 777, "login": "octo", "name": None, "email": "public@example.com"}
    emails = [{"email": "public@example.com", "primary": False, "verified": False},
              {"email": "Primary@Example.com", "primary": True, "verified": True}]
    with mock.patch.object(gh.requests, "get", side_effect=_github_get(user_payload, _Resp(True, emails))):
        profile = gh.GitHubOAuthProvider().get_profile({"access_token": "t"})
    assert profile == {"uid": "777", "email": "primary@example.com",
                       "display_name": "octo", "email_verified": True}, (
        f"GitHub profile should use the primary verified address, got {profile!r}")


@th.django_unit_test("github oauth: get_profile refuses when /user/emails fails or has no primary verified entry")
def test_github_get_profile_refuses_without_primary_verified(opts):
    from unittest import mock
    from mojo.apps.account.services.oauth import github as gh

    user_payload = {"id": 778, "login": "octo", "email": "public@example.com"}
    for emails_resp in (
        _Resp(False, status_code=403),  # e.g. GITHUB_SCOPES without user:email
        _Resp(True, [{"email": "public@example.com", "primary": True, "verified": False}]),
    ):
        with mock.patch.object(gh.requests, "get", side_effect=_github_get(user_payload, emails_resp)):
            try:
                gh.GitHubOAuthProvider().get_profile({"access_token": "t"})
            except ValueError:
                pass
            else:
                assert False, "GitHub sign-in without a primary verified address must be refused"
