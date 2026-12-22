"""What billing asks of a payment provider.

Every call goes through `call`, never inside a database transaction. A method
raises `ProviderRefused` for a definite no and `ProviderUnavailable` when the
outcome is not known. A provider's own words and names stay in its module.
"""
from django.db import connection
from objict import objict

from mojo.apps.billing.errors import BillingError

NEEDS = {       # method: the capability it belongs to. Any other is required.
    "start_payment": "hosted_payment",
    "charge_saved_method": "charge_saved_method",
    "start_save_method": "save_method", "list_methods": "save_method",
    "remove_method": "save_method",
    "refund": "refund", "get_refund": "refund",
    "list_transactions": "transactions",
    "list_payouts": "payouts", "get_payout_items": "payouts",
}
# With live payments off, what was started before can still be read and canceled.
STARTS = {"create_customer", "start_payment", "charge_saved_method", "start_save_method", "refund"}
READS = {"get_payment", "find_payment", "list_methods", "get_refund", "list_transactions",
         "list_payouts", "get_payout_items"}
METHOD_KINDS = ("card", "bank", "other")
FAILURES = {
    "declined": "The payment was declined",
    "insufficient_funds": "There is not enough money in the account",
    "expired_card": "The card has expired",
    "canceled": "The payment was canceled",
    "other": "The payment did not go through",
}


class ProviderUnavailable(BillingError):
    """No answer, so nobody knows whether it happened. Only a read can tell."""

    def __init__(self):
        super().__init__("provider_unavailable", "The payment provider did not answer. Try again.")


class ProviderRefused(BillingError):
    """A definite no. `failure_code` is one of FAILURES."""

    def __init__(self, failure_code="other"):
        self.failure_code = failure_code if failure_code in FAILURES else "other"
        super().__init__("payment_refused", FAILURES[self.failure_code])


class WebhookRefused(Exception):
    """The signature is wrong or too old."""


def payment_state(ref, reference, account_ref, mode, customer_ref, amount, currency, status,
                  method_kind="other", payment_ref=None, returned_amount=0, refunded_amount=0,
                  failure_code="", redirect_url=None, cleared_at=None):
    """A payment as the provider has it now.

    status: `action_required`, `submitted`, `succeeded`, `failed` or `canceled`.
    The last two are final: this object can never take money. A declined card on
    a page that is still open is `action_required`.
    method_kind and failure_code: a word that is not in METHOD_KINDS or FAILURES
    becomes `other`, so a new one can never keep money out of the books.
    reference: the one we gave. Empty for a payment billing did not start.
    payment_ref: what a refund or a payout names, when it is not `ref`.
    returned_amount: taken back by the bank. refunded_amount: given back by the business.
    """
    return objict(
        ref=ref, reference=reference, account_ref=account_ref, mode=mode, status=status,
        customer_ref=customer_ref, amount=amount, currency=currency,
        method_kind=method_kind if method_kind in METHOD_KINDS else "other",
        payment_ref=payment_ref or ref, returned_amount=returned_amount,
        refunded_amount=refunded_amount, redirect_url=redirect_url,
        failure_code=failure_code if not failure_code or failure_code in FAILURES else "other",
        cleared_at=cleared_at)


class BillingProviderBase:
    capabilities = frozenset()

    def __init__(self, mode, api_key, webhook_secret=None, live_enabled=False):
        self.mode = mode
        self.api_key = api_key
        self.webhook_secret = webhook_secret
        self.live_enabled = live_enabled

    def check(self, name):
        """Refuse a call this provider cannot do, or may not do now."""
        need = NEEDS.get(name)
        if need is not None and need not in self.capabilities:
            raise BillingError("not_supported", "The payment provider cannot do this")
        if name in STARTS and self.mode == "live" and not self.live_enabled:
            raise BillingError("not_supported", "Live payments are switched off")

    def call(self, name, /, *args, **kwargs):
        if connection.in_atomic_block:
            raise RuntimeError("A payment provider was called inside a database transaction")
        self.check(name)
        try:
            return self._send(name, *args, **kwargs)
        except ProviderRefused:
            if name in READS:       # our question was refused, not the payment
                raise ProviderUnavailable()
            raise

    def _send(self, name, /, *args, **kwargs):
        return getattr(self, name)(*args, **kwargs)

    def check_connection(self):
        """`account_ref` and `mode` of the key."""
        raise NotImplementedError

    def create_customer(self, reference, name, email):
        """The customer's reference. The same `reference` never makes a second one."""
        raise NotImplementedError

    def start_payment(self, reference, customer_ref, amount, currency, description, return_url,
                      expires_at, guest=False):
        """Open a page to pay on. The same `reference` never opens a second one. A
        `guest` is not signed in: the page must not show, use or save a payment
        method of this customer, nor show their email."""
        raise NotImplementedError

    def charge_saved_method(self, reference, customer_ref, method_ref, amount, currency,
                            description, return_url):
        """The same `reference` never charges twice. Without a `return_url` the customer is
        not there. A bank that wants them is `action_required` then too, not a refusal."""
        raise NotImplementedError

    def get_payment(self, ref):
        """A payment state, or None. `ref` may be its `ref` or its `payment_ref`."""
        raise NotImplementedError

    def find_payment(self, reference):
        """The payment we started with this reference, or None."""
        raise NotImplementedError

    def cancel_payment(self, ref):
        """Refused when it is too late. The caller reads it again either way."""
        raise NotImplementedError

    def start_save_method(self, customer_ref, return_url):
        """`redirect_url`, a page where the customer adds a method."""
        raise NotImplementedError

    def list_methods(self, customer_ref):
        """Rows of `ref`, `kind`, `brand`, `last4`, `exp_month`, `exp_year`, `needs_action`."""
        raise NotImplementedError

    def remove_method(self, ref):
        """No error when it is already gone."""
        raise NotImplementedError

    def refund(self, reference, payment_ref, amount, currency):
        """A refund state: `ref`, `reference`, `payment_ref`, `amount`, `currency` and
        `status` (`submitted`, `succeeded` or `failed`)."""
        raise NotImplementedError

    def get_refund(self, ref=None, reference=None):
        """A refund state, or None."""
        raise NotImplementedError

    def list_transactions(self, since, until):
        """Rows of `ref`, `kind` (`payment`, `return`, `refund`), `payment_ref`, `gross`,
        `fee`, `net`, `currency`, `created` and `payout_ref`. gross - fee = net."""
        raise NotImplementedError

    def list_payouts(self, since):
        """Rows of `ref`, `amount`, `currency`, `status` and `created`."""
        raise NotImplementedError

    def get_payout_items(self, ref):
        """The transactions in one payout. Their `net` adds up to it."""
        raise NotImplementedError

    def verify_webhook(self, body, headers):
        """Check the signature on the raw bytes, then return `event_ref`, `kind`,
        `object_kind` (`payment`, `methods` or anything else), `object_ref`,
        `account_ref` and `mode`. For `methods`, `object_ref` is the customer.
        A bank return is a `payment`. Raises WebhookRefused."""
        raise NotImplementedError
