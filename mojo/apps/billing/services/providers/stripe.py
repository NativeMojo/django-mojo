"""Stripe. Each business connects its own Stripe account.

A payment is a page (Stripe's Checkout Session, `cs_`), or a PaymentIntent (`pi_`)
for a saved method or a bank transfer. A page gets its PaymentIntent once the customer
presses Pay. Only a PaymentIntent that `succeeded` means paid.
"""
import datetime
import json
import math
import time

from objict import objict

from mojo.helpers.crypto.sign import verify_signature
from mojo.apps.billing.services.stripe_api import StripeApi, StripeRefused, StripeUnavailable
from .base import (
    BillingProviderBase, ProviderRefused, ProviderUnavailable, WebhookRefused, match_reversals,
    payment_state)

REFERENCE = "billing_reference"         # our reference, in Stripe's metadata
SIGNATURE = "Stripe-Signature"
MAX_AGE = 300
LATER = datetime.timedelta(minutes=30)  # Stripe keeps a page open for at least this long
EARLIER = datetime.timedelta(hours=1)   # its clock is not ours
AUTHENTICATION = "authentication_required"
DEAD = "abandoned"      # why we canceled it, in Stripe's words: it could not be paid any more

DEBIT, TRANSFER = "us_bank_account", "customer_balance"
TYPES = {"card": "card", "bank_debit": DEBIT}       # on a page
KINDS = {"card": "card", DEBIT: "bank", TRANSFER: "bank"}
PAID_WITH = {"card": "card", DEBIT: "bank_debit", TRANSFER: "bank_transfer"}
OPTIONS = {
    DEBIT: {"verification_method": "instant"},      # bank details typed by hand take days
    TRANSFER: {"funding_type": "bank_transfer", "bank_transfer": {"type": "us_bank_transfer"}},
}
# The least Stripe takes. It counts some other currencies in another unit than we do.
MINIMUM = {"USD": 50, "GBP": 100, "EUR": 100, "CAD": 100, "AUD": 100, "JPY": 100}
MAX_CARD = 999_999_999
MAX_DEBIT = 99_999_999      # above it Stripe leaves debits off the page without a word

FAILURE_CODES = {
    "card_declined": "declined", "declined": "declined",
    "insufficient_funds": "insufficient_funds", "expired_card": "expired_card",
    "merchant_request": "canceled",
    **dict.fromkeys((
        "lost_card", "stolen_card", "lost_or_stolen_card", "expired_or_canceled_card",
        "account_closed", "no_account", "debit_not_authorized", "bank_account_unusable",
    ), "method_unusable"),
}
REFUNDS = {"pending": "submitted", "requires_action": "action_required",
           "succeeded": "succeeded", "failed": "failed", "canceled": "failed"}
TRANSACTIONS = {
    "charge": "payment", "charge_failure": "payment", "refund": "refund",
    "refund_failure": "refund", "dispute": "return", "dispute_reversal": "return", "fee": "fee"}
PAYOUTS = {"paid": "paid", "failed": "failed", "canceled": "failed"}
CONTENTS = {"completed": "ready", "in_progress": "waiting"}
FUNDS = ("funding_reversed", "adjusted_for_overdraft", "transferred_to_balance")


def _time(seconds):
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc) if seconds else None


def _failure(error):
    """One of FAILURES for Stripe's reason. The bank's own is the exact one."""
    code = error.get("decline_code")
    if code not in FAILURE_CODES:
        code = error.get("code")
    return FAILURE_CODES.get(code, "other")


def _shown(kind, details):
    """What may be shown of a card or bank account. A bank transfer has neither."""
    return dict(brand=details.get("brand" if kind == "card" else "bank_name"),
                last4=details.get("last4"))


def _event_object(name, data):
    """What a webhook is about: `object_kind` and `object_ref`."""
    row = data["object"]
    kind, ref = "ignored", None
    if name.startswith("payment_intent."):
        kind, ref = "payment", row["id"]
    elif name.startswith(("setup_intent.", "payment_method.")) or (
            name.startswith("checkout.session.") and row["mode"] == "setup"):
        # A method that was removed has no customer any more.
        kind = "methods"
        ref = row["customer"] or data.get("previous_attributes", {}).get("customer")
    elif name.startswith(("checkout.session.", "charge.", "refund.")):
        kind, ref = "payment", row.get("payment_intent")
    elif name == "cash_balance.funds_available" or (
            name == "customer_cash_balance_transaction.created"
            and (row["type"] in FUNDS or row["type"].startswith("return_"))):
        kind, ref = "funds", row["customer"]
    return (kind, ref) if ref else ("ignored", "")


class StripeProvider(BillingProviderBase):
    capabilities = frozenset((
        "hosted_payment", "embedded_form", "charge_saved_method", "save_method", "refund",
        "transactions", "payouts", "bank_transfer"))

    def __init__(self, *, transport=None, **values):
        super().__init__(**values)
        self.api = StripeApi(self.api_key, transport=transport)

    def _send(self, name, /, *args, **kwargs):
        if not self.api_key.startswith((f"sk_{self.mode}_", f"rk_{self.mode}_")):
            raise ProviderRefused()
        try:
            return super()._send(name, *args, **kwargs)
        except StripeRefused as err:
            raise ProviderRefused(_failure(err.error))
        except StripeUnavailable:
            raise ProviderUnavailable()

    def check_connection(self):
        try:
            account, balance = self.api.get("account"), self.api.get("balance")
        except StripeUnavailable as err:
            if err.status in (401, 403):        # here it is the key that is in question
                raise ProviderRefused()
            raise
        return objict(account_ref=account["id"], mode=self._mode(balance))

    def _mode(self, row):
        return "live" if row["livemode"] else "test"

    def check_public_key(self, public_key):
        if not public_key.startswith(f"pk_{self.mode}_"):
            raise ProviderRefused()

    def create_customer(self, reference, name, email):
        return self.api.post(
            "customers", idempotency_key=reference, name=name or None, email=email or None,
            metadata={REFERENCE: reference})["id"]

    # ---- starting a payment ----

    def offers(self, amount, currency):
        if currency not in MINIMUM or amount < MINIMUM[currency]:
            return []
        names = ["card"] if amount <= MAX_CARD else []
        if currency == "USD":
            names += ["bank_debit"] if amount <= MAX_DEBIT else []
            names.append("bank_transfer")
        return names

    def _page(self, key, types, return_url, embedded=False, **values):
        if embedded:        # the customer leaves the form only when their bank needs it
            back = dict(ui_mode="embedded_page", return_url=return_url,
                        redirect_on_completion="if_required")
        else:
            back = dict(success_url=return_url, cancel_url=return_url)
        return self.api.post(
            "checkout/sessions", idempotency_key=key, allowed_payment_method_types=types,
            payment_method_options={name: OPTIONS[name] for name in types if name in OPTIONS},
            wallet_options={"link": {"display": "never"}}, **back, **values)

    def _empty(self, customer_ref):
        """Take off what an earlier guest typed on a page."""
        self.api.post(f"customers/{customer_ref}", name="", email="", address="", phone="")

    def start_payment(self, reference, customer_ref, amount, currency, description, return_url,
                      expires_at, methods, guest=False, embedded=False):
        if not methods:         # Stripe would choose them itself
            raise ProviderRefused()
        if guest:
            self._empty(customer_ref)
        ours = {REFERENCE: reference}
        page = self._page(
            reference, [TYPES[name] for name in methods], return_url, embedded, mode="payment",
            customer=customer_ref, client_reference_id=reference, metadata=ours,
            payment_intent_data={"metadata": ours, "description": description},
            line_items=[{"quantity": 1, "price_data": {
                "currency": currency.lower(), "unit_amount": amount,
                "product_data": {"name": description}}}],
            expires_at=int((expires_at + LATER).timestamp()),
            # Without this a customer abroad is asked for another currency.
            adaptive_pricing={"enabled": False},
            # This hides every saved method. Ours are `always` or `limited`, and Stripe
            # does not accept an empty list.
            saved_payment_method_options={"allow_redisplay_filters": ["unspecified"]})
        return self._state(page, None)

    def start_save_method(self, customer_ref, return_url):
        return self._page(None, ["card", DEBIT], return_url, mode="setup", customer=customer_ref,
                          currency="usd")["url"]

    def charge_saved_method(self, reference, customer_ref, method_ref, amount, currency,
                            description, return_url):
        kind = self.api.get(f"payment_methods/{method_ref}")["type"]
        customer = {"return_url": return_url} if return_url else {"off_session": True}
        return self._charge(reference, customer_ref, amount, currency, description, kind,
                            payment_method=method_ref, **customer)

    def _charge(self, reference, customer_ref, amount, currency, description, kind, **values):
        try:
            intent = self.api.post(
                "payment_intents", idempotency_key=reference, customer=customer_ref, amount=amount,
                currency=currency.lower(), description=description, metadata={REFERENCE: reference},
                allowed_payment_method_types=[kind], confirm=True, expand=["latest_charge"],
                **values)
        except StripeRefused as err:
            intent = err.error.get("payment_intent")
            if not intent:
                raise
        state = self._state(None, intent)
        if state.status == "failed":
            raise ProviderRefused(state.failure_code)
        return state

    def start_transfer(self, reference, customer_ref, amount, currency, description, guest=False):
        if guest:       # Stripe can email the bank details to this customer
            self._empty(customer_ref)
        return self._charge(
            reference, customer_ref, amount, currency, description, TRANSFER,
            payment_method_data={"type": TRANSFER},
            payment_method_options={TRANSFER: OPTIONS[TRANSFER]})

    def get_transfer_details(self, ref):
        intent = self.api.get(f"payment_intents/{ref}")
        transfer = (intent["next_action"] or {}).get("display_bank_transfer_instructions")
        for row in transfer["financial_addresses"] if transfer else ():
            if row["type"] == "aba":        # the others are for a sender abroad
                bank = row["aba"]
                return objict(
                    bank_name=bank["bank_name"], account_holder=bank.get("account_holder_name"),
                    routing_number=bank["routing_number"], account_number=bank["account_number"],
                    reference=transfer["reference"])
        return None

    def charge_funds(self, reference, customer_ref, amount, currency, description):
        state = self.start_transfer(reference, customer_ref, amount, currency, description)
        if state.status != "succeeded":
            self._close(state.ref)      # what it already took becomes unused again
            raise ProviderRefused("insufficient_funds")
        return state

    # ---- reading a payment ----

    def get_payment(self, ref):
        try:
            if not ref.startswith("cs_"):
                pages = self.api.get("checkout/sessions", payment_intent=ref, limit=1)["data"]
                if not pages:
                    return self._state(None, self.api.get(
                        f"payment_intents/{ref}", expand=["latest_charge"]))
                ref = pages[0]["id"]
            page = self.api.get(
                f"checkout/sessions/{ref}", expand=["payment_intent.latest_charge"])
        except StripeRefused as err:
            if err.code == "resource_missing":
                return None
            raise
        return self._state(page, page["payment_intent"])

    def find_payment(self, reference, customer_ref, since):
        # Stripe has no filter for our reference, and its search runs behind.
        created = {"gte": int((since - EARLIER).timestamp())}
        for path in ("checkout/sessions", "payment_intents"):
            for row in self.api.pages(path, customer=customer_ref, created=created):
                if row["metadata"].get(REFERENCE) == reference:
                    return self.get_payment(row["id"])
        return None

    def _state(self, page, intent):
        """`intent` is None while nobody has pressed Pay on the page."""
        source, intent = page or intent, intent or {}
        charge = intent.get("latest_charge")
        charge = charge if isinstance(charge, dict) else {}     # a refusal has only its id
        details = charge.get("payment_method_details") or {}
        kind = details.get("type")
        values = dict(
            ref=source["id"], payment_ref=intent.get("id"), account_ref=self.account_ref,
            mode=self._mode(source), customer_ref=source["customer"],
            reference=source["metadata"].get(REFERENCE, ""),
            amount=intent["amount"] if intent else page["amount_total"],
            currency=(intent or page)["currency"].upper(), method_kind=KINDS.get(kind),
            transaction_ref=charge.get("balance_transaction") or "",
            paid_with=PAID_WITH.get(kind), **_shown(kind, details.get(kind) or {}))
        return payment_state(**{**values, **self._progress(page, intent, charge, kind)})

    def _progress(self, page, intent, charge, kind):
        """The part of a payment state that says how far it is."""
        status = intent.get("status")
        if status == "succeeded":
            return dict(
                status="succeeded",
                # Stripe's dates of a debit are some seconds before it knew.
                cleared_at=None if kind == DEBIT else _time(charge["created"]),
                refunds=self._refunds(intent["id"]),
                disputes=self._disputes(intent["id"], kind) if charge["disputed"] else ())
        if status == "processing":
            return dict(status="submitted")
        if page and page["status"] == "open":
            return dict(status="action_required", redirect_url=page["url"],
                        form_secret=page["client_secret"] or "")
        if page and page["status"] == "expired":
            return dict(status="canceled")
        if status == "requires_action":
            return self._waiting(intent)
        if status == "canceled":
            code = charge.get("failure_code")
            # Some banks leave a failed charge when they only want the customer to confirm.
            if code and intent["cancellation_reason"] == DEAD:
                return dict(status="failed", failure_code=_failure(
                    {"code": code, "decline_code": (charge["outcome"] or {}).get("reason")}))
            return dict(status="canceled")
        return self._dead(intent)

    def _waiting(self, intent):
        transfer = intent["next_action"].get("display_bank_transfer_instructions")
        if transfer:
            return dict(
                status="action_required", method_kind="bank", paid_with="bank_transfer",
                instructions_url=transfer["hosted_instructions_url"],
                received_amount=intent["amount"] - transfer["amount_remaining"])
        page = intent["next_action"].get("redirect_to_url") or {}
        return dict(status="action_required", redirect_url=page.get("url"))

    def _dead(self, intent):
        """It needs another method, and there is no page to choose one on. Stripe would
        still take money for it, so it is closed here."""
        error = intent.get("last_payment_error") or {}
        if error.get("code") == AUTHENTICATION or not intent["metadata"].get(REFERENCE):
            return dict(status="action_required")       # billing closes it, or it is not ours
        self._close(intent["id"])
        if intent["status"] == "requires_confirmation":     # the bank account has no mandate
            return dict(status="failed", failure_code="method_unusable")
        return dict(status="failed", failure_code=_failure(error))

    def _close(self, intent_ref):
        try:
            self.api.post(f"payment_intents/{intent_ref}/cancel", cancellation_reason=DEAD)
        except StripeRefused:
            raise ProviderUnavailable()     # it has moved on, so it must be read again

    def cancel_payment(self, ref):
        if ref.startswith("cs_"):
            page = self.api.get(f"checkout/sessions/{ref}")
            if page["status"] == "open":    # this closes its PaymentIntent too
                self.api.post(f"checkout/sessions/{ref}/expire")
                return
            ref = page["payment_intent"]
            if ref is None:
                raise ProviderRefused()
        self.api.post(f"payment_intents/{ref}/cancel")

    # ---- refunds and disputes ----

    def refund(self, reference, payment_ref, amount, currency, email):
        intent = self.api.get(f"payment_intents/{payment_ref}", expand=["latest_charge"])
        if intent["currency"] != currency.lower():
            raise ProviderRefused()
        kind = (intent["latest_charge"] or {}).get("payment_method_details", {}).get("type")
        self.api.post(
            "refunds", idempotency_key=reference, payment_intent=payment_ref, amount=amount,
            metadata={REFERENCE: reference},
            instructions_email=email if kind == TRANSFER else None)

    def _refunds(self, intent_ref):
        return [objict(
            ref=row["id"], reference=(row["metadata"] or {}).get(REFERENCE, ""),
            amount=row["amount"], status=REFUNDS[row["status"]],
            failure_code=_failure({"code": row["failure_reason"]}) if row.get("failure_reason") else "")
            for row in self.api.pages("refunds", payment_intent=intent_ref)]

    def _disputes(self, intent_ref, kind):
        rows = []
        for row in self.api.pages("disputes", payment_intent=intent_ref):
            # These can be in another currency, so only their sign counts. `net` has the fee.
            is_taken = sum(one["amount"] for one in row["balance_transactions"]) < 0
            status = {"won": "won", "warning_closed": "won", "lost": "lost",
                      "prevented": "lost" if is_taken else "won"}.get(row["status"], "open")
            rows.append(objict(
                ref=row["id"], kind="return" if kind == DEBIT else "dispute", amount=row["amount"],
                taken_amount=row["amount"] if is_taken else 0, reason=row["reason"], status=status,
                due_at=_time(row["evidence_details"]["due_by"]), opened_at=_time(row["created"]),
                closed_at=None))
        return rows

    # ---- saved methods ----

    def list_methods(self, customer_ref):
        rows = []
        for row in self.api.pages(f"customers/{customer_ref}/payment_methods"):
            if row["type"] not in ("card", DEBIT):
                continue
            is_card, details = row["type"] == "card", row[row["type"]]
            rows.append(objict(
                ref=row["id"], kind=KINDS[row["type"]], **_shown(row["type"], details),
                exp_month=details.get("exp_month"), exp_year=details.get("exp_year"),
                needs_action=not is_card and not self._is_authorized(row["id"])))
        return rows

    def _is_authorized(self, method_ref):
        """A bank account whose mandate has ended still looks healthy itself."""
        for row in self.api.pages("setup_intents", payment_method=method_ref):
            if row["mandate"]:
                return self.api.get(f"mandates/{row['mandate']}")["status"] == "active"
        return False

    def remove_method(self, ref):
        try:
            self.api.post(f"payment_methods/{ref}/detach")
        except StripeRefused:
            pass        # unknown, or it belongs to no customer any more

    # ---- bank transfers without a payment ----

    def get_funds(self, customer_ref, currency):
        currency = currency.lower()
        try:
            cash = self.api.get(f"customers/{customer_ref}/cash_balance")
            rows = list(self.api.pages(f"customers/{customer_ref}/cash_balance_transactions"))
        except StripeRefused as err:
            if err.code == "resource_missing":      # somebody deleted this customer at Stripe
                return objict(unused_amount=0, reversals=[], kept=[])
            raise
        reversals, kept = [], []
        for row in rows:
            if row["currency"] != currency:
                continue
            found = objict(ref=row["id"], amount=abs(row["net_amount"]), created=_time(row["created"]))
            if row["type"] == "adjusted_for_overdraft":
                reversals.insert(0, objict(found, payment_ref=""))
            elif row["type"] == "transferred_to_balance":
                kept.insert(0, found)
        unused = (cash["available"] or {}).get(currency, 0)
        if reversals and not unused:
            self._match(customer_ref, reversals)
        return objict(unused_amount=unused, reversals=reversals, kept=kept)

    def _match(self, customer_ref, reversals):
        paid = []
        for row in self.api.pages(
                "payment_intents", customer=customer_ref, expand=["data.latest_charge"]):
            charge = row["latest_charge"] or {}
            if row["status"] == "requires_action" and self._waiting(row).get("received_amount"):
                return          # it could be this money too
            if row["status"] == "succeeded" and charge["payment_method_details"]["type"] == TRANSFER:
                paid.insert(0, objict(ref=row["id"], created=_time(charge["created"]),
                                      left=charge["amount"] - charge["amount_refunded"]))
        match_reversals(reversals, paid)

    # ---- the balance ----

    def _balance(self, **match):
        return self.api.pages("balance_transactions", expand=["data.source"], **match)

    def _transaction(self, row):
        source = row["source"] or {}
        return objict(
            ref=row["id"], kind=TRANSACTIONS.get(row["reporting_category"], "other"),
            payment_ref=source.get("payment_intent") or "",
            reference=(source.get("metadata") or {}).get(REFERENCE, ""),
            customer_ref=source.get("customer") or "", gross=row["amount"], fee=row["fee"],
            net=row["net"], currency=row["currency"].upper(), created=_time(row["created"]))

    def list_transactions(self, since, until):
        return [self._transaction(row) for row in self._balance(created={
            "gte": int(since.timestamp()), "lt": math.ceil(until.timestamp())})]

    def list_payouts(self, since):
        return [objict(
            ref=row["id"], amount=row["amount"], currency=row["currency"].upper(),
            status=PAYOUTS.get(row["status"], "pending"), created=_time(row["created"]),
            arrives_on=_time(row["arrival_date"]).date(),
            contents=CONTENTS.get(row["reconciliation_status"], "not_listed"))
            for row in self.api.pages("payouts", created={"gte": int(since.timestamp())})]

    def get_payout_items(self, ref):
        # Its own row is no part of it. An earlier payout made by hand is.
        return [self._transaction(row) for row in self._balance(payout=ref)
                if (row["source"] or {}).get("id") != ref]

    # ---- webhooks ----

    def verify_webhook(self, body, headers):
        """The header has a time and one signature for each secret in use: `v1`. Stripe
        also sends a `v0` with test events, which proves nothing."""
        parts = [part.partition("=")[::2] for part in headers.get(SIGNATURE, "").split(",")]
        at = dict(parts).get("t", "")
        try:
            is_fresh = abs(int(time.time()) - int(at)) <= MAX_AGE
        except ValueError:
            raise WebhookRefused()
        signed = at.encode() + b"." + body
        if not (is_fresh and self.webhook_secret and any(
                verify_signature(signed, value, self.webhook_secret)
                for name, value in parts if name == "v1" and value.isascii())):
            raise WebhookRefused()
        event = json.loads(body)
        kind, ref = _event_object(event["type"], event["data"])
        return objict(event_ref=event["id"], kind=event["type"], object_kind=kind, object_ref=ref,
                      account_ref=self.account_ref, mode=self._mode(event))
