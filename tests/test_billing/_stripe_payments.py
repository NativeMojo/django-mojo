"""Payments at the Stripe stand-in: pages, PaymentIntents, refunds, disputes, bank transfers and payouts.

`Account` is one Stripe account. What it accepts, refuses and answers was seen in Stripe's own
sandbox. The ids and amounts here are made up.

    stripe = Account()
    provider = StripeProvider(mode="test", api_key=KEY, transport=stripe.server, ...)
    page = stripe.objects[provider.call("start_payment", ...).ref]
    stripe.pay(page, "card")

The methods without `_` play the customer, their bank, or somebody in Stripe's Dashboard.
"""
import copy
import json
import time

from tests.test_billing._stripe_stand_in import PAGING, StandIn, StripeError, new_id, page as one_page

CARD, DEBIT, TRANSFER = "card", "us_bank_account", "customer_balance"
BANK = {"bank_name": "US Test Bank", "account_holder_name": "Test Business", "account_type": "checking",
        "bank_address": {"country": "US"}, "account_holder_address": {"country": "US"}}
SHOWN = {
    CARD: {"last4": "4242", "brand": "visa", "exp_month": 12, "exp_year": 2040},
    DEBIT: {"last4": "6789", "bank_name": "TEST BANK"}, TRANSFER: {}}
DECLINED = {"code": "card_declined", "decline_code": "generic_decline"}
LEAST = {"usd": 50, "jpy": 100}         # any other: 50 cents, whatever that is worth
PAGE = (
    "mode", "customer", "currency", "success_url", "cancel_url", "ui_mode", "return_url",
    "redirect_on_completion", "client_reference_id", "metadata[*]",
    "payment_intent_data[metadata][*]", "payment_intent_data[description]", "expires_at",
    "line_items[][quantity]", "line_items[][price_data][currency]", "line_items[][price_data][unit_amount]",
    "line_items[][price_data][product_data][name]", "allowed_payment_method_types[]",
    f"payment_method_options[{DEBIT}][verification_method]", "adaptive_pricing[enabled]",
    "wallet_options[link][display]", "saved_payment_method_options[allow_redisplay_filters][]")
INTENT = (
    "amount", "currency", "customer", "description", "metadata[*]", "confirm", "payment_method",
    "allowed_payment_method_types[]", "return_url", "off_session", "payment_method_data[type]",
    f"payment_method_options[{TRANSFER}][funding_type]", f"payment_method_options[{TRANSFER}][bank_transfer][type]")


def _now():
    return int(time.time())


def _missing(name, ref, status=404):
    return StripeError(status, f"No such {name}: '{ref}'", code="resource_missing", param=name)


class Account:
    def __init__(self, livemode=False):
        self.livemode = livemode
        self.server = StandIn()
        self.objects = {}       # everything there is, by id, oldest first
        self.behavior = {}      # what the bank of a saved method does
        self.paid_out = {}      # row of the balance: its payout
        self.account = new_id("acct")
        for name, work, allowed in (
                ("GET account", lambda params: {"id": self.account, "object": "account"}, ()),
                ("GET balance", lambda params: {"object": "balance", "livemode": self.livemode}, ()),
                ("POST customers", self._make_customer, ("name", "email", "metadata[*]")),
                ("POST customers/{id}", self._change_customer, ("name", "email", "address", "phone")),
                ("GET customers/{id}/payment_methods", self._customer_list("payment_method"), PAGING),
                ("GET customers/{id}/cash_balance", self._cash_balance, ()),
                ("GET customers/{id}/cash_balance_transactions",
                 self._customer_list("customer_cash_balance_transaction"), PAGING),
                ("GET payment_methods/{id}", self._get("payment_method"), ()),
                ("POST payment_methods/{id}/detach", self._detach, ()),
                ("GET setup_intents", self._list("setup_intent"), ("payment_method", *PAGING)),
                ("GET mandates/{id}", self._get("mandate"), ()),
                ("POST checkout/sessions", self._make_page, PAGE),
                ("GET checkout/sessions", self._list("checkout.session"),
                 ("customer", "payment_intent", "created[gte]", *PAGING)),
                ("GET checkout/sessions/{id}", self._get("checkout.session"), ()),
                ("POST checkout/sessions/{id}/expire", self._expire, ()),
                ("POST payment_intents", self._make_intent, INTENT),
                ("GET payment_intents", self._list("payment_intent"), ("customer", "created[gte]", *PAGING)),
                ("GET payment_intents/{id}", self._get("payment_intent"), ()),
                ("POST payment_intents/{id}/cancel", self._cancel, ("cancellation_reason",)),
                ("POST refunds", self._make_refund,
                 ("payment_intent", "amount", "metadata[*]", "instructions_email")),
                ("GET refunds", self._list("refund"), ("payment_intent", *PAGING)),
                ("GET disputes", self._list("dispute"), ("payment_intent", *PAGING)),
                ("GET balance_transactions", self._balance,
                 ("created[gte]", "created[lt]", "payout", *PAGING)),
                ("GET payouts", self._list("payout"), ("created[gte]", *PAGING))):
            self.server.route(name, work, allowed)

    # ---- objects ----

    def _make(self, prefix, name, /, **values):
        row = {"id": new_id(prefix), "object": name, "created": _now(), "livemode": self.livemode, **values}
        self.objects[row["id"]] = row
        return row

    def rows(self, name, **match):
        return [row for row in self.objects.values() if row["object"] == name
                and all(row[key] == value for key, value in match.items())]

    def _find(self, name, ref):
        row = self.objects.get(ref)
        if row is None or row["object"] != name:
            raise _missing(name, ref)
        return row

    def _show(self, row, params):
        """A copy, with what `expand` names written out. Everything else is only an id."""
        row = copy.deepcopy(row)
        for path in params.get("expand", ()):
            self._expand(row, path.split("."))
        return row

    def _expand(self, node, names):
        if isinstance(node, list):
            for one in node:
                self._expand(one, names)
            return
        name, *rest = names
        if isinstance(node[name], str):
            node[name] = copy.deepcopy(self.objects[node[name]])
        if rest and node[name]:
            self._expand(node[name], rest)

    def _get(self, name):
        return lambda params, ref: self._show(self._find(name, ref), params)

    def _list(self, name, **match):
        def work(params):
            created = params.get("created", {})
            same = {key: params[key] for key in ("customer", "payment_intent", "payment_method") if key in params}
            rows = [row for row in self.rows(name, **same, **match)
                    if int(created.get("gte", 0)) <= row["created"] < int(created.get("lt", 10 ** 12))]
            return self._show(one_page(rows, params), params)
        return work

    def _customer_list(self, name):
        def work(params, customer):
            self._find("customer", customer)
            return self._list(name, customer=customer)(params)
        return work

    # ---- customers and their methods ----

    def _make_customer(self, params):
        return self._make("cus", "customer", name=params.get("name"), email=params.get("email"), address=None,
                          phone=None, metadata=params.get("metadata", {}))

    def _change_customer(self, params, ref):
        row = self._find("customer", ref)
        row.update({name: value or None for name, value in params.items()})
        return row

    def add_method(self, customer, kind, asks=False, error=None):
        """The customer saves one on a setup page. Its bank `asks` for them at every charge,
        or answers every charge with `error`."""
        row = self._make("pm", "payment_method", type=kind, customer=customer, allow_redisplay="always",
                         metadata={}, **{kind: dict(SHOWN[kind])})
        mandate = None
        if kind == DEBIT:
            mandate = self._make("mandate", "mandate", payment_method=row["id"], status="active")["id"]
        self._make("seti", "setup_intent", customer=customer, payment_method=row["id"], status="succeeded",
                   mandate=mandate)
        self.behavior[row["id"]] = {"asks": asks, "error": error}
        return row

    def end_mandate(self, method):
        self.rows("mandate", payment_method=method["id"])[0]["status"] = "inactive"

    def _detach(self, params, ref):
        row = self._find("payment_method", ref)
        if row["customer"] is None:
            raise StripeError(400, "The payment method you provided is not attached to a customer so detachment "
                                   "is impossible.")
        row["customer"] = None
        return row

    # ---- pages ----

    def _check_amount(self, amount, currency):
        if amount < LEAST.get(currency, 50):
            raise StripeError(400, f"Amount must be at least 50 {currency}", code="amount_too_small", param="amount")

    def _can_take(self, kind, amount, currency):
        return kind == CARD and amount <= 999_999_999 or currency == "usd" and (
            kind == TRANSFER or kind == DEBIT and amount <= 99_999_999)

    def _make_page(self, params):
        in_form = params.get("ui_mode") == "embedded_page"
        for name in ("success_url", "cancel_url"):
            if in_form and name in params:
                raise StripeError(400, f"`{name}` is not supported with `ui_mode: embedded_page`.")
        for name in ("return_url",) if in_form else ("success_url", "cancel_url"):
            if not params[name].startswith("https://"):
                raise StripeError(400, "Not a valid URL", code="url_invalid", param=name)
        self._find("customer", params["customer"])
        kinds, saved = params["allowed_payment_method_types"], params.get("saved_payment_method_options")
        values = dict(
            mode=params["mode"], customer=params["customer"], metadata=params.get("metadata", {}),
            client_reference_id=params.get("client_reference_id"), status="open", payment_status="unpaid",
            payment_intent=None, currency=params.get("currency"), amount_total=None, expires_at=_now() + 86400,
            _intent=params.get("payment_intent_data", {}),
            _shown=(saved or {}).get("allow_redisplay_filters", ["always"]))
        if params["mode"] == "setup":
            if saved:
                raise StripeError(400, "`saved_payment_method_options` may not be specified in setup mode.",
                                  param="saved_payment_method_options")
        else:
            (line,) = params["line_items"]
            amount, currency = int(line["price_data"]["unit_amount"]), line["price_data"]["currency"]
            self._check_amount(amount, currency)
            kinds = [kind for kind in kinds if self._can_take(kind, amount, currency)]      # without a word
            if not kinds:
                raise StripeError(400, "All types provided in `allowed_payment_method_types` are invalid.",
                                  param="allowed_payment_method_types")
            if not params["expires_at"].isdigit():
                raise StripeError(400, "Invalid integer", code="parameter_invalid_integer", param="expires_at")
            if not _now() + 1790 <= int(params["expires_at"]) < _now() + 86400:
                raise StripeError(400, "The `expires_at` timestamp must be at least 30 minutes and less than 24 "
                                       "hours from Checkout Session creation.", param="expires_at")
            values.update(amount_total=amount, currency=currency, expires_at=int(params["expires_at"]))
        row = self._make("cs_test", "checkout.session", payment_method_types=kinds, **values)
        row.update(url=None if in_form else f"https://checkout.stripe.com/c/pay/{row['id']}",
                   client_secret=f"{row['id']}_secret_{new_id('made_up')}" if in_form else None)
        return row

    def _expire(self, params, ref):
        row = self._find("checkout.session", ref)
        if row["status"] != "open":
            raise StripeError(400, 'Only Checkout Sessions with a status in ["open"] can be expired. This Checkout '
                                   f"Session has a status of `{row['status']}`.")
        row.update(status="expired", url=None, client_secret=None)
        if row["payment_intent"]:
            self._end(self.objects[row["payment_intent"]], "automatic")
        return row

    def shows(self, page):
        """What whoever has the address of a page can see on it: the email and saved methods."""
        customer = self.objects[page["customer"]]
        return customer["email"], [row["id"] for row in self.rows("payment_method", customer=customer["id"])
                                   if row["allow_redisplay"] in page["_shown"]]

    def pay(self, page, kind, error=None, **typed):
        """The customer presses Pay. `typed` is what they fill in about themselves."""
        assert page["status"] == "open" and kind in page["payment_method_types"], f"the page has no {kind}: {page}"
        self.objects[page["customer"]].update(typed)
        if page["payment_intent"] is None:
            data = page["_intent"]
            page["payment_intent"] = self._new_intent(
                page["amount_total"], page["currency"], page["customer"], data.get("metadata", {}))["id"]
        intent = self.objects[page["payment_intent"]]
        if error:
            self._refuse(intent, kind, error)
            return intent
        page.update(status="complete", url=None, client_secret=None)
        self._take(intent, kind)
        return intent

    # ---- PaymentIntents ----

    def _new_intent(self, amount, currency, customer, metadata):
        return self._make("pi", "payment_intent", amount=amount, currency=currency, customer=customer,
                          metadata=metadata, status="requires_payment_method", next_action=None, latest_charge=None,
                          last_payment_error=None, cancellation_reason=None)

    def _make_intent(self, params):
        """Only confirmed at once, which is all that billing does."""
        assert params["confirm"] == "true", f"a PaymentIntent that is left open: {params}"
        kinds, amount, currency = params.get("allowed_payment_method_types"), int(params["amount"]), params["currency"]
        if not (kinds or "return_url" in params or "off_session" in params):
            raise StripeError(400, "You must provide a `return_url`.")
        customer = self._find("customer", params["customer"])["id"]
        self._check_amount(amount, currency)
        method = None
        if "payment_method" in params:
            method = self._find("payment_method", params["payment_method"])
            if method["customer"] is None:
                raise StripeError(400, "The provided PaymentMethod was previously used with a PaymentIntent without "
                                       "Customer attachment, or was detached from a Customer. It may not be used again.")
            if method["customer"] != customer:
                raise StripeError(400, "The PaymentMethod does not belong to the Customer you supplied.",
                                  param="payment_method")
        kind = method["type"] if method else params["payment_method_data"]["type"]
        if kind not in kinds or not self._can_take(kind, amount, currency):
            raise StripeError(400, f"{kind} cannot be used for this PaymentIntent", param="amount")
        intent = self._new_intent(amount, currency, customer, params.get("metadata", {}))
        behavior = self.behavior[method["id"]] if method else {}
        if kind == DEBIT and self.rows("mandate", payment_method=method["id"])[0]["status"] != "active":
            intent["status"] = "requires_confirmation"
            raise StripeError(400, "This PaymentIntent requires a mandate, but no existing mandate was found.",
                              payment_intent=intent)
        if behavior.get("asks"):
            if "off_session" in params:
                self._refuse(intent, kind, {"code": "authentication_required"}, is_charged=False)
                raise StripeError(402, "This payment requires authentication.", type="card_error",
                                  code="authentication_required", payment_intent=intent)
            intent.update(status="requires_action", next_action={"type": "redirect_to_url", "redirect_to_url": {
                "url": "https://hooks.stripe.com/3d_secure_2/hosted", "return_url": params["return_url"]}})
        elif behavior.get("error"):
            self._refuse(intent, kind, behavior["error"])
            raise StripeError(402, "Your payment was declined.", type="card_error", payment_intent=intent,
                              **behavior["error"])
        else:
            self._take(intent, kind)
        return self._show(intent, params)

    def _cancel(self, params, ref):
        intent = self._find("payment_intent", ref)
        if self.rows("checkout.session", payment_intent=ref, status="open"):
            raise StripeError(400, "You cannot perform this action on PaymentIntents created by Checkout. Try "
                                   "expiring the Checkout Session instead.")
        if intent["status"] in ("succeeded", "canceled"):
            raise StripeError(400, f"You cannot cancel this PaymentIntent because it has a status of "
                                   f"{intent['status']}.", code="payment_intent_unexpected_state")
        if intent["status"] == "processing":
            self.objects[intent["latest_charge"]]["status"] = "failed"
        self._end(intent, params.get("cancellation_reason"))
        return intent

    def _end(self, intent, reason):
        instructions = (intent["next_action"] or {}).get("display_bank_transfer_instructions")
        intent.update(status="canceled", cancellation_reason=reason, next_action=None, last_payment_error=None)
        if instructions:
            self._cash(intent["customer"], "unapplied_from_payment",
                       intent["amount"] - instructions["amount_remaining"])
            self._spread(intent["customer"])

    def _charge(self, intent, kind, status, **values):
        row = self._make(
            "ch" if kind == CARD else "py", "charge", amount=intent["amount"], amount_refunded=0,
            currency=intent["currency"], customer=intent["customer"], payment_intent=intent["id"],
            metadata=intent["metadata"], status=status, disputed=False, balance_transaction=None,
            payment_method_details={"type": kind, kind: dict(SHOWN[kind])}, **{"failure_code": None, "outcome": None, **values})
        intent["latest_charge"] = row["id"]
        return row

    def _refuse(self, intent, kind, error, is_charged=True):
        if is_charged:
            self._charge(intent, kind, "failed", failure_code=error["code"],
                         outcome={"reason": error.get("decline_code", error["code"])})
        intent.update(status="requires_payment_method", last_payment_error={"type": "card_error", **error})

    def _take(self, intent, kind):
        if kind == TRANSFER:
            intent.update(status="requires_action", next_action={
                "type": "display_bank_transfer_instructions", "display_bank_transfer_instructions": {
                    "amount_remaining": intent["amount"], "currency": intent["currency"],
                    "type": "us_bank_transfer", "reference": f"REF{intent['id'][-8:].upper()}",
                    "financial_addresses": [
                        {"type": "swift", "supported_networks": ["swift"], "swift": {
                            **BANK, "account_number": "999", "swift_code": "TESTUS00"}},
                        {"type": "aba", "supported_networks": ["ach", "us_domestic_wire"], "aba": {
                            **BANK, "account_number": "11119987600453127", "routing_number": "999999999"}}],
                    "hosted_instructions_url": f"https://payments.stripe.com/bank_transfers/instructions/{intent['id']}"}})
            self._apply(intent)
        elif kind == DEBIT:
            self._charge(intent, kind, "pending")
            intent["status"] = "processing"
        else:
            self._succeed(intent, self._charge(intent, kind, "succeeded"))

    def _succeed(self, intent, charge):
        kind, amount = charge["payment_method_details"]["type"], intent["amount"]
        fee = {CARD: round(amount * 0.029) + 30, DEBIT: min(round(amount * 0.008), 500), TRANSFER: 500}[kind]
        charge.update(status="succeeded", balance_transaction=self._move(
            "charge" if kind == CARD else "payment", "charge", amount, fee, charge)["id"])
        intent.update(status="succeeded", next_action=None, last_payment_error=None)
        for page in self.rows("checkout.session", payment_intent=intent["id"]):
            page.update(payment_status="paid", url=None)

    def clear_debit(self, intent, error=None):
        """The customer's bank pays a debit, or sends it back unpaid."""
        assert intent["status"] == "processing", f"no debit on its way: {intent['status']}"
        charge = self.objects[intent["latest_charge"]]
        if not error:
            self._succeed(intent, charge)
            return
        first = min(round(intent["amount"] * 0.008), 500)
        self._move("payment", "charge", intent["amount"], first, charge)
        self._move("payment_failure_refund", "charge_failure", -intent["amount"], 400 - first, charge)
        charge.update(status="failed", failure_code=error, outcome={"reason": "generic_decline"})
        intent.update(status="requires_payment_method", last_payment_error={
            "type": "card_error", "code": error, "decline_code": "generic_decline"})

    # ---- refunds and disputes ----

    def _make_refund(self, params):
        intent = self._find("payment_intent", params["payment_intent"])
        charge = self.objects.get(intent["latest_charge"])
        if intent["status"] != "succeeded":
            raise StripeError(400, "This PaymentIntent does not have a successful charge to refund.")
        kind, left = charge["payment_method_details"]["type"], charge["amount"] - charge["amount_refunded"]
        amount = int(params.get("amount", left))
        if any(row["balance_transactions"] and row["status"] != "won"
               for row in self.rows("dispute", charge=charge["id"])):
            raise StripeError(400, f"Charge {charge['id']} has been charged back; cannot issue a refund.",
                              code="charge_disputed")
        if not left:
            raise StripeError(400, f"Charge {charge['id']} has already been refunded.", code="charge_already_refunded")
        if amount > left:
            raise StripeError(400, f"Refund amount ({amount}) is greater than unrefunded amount on charge ({left})",
                              param="amount")
        if kind == TRANSFER and "instructions_email" not in params:
            raise StripeError(400, "Missing email. A refund to a bank transfer needs `instructions_email`.")
        row = self._make(
            "re" if kind == CARD else "pyr", "refund", amount=amount, charge=charge["id"], currency=charge["currency"],
            payment_intent=intent["id"], metadata=params.get("metadata", {}), failure_reason=None,
            status={CARD: "succeeded", DEBIT: "pending", TRANSFER: "requires_action"}[kind])
        charge["amount_refunded"] += amount
        self._move("refund" if kind == CARD else "payment_refund", "refund", -amount, 0, row)
        return row

    def refund(self, intent, amount):
        """Somebody refunds it in the Dashboard."""
        return self._make_refund({"payment_intent": intent["id"], "amount": amount, "instructions_email": "x@example.com"})

    def settle_refund(self, refund, status, reason=None):
        refund.update(status=status, failure_reason=reason)
        if status in ("failed", "canceled"):
            self.objects[refund["charge"]]["amount_refunded"] -= refund["amount"]
            self._move("refund_failure", "refund_failure", refund["amount"], 0, refund)

    def dispute(self, intent, amount=None, status="needs_response", reason="fraudulent", due_by=None):
        charge = self.objects[intent["latest_charge"]]
        charge["disputed"] = True
        row = self._make(
            "du", "dispute", amount=intent["amount"] if amount is None else amount, charge=charge["id"],
            currency=intent["currency"], payment_intent=intent["id"], reason=reason, status=status, metadata={},
            balance_transactions=[], evidence_details={"due_by": _now() + 8 * 86400 if due_by is None else due_by})
        if not status.startswith("warning_") and status != "prevented":
            self._withdraw(row)
        return row

    def _withdraw(self, dispute):
        dispute["balance_transactions"].append(copy.deepcopy(
            self._move("adjustment", "dispute", -dispute["amount"], 1500, dispute)))

    def settle_dispute(self, dispute, status):
        rows = dispute["balance_transactions"]
        if status in ("needs_response", "lost") and not rows:
            self._withdraw(dispute)
        elif status == "won" and rows:
            rows.append(copy.deepcopy(self._move("adjustment", "dispute_reversal", dispute["amount"], 0, dispute)))
        dispute["status"] = status

    # ---- bank transfers ----

    def _cash(self, customer, kind, amount, **values):
        rows = self.rows("customer_cash_balance_transaction", customer=customer)
        balance = (rows[-1]["ending_balance"] if rows else 0) + amount
        return self._make("ccsbtxn", "customer_cash_balance_transaction", customer=customer, currency="usd", type=kind,
                          net_amount=amount, ending_balance=balance, **values) if amount else None

    def cash(self, customer):
        rows = self.rows("customer_cash_balance_transaction", customer=customer)
        return rows[-1]["ending_balance"] if rows else 0

    def _cash_balance(self, params, customer):
        cash = self.cash(customer)          # Stripe answers for a deleted customer too, with nothing
        if customer not in self.objects:
            cash = 0
        return {"object": "cash_balance", "customer": customer, "livemode": self.livemode,
                "available": {"usd": cash} if cash else None}

    def _apply(self, intent):
        """Cash that nobody waits for goes on a new transfer at once."""
        details = intent["next_action"]["display_bank_transfer_instructions"]
        used = min(self.cash(intent["customer"]), details["amount_remaining"])
        details["amount_remaining"] -= used
        self._cash(intent["customer"], "applied_to_payment", -used)
        if not details["amount_remaining"]:
            self._succeed(intent, self._charge(intent, TRANSFER, "succeeded"))

    def fund(self, customer, amount):
        """A bank transfer arrives. The one that has waited longest gets it first."""
        self._cash(customer, "funded", amount)
        self._spread(customer)

    def _spread(self, customer):
        for intent in self.rows("payment_intent", customer=customer, status="requires_action"):
            if "display_bank_transfer_instructions" in intent["next_action"]:
                self._apply(intent)

    def take_back(self, customer, amount):
        """The bank takes a transfer back. The PaymentIntents it paid still say `succeeded`."""
        self._cash(customer, "funding_reversed", -amount)
        missing = -self.cash(customer)
        if missing > 0:
            row = self._cash(customer, "adjusted_for_overdraft", missing)
            self._move("payment_reversal", "dispute", -missing, 0, row)

    def keep(self, customer):
        cash = self.cash(customer)
        self._move("adjustment", "other_adjustment", cash, 0, self._cash(customer, "transferred_to_balance", -cash))

    # ---- the balance and payouts ----

    def _move(self, kind, category, amount, fee, source, currency="usd"):
        return self._make("txn", "balance_transaction", type=kind, reporting_category=category, amount=amount,
                          fee=fee, net=amount - fee, currency=currency, source=source and source["id"])

    def _balance(self, params):
        if "payout" not in params:
            return self._list("balance_transaction")(params)
        payout = self.objects.get(params["payout"])
        if payout is None:
            raise _missing("payout", params["payout"], 400)
        if not payout["automatic"]:
            raise StripeError(400, "Balance transaction history can only be filtered on automatic transfers, not "
                                   "manual.", param="payout")
        rows = [row for row in self.rows("balance_transaction") if self.paid_out.get(row["id"]) == payout["id"]]
        return self._show(one_page(rows, params), params)

    def pay_out(self, status="paid", reconciliation="completed"):
        """Pay out what is waiting. One made by hand is `not_applicable`: Stripe never says
        what is in it, and lists all of it, and the payout itself, in the next automatic one."""
        rows = [row for row in self.rows("balance_transaction") if row["id"] not in self.paid_out]
        payout = self._make(
            "po", "payout", amount=sum(row["net"] for row in rows), currency="usd", status=status, metadata={},
            automatic=reconciliation != "not_applicable", arrival_date=_now() // 86400 * 86400,
            reconciliation_status=reconciliation)
        own = self._move("payout", "payout", -payout["amount"], 0, payout)
        if payout["automatic"]:
            self.paid_out.update({row["id"]: payout["id"] for row in (*rows, own)})
        return payout

    # ---- webhooks ----

    def event(self, name, row, **previous):
        """The body of a webhook. `previous`: what a change has replaced."""
        data = {"object": row, **({"previous_attributes": previous} if previous else {})}
        return json.dumps({"id": new_id("evt"), "object": "event", "type": name, "livemode": self.livemode,
                           "created": _now(), "data": data}).encode()
