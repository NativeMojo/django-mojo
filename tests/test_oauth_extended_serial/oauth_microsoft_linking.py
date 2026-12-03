"""
Microsoft account linking (maestro #9105, plan #8967 B3 and "Settled first").

Calls ``_find_or_create_user`` and ``_lookup_known_user`` directly with
Microsoft-shaped profiles. Email links accounts only when Microsoft verified
it (``email_verified`` True, from ``xms_edov``); an unverified email never
links, and a new account on it waits for our own email code (#12255, the
held sign-up is covered in oauth_microsoft_pending.py). No email at all is
always refused (#12255 D1).
"""
from testit import helpers as th

PROVIDER = "microsoft"
TID = "72f988bf-86f1-41af-91ab-2d7cd011db47"


def _profile(oid, email, verified, **extra):
    profile = {
        "uid": f"{TID}:{oid}",
        "email": email,
        "email_verified": verified,
        "display_name": extra.pop("display_name", "Ms Linking User"),
        "given_name": extra.pop("given_name", None),
        "family_name": extra.pop("family_name", None),
    }
    profile.update(extra)
    return profile


def _clean(emails=(), oids=(), usernames=()):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    for oid in oids:
        conn = OAuthConnection.objects.filter(
            provider=PROVIDER, provider_uid=f"{TID}:{oid}").select_related("user").first()
        if conn:
            conn.user.delete()
    if emails:
        User.objects.filter(email__in=list(emails)).delete()
        OAuthConnection.objects.filter(provider=PROVIDER, email__in=list(emails)).delete()
    if usernames:
        User.objects.filter(username__in=list(usernames)).delete()


def _existing_user(username, email, verified=False):
    from mojo.apps.account.models import User
    user = User(username=username, email=email)
    user.is_email_verified = verified
    user.save()
    return user


@th.django_unit_test("microsoft linking: a verified email links to the existing account and verifies it")
def test_ms_link_verified(opts):
    from mojo.apps.account.rest.oauth import _find_or_create_user
    email, oid = "ms_link_verified@example.com", "oid-link-verified"
    _clean([email], [oid], ["ms_link_verified"])
    user = _existing_user("ms_link_verified", email, verified=False)
    try:
        linked, conn, created = _find_or_create_user(PROVIDER, _profile(oid, email, True))
        assert linked.pk == user.pk, "a verified email must link to the existing account"
        assert created is False, "linking must not report a new account"
        assert conn.provider_uid == f"{TID}:{oid}", f"connection uid must be tid:oid, got {conn.provider_uid}"
        user.refresh_from_db()
        assert user.is_email_verified is True, "linking on a verified email must mark it verified"
    finally:
        _clean([email], [oid], ["ms_link_verified"])


@th.django_unit_test("microsoft linking: an unverified or absent-verification email that matches an account is refused, creating nothing")
def test_ms_link_unverified_refused(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user
    email = "ms_link_refused@example.com"
    _clean([email], ["oid-refused-false", "oid-refused-absent"], ["ms_link_refused"])
    user = _existing_user("ms_link_refused", email, verified=False)
    try:
        users_before = User.objects.count()
        # get_profile maps an absent xms_edov to False (test_ms_profile_shape);
        # here the two oids check a second refusal creates nothing either.
        for oid in ("oid-refused-false", "oid-refused-absent"):
            profile = _profile(oid, email, False)
            raised = None
            try:
                _find_or_create_user(PROVIDER, profile)
            except merrors.PermissionDeniedException as exc:
                raised = exc
            assert raised is not None, f"{oid}: an unverified email matching an account must be refused"
            assert "already uses this email" in str(raised), f"{oid}: refusal wording, got {raised}"
            assert not OAuthConnection.objects.filter(
                provider=PROVIDER, provider_uid=f"{TID}:{oid}").exists(), \
                f"{oid}: no connection may be created on refusal"
        assert User.objects.count() == users_before, "no user may be created on refusal"
        user.refresh_from_db()
        assert user.is_email_verified is False, "a refused sign-in must not verify the existing email"
    finally:
        _clean([email], ["oid-refused-false", "oid-refused-absent"], ["ms_link_refused"])


@th.django_unit_test("microsoft linking: an unverified new email creates nothing and starts a pending sign-up")
def test_ms_create_unverified_starts_pending(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _EmailProofRequired, _find_or_create_user
    email, oid = "ms_unverified_new@example.com", "oid-unverified-new"
    _clean([email], [oid])
    try:
        users_before = User.objects.count()
        raised = None
        try:
            _find_or_create_user(
                PROVIDER, _profile(oid, email, False, given_name="Grace", family_name="Hopper"))
        except _EmailProofRequired as exc:
            raised = exc
        assert raised is not None, \
            "an unverified new email must ask for email proof (on_oauth_complete then holds the sign-up)"
        assert User.objects.count() == users_before, "no user may be created before the email is proven"
        assert not User.objects.filter(email=email).exists(), "no account may hold the unverified address"
        assert not OAuthConnection.objects.filter(
            provider=PROVIDER, provider_uid=f"{TID}:{oid}").exists(), \
            "no connection may be created before the email is proven"
    finally:
        _clean([email], [oid])


@th.django_unit_test("microsoft linking: a verified new email creates a verified account with that email")
def test_ms_create_verified(opts):
    from mojo.apps.account.rest.oauth import _find_or_create_user
    email, oid = "ms_verified_new@example.com", "oid-verified-new"
    _clean([email], [oid])
    try:
        user, conn, created = _find_or_create_user(PROVIDER, _profile(oid, email, True))
        assert created is True, "an unknown identity must create an account"
        assert user.email == email, f"a verified email is claimed, got {user.email}"
        assert user.is_email_verified is True, "a verified email creates a verified account"
    finally:
        _clean([email], [oid])


@th.django_unit_test("microsoft linking: no email at all is refused, creating nothing (#10926)")
def test_ms_no_email_refused(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import MICROSOFT_NO_EMAIL_MESSAGE, _find_or_create_user
    oid = "0f0e0d0c-0b0a-0908-0706-050403020101"
    _clean([], [oid])
    try:
        users_before = User.objects.count()
        raised = None
        try:
            _find_or_create_user(PROVIDER, _profile(oid, None, False, display_name=None))
        except merrors.PermissionDeniedException as exc:
            raised = exc
        assert raised is not None, "a first Microsoft sign-in with no email must be refused"
        assert MICROSOFT_NO_EMAIL_MESSAGE in str(raised), f"refusal must carry the no-email message, got {raised}"
        assert User.objects.count() == users_before, "no user may be created when the sign-in is refused"
        assert not OAuthConnection.objects.filter(
            provider=PROVIDER, provider_uid=f"{TID}:{oid}").exists(), \
            "no connection may be created when the sign-in is refused"
    finally:
        _clean([], [oid])


@th.django_unit_test("microsoft linking: no email is refused even with MICROSOFT_REQUIRE_EMAIL=False set, creating nothing (D1)")
def test_ms_no_email_refused_setting_ignored(opts):
    from django.conf import settings as django_settings
    from mojo import errors as merrors
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import MICROSOFT_NO_EMAIL_MESSAGE, _find_or_create_user
    oid = "0f0e0d0c-0b0a-0908-0706-050403020100"
    _clean([], [oid])
    original = getattr(django_settings, "MICROSOFT_REQUIRE_EMAIL", None)
    # A leftover setting from before #12255 must change nothing.
    django_settings.MICROSOFT_REQUIRE_EMAIL = False
    try:
        users_before = User.objects.count()
        raised = None
        try:
            _find_or_create_user(PROVIDER, _profile(oid, None, False, display_name=None))
        except merrors.PermissionDeniedException as exc:
            raised = exc
        assert raised is not None, "a leftover MICROSOFT_REQUIRE_EMAIL=False must not let no email sign up"
        assert getattr(raised, "status", None) == 403, f"the refusal must be a 403, got {getattr(raised, 'status', None)}"
        assert MICROSOFT_NO_EMAIL_MESSAGE in str(raised), f"refusal must carry the no-email message, got {raised}"
        assert User.objects.count() == users_before, "no user may be created when the sign-in is refused"
        assert not OAuthConnection.objects.filter(
            provider=PROVIDER, provider_uid=f"{TID}:{oid}").exists(), \
            "no connection may be created when the sign-in is refused"
    finally:
        if original is None:
            delattr(django_settings, "MICROSOFT_REQUIRE_EMAIL")
        else:
            django_settings.MICROSOFT_REQUIRE_EMAIL = original
        _clean([], [oid])


@th.django_unit_test("microsoft linking: an email-less account with no Microsoft email is refused (#12569)")
def test_ms_existing_connection_no_email(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user, LINKED_EMAIL_MISMATCH_MESSAGE
    oid = "oid-existing-no-email"
    _clean([], [oid], ["ms_existing_no_email"])
    user = User(username="ms_existing_no_email", email=None)
    user.save()
    OAuthConnection.objects.create(user=user, provider=PROVIDER, provider_uid=f"{TID}:{oid}", email=None)
    try:
        try:
            _find_or_create_user(PROVIDER, _profile(oid, None, False))
        except merrors.PermissionDeniedException as exc:
            assert exc.status == 403, f"expected 403, got {exc.status}"
            assert exc.reason == LINKED_EMAIL_MISMATCH_MESSAGE, f"got {exc.reason!r}"
        else:
            assert False, "a linked sign-in with no email on either side must be refused"
        user.refresh_from_db()
        assert user.email is None, "the account must not change"
    finally:
        _clean([], [oid], ["ms_existing_no_email"])


@th.django_unit_test("microsoft linking: with registration closed, no email gets the registration refusal first")
def test_ms_no_email_registration_closed_first(opts):
    from django.conf import settings as django_settings
    from mojo import errors as merrors
    from mojo.apps.account.rest.oauth import MICROSOFT_NO_EMAIL_MESSAGE, _find_or_create_user
    oid = "oid-no-email-reg-closed"
    _clean([], [oid])
    original = getattr(django_settings, "OAUTH_ALLOW_REGISTRATION", True)
    django_settings.OAUTH_ALLOW_REGISTRATION = False
    try:
        raised = None
        try:
            _find_or_create_user(PROVIDER, _profile(oid, None, False))
        except merrors.PermissionDeniedException as exc:
            raised = exc
        assert raised is not None, "closed registration must refuse the sign-in"
        assert "registration" in str(raised).lower(), f"the registration refusal must win, got {raised}"
        assert MICROSOFT_NO_EMAIL_MESSAGE not in str(raised), "the no-email message must not pre-empt closed registration"
    finally:
        django_settings.OAUTH_ALLOW_REGISTRATION = original
        _clean([], [oid])


@th.django_unit_test("microsoft linking: a known tid:oid with a different, unverified email is refused (#12569)")
def test_ms_existing_connection_wins(opts):
    from mojo import errors as merrors
    from mojo.apps.account.rest.oauth import _find_or_create_user, LINKED_EMAIL_MISMATCH_MESSAGE
    email, other, oid = "ms_conn_owner@example.com", "ms_conn_other@example.com", "oid-conn-wins"
    _clean([email, other], [oid], ["ms_conn_other"])
    other_user = _existing_user("ms_conn_other", other, verified=True)
    try:
        user, _, _ = _find_or_create_user(PROVIDER, _profile(oid, email, True))
        again, _, created = _find_or_create_user(PROVIDER, _profile(oid, email, True))
        assert again.pk == user.pk, "the same verified email signs in to the linked account"
        assert created is False, "no new account on a known tid:oid"
        try:
            _find_or_create_user(PROVIDER, _profile(oid, other, False))
        except merrors.PermissionDeniedException as exc:
            assert exc.status == 403 and exc.reason == LINKED_EMAIL_MISMATCH_MESSAGE, f"got {exc!r}"
        else:
            assert False, "a different email on a known tid:oid must be refused"
        other_user.refresh_from_db()
        assert not other_user.oauth_connections.filter(provider=PROVIDER).exists(), (
            "the sign-in must never move to the other account")
    finally:
        _clean([email, other], [oid], ["ms_conn_other"])


@th.django_unit_test("microsoft linking: the group's registration.methods gate covers microsoft")
def test_ms_registration_gate(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import Group
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import _find_or_create_user
    reg_uuid = "msr1234567890abcdef01234567890ab"
    oid = "oid-reg-gate"
    _clean([], [oid])
    Group.objects.filter(uuid=reg_uuid).delete()
    group = Group.objects.create(
        name="test-ms-reg-gated", uuid=reg_uuid, is_active=True,
        metadata={"auth_config": {"registration": {"methods": ["password"]}}})
    try:
        raised = False
        try:
            _find_or_create_user(PROVIDER, _profile(oid, None, False),
                                 state_data={"group_uuid": reg_uuid})
        except merrors.PermissionDeniedException:
            raised = True
        assert raised, "signup must be refused when the group's registration.methods omits microsoft"
        assert not OAuthConnection.objects.filter(provider=PROVIDER, provider_uid=f"{TID}:{oid}").exists(), \
            "no connection may be created when the gate blocks the signup"
    finally:
        _clean([], [oid])
        group.delete()


@th.django_unit_test("microsoft linking: the geofence pre-check ignores an unverified email")
def test_ms_lookup_known_user_ignores_unverified(opts):
    from mojo.apps.account.rest.oauth import _lookup_known_user
    email = "ms_geofence_lookup@example.com"
    _clean([email], [], ["ms_geofence_lookup"])
    user = _existing_user("ms_geofence_lookup", email, verified=True)
    try:
        assert _lookup_known_user(PROVIDER, _profile("oid-geo", email, False)) is None, \
            "an unverified email must not resolve another account (bypass_geofence borrowing)"
        found = _lookup_known_user(PROVIDER, _profile("oid-geo", email, True))
        assert found is not None and found.pk == user.pk, "a verified email still resolves the account"
    finally:
        _clean([email], [], ["ms_geofence_lookup"])


@th.django_unit_test("microsoft linking: an unverified sign-up, a wrong code or another sign-up's token leaves the address unclaimed")
def test_ms_pre_hijack_regression(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import User
    from mojo.apps.account.rest.oauth import _EmailProofRequired, _find_or_create_user
    from mojo.apps.account.services import oauth_pending
    from mojo.decorators.limits import clear_code_attempts
    email, oid = "ms_prehijack_victim@example.com", "oid-prehijack"
    other_email, other_oid = "ms_prehijack_other@example.com", "oid-prehijack-other"
    _clean([email, other_email], [oid, other_oid])
    clear_code_attempts(oauth_pending.CODE_KIND, email)
    clear_code_attempts(oauth_pending.CODE_KIND, other_email)
    tokens = []
    try:
        profile = _profile(oid, email, False)
        try:
            _find_or_create_user(PROVIDER, profile)
        except _EmailProofRequired:
            pass
        # Magic login and forgot-password resolve the account through
        # User.lookup_from_request -> User.lookup(email=...).
        assert User.lookup(email=email) is None, \
            "the attacker's Microsoft account must not be reachable by the victim's address"
        token, code, _ttl = oauth_pending.start(PROVIDER, profile, {})
        other_token, other_code, _ttl = oauth_pending.start(PROVIDER, _profile(other_oid, other_email, False), {})
        tokens += [token, other_token]
        wrong = "000000" if code != "000000" else "111111"
        for label, attempt_token, attempt_code in (
                ("a wrong code", token, wrong),
                ("another pending token with this sign-up's code", other_token, code)):
            if attempt_token == other_token and other_code == code:
                continue  # one-in-a-million collision: the two codes are the same
            refused = False
            try:
                oauth_pending.verify(attempt_token, attempt_code)
            except merrors.ValueException:
                refused = True
            assert refused, f"{label} must be refused"
            assert User.lookup(email=email) is None, f"{label} must leave the victim's address unclaimed"
            assert User.lookup(email=other_email) is None, f"{label} must not create the other sign-up's account"
    finally:
        for token in tokens:
            oauth_pending.discard(token)
        clear_code_attempts(oauth_pending.CODE_KIND, email)
        clear_code_attempts(oauth_pending.CODE_KIND, other_email)
        _clean([email, other_email], [oid, other_oid])
