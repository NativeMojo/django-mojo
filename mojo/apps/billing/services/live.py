"""Live money is for a project that has said who may give out billing's staff permissions.

It says so in the framework's MEMBER_PERMS_PROTECTION and APIKEY_PERMS_PROTECTION. Billing
asks only whether each names what it should. Who may give one is the project's own choice.
Then a business with live keys can be paid. BILLING_LIVE_ENABLED only switches that off.
"""
from mojo.helpers import logit
from mojo.helpers.settings import settings
from mojo.apps.account.models.api_key import _apikey_perms_protection
from mojo.apps.account.models.member import _member_perms_protection
from mojo.apps.billing.errors import BillingError

GUARDED = ("view_billing", "manage_billing", "record_payments", "refund_payments", "approve_money")
# A key with one of these manages members, so staff say which keys get one.
MANAGERS = ("groups", "manage_groups", "users", "manage_users")
# Calls that only stop something. A result from the provider can bring the first one.
STOPS = ("autopay.turned_off", "link.revoked", "subscription.end_set")


def is_on(source=settings):
    """Whether a live key may start anything. Yes, unless the settings file says no, as it
    should on a copy of a live database. A value that cannot be read is a no."""
    if source.get_static("BILLING_LIVE_ENABLED", True) is True:
        return True
    return source.get_static("BILLING_LIVE_ENABLED", False, kind="bool")


def missing(*maps):
    """What each setting still has to name, one text a setting. One that cannot be read names nothing."""
    members, keys = maps or (_member_perms_protection(), _apikey_perms_protection())
    found = []
    for setting, value, needs in (("MEMBER_PERMS_PROTECTION", members, GUARDED),
                                  ("APIKEY_PERMS_PROTECTION", keys, GUARDED + MANAGERS)):
        names = [name for name in needs if name not in (value or {})]
        if names:
            found.append(f"{setting} must name {', '.join(names)}")
    return found


def require():
    found = missing()
    if found:
        logit.error(f"billing: live money waits: {'; '.join(found)}")
        raise BillingError("not_supported", "Live billing is not set up yet")
