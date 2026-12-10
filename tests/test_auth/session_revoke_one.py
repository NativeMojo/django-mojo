"""Maestro item #13119 — sign out one session without ending the account's others.

Every sign-in stamps a random `sid` claim on its token pair; a refresh and a
password change carry it forward. `POST /api/auth/session/revoke` lists the
calling session's sid in `RevokedSession`, and `User.validate_jwt` refuses any
token carrying a listed sid. So the revoked session's access and refresh
tokens stop working, and every other session of the account keeps working.
Both sides are proven here: a check that refused nothing, or refused the whole
account, fails.

Each sign-in posts from its own address, so this module neither spends
127.0.0.1's budgets nor has to clear them under another module.
"""
import re
import time
import uuid

from testit import helpers as th
from testit.helpers import assert_true, assert_eq

TESTIT_TIER = "framework"

PWORD = "sro##mojo99Revoke"
REVOKE = "/api/auth/session/revoke"
USERS = ("sro_two", "sro_refresh", "sro_body", "sro_legacy", "sro_keys",
         "sro_other", "sro_claims", "sro_retain", "sro_repeat")
GROUP = "sro_keys_group"
CLIENT_ID = "testit-session-revoke-one-client"
RESOURCE_PATH = "/api/testit/session-revoke-one-probe"
RESOURCE = "https://oauth.testit.example" + RESOURCE_PATH
SID_RE = re.compile(r"^[0-9a-f]{32}$")


def _new_ip():
    octets = uuid.uuid4().int
    return "10.%d.%d.%d" % ((octets >> 16) & 0xFF, (octets >> 8) & 0xFF, octets & 0xFF)


def _client(opts, access_token=None):
    """A client with its own source address (nginx sets X-Real-IP)."""
    from testit.client import RestClient
    client = RestClient(opts.client.host)
    client.headers["X-Real-IP"] = _new_ip()
    if access_token:
        client.access_token = access_token
        client.is_authenticated = True
    return client


def _user(pk):
    from mojo.apps.account.models import User
    return User.objects.get(pk=pk)


def _sign_in(opts, username):
    """One signed-in device: the token pair it was given."""
    resp = _client(opts).post("/api/login", {"username": username, "password": PWORD})
    data = resp.response.data
    assert_eq(resp.status_code, 200, f"{username} must be able to sign in, got {resp.status_code}: {resp.response}")
    assert_true(data and data.access_token and data.refresh_token,
                f"sign-in must answer with a token pair, got {data}")
    return data


def _claims(token):
    from mojo.apps.account.utils.jwtoken import JWToken
    return JWToken().decode(token, validate=False)


def _token_works(opts, token):
    """True when the token still reads its account as a bearer."""
    return _client(opts, token).get("/api/user/me").status_code == 200


def _refresh(opts, refresh_token):
    return _client(opts).post("/api/auth/token/refresh", {"refresh_token": refresh_token})


def _refresh_works(opts, refresh_token):
    return _refresh(opts, refresh_token).status_code == 200


def _revoke(opts, access_token=None, body=None, headers=None):
    client = _client(opts, access_token)
    return client.post(REVOKE, body or {}, headers=headers or {})


def _revoked_flag(resp):
    return ((resp.json or {}).get("data") or {}).get("revoked")


def _assert_dead(opts, pair, what):
    assert_true(not _token_works(opts, pair.access_token),
                f"{what}: the revoked session's access token must be refused")
    assert_true(not _token_works(opts, pair.refresh_token),
                f"{what}: the revoked session's refresh token must be refused as a bearer")
    resp = _refresh(opts, pair.refresh_token)
    assert_eq(resp.status_code, 401,
              f"{what}: the revoked session's refresh token must not buy a new pair, got {resp.status_code}")


def _assert_alive(opts, pair, what):
    assert_true(_token_works(opts, pair.access_token),
                f"{what}: the account's other session must keep working")
    assert_true(_token_works(opts, pair.refresh_token),
                f"{what}: the other session's refresh token must still work as a bearer")


def _logout_rows(pk):
    from mojo.apps.incident.models.event import Event
    return Event.objects.filter(uid=pk, category="sessions:logout").count()


@th.django_unit_setup()
def setup_session_revoke_one(opts):
    from mojo.apps.account.models import Group, OAuthClient, User
    from mojo.decorators import limits

    User.objects.filter(username__in=list(USERS)).delete()
    Group.objects.filter(name=GROUP).delete()
    OAuthClient.objects.filter(client_id=CLIENT_ID).delete()
    for name in USERS:
        user = User(username=name, display_name=name, email=f"{name}@example.com")
        user.save()
        user.is_email_verified = True
        user.save_password(PWORD)
        user.remove_all_permissions()
        setattr(opts, f"{name}_id", user.pk)
        limits.clear_account_limits(user.pk)
    group = Group(name=GROUP)
    group.save()
    group.add_member(_user(opts.sro_keys_id))
    opts.sro_group_id = group.pk
    OAuthClient(client_id=CLIENT_ID, kind="dcr", client_name="Session Revoke One",
                redirect_uris=["http://127.0.0.1:8200/cb"]).save()


# -----------------------------------------------------------------
# One session ends; the other keeps working
# -----------------------------------------------------------------

@th.tier("core")
@th.django_unit_test("session revoke: one session ends, the account's other session keeps working")
def test_revoke_one_keeps_the_other(opts):
    a = _sign_in(opts, "sro_two")
    b = _sign_in(opts, "sro_two")
    assert_true(_claims(a.access_token).sid != _claims(b.access_token).sid,
                "two sign-ins must be two sessions")
    before = _logout_rows(opts.sro_two_id)

    resp = _revoke(opts, a.access_token)
    assert_eq(resp.status_code, 200, f"revoking one's own session must succeed, got {resp.status_code}: {resp.json}")
    assert_true(_revoked_flag(resp) is True, f"the session must be reported revoked: {resp.json}")

    _assert_dead(opts, a, "revoke by access token")
    _assert_alive(opts, b, "revoke by access token")
    assert_true(_refresh_works(opts, b.refresh_token),
                "the other session's refresh token must still buy a new pair")
    assert_eq(_logout_rows(opts.sro_two_id), before + 1,
              "one sessions:logout history row per successful revoke")


@th.django_unit_test("session revoke: after a refresh, both the old and the new pair are refused")
def test_revoke_after_refresh(opts):
    a = _sign_in(opts, "sro_refresh")
    b = _sign_in(opts, "sro_refresh")
    resp = _refresh(opts, a.refresh_token)
    assert_eq(resp.status_code, 200, f"refresh must work before the revoke, got {resp.status_code}")
    renewed = resp.response.data
    assert_eq(_claims(renewed.access_token).sid, _claims(a.access_token).sid,
              "a refresh keeps the session id")

    resp = _revoke(opts, renewed.access_token)
    assert_true(resp.status_code == 200 and _revoked_flag(resp) is True,
                f"revoking with the refreshed token must succeed: {resp.status_code} {resp.json}")
    _assert_dead(opts, a, "old pair after refresh")
    _assert_dead(opts, renewed, "new pair after refresh")
    _assert_alive(opts, b, "after refresh")


@th.django_unit_test("session revoke: a refresh_token in the body, with no header, revokes; an expired access token must use it")
def test_revoke_by_refresh_token(opts):
    from mojo.apps.account.utils.jwtoken import JWToken

    a = _sign_in(opts, "sro_body")
    b = _sign_in(opts, "sro_body")
    claims = _claims(a.access_token)
    expired = JWToken(_user(opts.sro_body_id).get_auth_key(), access_token_expiry=-1).create_access_token(
        uid=claims.uid, sid=claims.sid)
    resp = _revoke(opts, expired)
    assert_eq(resp.status_code, 401,
              f"an expired access token in the header is refused before the view, got {resp.status_code}")

    resp = _revoke(opts, body={"refresh_token": a.refresh_token})
    assert_true(resp.status_code == 200 and _revoked_flag(resp) is True,
                f"the body refresh_token must revoke its session: {resp.status_code} {resp.json}")
    _assert_dead(opts, a, "revoke by refresh_token")
    _assert_alive(opts, b, "revoke by refresh_token")

    resp = _revoke(opts, body={"refresh_token": b.access_token})
    assert_eq(resp.status_code, 401, f"an access token is not a refresh_token, got {resp.status_code}")
    resp = _revoke(opts, body={"refresh_token": "not-a-token"})
    assert_eq(resp.status_code, 401, f"garbage is refused, got {resp.status_code}")
    _assert_alive(opts, b, "after refused body tokens")


@th.django_unit_test("session revoke: a token without a session id is not revoked until it refreshes")
def test_legacy_token(opts):
    from mojo.apps.account.utils.jwtoken import JWToken

    user = _user(opts.sro_legacy_id)
    legacy = JWToken(user.get_auth_key()).create(uid=user.pk)
    assert_true("sid" not in _claims(legacy.access_token), "the legacy pair has no session id")

    resp = _revoke(opts, legacy.access_token)
    assert_true(resp.status_code == 200 and _revoked_flag(resp) is False,
                f"a legacy token is answered revoked=false: {resp.status_code} {resp.json}")
    assert_true(_token_works(opts, legacy.access_token), "a legacy token keeps working until it refreshes")

    resp = _refresh(opts, legacy.refresh_token)
    assert_eq(resp.status_code, 200, f"the legacy refresh must work, got {resp.status_code}")
    renewed = resp.response.data
    assert_true(SID_RE.match(_claims(renewed.access_token).get("sid") or ""),
                "a legacy session gets a session id on its next refresh")
    resp = _revoke(opts, renewed.access_token)
    assert_true(resp.status_code == 200 and _revoked_flag(resp) is True,
                f"the refreshed pair can be revoked: {resp.status_code} {resp.json}")
    _assert_dead(opts, renewed, "refreshed legacy pair")


@th.django_unit_test("session revoke: API keys, group keys, OAuth-server tokens and anonymous callers are refused")
def test_refused_callers(opts):
    from mojo.apps.account.models import ApiKey, Group, OAuthClient
    from mojo.apps.account.models.user_api_key import UserAPIKey
    from mojo.apps.account.services.oauth_server import tokens as oauth_tokens

    session = _sign_in(opts, "sro_keys")
    # Loaded after the sign-in, which may have given the account its key: a
    # stale copy would mint a new one and end every session.
    user = _user(opts.sro_keys_id)

    UserAPIKey.objects.filter(user=user).delete()
    key = UserAPIKey.create_for_user(user, expire_days=1, label="sro")
    resp = _revoke(opts, key.token)
    assert_eq(resp.status_code, 403, f"a per-user API key is refused, got {resp.status_code}")

    group = Group.objects.get(pk=opts.sro_group_id)
    ApiKey.objects.filter(group=group).delete()
    _api_key, raw = ApiKey.create_for_group(group, "sro", user=user, override_user=True)
    resp = _revoke(opts, headers={"Authorization": f"apikey {raw}"})
    assert_eq(resp.status_code, 403, f"a group ApiKey acting as the member is refused, got {resp.status_code}")

    client_row = OAuthClient.objects.get(client_id=CLIENT_ID)
    grant = oauth_tokens.create_grant(user, client_row, ["mcp"], RESOURCE, int(time.time()))
    resp = _revoke(opts, oauth_tokens.mint_access_token(grant))
    assert_true(resp.status_code in (401, 403),
                f"an OAuth-server token is refused, got {resp.status_code}")

    resp = _revoke(opts)
    assert_eq(resp.status_code, 401, f"an anonymous caller is refused, got {resp.status_code}")

    other = _sign_in(opts, "sro_other")
    resp = _revoke(opts, other.access_token, body={"refresh_token": session.refresh_token})
    assert_eq(resp.status_code, 403, f"another account's refresh_token is refused, got {resp.status_code}: {resp.json}")
    _assert_alive(opts, session, "after refused callers")
    _assert_alive(opts, other, "after refused callers")


@th.django_unit_test("session revoke: every session minter stamps or carries a 32-hex session id")
def test_minters_carry_sid(opts):
    from objict import objict

    a = _sign_in(opts, "sro_claims")
    sid = _claims(a.access_token).get("sid")
    assert_true(SID_RE.match(sid or ""), f"a sign-in stamps a 32-hex session id: {sid}")
    assert_eq(_claims(a.refresh_token).get("sid"), sid, "both tokens of a sign-in carry the same session id")

    renewed = _refresh(opts, a.refresh_token).response.data
    assert_eq((_claims(renewed.access_token).get("sid"), _claims(renewed.refresh_token).get("sid")),
              (sid, sid), "a refresh carries the session id on both tokens")

    user = _user(opts.sro_claims_id)
    request = objict(user=user, auth_token=objict(prefix="bearer", token=renewed.access_token))
    own = user._own_session_tokens(request)
    assert_true(own is not None, "the caller's own password change re-issues its tokens")
    assert_eq(_claims(own["access_token"]).get("sid"), sid, "a password change keeps the session id")

    minted = user.generate_jwt()
    assert_true(SID_RE.match(_claims(minted.access_token).get("sid") or ""),
                "generate_jwt stamps a session id")


@th.django_unit_test("session revoke: a row is kept for the longest token lifetime and expired rows are purged")
def test_retention_and_purge(opts):
    import datetime
    from mojo.apps.account.models import RevokedSession, User
    from mojo.helpers import dates

    user = _user(opts.sro_retain_id)
    RevokedSession.objects.filter(user=user).delete()
    stale = RevokedSession.objects.create(
        user=user, sid=uuid.uuid4().hex, expires=dates.utcnow() - datetime.timedelta(seconds=1))

    a = _sign_in(opts, "sro_retain")
    started = dates.utcnow()
    resp = _revoke(opts, a.access_token)
    assert_true(resp.status_code == 200 and _revoked_flag(resp) is True,
                f"revoke must succeed: {resp.status_code} {resp.json}")
    row = RevokedSession.objects.get(sid=_claims(a.access_token).sid)
    longest = max(User.session_token_expiries(user))
    assert_true(row.expires >= started + datetime.timedelta(seconds=longest),
                f"the row must outlive every token of the session: {row.expires} < now + {longest}s")
    assert_eq(row.user_id, user.pk, "the row belongs to the session's account")
    assert_true(not RevokedSession.objects.filter(pk=stale.pk).exists(),
                "an expired row is purged by the next revoke")


@th.django_unit_test("session revoke: a repeat call with the revoked token is a 401")
def test_repeat_call(opts):
    a = _sign_in(opts, "sro_repeat")
    first = _revoke(opts, a.access_token)
    assert_true(first.status_code == 200 and _revoked_flag(first) is True,
                f"the first call revokes: {first.status_code} {first.json}")
    again = _revoke(opts, a.access_token)
    assert_eq(again.status_code, 401, f"a repeat call with the revoked bearer is a 401, got {again.status_code}")
    again = _revoke(opts, body={"refresh_token": a.refresh_token})
    assert_eq(again.status_code, 401, f"a repeat call with the revoked refresh token is a 401, got {again.status_code}")
