"""
Held OAuth sign-ups waiting for an email code (#12255).

When a provider reports an email it has not verified (Microsoft without
``xms_edov``, or a Google or Apple ``email_verified`` that is not true), the new account is not created at /complete. The sign-up is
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

Redis keys (one lifetime, EMAIL_VERIFY_CODE_TTL, for both):
    oauth:pending:uid:<provider>:<uid>  = {token, provider, uid, email,
                                           display_name, given_name,
                                           family_name, group_uuid,
                                           frontend_uri, ip, ts, code}
    oauth:pending:<token>               = "<provider>:<uid>"   (pointer)

The identity key is the only owner of a held sign-up, and every change to it
is one atomic step on that single key (a SET, or a compare-and-set / compare-
and-delete script on its exact previous value), so it is safe on Redis
Cluster. A token is live only while the identity key still names it: a newer
start overwrites the record (superseding the older token), a match deletes it
(single use), and a stale resend or verify that read an older value changes
nothing.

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


# Replace / delete the identity key only when it still holds exactly the value
# the caller read, so a request that lost a race changes nothing.
_SET_IF_UNCHANGED = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
    return 1
end
return 0
"""
_DEL_IF_UNCHANGED = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    redis.call('DEL', KEYS[1])
    return 1
end
return 0
"""


def _text(value):
    return value.decode() if isinstance(value, bytes) else value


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
        "token": token,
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
    _store_start(get_connection(), token, record, ttl)
    return token, code, ttl


def _store_start(r, token, record, ttl):
    """Write a new held sign-up. One SET on the identity key replaces any
    older record for the identity, so whichever start writes last is the only
    live one; the pointer is written first so the token never resolves to
    nothing while its record exists."""
    identity = f"{record['provider']}:{record['uid']}"
    r.set(f"{_PREFIX}{token}", identity, ex=ttl)
    r.set(_uid_key(record["provider"], record["uid"]), json.dumps(record), ex=ttl)


def _load(token):
    """(identity_key, raw, record) for a live token, or None.

    Live means the pointer resolves and the identity key still names this
    token. Never changes anything.
    """
    if not _valid_token_hex(token):
        return None
    r = get_connection()
    identity = _text(r.get(f"{_PREFIX}{token}"))
    if not identity:
        return None
    key = f"{_UID_PREFIX}{identity}"
    raw = _text(r.get(key))
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if (not isinstance(record, dict) or record.get("token") != token
            or not record.get("email")):
        return None
    return key, raw, record


def peek(token):
    """The live record for `token`, or None. Never changes anything."""
    loaded = _load(token)
    return loaded[2] if loaded else None


def resend(token, *, ttl=None):
    """A fresh code and lifetime for a live record.

    Returns (email, code, ttl), or None when the token is not live, or stopped
    being live (superseded or used) after it was read. The old code stops
    working.
    `ttl` is a test seam.
    """
    loaded = _load(token)
    if loaded is None:
        return None
    key, raw, record = loaded
    ttl = int(ttl if ttl is not None else code_ttl())
    record["code"] = _new_code()
    r = get_connection()
    r.expire(f"{_PREFIX}{token}", ttl)
    if not r.eval(_SET_IF_UNCHANGED, 1, key, raw, json.dumps(record), ttl):
        return None
    return record["email"], record["code"], ttl


def discard(token):
    """Drop a held sign-up (its code could not be sent)."""
    loaded = _load(token)
    r = get_connection()
    if loaded is not None:
        key, raw, _record = loaded
        r.eval(_DEL_IF_UNCHANGED, 1, key, raw)
    if _valid_token_hex(token):
        r.delete(f"{_PREFIX}{token}")


def verify(token, code, request=None):
    """Check the code and, on a match, consume the held sign-up.

    Returns the record. Raises ValueException on an unknown, expired,
    superseded or already used token and on a wrong code, and
    RateLimitException (429) once the email's tries are used up.

    The try is counted against the email before the compare, across every
    pending sign-up for that address (CODE_ATTEMPT_LIMIT per
    CODE_ATTEMPT_WINDOW). A wrong code leaves the record, so the person can
    retry until the tries or the lifetime run out. A match consumes the record
    only if the identity key still holds exactly the value that was checked,
    so two submissions of the right code finish once, and a code that a
    resend or a newer start replaced meanwhile proves nothing.
    """
    loaded = _load(token)
    if loaded is None:
        raise merrors.ValueException(_EXPIRED)
    if not code:
        raise merrors.ValueException("Invalid code")
    key, raw, record = loaded
    email = record["email"]
    # Counted before the compare; a refused try raises the 429 here.
    check_code_attempt(CODE_KIND, email, request, ttl=code_ttl())
    if not crypto.codes_match(str(code).strip(), record.get("code")):
        raise merrors.ValueException("Invalid code")
    clear_code_attempts(CODE_KIND, email)
    r = get_connection()
    if not r.eval(_DEL_IF_UNCHANGED, 1, key, raw):
        # Used, superseded or re-coded between the read and here.
        raise merrors.ValueException(_EXPIRED)
    r.delete(f"{_PREFIX}{token}")
    return record
