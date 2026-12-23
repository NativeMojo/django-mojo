"""What billing asks of a payment provider.

Every call goes through `call`, never inside a database transaction. A method
raises `ProviderRefused` for a definite no and `ProviderUnavailable` when the
outcome is not known. A provider's own words and names stay in its module.
"""
import re

from django.db import connection
from objict import objict

from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.services import live

NEEDS = {       # method: the capability it belongs to. Any other is required.
    "start_payment": "hosted_payment", "check_public_key": "embedded_form",
    "charge_saved_method": "charge_saved_method",
    "start_save_method": "save_method", "list_methods": "save_method",
    "remove_method": "save_method",
    "refund": "refund",
    "start_transfer": "bank_transfer", "get_transfer_details": "bank_transfer", "get_funds": "bank_transfer", "charge_funds": "bank_transfer",
    "list_transactions": "transactions",
    "list_payouts": "payouts", "get_payout_items": "payouts",
}
# With live payments off, what was started before can still be read and canceled.
STARTS = {"create_customer", "start_payment", "start_transfer", "charge_saved_method",
          "start_save_method", "refund", "charge_funds"}
READS = {"get_payment", "find_payment", "list_methods", "get_transfer_details", "get_funds",
         "list_transactions", "list_payouts", "get_payout_items"}
METHODS = ("card", "bank_debit")        # what a page can offer. A `bank_transfer` needs no page.
TRANSFER_DETAILS = ("bank_name", "account_holder", "routing_number", "account_number", "reference")
METHOD_KINDS = ("card", "bank", "other")
FAILURES = {
    "declined": "The payment was declined",
    "insufficient_funds": "There is not enough money in the account",
    "expired_card": "The card has expired",
    "method_unusable": "This card or bank account can no longer be used",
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
                  method_kind="other", payment_ref=None, failure_code="", redirect_url=None,
                  form_secret="", cleared_at=None, instructions_url=None, received_amount=0,
                  transaction_ref="", paid_with="", brand="", last4="", refunds=(), disputes=()):
    """A payment as the provider has it now, with its refunds and disputes.

    status: `action_required`, `submitted`, `succeeded`, `failed` or `canceled`.
    The last two are final: this object can never take money. A declined card on
    a page that is still open is `action_required`.
    method_kind and failure_code: a word that is not in METHOD_KINDS or FAILURES
    becomes `other`, so a new one can never keep money out of the books.
    reference: the one we gave. Empty for a payment billing did not start.
    payment_ref: what a refund or a payout names, when it is not `ref`.
    transaction_ref: its row in `list_transactions`, empty while there is none.
    paid_with: one of METHODS or `bank_transfer`, once the customer chose one. With one of
    METHODS there can be a `brand`, the card's or the bank's name, and the `last4` digits.
    What the provider does not say, or is not in this shape, is empty. Never pass on more
    of a card or bank account than this.
    form_secret: what a page needs to show this payment's own form, while that is open. It
    then has no `redirect_url`.

    A bank transfer that is still waited for is `action_required` with an
    `instructions_url` and no `redirect_url`. `received_amount` is what has arrived
    of it so far.

    refunds: `ref`, `reference` (ours, or empty), `amount`, `status` (`submitted`,
    `action_required`, `succeeded` or `failed`) and `failure_code`. A `succeeded`
    one can still become `failed`.
    disputes: `ref`, `kind` (`dispute`, or `return` for a bank debit taken back),
    `amount`, `taken_amount` (what is gone now, 0 again after a win), `reason`,
    `status` (`open`, `won` or `lost`), `due_at`, `opened_at` and `closed_at`. A time
    the provider does not say is None.

    `refunded_amount`, given back by the business, and `returned_amount`, taken back
    by the bank, are worked out from these.
    """
    has_account = paid_with in METHODS
    return objict(
        ref=ref, reference=reference, account_ref=account_ref, mode=mode, status=status,
        customer_ref=customer_ref, amount=amount, currency=currency,
        method_kind=method_kind if method_kind in METHOD_KINDS else "other",
        payment_ref=payment_ref or ref, redirect_url=redirect_url, form_secret=form_secret,
        failure_code=failure_code if not failure_code or failure_code in FAILURES else "other",
        cleared_at=cleared_at, instructions_url=instructions_url, received_amount=received_amount,
        transaction_ref=transaction_ref,
        paid_with=paid_with if has_account or paid_with == "bank_transfer" else "",
        brand=(brand or "")[:64] if has_account else "",
        last4=last4 if has_account and re.fullmatch("[0-9]{4}", last4 or "") else "",
        refunds=list(refunds), disputes=list(disputes),
        refunded_amount=sum(row.amount for row in refunds if row.status != "failed"),
        returned_amount=sum(row.taken_amount for row in disputes))


def match_reversals(reversals, paid):
    """Fill the `payment_ref` of each bank transfer taken back, where only one paid
    transfer can be meant. Both are oldest first. `paid` has `ref`, `created` and
    `left`, what it has not lost yet."""
    for row in reversals:
        fits = [one for one in paid if one.created <= row.created and one.left >= row.amount]
        if len(fits) == 1:
            row.payment_ref = fits[0].ref
            fits[0].left -= row.amount


class BillingProviderBase:
    capabilities = frozenset()

    def __init__(self, mode, api_key, webhook_secret=None, live_enabled=False, account_ref=""):
        self.mode = mode
        self.api_key = api_key
        self.webhook_secret = webhook_secret
        self.live_enabled = live_enabled
        self.account_ref = account_ref      # empty until a key was accepted

    def check(self, name):
        """Refuse a call this provider cannot do, or may not do now."""
        need = NEEDS.get(name)
        if need is not None and need not in self.capabilities:
            raise BillingError("not_supported", "The payment provider cannot do this")
        if name in STARTS and self.mode == "live":
            if not self.live_enabled:
                raise BillingError("not_supported", "Live payments are switched off")
            if live.missing():
                raise BillingError("not_supported", "Live billing is not set up yet")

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

    def check_public_key(self, public_key):
        """Refuse one that is not for this mode. A page needs it to show the form. Asks nobody."""
        raise NotImplementedError

    def create_customer(self, reference, name, email):
        """The customer's reference. The same `reference` never makes a second one.
        `name` and `email` may be empty."""
        raise NotImplementedError

    def offers(self, amount, currency):
        """Which of METHODS, and `bank_transfer`, can take this much. It asks nobody, so it
        needs no `call`."""
        raise NotImplementedError

    def start_payment(self, reference, customer_ref, amount, currency, description, return_url,
                      expires_at, methods, guest=False, embedded=False):
        """Open a page to pay on with `methods`, some of METHODS. The same `reference` never
        opens a second one. A `guest` is not signed in: the page must
        not show, use or save a payment method, nor show an email. `customer_ref` is then
        a customer of its own, which has none. With `embedded` it is a form inside the
        project's own page: `form_secret` and no `redirect_url`."""
        raise NotImplementedError

    def start_transfer(self, reference, customer_ref, amount, currency, description, guest=False):
        """Ask for a bank transfer. It waits with an `instructions_url`, or is paid at once
        from money this customer sent earlier. The same `reference` never asks twice. A `guest`
        is as in `start_payment`."""
        raise NotImplementedError

    def get_transfer_details(self, ref):
        """TRANSFER_DETAILS of a bank transfer that is waited for: where the customer sends the
        money, and the `reference` that finds it. What the provider does not say is empty. None
        when it only has the page behind `instructions_url`, or waits no more."""
        raise NotImplementedError

    def charge_saved_method(self, reference, customer_ref, method_ref, amount, currency,
                            description, return_url):
        """The same `reference` never charges twice. Without a `return_url` the customer is
        not there. A bank that wants them is `action_required` then too, not a refusal."""
        raise NotImplementedError

    def get_payment(self, ref):
        """A payment state, or None. `ref` may be its `ref` or its `payment_ref`."""
        raise NotImplementedError

    def find_payment(self, reference, customer_ref, since):
        """The payment we started with this reference, or None. `customer_ref` and
        `since`, when we first asked for it, say where to look."""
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

    def refund(self, reference, payment_ref, amount, currency, email):
        """No error means accepted. `get_payment` says what became of it. Look there for
        the `reference` before sending it again: the provider may forget it after a day.
        `email` is where it asks for bank details, when it needs them."""
        raise NotImplementedError

    def get_funds(self, customer_ref, currency):
        """Money this customer sent by bank transfer: `unused_amount`, which no payment
        has taken. `reversals`, taken back by the bank after a payment had used it: `ref`,
        `amount`, `created` and `payment_ref`, empty when more than one payment can be
        meant. `kept`, moved to the business unused: `ref`, `amount` and `created`."""
        raise NotImplementedError

    def charge_funds(self, reference, customer_ref, amount, currency, description):
        """Pay from that unused money. With less than `amount` it takes nothing, and is
        refused with `insufficient_funds`."""
        raise NotImplementedError

    def list_transactions(self, since, until):
        """What moved the balance: rows of `ref`, `kind` (`payment`, `refund`, `return`,
        `fee` or `other`), `payment_ref`, `reference`, `customer_ref`, `gross`, `fee`, `net`,
        `currency` and `created`. gross - fee = net. Below zero it left the business: a
        `return` above zero is a dispute that was won. What the provider does not name is
        empty."""
        raise NotImplementedError

    def list_payouts(self, since):
        """Rows of `ref`, `amount`, `currency`, `status` (`pending`, `paid` or `failed`),
        `created`, `arrives_on` and `contents`: `waiting`, `ready`, or `not_listed` for one
        whose items can never be read."""
        raise NotImplementedError

    def get_payout_items(self, ref):
        """The transactions in one `ready` payout. Their `net` adds up to it."""
        raise NotImplementedError

    def verify_webhook(self, body, headers):
        """Check the signature on the raw bytes, then return `event_ref`, `kind`,
        `object_kind` (`payment`, `methods`, `funds` or anything else), `object_ref`,
        `account_ref` and `mode`. For `methods` and `funds`, `object_ref` is the
        customer. A refund, dispute or bank return is a `payment`. Raises WebhookRefused."""
        raise NotImplementedError
