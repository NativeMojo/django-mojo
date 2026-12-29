"""The accounting systems billing can send its documents to. A new one is a module and
a line here. documents.py says what is sent, and queue.py when."""
from contextlib import contextmanager

from django.utils.module_loading import import_string

from mojo.helpers.settings import settings
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.services import live
from .base import AccountingRefused, AccountingUnavailable

CONNECTORS = {
    "fake": "mojo.apps.billing.services.accounting.fake.FakeConnector",
    "quickbooks": "mojo.apps.billing.services.accounting.quickbooks.QuickBooksConnector",
}


def find_class(kind):
    if not isinstance(kind, str) or kind not in CONNECTORS:
        raise BillingError("invalid_field", "kind is not a known accounting system")
    return import_string(CONNECTORS[kind])


def is_on(row, live_enabled=None, fake_allowed=None):
    """Whether this connection may reach its accounting system from this server."""
    if row.mode not in find_class(row.kind).modes:
        return False
    if row.kind == "fake":
        if fake_allowed is None:
            # Only the settings file counts. A database setting cannot turn it on.
            fake_allowed = settings.get_static("BILLING_ALLOW_FAKE_PROVIDER", False, kind="bool")
        return fake_allowed
    if row.mode == "live":
        return live.is_on() if live_enabled is None else live_enabled
    return True


def connect(row, transport=None, live_enabled=None, fake_allowed=None):
    """The only way to reach an accounting system."""
    if not is_on(row, live_enabled, fake_allowed):
        raise BillingError("not_supported",
                           f"This accounting system cannot be used here for {row.mode} documents")
    return find_class(row.kind)(mode=row.mode, ref=str(row.pk), row=row, transport=transport)


@contextmanager
def asking(code):
    """Around what staff ask an accounting system. Its no becomes this error code."""
    try:
        yield
    except AccountingRefused as err:
        raise BillingError(code, str(err)) from None
    except AccountingUnavailable:
        raise BillingError("provider_unavailable", "The accounting system gave no answer") from None


def choices(row, transport=None):
    """What each name in `posts_to` may be: {name: [{id, name}]}."""
    with asking("wrong_state"):
        return connect(row, transport).choices()


def check_choices(row, chosen, transport=None):
    """Refuse an account or a product that is not there, or that is of another type."""
    found = choices(row, transport)
    for name, value in chosen.items():
        if value not in [each["id"] for each in found[name]]:
            raise BillingError("invalid_field", f"posts_to: {name} is not one of its choices")
    clearing = row.posts_to.get("clearing")
    if clearing and clearing in (row.posts_to.get("bank"), row.posts_to.get("manual")):
        raise BillingError("invalid_field", "posts_to: clearing must be an account of its own")


def check_ready(row, transport=None):
    """Refuse to switch on a connection that could not send anything."""
    with asking("wrong_state"):
        connect(row, transport).open()
