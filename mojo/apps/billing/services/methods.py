"""Saved payment methods. The provider keeps them, and we keep what may be shown."""
import datetime

from django.db import transaction
from django.db.models import Q

from mojo.helpers import dates
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import PaymentMethod, ProviderCustomer
from mojo.apps.billing.services import inputs, ledger, providers
from mojo.apps.billing.services.providers.base import ProviderUnavailable

POLL = datetime.timedelta(seconds=3)
TRIES = 3


CARDS = {"amex": "American Express", "diners": "Diners Club", "jcb": "JCB", "unionpay": "UnionPay"}


def kind_of(row):
    """What a payment was made with, or a saved method is: `card`, `bank` or empty."""
    found = getattr(row, "paid_with", "") or getattr(row, "kind", "") or ""
    return "bank" if found.startswith("bank") else "card" if found == "card" else ""


def name_of(row):
    """A payment, a try or a saved method for people: "Visa ending 4242" or "Chase bank account
    ending 6789". Empty when nobody knows what it was."""
    kind = kind_of(row)
    if not kind:
        return ""
    if getattr(row, "paid_with", "") == "bank_transfer":
        return "a bank transfer"
    brand = "" if row.brand == "unknown" else CARDS.get(row.brand) or (
        row.brand.capitalize() if kind == "card" else row.brand)
    if kind == "bank":
        brand = f"{brand or 'your'} {'account' if 'bank' in brand.lower() else 'bank account'}"
    return (brand or "your card") + (f" ending {row.last4}" if row.last4 else "")


def find_customer(account_id, provider_id, is_guest=False):
    return ProviderCustomer.objects.filter(
        account=account_id, provider=provider_id, is_guest=is_guest).first()


def customer(account, provider, is_guest=False):
    """The provider's customer for this account, created there on first use. The one for
    guests has no name and no email, because their page could show those."""
    found = find_customer(account.pk, provider.pk, is_guest)
    if found is None:
        values = dict(reference=f"{account.uuid}-guest", name="", email="") if is_guest \
            else dict(reference=account.uuid, name=account.name, email=account.email)
        ref = providers.connect(provider).call("create_customer", **values)
        found, _ = ProviderCustomer.objects.get_or_create(
            account=account, provider=provider, is_guest=is_guest, defaults={"provider_ref": ref})
    return found


def start_save(account, return_url):
    """The provider's page where the customer adds a method."""
    provider = providers.active(account)
    client = providers.connect(provider)
    client.check("start_save_method")
    inputs.return_url(return_url, account.issuer)
    return client.call("start_save_method",
                       customer_ref=customer(account, provider).provider_ref, return_url=return_url)


def sync(row):
    """Make our list match the provider's. `row` is a `ProviderCustomer`, never a guest's."""
    for _ in range(TRIES):
        row = ProviderCustomer.objects.select_related("provider").get(pk=row.pk)
        found = providers.connect(row.provider).call("list_methods", row.provider_ref)
        if _apply(row, found):
            return
    raise ProviderUnavailable()


def refresh(account, provider):
    """For a page the customer comes back to: read at most every few seconds."""
    row, now = find_customer(account.pk, provider.pk), dates.utcnow()
    if row is not None and ProviderCustomer.objects.filter(
            Q(checked_at=None) | Q(checked_at__lte=now - POLL), pk=row.pk).update(checked_at=now):
        try:
            sync(row)
        except BillingError:
            pass


@transaction.atomic
def _apply(row, found):
    """False when the list was read again since, so this one may be old."""
    account = ledger.lock_account(row.account_id)
    stored = ProviderCustomer.objects.get(pk=row.pk)
    if stored.revision != row.revision:
        return False
    stored.checked_at = dates.utcnow()
    ledger.save(stored)
    known = {method.provider_ref: method for method in PaymentMethod.objects.filter(
        account=account, provider=row.provider)}
    for values in found:
        method = known.pop(values.ref, None)
        if method is None:
            _add(account, row.provider, values)
        elif method.status != "removed":        # removed is final
            was = method.status
            _fill(method, values)
            method.save()
            if was != "active" and _is_first(account, method):
                _make_default(account, method, None)
    for method in known.values():
        if method.status != "removed":
            _remove(account, method, None)
    return True


def _fill(method, values):
    for name in ("kind", "brand", "last4", "exp_month", "exp_year"):
        setattr(method, name, values[name])
    method.status = "needs_action" if values.needs_action else "active"
    inputs.clean(method)


def _is_first(account, method):
    """The first method that can be used becomes the default, also the first one at
    a new provider."""
    default = account.default_payment_method
    return method.status == "active" and method.provider.is_active and (
        default is None or default.provider_id != method.provider_id)


def _make_default(account, method, request):
    account.default_payment_method = method
    ledger.save(account)
    _note(account, "method.default_changed", method, request)


def _add(account, provider, values):
    method = PaymentMethod(account=account, provider=provider, provider_ref=values.ref)
    _fill(method, values)
    method.save()
    first = _is_first(account, method)
    if first:
        account.default_payment_method = method
        ledger.save(account)
    _note(account, "method.saved", method, None, is_default=first)


def _remove(account, method, request):
    method.status = "removed"
    method.save()
    was_default = account.default_payment_method_id == method.pk
    if was_default:
        account.default_payment_method = None
        ledger.save(account)
    _note(account, "method.removed", method, request, was_default=was_default)


def _note(account, kind, method, request, **data):
    ledger.finish(account, kind, "", None, request, method=method.uuid, **data)


@transaction.atomic
def set_default(method, request=None):
    account = ledger.lock_account(method.account_id)
    if PaymentMethod.objects.get(pk=method.pk).status != "active":
        raise BillingError("wrong_state", "This payment method cannot be used")
    if account.default_payment_method_id != method.pk:
        _make_default(account, method, request)


def remove(method, request=None):
    """Remove it at the provider first, so it cannot be charged once it is gone here."""
    providers.connect(method.provider).call("remove_method", method.provider_ref)
    with transaction.atomic():
        account = ledger.lock_account(method.account_id)
        row = PaymentMethod.objects.get(pk=method.pk)
        if row.status != "removed":
            _remove(account, row, request)
