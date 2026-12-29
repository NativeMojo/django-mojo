"""How staff let billing into their QuickBooks company, and how it stays signed in.

    url = start(row, return_url)["url"]             # they sign in there and choose a company
    back = finish(state, code, company_ref)         # Intuit sends them to our callback
    row = fresh(row)                                # before a call: a token that still lasts
"""
import json
import secrets
import time
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

from django.db import IntegrityError, transaction

from mojo.apps.account.models import User
from mojo.apps.account.utils import webapp_url
from mojo.helpers import dates
from mojo.helpers.redis import get_connection
from mojo.helpers.request import API_ROOT
from mojo.models.rest import _resolve_stamp_actor
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import AccountingConnection, AccountingCustomer, AccountingLink
from mojo.apps.billing.services import accounting, inputs, keys, ledger
from .base import AccountingRefused, AccountingUnavailable
from .quickbooks_api import SYSTEMS, Api, app_keys, tokens

SIGN_IN_URL = "https://appcenter.intuit.com/connect/oauth2"
SCOPE = "com.intuit.quickbooks.accounting"
# The person with the QuickBooks login can be somebody else than who starts it.
LASTS = timedelta(hours=1)
SPARE = 300             # seconds that a token must still last


def callback_url():
    """The address to register at Intuit, letter for letter, or "" while BASE_URL is not set."""
    base = webapp_url.get_api_base_url()
    return f"{base}{API_ROOT}/billing/accounting/callback" if base else ""


def _key(state):
    return f"billing:accounting_state:{state}"


def start(row, return_url, request=None, redirect_uri=None):
    """The address where they sign in. It works once. Nothing is saved on the connection."""
    if not accounting.connect(row).needs_sign_in:
        raise BillingError("not_supported", "Nobody signs in to this accounting system")
    keys.require_private_bodies()
    if not all(app_keys(row.mode)):
        name = SYSTEMS[row.mode][1]
        raise BillingError("not_supported", f"Set {name}_ID and {name}_SECRET first")
    redirect_uri = redirect_uri or callback_url()
    if not redirect_uri:
        raise BillingError("not_supported", "Set BASE_URL first, the address of this server")
    return_url = inputs.return_url(return_url, row.issuer)
    state, user = secrets.token_urlsafe(32), _resolve_stamp_actor(request)
    get_connection().set(_key(state), json.dumps({
        "connection": row.pk, "user": user and user.pk, "return_url": return_url,
        "redirect_uri": redirect_uri}), ex=LASTS)
    query = {"client_id": app_keys(row.mode)[0], "response_type": "code", "scope": SCOPE,
             "redirect_uri": redirect_uri, "state": state}
    return {"url": f"{SIGN_IN_URL}?{urlencode(query)}", "expires_at": dates.utcnow() + LASTS}


def finish(state, code, company_ref, transport=None):
    """The address to send them back to, with `accounting` saying how it went. Only the state
    is trusted, and it works once."""
    kept = get_connection().getdel(_key(state)) if isinstance(state, str) else None
    if not kept:
        raise BillingError("not_found", "This sign-in is over. Start again.")
    kept = json.loads(kept)
    row = AccountingConnection.objects.get(pk=kept["connection"])
    found = _finish(row, kept, code, company_ref, transport)
    parts = urlsplit(kept["return_url"])
    return parts._replace(query="&".join(filter(None, (parts.query, f"accounting={found}")))).geturl()


def _finish(row, kept, code, company_ref, transport):
    if not code:
        return "declined"
    if not accounting.is_on(row):
        return "not_supported"
    if not (isinstance(company_ref, str) and company_ref.isascii() and company_ref.isdigit()
            and len(company_ref) <= 64):
        return "failed"
    try:
        pair = tokens(row.mode, transport, grant_type="authorization_code", code=code,
                      redirect_uri=kept["redirect_uri"])
        # Only a token of this very company can read it.
        rows = Api(row.mode, company_ref, pair["access_token"], transport).query("CompanyInfo")
    except (AccountingRefused, AccountingUnavailable):
        return "failed"
    company = rows[0] if rows else {}
    if company.get("Country") != "US":
        return "not_supported"          # its tax codes and letters are others
    try:
        with transaction.atomic():
            return _save(row.lock_stored(), kept, pair, company_ref, company.get("CompanyName", ""))
    except IntegrityError:
        return "other_company"          # it has another connection


def _save(row, kept, pair, company_ref, name):
    if row.company_ref != company_ref:
        # What was sent has the first company's references, which mean other things here.
        if AccountingLink.objects.filter(connection=row, status__in=("sent", "unknown")).exists():
            return "other_company"
        AccountingCustomer.objects.filter(connection=row).delete()
        row.posts_to, row.is_active = {}, False
    row.company_ref, row.company_name = company_ref, name[:255]
    _keep(row, pair)
    ledger.save(row)
    ledger.record(None, user=User.objects.filter(pk=kept["user"]).first(), issuer_id=row.issuer_id,
                  kind="accounting.connected",
                  data={"accounting": row.pk, "company_ref": company_ref, "company_name": row.company_name})
    return "connected"


def _keep(row, pair):
    """Both, each time: the refresh token changes about once a day, and then the old one stops."""
    row.set_secret("access_token", pair["access_token"])
    row.set_secret("refresh_token", pair["refresh_token"])
    row.set_secret("expires_at", int(time.time()) + int(pair.get("expires_in", 0)))


def _lasts(row):
    return row.get_secret("expires_at", 0) > time.time() + SPARE


def fresh(row, transport=None):
    """The row with an access token that still lasts. Two refreshes at once can end the
    connection, so the row stays locked while Intuit is asked. Nothing is sent in here."""
    if _lasts(row):
        return row
    with transaction.atomic(durable=True):
        row = row.lock_stored()
        if not _lasts(row):             # else another job was faster
            if not row.is_connected():
                raise AccountingUnavailable()
            try:
                _keep(row, tokens(row.mode, transport, grant_type="refresh_token",
                                  refresh_token=row.get_secret("refresh_token")))
            except AccountingRefused:
                row.clear_secrets()     # signed out: staff must sign in again
            row.save(update_fields=["mojo_secrets", "modified"])
    if not row.is_connected():
        raise AccountingUnavailable()
    return row
