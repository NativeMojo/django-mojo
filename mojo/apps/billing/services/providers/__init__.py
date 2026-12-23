"""The payment providers billing can use. A new one is a module and a line here."""
from django.utils.module_loading import import_string

from mojo.helpers.settings import settings
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import BillingProvider

PROVIDERS = {
    "fake": "mojo.apps.billing.services.providers.fake.FakeProvider",
    "stripe": "mojo.apps.billing.services.providers.stripe.StripeProvider",
}


def find_class(kind):
    if not isinstance(kind, str) or kind not in PROVIDERS:
        raise BillingError("invalid_field", "kind is not a known provider")
    return import_string(PROVIDERS[kind])


def _on(name, value):
    # Only the settings file counts. A database setting cannot turn these on.
    return settings.get_static(name, False, kind="bool") if value is None else value


def connect(row, api_key=None, live_enabled=None, fake_allowed=None):
    """The only way to reach a provider. `api_key` tries a key before it is saved."""
    cls = find_class(row.kind)
    api_key = api_key or row.get_secret("api_key")
    if not api_key:
        raise BillingError("not_supported", "This provider has no keys yet")
    if row.kind == "fake" and (row.mode != "test"
                               or not _on("BILLING_ALLOW_FAKE_PROVIDER", fake_allowed)):
        raise BillingError("not_supported", "The fake provider is only for tests")
    return cls(mode=row.mode, api_key=api_key, webhook_secret=row.get_secret("webhook_secret"),
               live_enabled=_on("BILLING_LIVE_ENABLED", live_enabled), account_ref=row.account_ref)


def find_active(account):
    """The provider that takes this account's payments, or None."""
    row = BillingProvider.objects.filter(
        issuer=account.issuer_id, mode=account.mode, is_active=True).first()
    return row if row is not None and row.keys_are_set() else None


def active(account):
    row = find_active(account)
    if row is None:
        raise BillingError("not_supported", "This account cannot pay online")
    return row


def can(account, name, own_page=False):
    """Whether this account's provider can open a page for a call now. Without
    return_origins there is no address to come back to, except to our `own_page`."""
    if not (own_page or account.issuer.return_origins):
        return False
    try:
        connect(active(account)).check(name)
    except BillingError:
        return False
    return True
