"""
A sign-in through a linked connection must carry the account's email (#12569).

Step 1 of _find_or_create_user (an existing OAuthConnection) now checks the
provider email against User.email: equal after trimming and lowercasing, and
confirmed by the provider (email_verified True or absent) or by us
(User.is_email_verified). Otherwise 403 with LINKED_EMAIL_MISMATCH_MESSAGE and
one oauth:email_mismatch incident that names no address. An account with no
email adopts a provider-confirmed email that no other account uses (Ian's D1,
the plan default "Adopt").
"""
import uuid as _uuid

from testit import helpers as th

TESTIT_TIER = "extended"


def _suffix():
    return _uuid.uuid4().hex[:10]


def _linked(provider, email, verified=True, conn_email=None, username=None, active=True):
    """A user with `email` and a connection for `provider`; returns (user, uid)."""
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    user = User(username=username or f"linked-{_suffix()}", email=email)
    user.is_email_verified = verified
    user.is_active = active
    user.save()
    uid = f"{provider}-linked-{_suffix()}"
    OAuthConnection.objects.create(
        user=user, provider=provider, provider_uid=uid,
        email=conn_email if conn_email is not None else email)
    return user, uid


def _cleanup(*users):
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.incident.models.event import Event
    for user in users:
        if user is None or user.pk is None:
            continue
        Event.objects.filter(category="oauth:email_mismatch", model_id=user.pk).delete()
        OAuthConnection.objects.filter(user=user).delete()
        user.delete()


def _events(user):
    from mojo.apps.incident.models.event import Event
    return list(Event.objects.filter(category="oauth:email_mismatch", model_id=user.pk))


def _assert_refused(provider, profile, user, *, addresses=()):
    """403 with the one message, nothing written, one incident naming no address."""
    from mojo import errors as merrors
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user, LINKED_EMAIL_MISMATCH_MESSAGE

    before_email, before_verified = user.email, user.is_email_verified
    conn_before = OAuthConnection.objects.get(provider=provider, provider_uid=profile["uid"])
    try:
        _find_or_create_user(provider, profile)
    except merrors.PermissionDeniedException as exc:
        assert exc.status == 403, f"expected 403, got {exc.status}"
        assert exc.reason == LINKED_EMAIL_MISMATCH_MESSAGE, f"expected the mismatch message, got {exc.reason!r}"
    else:
        assert False, f"linked sign-in should be refused: {profile!r}"
    user.refresh_from_db()
    assert user.email == before_email, "the account's email must not change"
    assert user.is_email_verified == before_verified, "is_email_verified must not change"
    conn_after = OAuthConnection.objects.get(pk=conn_before.pk)
    assert conn_after.email == conn_before.email, "the connection must not change"
    assert conn_after.user_id == user.pk, "the connection must stay on its account"
    events = _events(user)
    assert len(events) == 1, f"expected one oauth:email_mismatch incident, got {len(events)}"
    text = f"{events[0].details or ''} {getattr(events[0], 'title', '') or ''}"
    for address in addresses:
        if address:
            assert address.lower() not in text.lower(), f"the incident must not name {address!r}: {text!r}"
    assert events[0].level == 5, f"incident level should be 5, got {events[0].level}"


@th.django_unit_test("linked email: the same email signs in")
def test_same_email_signs_in(opts):
    from mojo.apps.account.rest.oauth import _find_or_create_user
    email = f"linked-same-{_suffix()}@example.com"
    user, uid = _linked("google", email)
    try:
        signed_in, conn, created = _find_or_create_user(
            "google", {"uid": uid, "email": email, "email_verified": True, "display_name": "x"})
        assert signed_in.pk == user.pk and created is False
        assert not _events(user), "an allowed sign-in records no incident"
    finally:
        _cleanup(user)


@th.django_unit_test("linked email: case and whitespace differences still sign in")
def test_case_and_space_sign_in(opts):
    from mojo.apps.account.rest.oauth import _find_or_create_user
    email = f"linked-case-{_suffix()}@example.com"
    user, uid = _linked("google", email)
    try:
        signed_in, conn, _ = _find_or_create_user(
            "google", {"uid": uid, "email": f"  {email.upper()} ", "email_verified": True})
        assert signed_in.pk == user.pk
    finally:
        _cleanup(user)


@th.django_unit_test("linked email: a different email is refused with one incident naming no address")
def test_different_email_refused(opts):
    email = f"linked-diff-{_suffix()}@example.com"
    other = f"linked-other-{_suffix()}@example.com"
    user, uid = _linked("google", email)
    try:
        _assert_refused("google", {"uid": uid, "email": other, "email_verified": True},
                        user, addresses=(email, other))
    finally:
        _cleanup(user)


@th.django_unit_test("linked email: the incident names neither address when the username is an email")
def test_incident_with_email_username(opts):
    email = f"linked-uname-{_suffix()}@example.com"
    other = f"linked-other-{_suffix()}@example.com"
    user, uid = _linked("microsoft", email, username=email)
    try:
        _assert_refused("microsoft", {"uid": uid, "email": other, "email_verified": True},
                        user, addresses=(email, other))
        assert f"User {user.pk} " in _events(user)[0].details, "the incident names the account by id"
    finally:
        _cleanup(user)


@th.django_unit_test("linked email: an empty provider email is refused")
def test_empty_provider_email_refused(opts):
    email = f"linked-empty-{_suffix()}@example.com"
    user, uid = _linked("microsoft", email)
    try:
        _assert_refused("microsoft", {"uid": uid, "email": None, "email_verified": False},
                        user, addresses=(email,))
    finally:
        _cleanup(user)


@th.django_unit_test("linked email: an unverified match is refused unless we verified the account")
def test_unverified_match(opts):
    from mojo.apps.account.rest.oauth import _find_or_create_user
    email = f"linked-unver-{_suffix()}@example.com"
    unproven, uid1 = _linked("microsoft", email, verified=False)
    proven = None
    try:
        _assert_refused("microsoft", {"uid": uid1, "email": email, "email_verified": False},
                        unproven, addresses=(email,))
        email2 = f"linked-proven-{_suffix()}@example.com"
        proven, uid2 = _linked("microsoft", email2, verified=True)
        signed_in, _, _ = _find_or_create_user(
            "microsoft", {"uid": uid2, "email": email2, "email_verified": False})
        assert signed_in.pk == proven.pk, "our own verification counts (#12255 code-proven accounts)"
    finally:
        _cleanup(unproven, proven)


@th.django_unit_test("linked email: a provider without the flag is trusted on a match")
def test_no_flag_trusted(opts):
    from mojo.apps.account.rest.oauth import _find_or_create_user
    email = f"linked-noflag-{_suffix()}@example.com"
    user, uid = _linked("acme_custom", email, verified=False)
    try:
        signed_in, _, _ = _find_or_create_user("acme_custom", {"uid": uid, "email": email})
        assert signed_in.pk == user.pk
    finally:
        _cleanup(user)


@th.django_unit_test("linked email: an allowed sign-in refreshes the connection's email")
def test_conn_email_refreshed(opts):
    from mojo.apps.account.rest.oauth import _find_or_create_user
    email = f"linked-refresh-{_suffix()}@example.com"
    user, uid = _linked("google", email, conn_email=f"old-{_suffix()}@example.com")
    try:
        _, conn, _ = _find_or_create_user("google", {"uid": uid, "email": email, "email_verified": True})
        assert conn.email == email, f"conn.email should become the provider email, got {conn.email!r}"
    finally:
        _cleanup(user)


# -----------------------------------------------------------------
# D1: accounts with no email (default "Adopt")
# -----------------------------------------------------------------

@th.django_unit_test("linked email D1: an email-less account adopts a confirmed email nobody uses")
def test_d1_adopt(opts):
    from mojo.apps.account.rest.oauth import _find_or_create_user
    user, uid = _linked("google", None, verified=False, conn_email="")
    email = f"linked-adopt-{_suffix()}@example.com"
    try:
        signed_in, conn, _ = _find_or_create_user(
            "google", {"uid": uid, "email": f" {email.upper()}", "email_verified": True})
        assert signed_in.pk == user.pk
        user.refresh_from_db()
        assert user.email == email, f"the account should adopt the email, got {user.email!r}"
        assert user.is_email_verified is True, "the adopted email is verified"
        assert conn.email == email
        assert not _events(user)
    finally:
        _cleanup(user)


@th.django_unit_test("linked email D1: an email-less account refuses an unconfirmed email")
def test_d1_unconfirmed_refused(opts):
    user, uid = _linked("microsoft", None, verified=False, conn_email="")
    email = f"linked-d1-unver-{_suffix()}@example.com"
    try:
        _assert_refused("microsoft", {"uid": uid, "email": email, "email_verified": False},
                        user, addresses=(email,))
    finally:
        _cleanup(user)


@th.django_unit_test("linked email D1: an email-less account refuses an email another account uses")
def test_d1_taken_refused(opts):
    from mojo.apps.account.models import User
    email = f"linked-d1-taken-{_suffix()}@example.com"
    holder = User(username=f"holder-{_suffix()}", email=email)
    holder.save()
    user, uid = _linked("google", None, verified=False, conn_email="")
    try:
        _assert_refused("google", {"uid": uid, "email": email.upper(), "email_verified": True},
                        user, addresses=(email,))
        holder.refresh_from_db()
        assert holder.email == email
    finally:
        _cleanup(user)
        holder.delete()


@th.django_unit_test("linked email D1: an email-less account with no provider email is refused")
def test_d1_nothing_refused(opts):
    user, uid = _linked("google", None, verified=False, conn_email="")
    try:
        _assert_refused("google", {"uid": uid, "email": "", "email_verified": True}, user)
    finally:
        _cleanup(user)


@th.django_unit_test("linked email D1: an email given to the account after it was read is not overwritten")
def test_d1_stale_account_not_overwritten(opts):
    """conn.user is read before adoption; a concurrent email must win the row."""
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo import errors as merrors
    from mojo.apps.account.rest.oauth import _assert_linked_email, LINKED_EMAIL_MISMATCH_MESSAGE
    user, uid = _linked("google", None, verified=False, conn_email="")
    committed = f"linked-committed-{_suffix()}@example.com"
    supplied = f"linked-supplied-{_suffix()}@example.com"
    try:
        stale = OAuthConnection.objects.select_related("user").get(provider="google", provider_uid=uid)
        assert not stale.user.email
        User.objects.filter(pk=user.pk).update(email=committed, is_email_verified=True)
        # Different from the email now on the row: refused, the row kept.
        try:
            _assert_linked_email("google", stale, {"uid": uid, "email": supplied, "email_verified": True})
        except merrors.PermissionDeniedException as exc:
            assert exc.status == 403 and exc.reason == LINKED_EMAIL_MISMATCH_MESSAGE, f"got {exc.status} {exc.reason!r}"
        else:
            assert False, "a stale email-less read must not adopt over a committed email"
        user.refresh_from_db()
        assert user.email == committed, f"a stale read must not overwrite the account's email, got {user.email!r}"
        assert len(_events(user)) == 1, "one oauth:email_mismatch incident"
        # The same email as the row: signs in, nothing rewritten.
        stale = OAuthConnection.objects.select_related("user").get(provider="google", provider_uid=uid)
        stale.user.email = None
        _assert_linked_email("google", stale, {"uid": uid, "email": committed, "email_verified": True})
        assert stale.user.email == committed
        user.refresh_from_db()
        assert user.email == committed and user.is_email_verified is True
    finally:
        _cleanup(user)


@th.django_unit_test("linked email D1: a disabled email-less account adopts nothing")
def test_d1_disabled_adopts_nothing(opts):
    from mojo.apps.account.rest.oauth import _find_or_create_user
    user, uid = _linked("google", None, verified=False, conn_email="", active=False)
    email = f"linked-disabled-{_suffix()}@example.com"
    try:
        found, _conn, _ = _find_or_create_user(
            "google", {"uid": uid, "email": email, "email_verified": True})
        assert found.pk == user.pk and not found.is_active
        user.refresh_from_db()
        assert not user.email, f"a disabled account must not adopt an email, got {user.email!r}"
        assert user.is_email_verified is False
        assert not _events(user)
    finally:
        _cleanup(user)
