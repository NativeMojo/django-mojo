"""
A linked sign-in through the real /complete view (#12569).

Drives on_oauth_complete with a synthetic Microsoft-named provider whose state
lives in Redis (the same seam as oauth_microsoft_pending), so the view's own
order is what is tested: a disabled email-less account adopts nothing, stores
no provider token and gets no session.
"""
import uuid as _uuid

from testit import helpers as th

from tests.test_oauth_extended_serial.oauth_microsoft_pending import _request, _synthetic_provider

PROVIDER = "microsoft"


@th.django_unit_test("linked email /complete: a disabled email-less account adopts nothing and gets no session")
def test_complete_disabled_adopts_nothing(opts):
    from unittest import mock
    from mojo import errors as merrors
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest import oauth as oauth_rest
    suffix = _uuid.uuid4().hex[:10]
    email = f"linked-complete-{suffix}@example.com"
    user = User(username=f"linked-complete-{suffix}", email=None)
    user.is_email_verified = False
    user.is_active = False
    user.save()
    conn = OAuthConnection.objects.create(
        user=user, provider=PROVIDER, provider_uid=f"linked-complete-{suffix}", email="")
    svc = _synthetic_provider({"uid": conn.provider_uid, "email": email, "email_verified": True})
    try:
        state = svc.create_state({})
        request = _request(f"/api/auth/oauth/{PROVIDER}/complete", {"code": "synthetic-code", "state": state})
        with mock.patch.object(oauth_rest, "get_provider", return_value=svc), \
                mock.patch.object(oauth_rest, "jwt_login") as login:
            try:
                oauth_rest.on_oauth_complete(request, PROVIDER)
            except merrors.PermissionDeniedException as exc:
                assert exc.reason == "Account is disabled", f"expected the disabled refusal, got {exc.reason!r}"
            else:
                assert False, "a disabled account must be refused"
        assert not login.called, "no session may be issued"
        user.refresh_from_db()
        conn.refresh_from_db()
        assert not user.email, f"a disabled account must not adopt an email, got {user.email!r}"
        assert user.is_email_verified is False
        assert conn.get_secret("access_token") is None and conn.get_secret("refresh_token") is None, \
            "no provider token may be stored"
    finally:
        OAuthConnection.objects.filter(user=user).delete()
        user.delete()
