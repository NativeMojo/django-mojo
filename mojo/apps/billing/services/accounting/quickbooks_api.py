"""A small client for QuickBooks Online's accounting API. It knows nothing about billing.

`test` is Intuit's sandbox and `live` the real system. A company of one is not known at the
other, and the app has its own two keys for each. All of it follows from the mode.
"""
import requests

from mojo.helpers import logit
from mojo.helpers.settings import settings
from .base import AccountingRefused, AccountingUnavailable

SYSTEMS = {
    "test": ("https://sandbox-quickbooks.api.intuit.com", "BILLING_QUICKBOOKS_TEST_CLIENT"),
    "live": ("https://quickbooks.api.intuit.com", "BILLING_QUICKBOOKS_CLIENT"),
}
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
MINOR_VERSION = "75"
MAX_ROWS = 1000         # the most a query gives. Without asking it gives fewer.
TIMEOUT = (5, 50)       # seconds to connect, then to wait. Intuit ends a call after 45.


def app_keys(mode):
    """The app's own client ID and secret. Only the settings file counts."""
    name = SYSTEMS[mode][1]
    return settings.get_static(f"{name}_ID", ""), settings.get_static(f"{name}_SECRET", "")


def _call(transport, method, url, what, **fields):
    """The status and the body. Without an answer the status is None."""
    status, body, trace = None, None, ""
    try:
        response = (transport or requests.request)(method, url, timeout=TIMEOUT, **fields)
        status, trace = response.status_code, response.headers.get("intuit_tid", "")
        body = response.json()
    except (requests.RequestException, UnicodeError):
        pass        # raised by the caller, not here: this error can hold a token
    body = body if isinstance(body, dict) else {}
    if status != 200:
        # Never the body: it can hold a customer's name. Intuit asks for intuit_tid.
        logit.error(f"quickbooks: {what} got status {status}, intuit_tid {trace}")
    return status, body


def tokens(mode, transport=None, **form):
    """A new access_token and refresh_token. Refused only when what was sent for them is no
    good any more. A wrong key of the app says nothing about that."""
    status, body = _call(transport, "POST", TOKEN_URL, "sign-in", auth=app_keys(mode), data=form,
                         headers={"Accept": "application/json"})
    if status == 400 and body.get("error") == "invalid_grant":
        raise AccountingRefused("QuickBooks needs a new sign-in")
    if status != 200 or not (body.get("access_token") and body.get("refresh_token")):
        raise AccountingUnavailable()
    return body


def plain(value):
    """A company in the US takes no other letters than these."""
    if isinstance(value, dict):
        return {name: plain(each) for name, each in value.items()}
    if isinstance(value, list):
        return [plain(each) for each in value]
    return value.encode("latin-1", "replace").decode("latin-1") if isinstance(value, str) else value


def quoted(text):
    """Text inside a query."""
    text = plain(str(text)).replace("\\", "\\\\").replace("'", "\\'")
    return f"'{text}'"


class Api:
    """One company. `transport` is called like `requests.request`. Tests pass their own."""

    def __init__(self, mode, company_ref, token, transport=None):
        self._url = f"{SYSTEMS[mode][0]}/v3/company/{company_ref}/"
        self._token = token
        self._transport = transport

    def query(self, record, where=""):
        """Every record of this kind that fits, at most 1000."""
        text = f"select * from {record}{' where ' if where else ''}{where} maxresults {MAX_ROWS}"
        body = self._send("GET", "query", f"query {record}", params={"query": text})
        return body.get("QueryResponse", {}).get(record, [])

    def create(self, record, values, request_id=None):
        """The new record. The same `request_id` gives the first answer again."""
        params = {"requestid": request_id} if request_id else {}
        body = self._send("POST", record.lower(), f"create {record}", params=params, json=plain(values))
        if record not in body:
            raise AccountingUnavailable()
        return body[record]

    def _send(self, method, path, what, params, **fields):
        status, body = _call(
            self._transport, method, self._url + path, what,
            params={**params, "minorversion": MINOR_VERSION},
            headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"}, **fields)
        errors = body.get("Fault", {}).get("Error")
        if status == 400 and errors:
            raise AccountingRefused(f"QuickBooks said: {errors[0].get('Detail') or errors[0].get('Message')}")
        if status != 200 or not body:
            raise AccountingUnavailable()
        return body
