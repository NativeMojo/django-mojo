"""
Held OAuth sign-ups waiting for an email code (#12255).

When a provider reports an email it has not verified (Microsoft without
``xms_edov``), the new account is not created at /complete. The sign-up is
held here and a 6-digit code goes to the address. The account is created only
when that code comes back with the pending token, so the person has proven
they own the address before any User row exists. Modeled on
``phone_register`` (verify-then-register).

  start(provider, profile, state_data, ip) -> (token, code, ttl)
      Holds the sign-up. The caller sends ``code`` to the email. A new start
      for the same provider identity supersedes the older one.

  peek(token) -> record or None
      Reads a live record without changing it.

  resend(token) -> (email, code, ttl) or None
      A fresh code and a fresh lifetime on the same record.

  verify(token, code, request) -> record
      Counts the try against the email, compares the code and, on a match,
      consumes the record (single use). A wrong code leaves it in place.

  discard(token)
      Drops a record whose code could not be sent.

Redis keys (one lifetime, EMAIL_VERIFY_CODE_TTL, for record and code):
    oauth:pending:<token>               = {provider, uid, email, display_name,
                                           given_name, family_name, group_uuid,
                                           frontend_uri, ip, ts, code}
    oauth:pending:uid:<provider>:<uid>  = <token>   (one live sign-up per identity)

Provider access and refresh tokens are never stored here: the next sign-in
stores them on the connection.
"""
import json
import uuid

from mojo import errors as merrors
from mojo.decorators.limits import check_code_attempt, clear_code_attempts
from mojo.helpers import crypto, dates
from mojo.helpers.redis import get_connection


_PREFIX = "oauth:pending:"
_UID_PREFIX = "oauth:pending:uid:"
CODE_KIND = "oauth_email"
_EXPIRED = "This sign-up code has expired. Sign in again to get a new one."


def code_ttl():
    from mojo.apps.account.utils import tokens
    return tokens.email_verify_code_ttl()


def _valid_token_hex(token):
    return (
        isinstance(token, str)
        and len(token) == 32
        and token.isalnum()
    )


def _uid_key(provider, uid):
    return f"{_UID_PREFIX}{provider}:{uid}"


def _new_code():
    return crypto.random_string(6, allow_digits=True, allow_chars=False, allow_special=False)


def mask_email(email):
    """``jane@example.com`` -> ``j***@example.com``."""
    local, _, domain = str(email or "").partition("@")
    if not domain:
        return "***"
    return f"{local[:1]}***@{domain}"


def start(provider, profile, state_data, ip=None, *, ttl=None):
    """Hold a sign-up and mint its code. Returns (token, code, ttl).

    `ttl` is a test seam, not part of the service contract.
    """
    email = profile.get("email")
    uid = profile.get("uid")
    if not email or not uid:
        raise merrors.ValueException("email and uid are required")
    state_data = state_data or {}
    ttl = int(ttl if ttl is not None else code_ttl())
    token = uuid.uuid4().hex
    code = _new_code()
    record = {
        "provider": provider,
        "uid": uid,
        "email": email,
        "display_name": profile.get("display_name"),
        "given_name": profile.get("given_name"),
        "family_name": profile.get("family_name"),
        "group_uuid": state_data.get("group_uuid") or None,
        "frontend_uri": state_data.get("frontend_uri") or None,
        "ip": ip or "",
        "ts": int(dates.utcnow().timestamp()),
        "code": code,
    }
    r = get_connection()
    # A newer start for the same identity supersedes the older one, so a
    # token from an earlier attempt can never finish after a later one began.
    previous = r.get(_uid_key(provider, uid))
    if previous:
        if isinstance(previous, bytes):
            previous = previous.decode()
        r.delete(f"{_PREFIX}{previous}")
    r.setex(f"{_PREFIX}{token}", ttl, json.dumps(record))
    r.setex(_uid_key(provider, uid), ttl, token)
    return token, code, ttl


def peek(token):
    """The live record for `token`, or None. Never changes anything."""
    if not _valid_token_hex(token):
        return None
    raw = get_connection().get(f"{_PREFIX}{token}")
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict) or not record.get("email"):
        return None
    return record


def resend(token, *, ttl=None):
    """A fresh code and lifetime for a live record.

    Returns (email, code, ttl), or None when the token is not live. The old
    code stops working. `ttl` is a test seam.
    """
    record = peek(token)
    if record is None:
        return None
    ttl = int(ttl if ttl is not None else code_ttl())
    record["code"] = _new_code()
    r = get_connection()
    r.setex(f"{_PREFIX}{token}", ttl, json.dumps(record))
    r.setex(_uid_key(record["provider"], record["uid"]), ttl, token)
    return record["email"], record["code"], ttl


def discard(token):
    """Drop a held sign-up (its code could not be sent)."""
    record = peek(token)
    r = get_connection()
    if _valid_token_hex(token):
        r.delete(f"{_PREFIX}{token}")
    if record is not None:
        _clear_uid_index(r, record, token)


def _clear_uid_index(r, record, token):
    key = _uid_key(record.get("provider"), record.get("uid"))
    current = r.get(key)
    if isinstance(current, bytes):
        current = current.decode()
    if current == token:
        r.delete(key)


def verify(token, code, request=None):
    """Check the code and, on a match, consume the held sign-up.

    Returns the record. Raises ValueException on an unknown, expired,
    superseded or already used token and on a wrong code, and
    RateLimitException (429) once the email's tries are used up.

    The try is counted against the email before the compare, across every
    pending sign-up for that address (CODE_ATTEMPT_LIMIT per
    CODE_ATTEMPT_WINDOW). A wrong code leaves the record, so the person can
    retry until the tries or the lifetime run out. A match consumes the record
    with GETDEL, so two submissions of the right code finish once.
    """
    record = peek(token)
    if record is None:
        raise merrors.ValueException(_EXPIRED)
    if not code:
        raise merrors.ValueException("Invalid code")
    email = record["email"]
    # Counted before the compare; a refused try raises the 429 here.
    check_code_attempt(CODE_KIND, email, request, ttl=code_ttl())
    if not crypto.codes_match(str(code).strip(), record.get("code")):
        raise merrors.ValueException("Invalid code")
    clear_code_attempts(CODE_KIND, email)
    r = get_connection()
    raw = r.getdel(f"{_PREFIX}{token}")
    if not raw:
        # Consumed or superseded between the read and here.
        raise merrors.ValueException(_EXPIRED)
    try:
        consumed = json.loads(raw)
    except (TypeError, ValueError):
        raise merrors.ValueException(_EXPIRED)
    _clear_uid_index(r, consumed, token)
    # A resend between the read and the GETDEL replaced the code: the one
    # just matched is no longer the record's, so it proves nothing.
    if not crypto.codes_match(str(code).strip(), consumed.get("code")):
        raise merrors.ValueException(_EXPIRED)
    return consumed
