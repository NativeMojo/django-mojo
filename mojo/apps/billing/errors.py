from functools import wraps

from mojo import errors as me

STATUS = {
    "invalid_field": 400,
    "own_request": 403,
    "person_needed": 403,
    "idempotency_key_required": 400,
    "not_supported": 400,
    "not_found": 404,
    "record_changed": 409,
    "idempotency_conflict": 409,
    "wrong_state": 409,
    "already_exists": 409,
    "payment_in_progress": 409,
    "dispute_open": 409,
    "tax_needed": 409,
    "over_limit": 422,
    "payment_refused": 422,
    "tax_problem": 422,
    "provider_unavailable": 503,
    "tax_unavailable": 503,
}


class BillingError(me.ValueException):
    """A refused billing call. `error_code` is part of the API contract."""

    def __init__(self, error_code, message):
        status = STATUS[error_code]
        super().__init__(message, code=status, status=status)
        self.error_code = error_code


class PaymentInProgress(BillingError):
    """The invoice has an open payment at a provider. services.attempts.run
    closes it there and tries again."""

    def __init__(self, attempt):
        super().__init__("payment_in_progress", "A payment on this invoice is in progress")
        self.attempt = attempt


class TaxNeeded(BillingError):
    """The tax of this draft was not worked out, or not for today and for what is on
    it now. `services.attempts.run` asks for it and tries again."""

    def __init__(self, invoice, question):
        super().__init__("tax_needed", "The tax of this invoice must be worked out first")
        self.invoice = invoice
        self.question = question


class ApprovalNeeded(Exception):
    """The call waits for a second person. Raised after the request is saved."""

    def __init__(self, approval):
        super().__init__("This needs a second person")
        self.approval = approval


def billing_errors(func):
    """Innermost on every billing route. A refusal is sent with its own HTTP
    status and error_code, and files no incident. A call that waits for a
    second person is not an error: 200, with the request and no record."""
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except ApprovalNeeded as wait:
            return {"status": True, "data": {"approval": wait.approval.to_dict("basic")}}
        except BillingError as err:
            return {"status": False, "error": err.reason, "code": err.status,
                    "error_code": err.error_code}
    return wrapper
