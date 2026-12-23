"""Live money is for a project that has said who may give out billing's staff permissions.

It says so in the framework's MEMBER_PERMS_PROTECTION and APIKEY_PERMS_PROTECTION. Billing
asks only whether both name each permission. Who may give one is the project's own choice.
"""
from mojo.helpers import logit
from mojo.apps.account.models.api_key import _apikey_perms_protection
from mojo.apps.account.models.member import _member_perms_protection
from mojo.apps.billing.errors import BillingError

GUARDED = ("view_billing", "manage_billing", "record_payments", "refund_payments", "approve_money")
# Calls that only stop something. A result from the provider can bring the first one.
STOPS = ("autopay.turned_off", "link.revoked", "subscription.end_set")


def missing(*maps):
    """The permissions that are not in both settings. One that cannot be read holds none."""
    maps = maps or (_member_perms_protection(), _apikey_perms_protection())
    return [name for name in GUARDED if not all(name in (one or {}) for one in maps)]


def require():
    names = missing()
    if names:
        logit.error("billing: live money waits until MEMBER_PERMS_PROTECTION and "
                    f"APIKEY_PERMS_PROTECTION both name {', '.join(names)}")
        raise BillingError("not_supported", "Live billing is not set up yet")
