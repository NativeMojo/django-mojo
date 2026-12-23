"""The accounting systems billing can send its documents to. A new one is a module and
a line here. documents.py says what is sent, and queue.py when."""
from django.utils.module_loading import import_string

from mojo.helpers.settings import settings
from mojo.apps.billing.errors import BillingError

CONNECTORS = {
    "fake": "mojo.apps.billing.services.accounting.fake.FakeConnector",
}


def find_class(kind):
    if not isinstance(kind, str) or kind not in CONNECTORS:
        raise BillingError("invalid_field", "kind is not a known accounting system")
    return import_string(CONNECTORS[kind])


def connect(row, fake_allowed=None):
    """The only way to reach an accounting system."""
    cls = find_class(row.kind)
    if fake_allowed is None:
        # Only the settings file counts. A database setting cannot turn it on.
        fake_allowed = settings.get_static("BILLING_ALLOW_FAKE_PROVIDER", False, kind="bool")
    if row.kind == "fake" and (row.mode != "test" or not fake_allowed):
        raise BillingError("not_supported", "The fake accounting system is only for tests")
    return cls(mode=row.mode, ref=str(row.pk))
