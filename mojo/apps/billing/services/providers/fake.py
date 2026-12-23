"""A payment provider that moves no money, for tests and for trying billing out.

Its state is in Redis for a week, so web, job and test processes see the same
payments. `Sandbox` plays the customer and the bank. It has no endpoint.
"""
import datetime
import json
import secrets
import time

from objict import objict

from mojo.helpers import dates
from mojo.helpers.crypto.sign import generate_signature, verify_signature
from mojo.helpers.redis import get_connection
from .base import (
    FAILURES, METHODS, BillingProviderBase, ProviderRefused, ProviderUnavailable, WebhookRefused,
    match_reversals, payment_state)

KEEP = 7 * 86400            # longer than the daily check looks back
SIGNATURE = "X-Fake-Signature"
MAX_AGE = 300
DISPUTE_FEE = 1500
# outcome: the statuses it may come from, and the status it leads to
OUTCOMES = {
    "declined": (("action_required",), "action_required"),
    "submitted": (("action_required",), "submitted"),
    "succeeded": (("action_required", "submitted"), "succeeded"),
    "failed": (("action_required", "submitted"), "failed"),
    "canceled": (("action_required",), "canceled"),
    "returned": (("succeeded",), "succeeded"),
    "refunded": (("succeeded",), "succeeded"),
}
PAYS = ("declined", "submitted", "succeeded", "failed")     # the customer chose what to pay with
PAID_WITH = {"card": "card", "bank": "bank_debit"}
TRANSFER_TO = {"bank_name": "Test Bank", "account_holder": "Test Business",
               "routing_number": "110000000", "account_number": "000123456789"}
SHOWN = {"card": {"brand": "visa", "last4": "4242"}, "bank": {"brand": "Test Bank", "last4": "6789"}}


def new_account(mode="test", account_ref=None):
    """Keys for a new account, or more keys for the same one."""
    account_ref = account_ref or f"facct_{secrets.token_hex(12)}"
    return objict(account_ref=account_ref, webhook_secret=f"fwh_{secrets.token_hex(24)}",
                  api_key=f"fk_{mode}_{account_ref[6:]}_{secrets.token_hex(24)}",
                  public_key=f"fpk_{mode}_{secrets.token_hex(24)}")


def _now():
    return dates.utcnow().isoformat()


def _time(value):
    return value and datetime.datetime.fromisoformat(value)


class Sandbox:
    """One fake account: what it stores, and what a test can make happen."""

    def __init__(self, account_ref):
        self.redis = get_connection()
        self.key = f"billing:fake:{account_ref}"
        self.account_ref = account_ref

    def lock(self):
        return self.redis.lock(f"{self.key}:lock", timeout=10, blocking_timeout=5)

    def put(self, table, ref, row):
        self.redis.hset(f"{self.key}:{table}", ref, json.dumps(row, default=str))
        self.redis.expire(f"{self.key}:{table}", KEEP)
        return row

    def all(self, table):
        rows = [objict.fromdict(json.loads(row))
                for row in self.redis.hvals(f"{self.key}:{table}")]
        return sorted(rows, key=lambda row: row.get("created", ""))

    def find(self, table, **match):
        for row in self.all(table):
            if all(row[name] == value for name, value in match.items()):
                return row
        return None

    def payment(self, ref):
        return self.find("payments", ref=ref) or self.find("payments", payment_ref=ref)

    def calls(self):
        """The name of every call made, oldest first."""
        return self.redis.lrange(f"{self.key}:calls", 0, -1)

    def note_call(self, name):
        self.redis.rpush(f"{self.key}:calls", name)
        self.redis.expire(f"{self.key}:calls", KEEP)

    def fail_next(self, call, how):
        """Make the next `call` time out before or after it takes effect
        (`timeout_before`, `timeout_after`), or be refused with a failure code."""
        self.redis.set(f"{self.key}:fail:{call}", how, ex=KEEP)

    def failure(self, call):
        return self.redis.getdel(f"{self.key}:fail:{call}")

    def add_payment(self, status, **values):
        row = dict({
            "ref": f"fcs_test_{secrets.token_hex(29)}", "payment_ref": f"fpi_{secrets.token_hex(12)}",
            "created": _now(), "cleared_at": None, "transaction_ref": "", "failure_code": "",
            "form_secret": "", "paid_with": "", "brand": "", "last4": "", "is_transfer": False,
            "received_amount": 0, "refunds": [], "disputes": []},
            **values, status=status)
        if status == "succeeded":
            self._clear(row)
        return objict.fromdict(self.put("payments", row["ref"], row))

    def _clear(self, row):
        row["cleared_at"] = _now()
        row["transaction_ref"] = self._move(
            "payment", row, row["amount"], row["amount"] * 3 // 100, row["reference"])

    def _move(self, kind, row, gross, fee=0, reference="", payout_ref=None):
        """A row of the balance. `row` is the payment, or the customer's money."""
        ref = f"ftxn_{secrets.token_hex(12)}"
        self.put("transactions", ref, dict(
            ref=ref, kind=kind, payment_ref=row.get("payment_ref", ""), reference=reference,
            customer_ref=row.get("customer_ref", ""), gross=gross, fee=fee, net=gross - fee,
            currency=row["currency"], created=_now(), payout_ref=payout_ref))
        return ref

    def complete(self, ref, outcome, amount=None, method_kind=None):
        """What happens to a payment on the provider's side. See OUTCOMES. A bank transfer
        waits for `fund`."""
        come_from, status = OUTCOMES[outcome]
        with self.lock():
            row = self.payment(ref)
            if row.status not in come_from:
                raise ValueError(f"A {row.status} payment cannot be {outcome}")
            was, row.status = row.status, status
            row.method_kind = method_kind or row.method_kind
            if outcome in PAYS and (method_kind or not row.paid_with):
                row.update(paid_with=PAID_WITH.get(row.method_kind, ""), **SHOWN.get(row.method_kind, {}))
            amount = row.amount if amount is None else amount
            if outcome in ("declined", "failed"):
                row.failure_code = "declined"
            if outcome == "succeeded":
                self._clear(row)
            elif outcome == "failed" and was == "submitted":
                self._move("payment", row, row.amount, row.amount * 3 // 100, row.reference)
                self._move("payment", row, -row.amount, 0, row.reference)
            elif outcome == "canceled":
                freed, row.received_amount = row.received_amount, 0
            elif outcome == "refunded":
                self.add_refund(row, amount)
            elif outcome == "returned":
                self._add_dispute(row, amount, kind="return", status="lost", closed_at=_now())
            self.put("payments", row.ref, row)
            if outcome == "canceled" and freed:
                self._spread(row.customer_ref, freed)

    # ---- refunds and disputes ----

    def add_refund(self, row, amount, reference=""):
        """A card is refunded at once, a debit in days, and a transfer waits until the
        customer names a bank account. The caller has the lock and saves `row`."""
        ref = f"fre_{secrets.token_hex(12)}"
        status = "submitted" if row.method_kind == "bank" else "succeeded"
        if row.is_transfer:
            status = "action_required"
        row.refunds.append(dict(
            ref=ref, reference=reference, amount=amount, status=status, failure_code=""))
        self._move("refund", row, -amount, reference=reference)
        return ref

    def _add_dispute(self, row, amount, taken=True, **values):
        dispute = dict({
            "ref": f"fdp_{secrets.token_hex(12)}", "kind": "dispute", "amount": amount,
            "taken_amount": 0, "reason": "fraudulent", "status": "open", "due_at": None,
            "opened_at": _now(), "closed_at": None}, **values)
        row.disputes.append(dispute)
        if taken:
            self._take(row, dispute)
        return dispute["ref"]

    def _take(self, row, dispute):
        dispute["taken_amount"] = dispute["amount"]
        self._move("return", row, -dispute["amount"], DISPUTE_FEE)

    def _change_part(self, table, ref, work):
        with self.lock():
            for row in self.all("payments"):
                for part in row[table]:
                    if part.ref == ref:
                        work(row, part)
                        self.put("payments", row.ref, row)

    def settle_refund(self, ref, status, failure_code="declined"):
        """`succeeded`, or `failed`, also after it succeeded. The money is back then."""
        def work(row, refund):
            refund.status = status
            if status == "failed":
                refund.failure_code = failure_code
                self._move("refund", row, refund.amount, reference=refund.reference)
        self._change_part("refunds", ref, work)

    def dispute(self, ref, amount=None, is_question=False):
        """The customer's bank takes a card payment back. A question takes nothing yet."""
        with self.lock():
            row = self.payment(ref)
            made = self._add_dispute(
                row, row.amount if amount is None else amount, taken=not is_question,
                due_at=(dates.utcnow() + datetime.timedelta(days=9)).isoformat())
            self.put("payments", row.ref, row)
        return made

    def settle_dispute(self, ref, status):
        """`won`, `lost`, or `open` for a question that became a dispute."""
        def work(row, dispute):
            if status != "won" and not dispute.taken_amount:
                self._take(row, dispute)
            elif status == "won" and dispute.taken_amount:
                self._move("return", row, dispute.taken_amount)
                dispute.taken_amount = 0
            dispute.status = status
            dispute.closed_at = None if status == "open" else _now()
        self._change_part("disputes", ref, work)

    # ---- a customer's bank transfers ----

    def unused(self, customer_ref):
        return int(self.redis.hget(f"{self.key}:funds", customer_ref) or 0)

    def _add_funds(self, customer_ref, amount):
        self.redis.hincrby(f"{self.key}:funds", customer_ref, amount)
        self.redis.expire(f"{self.key}:funds", KEEP)

    def use_funds(self, row):
        """Put unused money on a payment. The caller has the lock and saves `row`."""
        used = min(self.unused(row.customer_ref), row.amount - row.received_amount)
        self._add_funds(row.customer_ref, -used)
        row.received_amount += used
        if row.received_amount == row.amount:
            row.status = "succeeded"
            self._clear(row)

    def fund(self, customer_ref, amount):
        """A bank transfer arrives."""
        with self.lock():
            self._spread(customer_ref, amount)

    def _spread(self, customer_ref, amount):
        """New money goes to the payment that has waited longest, then to the next one. The
        rest stays unused."""
        self._add_funds(customer_ref, amount)
        for row in self.all("payments"):
            if row.customer_ref == customer_ref and row.is_transfer \
                    and row.status == "action_required":
                self.use_funds(row)
                self.put("payments", row.ref, row)

    def _money(self, table, customer_ref, amount):
        ref = f"fcb_{secrets.token_hex(12)}"
        return self.put(table, ref, dict(
            ref=ref, customer_ref=customer_ref, amount=amount, currency="USD", created=_now()))

    def take_back(self, customer_ref, amount):
        """The bank takes a transfer back. Unused money goes first. The rest leaves the
        business, and the payments that used it still say `succeeded`."""
        with self.lock():
            unused = min(self.unused(customer_ref), amount)
            self._add_funds(customer_ref, -unused)
            if amount > unused:
                row = self._money("reversals", customer_ref, amount - unused)
                self._move("return", row, unused - amount)

    def keep(self, customer_ref):
        """Money that stayed unused for too long moves to the business."""
        with self.lock():
            amount = self.unused(customer_ref)
            self._add_funds(customer_ref, -amount)
            self._move("other", self._money("kept", customer_ref, amount), amount)

    def change(self, ref, **values):
        """Break a payment, to test what billing does with a wrong answer."""
        with self.lock():
            row = self.payment(ref)
            row.update(values)
            self.put("payments", row.ref, row)

    def add_method(self, customer_ref, kind="card", **values):
        """The customer adds a method on the page `start_save_method` opened. With
        `confirm=True` the bank wants them to confirm every charge."""
        ref = f"fpm_{secrets.token_hex(12)}"
        self.put("methods", ref, dict(
            {"ref": ref, "customer_ref": customer_ref, "kind": kind,
             **SHOWN["card" if kind == "card" else "bank"],
             "exp_month": 12 if kind == "card" else None,
             "exp_year": 2040 if kind == "card" else None, "needs_action": False,
             "created": _now()}, **values))
        return ref

    def take_fee(self, amount):
        """The provider charges the business for something else than a payment."""
        self._move("fee", {"currency": "USD"}, -amount)

    def pay_out(self, contents="ready", status=None):
        """Pay out everything that waits. `contents` as in `list_payouts`. One that is
        `waiting` is on its way, unless you say otherwise. One that is `not_listed` was
        made by hand: all of it, and the payout itself, is in the next one too."""
        status = status or ("pending" if contents == "waiting" else "paid")
        ref = f"fpo_{secrets.token_hex(12)}"
        rows = [row for row in self.all("transactions") if row.payout_ref is None]
        by_hand = contents == "not_listed"
        for row in rows:
            self.put("transactions", row.ref, dict(row, payout_ref=None if by_hand else ref))
        amount, currency = sum(row.net for row in rows), rows[0].currency
        self._move("payout", {"currency": currency}, -amount, payout_ref=None if by_hand else "")
        self.put("payouts", ref, dict(
            ref=ref, amount=amount, currency=currency, status=status, contents=contents,
            created=_now(), arrives_on=dates.utcnow().date().isoformat()))
        return ref

    def change_payout(self, ref, **values):
        self.put("payouts", ref, dict(self.find("payouts", ref=ref), **values))

    def webhook(self, secret, object_kind, object_ref, event_ref=None, age=0, **values):
        """A signed webhook: the raw body, and its headers."""
        body = json.dumps({
            "id": event_ref or f"fevt_{secrets.token_hex(12)}", "type": f"{object_kind}.changed",
            "object_kind": object_kind, "object_ref": object_ref,
            "account": self.account_ref, "mode": "test", **values}).encode()
        at = str(int(time.time()) - age)
        signature = generate_signature(at.encode() + b"." + body, secret)
        return body, {SIGNATURE: f"t={at},v1={signature}"}


class FakeProvider(BillingProviderBase):
    capabilities = frozenset((
        "hosted_payment", "embedded_form", "charge_saved_method", "save_method", "refund",
        "transactions", "payouts", "bank_transfer"))

    def __init__(self, **values):
        super().__init__(**values)
        parts = self.api_key.split("_")
        self.key_mode = parts[1] if len(parts) == 4 and parts[0] == "fk" else None
        self.sandbox = Sandbox(f"facct_{parts[2]}" if self.key_mode else "")

    def _send(self, name, /, *args, **kwargs):
        self.sandbox.note_call(name)
        how = self.sandbox.failure(name)
        if how == "timeout_before":
            raise ProviderUnavailable()
        if how in FAILURES:
            raise ProviderRefused(how)
        result = super()._send(name, *args, **kwargs)
        if how == "timeout_after":
            raise ProviderUnavailable()
        return result

    def check_connection(self):
        if self.key_mode not in ("test", "live"):
            raise ProviderRefused()
        return objict(account_ref=self.sandbox.account_ref, mode=self.key_mode)

    def check_public_key(self, public_key):
        if not public_key.startswith(f"fpk_{self.mode}_"):
            raise ProviderRefused()

    def create_customer(self, reference, name, email):
        with self.sandbox.lock():
            found = self.sandbox.find("customers", reference=reference)
            if found is None:
                ref = f"fcus_{secrets.token_hex(12)}"
                found = objict.fromdict(self.sandbox.put(
                    "customers", ref, {"ref": ref, "reference": reference}))
            return found.ref

    def _state(self, row):
        if row is None:
            return None
        values = {name: row[name] for name in (
            "ref", "reference", "account_ref", "mode", "customer_ref", "amount", "currency",
            "status", "method_kind", "payment_ref", "failure_code", "transaction_ref", "refunds")}
        if row.status == "action_required":
            if row.form_secret:
                values["form_secret"] = row.form_secret
            else:
                name = "instructions_url" if row.is_transfer else "redirect_url"
                values[name] = f"https://pay.fake.invalid/{row.ref}"
            values["received_amount"] = row.received_amount
        for name in ("paid_with", "brand", "last4"):
            values[name] = row.get(name)
        disputes = [objict(row, **{name: _time(row[name]) for name in (
            "due_at", "opened_at", "closed_at")}) for row in row.disputes]
        return payment_state(cleared_at=_time(row.cleared_at), disputes=disputes, **values)

    def _open(self, reference, status, **values):
        with self.sandbox.lock():
            row = self.sandbox.find("payments", reference=reference)
            if row is None:
                row = self.sandbox.add_payment(
                    status, reference=reference, account_ref=self.sandbox.account_ref,
                    mode=self.mode, **values)
            return self._state(row)

    def offers(self, amount, currency):
        if amount <= 0:
            return []
        return [*METHODS, "bank_transfer"] if currency == "USD" else ["card"]

    def start_payment(self, reference, customer_ref, amount, currency, description, return_url,
                      expires_at, methods, guest=False, embedded=False):
        return self._open(reference, "action_required", customer_ref=customer_ref, amount=amount,
                          currency=currency, method_kind="card", methods=methods, guest=guest,
                          form_secret=f"fcs_secret_{secrets.token_hex(24)}" if embedded else "")

    def start_transfer(self, reference, customer_ref, amount, currency, description, guest=False):
        with self.sandbox.lock():
            row = self.sandbox.find("payments", reference=reference)
            if row is None:
                row = self.sandbox.add_payment(
                    "action_required", reference=reference, customer_ref=customer_ref,
                    account_ref=self.sandbox.account_ref, mode=self.mode, amount=amount,
                    currency=currency, method_kind="bank", paid_with="bank_transfer",
                    is_transfer=True, guest=guest)
                self.sandbox.use_funds(row)
                self.sandbox.put("payments", row.ref, row)
            return self._state(row)

    def get_transfer_details(self, ref):
        row = self.sandbox.payment(ref)
        if row.status != "action_required" or not row.is_transfer:
            return None
        return objict(TRANSFER_TO, reference=f"REF{row.ref[-9:].upper()}")

    def charge_saved_method(self, reference, customer_ref, method_ref, amount, currency,
                            description, return_url):
        method = self.sandbox.find("methods", ref=method_ref, customer_ref=customer_ref)
        if method is None:
            raise ProviderRefused()
        status = "submitted" if method.kind == "bank" else "succeeded"
        return self._open(
            reference, "action_required" if method.confirm else status, customer_ref=customer_ref,
            amount=amount, currency=currency, method_kind=method.kind,
            paid_with=PAID_WITH.get(method.kind, ""), brand=method.brand, last4=method.last4)

    def get_payment(self, ref):
        return self._state(self.sandbox.payment(ref))

    def find_payment(self, reference, customer_ref, since):
        return self._state(self.sandbox.find("payments", reference=reference))

    def cancel_payment(self, ref):
        try:
            self.sandbox.complete(ref, "canceled")
        except ValueError:
            raise ProviderRefused()

    def start_save_method(self, customer_ref, return_url):
        return f"https://pay.fake.invalid/save/{customer_ref}"

    def list_methods(self, customer_ref):
        return [objict({name: row[name] for name in (
            "ref", "kind", "brand", "last4", "exp_month", "exp_year", "needs_action")})
            for row in self.sandbox.all("methods") if row.customer_ref == customer_ref]

    def remove_method(self, ref):
        self.sandbox.redis.hdel(f"{self.sandbox.key}:methods", ref)

    def refund(self, reference, payment_ref, amount, currency, email):
        with self.sandbox.lock():
            row = self.sandbox.payment(payment_ref)
            if row is None or row.currency != currency or row.status != "succeeded":
                raise ProviderRefused()
            if any(one.reference == reference for one in row.refunds):
                return
            paid = self._state(row)
            if amount + paid.refunded_amount + paid.returned_amount > paid.amount:
                raise ProviderRefused()
            self.sandbox.add_refund(row, amount, reference)
            self.sandbox.put("payments", row.ref, row)

    def _rows(self, table, names, **match):
        return [objict({name: row[name] for name in names}, created=_time(row.created))
                for row in self.sandbox.all(table)
                if all(row[name] == value for name, value in match.items())]

    def get_funds(self, customer_ref, currency):
        mine = dict(customer_ref=customer_ref, currency=currency)
        reversals, kept = (self._rows(name, ("ref", "amount"), **mine)
                           for name in ("reversals", "kept"))
        for row in reversals:
            row.payment_ref = ""
        transfers = [self._state(row) for row in self.sandbox.all("payments")
                     if row.customer_ref == customer_ref and row.is_transfer]
        unused = self.sandbox.unused(customer_ref)
        if not unused and not any(row.received_amount for row in transfers):
            match_reversals(reversals, [
                objict(ref=row.payment_ref, created=row.cleared_at,
                       left=row.amount - row.refunded_amount)
                for row in transfers if row.status == "succeeded"])
        return objict(unused_amount=unused, reversals=reversals, kept=kept)

    def charge_funds(self, reference, customer_ref, amount, currency, description):
        state = self.start_transfer(reference, customer_ref, amount, currency, description)
        if state.status != "succeeded":
            self.cancel_payment(state.ref)
            raise ProviderRefused("insufficient_funds")
        return state

    def _transactions(self, **match):
        rows = self._rows("transactions", (
            "ref", "kind", "payment_ref", "reference", "customer_ref", "gross", "fee", "net",
            "currency"), **match)
        for row in rows:
            row.kind = "other" if row.kind == "payout" else row.kind
        return rows

    def list_transactions(self, since, until):
        return [row for row in self._transactions() if since <= row.created <= until]

    def list_payouts(self, since):
        rows = self._rows("payouts", ("ref", "amount", "currency", "status", "contents", "arrives_on"))
        for row in rows:
            row.arrives_on = datetime.date.fromisoformat(row.arrives_on)
        return [row for row in rows if row.created >= since]

    def get_payout_items(self, ref):
        if self.sandbox.find("payouts", ref=ref).contents != "ready":
            raise ProviderRefused()
        return self._transactions(payout_ref=ref)

    def verify_webhook(self, body, headers):
        try:
            parts = dict(part.split("=", 1) for part in headers.get(SIGNATURE, "").split(","))
            signed = parts["t"].encode() + b"." + body
            fresh = abs(int(time.time()) - int(parts["t"])) <= MAX_AGE
            signature = parts["v1"]
        except (KeyError, ValueError):
            raise WebhookRefused()
        if not (fresh and self.webhook_secret and signature.isascii()
                and verify_signature(signed, signature, self.webhook_secret)):
            raise WebhookRefused()
        data = json.loads(body)
        return objict(event_ref=data["id"], kind=data["type"], object_kind=data["object_kind"],
                      object_ref=data["object_ref"], account_ref=data["account"],
                      mode=data["mode"])
