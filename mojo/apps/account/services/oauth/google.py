"""
Google OAuth2 provider.

Required settings:
    GOOGLE_CLIENT_ID
    GOOGLE_CLIENT_SECRET

Optional:
    GOOGLE_SCOPES  (default: openid email profile)
"""
from urllib.parse import urlencode, quote

import requests

from mojo.helpers import logit
from mojo.helpers.settings import settings

from .base import OAuthProvider, claim_is_true

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"


class GoogleOAuthProvider(OAuthProvider):

    name = "google"

    def get_auth_url(self, state, redirect_uri):
        client_id = settings.get("GOOGLE_CLIENT_ID")
        scopes = settings.get("GOOGLE_SCOPES", "openid email profile")
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scopes,
            "state": state,
            "access_type": "offline",
            "prompt": "consent",
        }
        return f"{GOOGLE_AUTH_URL}?{urlencode(params, quote_via=quote)}"

    def exchange_code(self, code, redirect_uri):
        resp = requests.post(GOOGLE_TOKEN_URL, data={
            "code": code,
            "client_id": settings.get("GOOGLE_CLIENT_ID"),
            "client_secret": settings.get("GOOGLE_CLIENT_SECRET"),
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }, timeout=10)

        if not resp.ok:
            logit.error("oauth.google", f"Token exchange failed: {resp.status_code} {resp.text}")
            raise ValueError("Failed to exchange authorization code with Google")

        return resp.json()

    def get_profile(self, tokens):
        access_token = tokens.get("access_token")
        resp = requests.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )

        if not resp.ok:
            logit.error("oauth.google", f"Profile fetch failed: {resp.status_code} {resp.text}")
            raise ValueError("Failed to fetch profile from Google")

        return self.profile_from_userinfo(resp.json())

    @staticmethod
    def profile_from_userinfo(data):
        """Map a Google userinfo response to the profile contract.

        Raises ValueError when Google sends no email (the ``email`` scope was
        dropped, or the field was withheld), as Apple and GitHub do (#12570).
        ``email_verified`` is Google's own claim; a missing claim is
        unverified (#12571, #8971).
        """
        email = (data.get("email") or "").lower().strip()
        if not email:
            raise ValueError("Google did not return an email address")
        return {
            "uid": data.get("sub"),
            "email": email,
            "display_name": data.get("name") or data.get("given_name"),
            "email_verified": claim_is_true(data.get("email_verified")),
        }
