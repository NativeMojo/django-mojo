"""A small client for Stripe's REST API. It knows nothing about billing.

`StripeRefused` is a definite no. `StripeUnavailable` means that nobody knows
whether it happened: read it, or send it again with the same idempotency key.
"""
import requests

API_URL = "https://api.stripe.com/v1/"
API_VERSION = "2026-12-16.endive"
TIMEOUT = (5, 25)       # seconds to connect, then to wait for an answer
REFUSALS = (400, 402, 404)


class StripeRefused(Exception):
    """`error` is all that Stripe said. For a declined card it also has
    `decline_code` and the `payment_intent`."""

    def __init__(self, status, code=None, param=None, message="", error=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.param = param
        self.message = message
        self.error = error or {}


class StripeUnavailable(Exception):
    """`status` is None when nothing came back. 401 and 403 are about the key.
    Stripe's own words are left out: they can show a part of the key."""

    def __init__(self, status=None):
        super().__init__(f"Stripe gave no usable answer (status {status})")
        self.status = status


def encode(params, prefix=""):
    """Stripe's form fields: {"a": {"b": [{"c": 1}]}} is a[b][0][c]=1. None is
    left out. An empty text empties the field at Stripe."""
    fields = []
    for key, value in params.items() if isinstance(params, dict) else enumerate(params):
        name = f"{prefix}[{key}]" if prefix else key
        if isinstance(value, (dict, list, tuple)):
            fields.extend(encode(value, name))
        elif isinstance(value, bool):
            fields.append((name, "true" if value else "false"))
        elif value is not None:
            fields.append((name, str(value)))
    return fields


class StripeApi:
    """`transport` is called like `requests.request`. Tests pass their own."""

    def __init__(self, key, *, transport=None):
        self._key = key
        self._transport = requests.request if transport is None else transport

    def get(self, path, **params):
        return self._send("GET", path, params=encode(params))

    def post(self, path, idempotency_key=None, **params):
        return self._send("POST", path, idempotency_key, data=encode(params))

    def delete(self, path):
        return self._send("DELETE", path)

    def pages(self, path, **params):
        """Every row of a list, page after page, in Stripe's order: newest first."""
        params.setdefault("limit", 100)
        while True:
            page = self.get(path, **params)
            yield from page["data"]
            if not page["has_more"]:
                return
            params["starting_after"] = page["data"][-1]["id"]

    def _send(self, method, path, idempotency_key=None, **fields):
        headers = {"Authorization": f"Bearer {self._key}", "Stripe-Version": API_VERSION}
        if idempotency_key:
            headers["Idempotency-Key"] = str(idempotency_key)
        status = body = None
        try:
            response = self._transport(
                method, API_URL + path, headers=headers, timeout=TIMEOUT, **fields)
            status = response.status_code
            body = response.json()
        except (requests.RequestException, UnicodeError):
            pass    # raised below, not here: this error can hold the key
        body = body if isinstance(body, dict) else {}
        if status == 200 and body:
            return body
        error = body.get("error")
        if status in REFUSALS and isinstance(error, dict) and error.get("type") != "idempotency_error":
            raise StripeRefused(
                status, error.get("code"), error.get("param"), error.get("message", ""), error)
        raise StripeUnavailable(status)
