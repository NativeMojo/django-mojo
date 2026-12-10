import jwt
import secrets
import datetime
import time
from objict import objict

from mojo.helpers.settings import settings


def new_session_id():
    """A random 128-bit session id (`sid` claim). Stamped on both tokens of a
    sign-in and carried across refreshes, so one session can be revoked
    without ending the account's others (maestro #13119)."""
    return secrets.token_hex(16)


class JWToken:
    def __init__(self, key=None, access_token_expiry=None, refresh_token_expiry=None, alg=None, token=None):
        if key is None:
            key = f"{time.time()}"
        if access_token_expiry is None:
            access_token_expiry = settings.get("JWT_TOKEN_EXPIRY", 21600)
        if refresh_token_expiry is None:
            refresh_token_expiry = settings.get("JWT_REFRESH_TOKEN_EXPIRY", 604800)
        if alg is None:
            alg = settings.get("JWT_ALGORITHM", "HS256")
        self.key = key
        self.access_token_expiry = access_token_expiry
        self.refresh_token_expiry = refresh_token_expiry
        self.alg = alg
        self.is_expired = False
        self.invalid_sig = False
        self.is_valid = False
        self.payload = None
        self.token = token
        if token is not None:
            self.is_valid, self.payload = self.decode(token)

    def decode(self, token, validate=True):
        payload = objict.fromdict(jwt.decode(token, self.key, algorithms=self.alg, options={"verify_signature":False}))
        if not validate:
            return payload
        is_valid = self.is_token_valid(token)
        return is_valid, payload

    def create(self, token_type="access", **kwargs):
        package = objict()
        package.access_token = self.create_access_token(token_type=token_type, **kwargs)
        package.refresh_token = self.create_refresh_token(**kwargs)
        return package

    def create_access_token(self, token_type="access", **kwargs):
        payload = dict(kwargs)
        payload['exp'] = self._get_exp_time(self.access_token_expiry)
        payload['token_type'] = token_type
        payload["iat"] = int(time.time())
        # A caller-supplied jti wins. The OAuth server stores the jti of the
        # current access token on the grant row, which is how a presented token
        # resolves back to its grant; overwriting it here would make that link
        # impossible. Callers that pass none keep the old random value.
        if "jti" not in payload:
            payload["jti"] = secrets.token_hex(4)
        token = jwt.encode(payload, self.key, algorithm=self.alg)
        self.payload = objict.fromdict(payload)
        self.token = token
        return token

    def create_refresh_token(self, **kwargs):
        payload = dict(kwargs)
        payload['exp'] = self._get_exp_time(self.refresh_token_expiry)
        payload['token_type'] = "refresh"
        payload["iat"] = int(time.time())
        payload["jti"] = secrets.token_hex(4)
        token = jwt.encode(payload, self.key, algorithm=self.alg)
        return token

    def refresh_access_token(self, refresh_token):
        try:
            decoded = jwt.decode(refresh_token, self.key, algorithms=[self.alg])
            new_access_token = self.create_access_token(**decoded)
            return new_access_token
        except jwt.ExpiredSignatureError:
            raise Exception("Refresh token has expired.")
        except jwt.InvalidTokenError:
            raise Exception("Invalid refresh token.")

    def _get_exp_time(self, expiry_seconds):
        return datetime.datetime.utcnow() + datetime.timedelta(seconds=expiry_seconds)

    def is_token_valid(self, token, audience=None):
        """Verify signature and expiry, and — when given — the `aud` claim.

        PyJWT refuses ANY token carrying `aud` when no audience is supplied, so
        an audience-bound token cannot be validated through the legacy call.
        With `audience=None` the behaviour is byte-identical to before: a
        legacy-shaped token that somehow carries an `aud` still fails.
        """
        try:
            self.is_expired = False
            self.invalid_sig = False
            jwt.decode(token, self.key, algorithms=['HS256'], audience=audience)
            self.is_valid = True
            return True
        except jwt.ExpiredSignatureError:
            self.is_expired = True
            return False
        except jwt.InvalidTokenError:
            self.invalid_sig = True
            return False
