"""
A connection an administrator switched off never signs anyone in (#12573).

Step 1 of _find_or_create_user refuses an OAuthConnection with is_active False
before the email check: 403 with OAUTH_CONNECTION_INACTIVE_MESSAGE and one
level-5 oauth:connection_inactive incident that names no address. Nothing is
adopted, conn.email is not refreshed, and steps 2 and 3 never run, so no
second connection is made for the same identity.
"""
import uuid as _uuid

from testit import helpers as th

TESTIT_TIER = "extended"


def _suffix():
    return _uuid.uuid4().hex[:10]


def _linked(provider, email, *, conn_email=None, active_conn=False, active_user=True):
    """A user and a connection for `provider`, switched off by default."""
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    user = User(username=f"inactive-{_suffix()}", email=email)
    user.is_email_verified = bool(email)
    user.is_active = active_user
    user.save()
    conn = OAuthConnection.objects.create(
        user=user, provider=provider, provider_uid=f"{provider}-inactive-{_suffix()}",
        email=conn_email if conn_email is not None else email, is_active=active_conn)
    return user, conn


def _cleanup(*users):
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.incident.models.event import Event
    for user in users:
        if user is None or user.pk is None:
            continue
        Event.objects.filter(category="oauth:connection_inactive", model_id=user.pk).delete()
        OAuthConnection.objects.filter(user=user).delete()
        user.delete()


def _events(user):
    from mojo.apps.incident.models.event import Event
    return list(Event.objects.filter(category="oauth:connection_inactive", model_id=user.pk))


def _assert_refused(provider, conn, profile, user, *, addresses=()):
    """403 with the message, nothing written, one incident naming no address."""
    from mojo import errors as merrors
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user, OAUTH_CONNECTION_INACTIVE_MESSAGE

    before = (user.email, user.is_email_verified, conn.email, conn.is_active)
    rows = OAuthConnection.objects.filter(provider=provider, provider_uid=conn.provider_uid).count()
    try:
        _find_or_create_user(provider, profile)
    except merrors.PermissionDeniedException as exc:
        assert exc.status == 403, f"expected 403, got {exc.status}"
        assert exc.reason == OAUTH_CONNECTION_INACTIVE_MESSAGE, f"expected the inactive message, got {exc.reason!r}"
    else:
        assert False, f"a switched-off connection must not sign in: {profile!r}"
    user.refresh_from_db()
    conn.refresh_from_db()
    assert (user.email, user.is_email_verified, conn.email, conn.is_active) == before, \
        "the account and the connection must not change"
    assert OAuthConnection.objects.filter(provider=provider, provider_uid=conn.provider_uid).count() == rows, \
        "no second connection may be made for the identity"
    events = _events(user)
    assert len(events) == 1, f"expected one oauth:connection_inactive incident, got {len(events)}"
    assert events[0].level == 5, f"incident level should be 5, got {events[0].level}"
    assert f"User {user.pk} " in events[0].details, "the incident names the account by id"
    for address in addresses:
        if address:
            assert address.lower() not in (events[0].details or "").lower(), \
                f"the incident must not name {address!r}"


@th.django_unit_test("inactive connection: refused with 403 and one incident naming no address")
def test_inactive_refused(opts):
    email = f"inactive-same-{_suffix()}@example.com"
    user, conn = _linked("google", email)
    try:
        _assert_refused("google", conn, {"uid": conn.provider_uid, "email": email, "email_verified": True},
                        user, addresses=(email,))
    finally:
        _cleanup(user)


@th.django_unit_test("inactive connection: an email-less account adopts nothing")
def test_inactive_adopts_nothing(opts):
    user, conn = _linked("google", None, conn_email="")
    email = f"inactive-adopt-{_suffix()}@example.com"
    try:
        _assert_refused("google", conn, {"uid": conn.provider_uid, "email": email, "email_verified": True},
                        user, addresses=(email,))
        assert not user.email, f"nothing may be adopted, got {user.email!r}"
    finally:
        _cleanup(user)


@th.django_unit_test("inactive connection: a different provider email does not refresh conn.email")
def test_inactive_conn_email_not_refreshed(opts):
    email = f"inactive-conn-{_suffix()}@example.com"
    old = f"inactive-old-{_suffix()}@example.com"
    user, conn = _linked("github", email, conn_email=old)
    try:
        _assert_refused("github", conn, {"uid": conn.provider_uid, "email": email, "email_verified": True},
                        user, addresses=(email, old))
        assert conn.email == old
    finally:
        _cleanup(user)


@th.django_unit_test("inactive connection: no second connection, even with another account's email")
def test_inactive_no_second_row(opts):
    """A matching email on another account must not reach step 2's link."""
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    other_email = f"inactive-other-{_suffix()}@example.com"
    other = User(username=f"inactive-other-{_suffix()}", email=other_email)
    other.is_email_verified = True
    other.save()
    user, conn = _linked("google", f"inactive-owner-{_suffix()}@example.com")
    try:
        _assert_refused("google", conn, {"uid": conn.provider_uid, "email": other_email, "email_verified": True},
                        user, addresses=(other_email,))
        assert not OAuthConnection.objects.filter(user=other).exists(), "nothing may link to the other account"
    finally:
        _cleanup(user, other)


@th.django_unit_test("inactive connection: on a disabled account the inactive refusal comes first")
def test_inactive_before_disabled(opts):
    email = f"inactive-disabled-{_suffix()}@example.com"
    user, conn = _linked("microsoft", email, active_user=False)
    try:
        _assert_refused("microsoft", conn, {"uid": conn.provider_uid, "email": email, "email_verified": True},
                        user, addresses=(email,))
    finally:
        _cleanup(user)


@th.django_unit_test("inactive connection: switched back on, it signs in")
def test_reactivated_signs_in(opts):
    from mojo.apps.account.rest.oauth import _find_or_create_user
    email = f"inactive-back-{_suffix()}@example.com"
    user, conn = _linked("google", email)
    try:
        conn.is_active = True
        conn.save()
        found, found_conn, created = _find_or_create_user(
            "google", {"uid": conn.provider_uid, "email": email, "email_verified": True})
        assert found.pk == user.pk and found_conn.pk == conn.pk and created is False
        assert not _events(user)
    finally:
        _cleanup(user)
