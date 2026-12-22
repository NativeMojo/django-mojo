"""Signed-in-person and recent-login checks that no setting can switch off.

`requires_fresh_auth` lets machine credentials through and obeys
FRESH_AUTH_ENFORCE. These checks do neither: billing depends on both.
"""
import time

from mojo import errors as merrors

RECENT_LOGIN_SECONDS = 15 * 60
CLOCK_SKEW_SECONDS = 60


def is_person(request):
    """True only for a person signed in directly: not an API key of any kind,
    a group token, a connected OAuth app, or the Assistant acting for them."""
    from mojo.helpers.request import credential_kind
    if request is None or getattr(request, "assistant_delegated", None):
        return False
    return credential_kind(request) == "user"


def require_person(request):
    if not is_person(request):
        raise merrors.PermissionDeniedException("A signed-in person is required")


def require_recent_login(request, seconds=RECENT_LOGIN_SECONDS):
    """Require a person whose token records a real login in the last `seconds`."""
    from mojo.apps.account.services.fresh_auth import token_auth_time
    require_person(request)
    signed_in_at = token_auth_time(request)
    if signed_in_at is None:
        raise merrors.ReauthRequiredException()
    age = time.time() - signed_in_at
    if age > seconds or age < -CLOCK_SKEW_SECONDS:
        raise merrors.ReauthRequiredException()
