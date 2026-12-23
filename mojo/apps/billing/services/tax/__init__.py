"""The tax services billing can use. A new one is a module and a line here."""
from django.utils.module_loading import import_string

from mojo.helpers.settings import settings
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import BillingProvider
from .base import TaxUnavailable

TAX_PROVIDERS = {
    "fixed": "mojo.apps.billing.services.tax.fixed.FixedTax",
    "stripe": "mojo.apps.billing.services.tax.stripe.StripeTax",
    "fake": "mojo.apps.billing.services.tax.fake.FakeTax",
}


def find_class(kind):
    if not isinstance(kind, str) or kind not in TAX_PROVIDERS:
        raise BillingError("invalid_field", "tax_provider is not a known tax service")
    return import_string(TAX_PROVIDERS[kind])


def _find_row(issuer, mode, kind):
    """The business's own keys of this kind: the active row, else the newest with keys.
    So a business that is paid by bank can use the tax service of a payment provider."""
    rows = BillingProvider.objects.filter(issuer=issuer.pk, mode=mode, kind=kind)
    return next((row for row in rows.order_by("-is_active", "-pk") if row.keys_are_set()), None)


def _is_on(row, live_enabled, fake_allowed):
    # Only the settings file counts. A database setting cannot turn these on.
    if row.kind == "fake":
        if fake_allowed is None:
            fake_allowed = settings.get_static("BILLING_ALLOW_FAKE_PROVIDER", False, kind="bool")
        return row.mode == "test" and fake_allowed
    if live_enabled is None:
        live_enabled = settings.get_static("BILLING_LIVE_ENABLED", False, kind="bool")
    return row.mode == "test" or live_enabled


def connect(issuer, mode, row=None, transport=None, live_enabled=None, fake_allowed=None):
    """The only way to reach a tax service. `row` is the BillingProvider that an earlier
    sale was recorded with. The business may use another service today."""
    kind = issuer.tax_provider if row is None else row.kind
    cls = find_class(kind)
    if cls.is_remote:
        row = row or _find_row(issuer, mode, kind)
        if row is None or not row.keys_are_set() or not _is_on(row, live_enabled, fake_allowed):
            raise TaxUnavailable("not_set_up")
    return cls(rates=issuer.tax_rates, row=row, transport=transport)
