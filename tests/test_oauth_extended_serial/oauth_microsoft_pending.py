"""
Microsoft sign-up with an unconfirmed email is held until our own code proves
the address (maestro #12255).

/complete cannot run here without a real provider, so its pending branch is
driven at the closest seam: ``_find_or_create_user`` raises
``_EmailProofRequired`` and on_oauth_complete hands the same arguments to
``_start_email_proof``, which these tests call in-process with its ``send=``
seam (the test project ships no mailbox, so a real send is never accepted).
The held sign-up is then made with ``oauth_pending.start`` and finished over
HTTP through the real ``verify_email`` endpoint. Resend is driven in-process
through its ``send=`` seam for the same mailbox reason. The race cases at the
end wrap ``oauth_pending._load`` / ``_store_start`` only to pause one request
while a competing one runs; the real functions still do all the work.
"""
import json
import time
import uuid as _uuid

from testit import helpers as th
from tests.test_register import _capture

PROVIDER = "microsoft"
TID = "72f988bf-86f1-41af-91ab-2d7cd011db47"
CAPTURE_REGISTER = "tests.test_register._capture.capture_register"
LOOPBACK = "127.0.0.1"
VERIFY_URL = "/api/auth/oauth/{provider}/verify_email"


def _suffix():
    return _uuid.uuid4().hex[:10]


def _identity():
    suffix = _suffix()
    return f"ms-pending-{suffix}@example.com", f"oid-pending-{suffix}"


def _profile(oid, email, **extra):
    profile = {
        "uid": f"{TID}:{oid}",
        "email": email,
        "email_verified": False,
        "display_name": "Pending Person",
        "given_name": "Pending",
        "family_name": "Person",
    }
    profile.update(extra)
    return profile


def _fresh(*emails):
    """Clear every counter these tests drive, before and after each case."""
    from mojo.apps.account.services import oauth_pending
    from mojo.decorators.limits import clear_code_attempts, clear_code_sends, clear_rate_limits
    clear_rate_limits(ip=LOOPBACK, key="oauth_email_verify")
    clear_rate_limits(ip=LOOPBACK, key="oauth_email_resend")
    for email in emails:
        clear_code_attempts(oauth_pending.CODE_KIND, email)
        clear_code_sends(oauth_pending.CODE_KIND, email)


def _clean(emails=(), oids=(), groups=()):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    for oid in oids:
        OAuthConnection.objects.filter(provider=PROVIDER, provider_uid=f"{TID}:{oid}").delete()
    if emails:
        User.objects.filter(email__in=list(emails)).delete()
    for group in groups:
        group.delete()
    _fresh(*emails)


def _nothing_created(email, oid, label):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    assert not User.objects.filter(email=email).exists(), f"{label}: no user may be created"
    assert not OAuthConnection.objects.filter(provider=PROVIDER, provider_uid=f"{TID}:{oid}").exists(), \
        f"{label}: no connection may be created"


def _verify(opts, token, code, provider=PROVIDER, headers=None):
    opts.client.logout()
    return opts.client.post(VERIFY_URL.format(provider=provider),
                            {"pending_token": token, "code": code}, headers=headers or {})


def _wrong(code):
    return "000000" if code != "000000" else "111111"


def _open_group(methods=("microsoft",)):
    from mojo.apps.account.models import Group
    return Group.objects.create(
        name=f"test-12255-{_suffix()}", uuid=_uuid.uuid4().hex, is_active=True,
        metadata={"auth_config": {"registration": {"methods": list(methods)}}})


class _Sender:
    """Stand-in for the mailbox sender, injected through the `send=` seam."""

    def __init__(self, accepted=True):
        self.accepted = accepted
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if not self.accepted:
            return None
        from mojo.apps.aws.models import SentMessage
        # An UNSAVED accepted SentMessage: the real result shape, no DB, no SES.
        return SentMessage(status="sending", ses_message_id=f"0100-12255-{_suffix()}")


def _request(path, data=None):
    """A RequestFactory POST carrying the attributes mojo middleware stamps."""
    from django.test import RequestFactory
    from objict import objict
    from mojo.middleware.mojo import ANONYMOUS_USER

    request = RequestFactory(REMOTE_ADDR=LOOPBACK).post(path, {})
    request.DATA = objict(data or {})
    request.ip = LOOPBACK
    request.user = ANONYMOUS_USER
    request.bearer = None
    request.group = None
    request.duid = None
    request.muid = None
    request.user_agent = "testit"
    return request


def _body(response):
    return json.loads(response.content)


def _pending_keys_for(uid):
    """Every held-sign-up key in Redis that belongs to this provider identity."""
    from mojo.apps.account.services import oauth_pending
    from mojo.helpers.redis import get_connection
    r = get_connection()
    found = []
    if r.get(oauth_pending._uid_key(PROVIDER, uid)):
        found.append("uid index")
    for key in r.scan_iter(match="oauth:pending:*"):
        if ":uid:" in key:
            continue
        raw = r.get(key)
        try:
            if raw and json.loads(raw).get("uid") == uid:
                found.append(key)
        except ValueError:
            continue
    return found


# -----------------------------------------------------------------
# /complete's pending branch
# -----------------------------------------------------------------

@th.django_unit_test("microsoft pending: complete with an unverified email answers pending, sends one code and creates nothing")
def test_complete_answers_pending(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.rest.oauth import _EmailProofRequired, _find_or_create_user, _start_email_proof
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    profile = _profile(oid, email)
    token = None
    try:
        users_before = User.objects.count()
        raised = False
        try:
            _find_or_create_user(PROVIDER, profile, {}, None)
        except _EmailProofRequired:
            raised = True
        assert raised, "an unverified new email must ask for email proof"
        sender = _Sender()
        response = _start_email_proof(_request("/api/auth/oauth/microsoft/complete"),
                                      PROVIDER, profile, {"frontend_uri": "https://auth.example.test/auth"},
                                      send=sender)
        assert response.status_code == 200, f"the pending answer is a 200, got {response.status_code}"
        data = _body(response).get("data") or {}
        token = data.get("pending_token")
        assert data.get("email_verification_required") is True, f"the answer must flag email proof, got {data}"
        assert isinstance(token, str) and len(token) == 32, f"a 32-hex pending token is expected, got {token!r}"
        assert data.get("email") == "m***@example.com", f"the email must be masked, got {data.get('email')!r}"
        assert data.get("expires_in") == oauth_pending.code_ttl(), f"expires_in must be the code lifetime, got {data}"
        assert data.get("provider") == PROVIDER, f"the answer must name the provider, got {data}"
        assert "access_token" not in data and "refresh_token" not in data, "no session may be issued yet"
        assert len(sender.calls) == 1, f"exactly one code must be sent, got {len(sender.calls)}"
        call = sender.calls[0]
        assert call.get("to") == email, f"the code goes to the reported address, got {call.get('to')}"
        assert call.get("template_name") == "oauth_email_verify_code", f"wrong template {call.get('template_name')}"
        assert call.get("allow_unverified") is True, "the address has no account yet, so allow_unverified is needed"
        record = oauth_pending.peek(token)
        assert record is not None, "the sign-up must be held in Redis"
        assert call["context"].get("code") == record["code"], "the emailed code must be the held one"
        assert call["context"].get("provider") == "Microsoft", f"the email names the provider, got {call['context']}"
        assert "access_token" not in json.dumps(record), "no provider token may be held"
        assert User.objects.count() == users_before, "no user may be created before the code comes back"
        _nothing_created(email, oid, "pending")
    finally:
        if token:
            oauth_pending.discard(token)
        _clean([email], [oid])


@th.django_unit_test("microsoft pending: a failed send discards the held sign-up and answers send-unavailable")
def test_failed_send_discards(opts):
    from mojo.apps.account.rest.oauth import _start_email_proof
    from mojo.apps.account.services import email_delivery
    email, oid = _identity()
    _clean([email], [oid])
    try:
        sender = _Sender(accepted=False)
        response = _start_email_proof(_request("/api/auth/oauth/microsoft/complete"),
                                      PROVIDER, _profile(oid, email), {}, send=sender)
        assert response.status_code == 503, f"a refused send must answer 503, got {response.status_code}"
        body = _body(response)
        assert body.get("error") == email_delivery.EMAIL_SEND_UNAVAILABLE, f"the safe retry message is expected, got {body}"
        assert "data" not in body, f"no pending token may be handed out for an unsent code, got {body}"
        assert len(sender.calls) == 1, "the send must have been attempted once"
        assert _pending_keys_for(f"{TID}:{oid}") == [], "the held sign-up must be discarded"
        _nothing_created(email, oid, "failed send")
    finally:
        _clean([email], [oid])


# -----------------------------------------------------------------
# verify_email
# -----------------------------------------------------------------

@th.django_unit_test("microsoft pending: the right code creates the verified user, connection and group, firing the handler once")
def test_right_code_creates_account(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.member import GroupMember
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    group = _open_group()
    _clean([email], [oid])
    capture_id = _capture.new_capture_id()
    try:
        token, code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {"group_uuid": str(group.uuid)})
        resp = _verify(opts, token, code, headers={
            "X-Mojo-Test-Capture-Id": capture_id,
            "X-Mojo-Test-User-Registered-Handler": CAPTURE_REGISTER,
        })
        assert resp.status_code == 200, f"the right code must sign up, got {resp.status_code}: {resp.response}"
        data = resp.response.data
        assert data.access_token and data.refresh_token, f"a session must be issued, got {data}"
        user = User.objects.filter(email=email).first()
        assert user is not None, "the account must be created with the proven email"
        assert user.is_email_verified is True, "the proven email must be marked verified"
        assert user.display_name == "Pending Person", f"the provider's name is kept, got {user.display_name}"
        assert not user.has_usable_password(), "an OAuth account has no usable password"
        conn = OAuthConnection.objects.filter(provider=PROVIDER, provider_uid=f"{TID}:{oid}").first()
        assert conn is not None and conn.user_id == user.pk, "the Microsoft connection must belong to the new account"
        assert conn.email == email, f"the connection keeps the address, got {conn.email}"
        assert GroupMember.objects.filter(group=group, user=user).exists(), "the account must join the sign-in's group"
        calls = _capture.read_capture(capture_id).get("register", [])
        assert len(calls) == 1, f"USER_REGISTERED_HANDLER must fire once, got {calls}"
        assert calls[0]["source"] == "oauth" and calls[0]["group_uuid"] == str(group.uuid), \
            f"the handler must get source=oauth and the group, got {calls[0]}"
        assert oauth_pending.peek(token) is None, "the held sign-up is consumed"
    finally:
        _capture.clear_capture(capture_id)
        _clean([email], [oid], [group])


@th.django_unit_test("microsoft pending: a wrong code creates nothing and keeps the held sign-up")
def test_wrong_code_keeps_pending(opts):
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    token = None
    try:
        token, code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {})
        resp = _verify(opts, token, _wrong(code))
        assert resp.status_code == 400, f"a wrong code must be refused with 400, got {resp.status_code}"
        _nothing_created(email, oid, "wrong code")
        assert oauth_pending.peek(token) is not None, "a wrong code must leave the held sign-up for a retry"
        resp = _verify(opts, token, code)
        assert resp.status_code == 200, f"the right code still works after a wrong one, got {resp.status_code}"
    finally:
        if token:
            oauth_pending.discard(token)
        _clean([email], [oid])


@th.django_unit_test("microsoft pending: the try cap answers 429, even for the right code")
def test_try_cap(opts):
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    token = None
    try:
        token, code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {})
        for attempt in range(5):
            resp = _verify(opts, token, _wrong(code))
            assert resp.status_code == 400, f"wrong try {attempt + 1} must be a 400, got {resp.status_code}"
        resp = _verify(opts, token, code)
        assert resp.status_code == 429, f"the sixth try must be refused with 429, got {resp.status_code}"
        _nothing_created(email, oid, "try cap")
    finally:
        if token:
            oauth_pending.discard(token)
        _clean([email], [oid])


@th.django_unit_test("microsoft pending: an expired sign-up is refused and creates nothing")
def test_expired(opts):
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    try:
        token, code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {}, ttl=1)
        time.sleep(1.5)
        resp = _verify(opts, token, code)
        assert resp.status_code == 400, f"an expired sign-up must be refused, got {resp.status_code}"
        _nothing_created(email, oid, "expired")
    finally:
        _clean([email], [oid])


@th.django_unit_test("microsoft pending: a replayed code is refused, leaving one account")
def test_replayed(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    try:
        token, code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {})
        first = _verify(opts, token, code)
        assert first.status_code == 200, f"the first submission must sign up, got {first.status_code}"
        again = _verify(opts, token, code)
        assert again.status_code == 400, f"a replay must be refused, got {again.status_code}"
        assert not (again.response.data or {}).get("access_token"), "a replay must not issue a session"
        assert User.objects.filter(email=email).count() == 1, "exactly one account may exist"
    finally:
        _clean([email], [oid])


@th.django_unit_test("microsoft pending: a second start supersedes the first sign-up")
def test_superseded(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    try:
        old_token, old_code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {})
        new_token, new_code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {})
        assert oauth_pending.peek(old_token) is None, "the older held sign-up must be gone"
        resp = _verify(opts, old_token, old_code)
        assert resp.status_code == 400, f"the superseded token must be refused, got {resp.status_code}"
        _nothing_created(email, oid, "superseded")
        resp = _verify(opts, new_token, new_code)
        assert resp.status_code == 200, f"the newer sign-up still finishes, got {resp.status_code}"
        assert User.objects.filter(email=email).count() == 1, "exactly one account may exist"
    finally:
        _clean([email], [oid])


@th.django_unit_test("microsoft pending: an email registered during the wait refuses 403")
def test_email_registered_during_wait(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.rest.oauth import EMAIL_IN_USE_MESSAGE
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    try:
        token, code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {})
        owner = User(username=f"owner-{_suffix()}", email=email)
        owner.is_email_verified = False
        owner.save()
        resp = _verify(opts, token, code)
        assert resp.status_code == 403, f"a taken email must be refused with 403, got {resp.status_code}"
        assert resp.response.error == EMAIL_IN_USE_MESSAGE, f"the collision text is expected, got {resp.response}"
        assert User.objects.filter(email=email).count() == 1, "no second account may be created"
        assert not OAuthConnection.objects.filter(provider=PROVIDER, provider_uid=f"{TID}:{oid}").exists(), \
            "the identity must not be linked to the existing account"
        owner.refresh_from_db()
        assert owner.is_email_verified is False, "the existing account must be left as it was"
    finally:
        _clean([email], [oid])


@th.django_unit_test("microsoft pending: registration closed during the wait refuses")
def test_registration_closed_during_wait(opts):
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    group = _open_group()
    _clean([email], [oid])
    try:
        token, code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {"group_uuid": str(group.uuid)})
        group.metadata = {"auth_config": {"registration": {"enabled": False, "methods": ["microsoft"]}}}
        group.save()
        resp = _verify(opts, token, code)
        assert resp.status_code == 403, f"closed registration must refuse, got {resp.status_code}"
        assert "registration" in str(resp.response.error).lower(), f"the registration refusal is expected, got {resp.response}"
        _nothing_created(email, oid, "registration closed")
    finally:
        _clean([email], [oid], [group])


@th.django_unit_test("microsoft pending: a connection created during the wait answers 409")
def test_connection_created_during_wait(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    other_email = f"other-{email}"
    _clean([email, other_email], [oid])
    try:
        token, code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {})
        other = User(username=f"linked-{_suffix()}", email=other_email)
        other.save()
        OAuthConnection.objects.create(user=other, provider=PROVIDER, provider_uid=f"{TID}:{oid}", email=email)
        resp = _verify(opts, token, code)
        assert resp.status_code == 409, f"an identity linked meanwhile must answer 409, got {resp.status_code}"
        assert not User.objects.filter(email=email).exists(), "no account may be created for the held email"
        assert OAuthConnection.objects.filter(provider=PROVIDER, provider_uid=f"{TID}:{oid}").count() == 1, \
            "the existing connection must stay the only one"
    finally:
        _clean([email, other_email], [oid])


@th.django_unit_test("microsoft pending: one sign-up's code does not confirm another")
def test_code_bound_to_its_sign_up(opts):
    from mojo.apps.account.services import oauth_pending
    email_a, oid_a = _identity()
    email_b, oid_b = _identity()
    _clean([email_a, email_b], [oid_a, oid_b])
    tokens = []
    try:
        token_a, code_a, _ttl = oauth_pending.start(PROVIDER, _profile(oid_a, email_a), {})
        token_b, code_b, _ttl = oauth_pending.start(PROVIDER, _profile(oid_b, email_b), {})
        tokens += [token_a, token_b]
        if code_a == code_b:
            token_b, code_b, _ttl = oauth_pending.start(PROVIDER, _profile(oid_b, email_b), {})
            tokens.append(token_b)
        resp = _verify(opts, token_a, code_b)
        assert resp.status_code == 400, f"B's code must not confirm A, got {resp.status_code}"
        _nothing_created(email_a, oid_a, "A with B's code")
        _nothing_created(email_b, oid_b, "A with B's code")
        assert oauth_pending.peek(token_b) is not None, "B's sign-up is untouched"
    finally:
        for token in tokens:
            oauth_pending.discard(token)
        _clean([email_a, email_b], [oid_a, oid_b])


@th.django_unit_test("microsoft pending: a provider path mismatch is refused")
def test_provider_path_mismatch(opts):
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    token = None
    try:
        token, code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {})
        resp = _verify(opts, token, code, provider="google")
        assert resp.status_code == 400, f"a Microsoft sign-up must not finish on the google path, got {resp.status_code}"
        assert not (resp.response.data or {}).get("access_token"), "no session may be issued"
        _nothing_created(email, oid, "provider mismatch")
    finally:
        if token:
            oauth_pending.discard(token)
        _clean([email], [oid])


# -----------------------------------------------------------------
# Resend
# -----------------------------------------------------------------

def _resend(token, sender, provider=PROVIDER):
    from mojo.apps.account.rest import oauth as oauth_rest
    path = f"/api/auth/oauth/{provider}/verify_email/resend"
    return oauth_rest.on_oauth_verify_email_resend(
        _request(path, {"pending_token": token}), provider, send=sender)


@th.django_unit_test("microsoft pending: resend sends a fresh code within the cap and answers the same for an unknown token")
def test_resend(opts):
    from mojo.apps.account.services import oauth_pending
    from mojo.decorators.limits import clear_rate_limits
    email, oid = _identity()
    _clean([email], [oid])
    token = None
    try:
        token, first_code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {})
        sender = _Sender()
        bodies = []
        for attempt in range(5):
            response = _resend(token, sender)
            assert response.status_code == 200, f"resend {attempt + 1} must answer 200, got {response.status_code}"
            bodies.append(_body(response))
        assert len(sender.calls) == 5, f"five resends inside the cap must send five codes, got {len(sender.calls)}"
        record = oauth_pending.peek(token)
        assert sender.calls[-1]["context"]["code"] == record["code"], "the last code sent must be the live one"
        assert sender.calls[-1]["to"] == email, "the code goes to the held address"
        capped = _resend(token, sender)
        assert capped.status_code == 200 and len(sender.calls) == 5, \
            f"the sixth resend must send nothing and still answer 200, got {capped.status_code}, {len(sender.calls)} sends"
        clear_rate_limits(ip=LOOPBACK, key="oauth_email_resend")
        unknown = _resend(_uuid.uuid4().hex, sender)
        assert unknown.status_code == 200, f"an unknown token must answer 200, got {unknown.status_code}"
        assert len(sender.calls) == 5, "an unknown token must send nothing"
        other_path = _resend(token, sender, provider="google")
        assert len(sender.calls) == 5, "another provider's path must send nothing"
        for label, response in (("capped", capped), ("unknown token", unknown), ("other path", other_path)):
            assert _body(response) == bodies[0], f"{label} must give the same answer as a live resend, got {_body(response)}"
    finally:
        if token:
            oauth_pending.discard(token)
        _clean([email], [oid])


# -----------------------------------------------------------------
# Races on the held record (Brenda's review 237541): each case pauses one
# request at the point where it has read the record, lets a competing request
# finish, then resumes it. Only test-owned identities and keys are touched.
# -----------------------------------------------------------------

def _live(tokens):
    from mojo.apps.account.services import oauth_pending
    return [token for token in tokens if oauth_pending.peek(token) is not None]


@th.django_unit_test("microsoft pending race: a resend paused by a newer start cannot revive the old sign-up")
def test_race_resend_vs_start(opts):
    from unittest import mock
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    newer = []
    try:
        old_token, _code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {})
        real_load = oauth_pending._load

        def load_then_start(token):
            loaded = real_load(token)
            newer.append(oauth_pending.start(PROVIDER, _profile(oid, email), {}))
            return loaded

        with mock.patch.object(oauth_pending, "_load", side_effect=load_then_start):
            resent = oauth_pending.resend(old_token)
        assert resent is None, "a resend that lost to a newer start must send nothing"
        assert _live([old_token, newer[0][0]]) == [newer[0][0]], \
            "only the newer sign-up may be live after the race"
        try:
            oauth_pending.verify(old_token, newer[0][1])
        except Exception:
            pass
        else:
            assert False, "the superseded token must not verify, even with the live code"
        record = oauth_pending.verify(newer[0][0], newer[0][1])
        assert record["uid"] == f"{TID}:{oid}", "the newer sign-up still verifies"
    finally:
        _clean([email], [oid])


@th.django_unit_test("microsoft pending race: a resend paused by a verify cannot revive the used sign-up")
def test_race_resend_vs_verify(opts):
    from unittest import mock
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    try:
        token, code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {})
        real_load = oauth_pending._load
        verified = []

        def load_then_verify(token_arg):
            loaded = real_load(token_arg)
            with mock.patch.object(oauth_pending, "_load", side_effect=real_load):
                verified.append(oauth_pending.verify(token_arg, code))
            return loaded

        with mock.patch.object(oauth_pending, "_load", side_effect=load_then_verify):
            resent = oauth_pending.resend(token)
        assert verified, "the competing verify must have finished"
        assert resent is None, "a resend that lost to a verify must send nothing"
        assert oauth_pending.peek(token) is None, "the used sign-up must stay used"
        try:
            oauth_pending.verify(token, code)
        except Exception:
            pass
        else:
            assert False, "a used sign-up must not verify a second time"
    finally:
        _clean([email], [oid])


@th.django_unit_test("microsoft pending race: two overlapping starts leave exactly one live sign-up")
def test_race_start_vs_start(opts):
    from unittest import mock
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    tokens = []
    try:
        real_store = oauth_pending._store_start
        fired = []

        def store_after_other_start(r, token, record, ttl):
            if not fired:
                fired.append(True)
                with mock.patch.object(oauth_pending, "_store_start", side_effect=real_store):
                    tokens.append(oauth_pending.start(PROVIDER, _profile(oid, email), {})[0])
            return real_store(r, token, record, ttl)

        with mock.patch.object(oauth_pending, "_store_start", side_effect=store_after_other_start):
            tokens.append(oauth_pending.start(PROVIDER, _profile(oid, email), {})[0])
        assert len(tokens) == 2, "both starts must have run"
        assert _live(tokens) == [tokens[1]], \
            f"only the start that wrote last may be live, got {len(_live(tokens))} live"
    finally:
        _clean([email], [oid])


@th.django_unit_test("microsoft pending race: a verify that read an old code loses to a resend")
def test_race_verify_vs_resend(opts):
    from unittest import mock
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    try:
        token, code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {})
        real_load = oauth_pending._load
        resent = []

        def load_then_resend(token_arg):
            loaded = real_load(token_arg)
            with mock.patch.object(oauth_pending, "_load", side_effect=real_load):
                resent.append(oauth_pending.resend(token_arg))
            return loaded

        with mock.patch.object(oauth_pending, "_load", side_effect=load_then_resend):
            try:
                oauth_pending.verify(token, code)
            except Exception:
                pass
            else:
                assert False, "a code replaced by a resend meanwhile must prove nothing"
        assert resent and resent[0] is not None, "the competing resend must have succeeded"
        record = oauth_pending.verify(token, resent[0][1])
        assert record["email"] == email, "the resent code still finishes the sign-up"
    finally:
        _clean([email], [oid])


# -----------------------------------------------------------------
# /complete itself, with a synthetic provider (Brenda's review 237541)
# -----------------------------------------------------------------

def _synthetic_provider(profile):
    """A Microsoft-named provider whose exchange and profile need no network.

    State is stored and consumed by the real base class in Redis, so
    /complete's state check runs for real.
    """
    from mojo.apps.account.services.oauth.base import OAuthProvider

    class _Synthetic(OAuthProvider):
        name = PROVIDER

        def get_auth_url(self, state, redirect_uri):
            return "https://login.example.test/authorize"

        def exchange_code(self, code, redirect_uri):
            return {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh"}

        def get_profile(self, tokens):
            return dict(profile)

    return _Synthetic()


@th.django_unit_test("microsoft pending: the /complete view answers pending, sends one code and creates nothing")
def test_complete_view_answers_pending(opts):
    from unittest import mock
    from mojo.apps.account.models import User
    from mojo.apps.account.rest import oauth as oauth_rest
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    profile = _profile(oid, email)
    svc = _synthetic_provider(profile)
    token = None
    try:
        users_before = User.objects.count()
        state = svc.create_state({})
        sender = _Sender()
        request = _request(f"/api/auth/oauth/{PROVIDER}/complete", {"code": "synthetic-code", "state": state})
        with mock.patch.object(oauth_rest, "get_provider", return_value=svc):
            response = oauth_rest.on_oauth_complete(request, PROVIDER, send=sender)
        assert response.status_code == 200, f"the pending answer is a 200, got {response.status_code}"
        data = _body(response).get("data") or {}
        token = data.get("pending_token")
        assert data.get("email_verification_required") is True, f"/complete must answer pending, got {data}"
        assert "access_token" not in data and "refresh_token" not in data, "no session may be issued"
        assert len(sender.calls) == 1 and sender.calls[0].get("to") == email, \
            f"exactly one code goes to the reported address, got {sender.calls}"
        record = oauth_pending.peek(token)
        assert record is not None and record["code"] == sender.calls[0]["context"]["code"], \
            "the held sign-up must carry the code that was sent"
        assert "synthetic-access" not in json.dumps(record), "no provider token may be held"
        assert User.objects.count() == users_before, "no user may be created by /complete"
        _nothing_created(email, oid, "complete view")
        assert svc.peek_state(state) is None, "the OAuth state must be spent"
    finally:
        if token:
            oauth_pending.discard(token)
        _clean([email], [oid])


@th.django_unit_test("microsoft pending: a failing USER_REGISTERED_HANDLER rolls the account back and spends the code")
def test_handler_failure_rolls_back(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.models.oauth import OAuthConnection
    from mojo.apps.account.services import oauth_pending
    email, oid = _identity()
    _clean([email], [oid])
    try:
        token, code, _ttl = oauth_pending.start(PROVIDER, _profile(oid, email), {})
        resp = _verify(opts, token, code, headers={
            "X-Mojo-Test-User-Registered-Handler": "tests.test_register._capture.raise_register",
        })
        assert resp.status_code != 200, f"a failing handler must not sign anyone in, got {resp.status_code}"
        assert not (resp.response.data or {}).get("access_token"), "no session may be issued"
        assert not User.objects.filter(email=email).exists(), "the account must be rolled back"
        assert not OAuthConnection.objects.filter(provider=PROVIDER, provider_uid=f"{TID}:{oid}").exists(), \
            "the connection must be rolled back"
        assert oauth_pending.peek(token) is None, "the code is spent: the person signs in again"
    finally:
        _clean([email], [oid])
