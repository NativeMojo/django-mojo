"""A provider's keys. They are tried before they are saved, and never sent back."""
from django.db import transaction

from mojo.helpers import request as request_helper
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import BillingProvider
from mojo.apps.billing.services import inputs, ledger, live, providers
from mojo.apps.billing.services.providers.base import ProviderRefused


def bodies_are_private():
    """Whether requests to billing stay out of the request log and incidents."""
    path = f"{request_helper.API_ROOT}/billing"
    return bool(request_helper.host_label(path, request_helper.host_sensitive_paths()))


def require_private_bodies():
    """The body is logged before a view runs, so a key would be in the log."""
    if not bodies_are_private():
        raise BillingError("not_supported", "Add the billing path to MOJO_SENSITIVE_BODY_PATHS first")


def set_keys(provider, api_key=None, webhook_secret=None, public_key=None,
             expected_revision=None, request=None):
    """Save the keys that are sent. A key for other money, or an `api_key` for another
    account at the provider, is refused. An empty `public_key` takes it away, and with
    it the form in the project's page."""
    require_private_bodies()
    sent = {name: inputs.text(value, name).strip() for name, value in (
        ("api_key", api_key), ("webhook_secret", webhook_secret), ("public_key", public_key or None))
        if value is not None}
    if public_key == "":
        sent["public_key"] = ""
    if not sent:
        raise BillingError("invalid_field", "Send api_key, webhook_secret or public_key")
    row = BillingProvider.objects.get(pk=provider.pk)
    names = live.missing() if row.mode == "live" else ()
    if names:
        raise BillingError("not_supported", f"Name {', '.join(names)} in both MEMBER_PERMS_PROTECTION "
                                            "and APIKEY_PERMS_PROTECTION first")
    ledger.check(row, expected_revision)
    found = None
    if "api_key" in sent:
        try:
            found = providers.connect(row, api_key=sent["api_key"]).call("check_connection")
        except ProviderRefused:
            raise BillingError("invalid_field", "The provider did not accept this api_key")
        if found.mode != row.mode:
            raise BillingError("invalid_field", f"This api_key is not for {row.mode} money")
        if row.account_ref and found.account_ref != row.account_ref:
            raise BillingError("invalid_field", "This api_key is for another account")
    elif not row.keys_are_set():
        raise BillingError("invalid_field", "Send api_key first")
    if sent.get("public_key"):
        client = providers.connect(row, api_key=sent.get("api_key"))
        client.check("check_public_key")
        try:
            client.check_public_key(sent["public_key"])
        except ProviderRefused:
            raise BillingError("invalid_field", f"This public_key is not for {row.mode} money")
    with transaction.atomic():
        stored = row.lock_stored()
        ledger.check(stored, row.revision)
        for name, value in sent.items():
            if name == "public_key":
                stored.public_key = value
            else:
                stored.set_secret(name, value)
        if found is not None:
            stored.account_ref = found.account_ref
        ledger.save(stored)
        ledger.record(request, issuer_id=stored.issuer_id, kind="provider.keys_set",
                      data={"provider": stored.pk, "keys": sorted(sent)})
    return stored
