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
    def __init__(self, ok, payload=None, status_code=200, next_url=None):
        self.ok = ok
        self._payload = payload
        self.status_code = status_code if ok else (status_code if status_code != 200 else 403)
        # requests.Response.links: the parsed Link header
        self.links = {"next": {"url": next_url, "rel": "next"}} if next_url else {}

    def json(self):
        return self._payload


def _github_get(user_payload, emails_resp):
    from mojo.apps.account.services.oauth import github as gh

    def fake_get(url, headers=None, timeout=None):
        if url == gh.GITHUB_USER_URL:
            return _Resp(True, user_payload)
        if url.startswith(gh.GITHUB_EMAILS_URL):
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


def _paged_get(user_payload, pages, calls):
    """/user/emails served as `pages`: {url: _Resp}. Records every URL asked."""
    from mojo.apps.account.services.oauth import github as gh

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        if url == gh.GITHUB_USER_URL:
            return _Resp(True, user_payload)
        if url in pages:
            return pages[url]
        raise AssertionError(f"unexpected GitHub call {url}")
    return fake_get


_PAGE1 = "https://api.github.com/user/emails?per_page=100"
_PAGE2 = "https://api.github.com/user/emails?per_page=100&page=2"


def _secondaries(n):
    return [{"email": f"secondary{i}@example.com", "primary": False, "verified": True}
            for i in range(n)]


@th.django_unit_test("github oauth: get_profile follows /user/emails pages to the primary verified address")
def test_github_get_profile_follows_pages(opts):
    from unittest import mock
    from mojo.apps.account.services.oauth import github as gh

    user_payload = {"id": 779, "login": "octo", "email": "secondary0@example.com"}
    calls = []
    pages = {
        _PAGE1: _Resp(True, _secondaries(100), next_url=_PAGE2),
        _PAGE2: _Resp(True, [{"email": "Primary@Example.com", "primary": True, "verified": True}]),
    }
    with mock.patch.object(gh.requests, "get", side_effect=_paged_get(user_payload, pages, calls)):
        profile = gh.GitHubOAuthProvider().get_profile({"access_token": "t"})
    assert profile["email"] == "primary@example.com", f"page 2's primary should win, got {profile!r}"
    assert profile["email_verified"] is True
    assert calls == [gh.GITHUB_USER_URL, _PAGE1, _PAGE2], f"unexpected calls {calls!r}"


@th.django_unit_test("github oauth: a later page that fails, or a next link off the API host, refuses")
def test_github_get_profile_pages_fail_closed(opts):
    from unittest import mock
    from mojo.apps.account.services.oauth import github as gh

    user_payload = {"id": 780, "login": "octo", "email": "secondary0@example.com"}
    cases = (
        # page 2 fails: never fall back to page 1's addresses or the public email
        {_PAGE1: _Resp(True, _secondaries(100), next_url=_PAGE2),
         _PAGE2: _Resp(False, status_code=502)},
        # a next link to another host is not followed
        {_PAGE1: _Resp(True, _secondaries(100),
                       next_url="https://evil.example.com/user/emails?page=2")},
    )
    for pages in cases:
        calls = []
        with mock.patch.object(gh.requests, "get", side_effect=_paged_get(user_payload, pages, calls)):
            try:
                gh.GitHubOAuthProvider().get_profile({"access_token": "t"})
            except ValueError:
                pass
            else:
                assert False, f"GitHub sign-in must be refused for pages {list(pages)!r}"
        assert not any("evil.example.com" in c for c in calls), f"followed an off-host link: {calls!r}"


@th.django_unit_test("github oauth: /user/emails paging stops at the page cap")
def test_github_get_profile_page_cap(opts):
    from unittest import mock
    from mojo.apps.account.services.oauth import github as gh

    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        if url == gh.GITHUB_USER_URL:
            return _Resp(True, {"id": 781, "login": "octo"})
        n = len(calls)
        return _Resp(True, _secondaries(1),
                     next_url=f"https://api.github.com/user/emails?per_page=100&page={n + 1}")

    with mock.patch.object(gh.requests, "get", side_effect=fake_get):
        try:
            gh.GitHubOAuthProvider().get_profile({"access_token": "t"})
        except ValueError:
            pass
        else:
            assert False, "no primary verified address anywhere must refuse"
    assert len(calls) == 1 + gh.GITHUB_EMAILS_MAX_PAGES, f"expected the page cap, got {len(calls)} calls"
