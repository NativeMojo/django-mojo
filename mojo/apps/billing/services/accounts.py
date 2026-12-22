from django.db import IntegrityError, transaction

from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import BillingAccount, IssuerProfile
from mojo.apps.billing.services import inputs, ledger


def find_issuer(issuer):
    """The issuer, given itself or its slug. Without one, the only active issuer."""
    if isinstance(issuer, IssuerProfile):
        return issuer
    rows = IssuerProfile.objects.filter(is_active=True)
    if issuer is not None:
        rows = rows.filter(slug=str(issuer))
    rows = list(rows[:2])
    if len(rows) != 1:
        raise BillingError("invalid_field", "Name one active issuer")
    return rows[0]


def _identity(group, user, issuer, currency, mode):
    """The columns that make an account unique."""
    if (group is None) == (user is None):
        raise BillingError("invalid_field", "Name a group or a user, not both")
    issuer = find_issuer(issuer)
    return dict(issuer=issuer, group=group, user=user,
                currency=issuer.currency if currency is None else currency,
                mode="live" if mode is None else mode)


def find_or_create(group=None, user=None, issuer=None, currency=None, mode="live", **fields):
    """The account, and whether this call created it."""
    identity = _identity(group, user, issuer, currency, mode)
    found = BillingAccount.objects.filter(**identity).first()
    if found is not None:
        return found, False
    row = BillingAccount(**identity, **fields)
    inputs.clean(row)
    try:
        with transaction.atomic():
            row.save()
            ledger.log_edit(row, "created")
    except IntegrityError:      # another request created it first
        return BillingAccount.objects.get(**identity), False
    return row, True


def get_account(group=None, user=None, issuer=None, currency=None, mode="live", create=False,
                **fields):
    """The payer's account, or None. With create=True a missing one is created
    from `fields`. An existing one comes back unchanged."""
    if create:
        return find_or_create(group, user, issuer, currency, mode, **fields)[0]
    return BillingAccount.objects.filter(
        **_identity(group, user, issuer, currency, mode)).first()


def recipients(account):
    """Every address billing email goes to, main one first, without repeats."""
    found = {}
    for email in [account.email, *account.extra_emails]:
        if email:
            found.setdefault(email.lower(), email)
    return list(found.values())
