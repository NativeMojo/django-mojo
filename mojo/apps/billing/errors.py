from functools import wraps

from mojo import errors as me

STATUS = {
    "invalid_field": 400,
    "idempotency_key_required": 400,
    "not_found": 404,
    "record_changed": 409,
    "idempotency_conflict": 409,
    "wrong_state": 409,
    "already_exists": 409,
    "over_limit": 422,
}


class BillingError(me.ValueException):
    """A refused billing call. `error_code` is part of the API contract."""

    def __init__(self, error_code, message):
        status = STATUS[error_code]
        super().__init__(message, code=status, status=status)
        self.error_code = error_code


def billing_errors(func):
    """Innermost on every billing route. A refusal is sent with its own HTTP
    status and error_code, and files no incident."""
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except BillingError as err:
            return {"status": False, "error": err.reason, "code": err.status,
                    "error_code": err.error_code}
    return wrapper
