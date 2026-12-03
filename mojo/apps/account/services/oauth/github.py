"""
GitHub OAuth2 provider.

Required settings:
    GITHUB_CLIENT_ID
    GITHUB_CLIENT_SECRET

Optional:
    GITHUB_SCOPES  (default: read:user user:email)

The email is always the primary, verified address from GET /user/emails
(it needs the ``user:email`` scope). The /user ``email`` is the public profile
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
        """GET /user/emails, or None when it fails (needs ``user:email``)."""
        resp = requests.get(GITHUB_EMAILS_URL, headers=headers, timeout=10)
        if not resp.ok:
            logit.error("oauth.github", f"Email fetch failed: {resp.status_code}")
            return None
        return resp.json()
