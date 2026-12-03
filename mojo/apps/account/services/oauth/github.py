"""
GitHub OAuth2 provider.

Required settings:
    GITHUB_CLIENT_ID
    GITHUB_CLIENT_SECRET

Optional:
    GITHUB_SCOPES  (default: read:user user:email)

The email is always the primary, verified address from GET /user/emails
(it needs the ``user:email`` or ``user`` scope; the list is paginated). The /user ``email`` is the public profile
address, which GitHub does not mark as verified, so it is never used (#12571).
With no primary verified address, or when /user/emails fails, the sign-in is
refused.
"""
from urllib.parse import urlencode, quote

import requests

from mojo.helpers import logit
from mojo.helpers.settings import settings

from .base import OAuthProvider

GITHUB_AUTH_URL = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_URL = "https://api.github.com/user"
GITHUB_EMAILS_URL = "https://api.github.com/user/emails"
# /user/emails is paginated (default 30 per page, at most 100) with no promise
# that the primary address comes first. Follow its Link "next" pages, only on
# the API host, up to this many pages.
GITHUB_API_PREFIX = "https://api.github.com/"
GITHUB_EMAILS_PER_PAGE = 100
GITHUB_EMAILS_MAX_PAGES = 10


class GitHubOAuthProvider(OAuthProvider):

    name = "github"

    def get_auth_url(self, state, redirect_uri):
        client_id = settings.get("GITHUB_CLIENT_ID")
        scopes = settings.get("GITHUB_SCOPES", "read:user user:email")
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": scopes,
        }
        return f"{GITHUB_AUTH_URL}?{urlencode(params, quote_via=quote)}"

    def exchange_code(self, code, redirect_uri):
        resp = requests.post(GITHUB_TOKEN_URL, json={
            "client_id": settings.get("GITHUB_CLIENT_ID"),
            "client_secret": settings.get("GITHUB_CLIENT_SECRET"),
            "code": code,
        }, headers={"Accept": "application/json"}, timeout=10)

        if not resp.ok:
            logit.error("oauth.github", f"Token exchange failed: {resp.status_code}")
            raise ValueError("Failed to exchange authorization code with GitHub")

        return resp.json()

    def get_profile(self, tokens):
        access_token = tokens.get("access_token")
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }

        # Fetch user profile
        resp = requests.get(GITHUB_USER_URL, headers=headers, timeout=10)
        if not resp.ok:
            logit.error("oauth.github", f"Profile fetch failed: {resp.status_code}")
            raise ValueError("Failed to fetch profile from GitHub")

        # Only the primary, verified address: the /user email is the public
        # profile address and carries no verified flag (#12571).
        return self.profile_from_api(resp.json(), self._fetch_emails(headers))

    @staticmethod
    def profile_from_api(user_data, emails):
        """Map GitHub's /user and /user/emails answers to the profile contract.

        ``emails`` is the /user/emails list, or None when that call failed.
        The email is the primary, verified entry; without one this raises
        ValueError and the sign-in is refused.
        """
        email = ""
        for entry in emails or []:
            if isinstance(entry, dict) and entry.get("primary") and entry.get("verified"):
                email = (entry.get("email") or "").lower().strip()
                break
        if not email:
            raise ValueError("Could not retrieve verified email from GitHub")

        return {
            "uid": str(user_data["id"]),
            "email": email,
            "display_name": user_data.get("name") or user_data.get("login"),
            "email_verified": True,
        }

    def _fetch_emails(self, headers):
        """GET /user/emails across its pages, or None when a page fails.

        Needs the ``user:email`` (or ``user``) scope. Stops at the first page
        that holds the primary, verified address; otherwise follows the Link
        ``next`` page while it stays on the API host, up to
        GITHUB_EMAILS_MAX_PAGES. Any failed page refuses the whole lookup.
        """
        entries = []
        url = f"{GITHUB_EMAILS_URL}?per_page={GITHUB_EMAILS_PER_PAGE}"
        for _page in range(GITHUB_EMAILS_MAX_PAGES):
            resp = requests.get(url, headers=headers, timeout=10)
            if not resp.ok:
                logit.error("oauth.github", f"Email fetch failed: {resp.status_code}")
                return None
            page = resp.json()
            if not isinstance(page, list):
                return None
            entries.extend(page)
            if any(isinstance(e, dict) and e.get("primary") and e.get("verified") for e in page):
                break
            url = ((getattr(resp, "links", None) or {}).get("next") or {}).get("url")
            if not url or not url.startswith(GITHUB_API_PREFIX):
                break
        return entries
