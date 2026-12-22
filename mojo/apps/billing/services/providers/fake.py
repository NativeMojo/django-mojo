"""A payment provider that moves no money, for tests and for trying billing out.

Its state is in Redis for a day, so web, job and test processes see the same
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
    FAILURES, BillingProviderBase, ProviderRefused, ProviderUnavailable, WebhookRefused,
    payment_state)

KEEP = 86400
SIGNATURE = "X-Fake-Signature"
MAX_AGE = 300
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


def new_account(mode="test", account_ref=None):
    """Keys for a new account, or more keys for the same one."""
    account_ref = account_ref or f"facct_{secrets.token_hex(12)}"
    return objict(account_ref=account_ref, webhook_secret=f"fwh_{secrets.token_hex(24)}",
                  api_key=f"fk_{mode}_{account_ref[6:]}_{secrets.token_hex(24)}")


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
        now = dates.utcnow().isoformat()
        row = dict(values, status=status, created=now, returned_amount=0, refunded_amount=0,
                   failure_code="", ref=f"fcs_test_{secrets.token_hex(29)}",
                   payment_ref=f"fpi_{secrets.token_hex(12)}", cleared_at=None)
        self.put("payments", row["ref"], row)
        if status == "succeeded":
            self._cleared(row, now)
        return objict.fromdict(row)

    def _cleared(self, row, now):
        row["cleared_at"] = now
        self.put("payments", row["ref"], row)
        self._transaction("payment", row, row["amount"], row["amount"] * 3 // 100)

    def _transaction(self, kind, row, gross, fee):
        ref = f"ftxn_{secrets.token_hex(12)}"
        self.put("transactions", ref, dict(
            ref=ref, kind=kind, payment_ref=row["payment_ref"], gross=gross, fee=fee,
            net=gross - fee, currency=row["currency"], created=dates.utcnow().isoformat(),
            payout_ref=None))

    def complete(self, ref, outcome, amount=None, method_kind=None):
        """What happens to a payment on the provider's side. See OUTCOMES."""
        come_from, status = OUTCOMES[outcome]
        with self.lock():
            row = self.payment(ref)
            if row.status not in come_from:
                raise ValueError(f"A {row.status} payment cannot be {outcome}")
            row.status = status
            row.method_kind = method_kind or row.method_kind
            if outcome in ("declined", "failed"):
                row.failure_code = "declined"
            if outcome in ("returned", "refunded"):
                amount = row.amount if amount is None else amount
                row[f"{outcome}_amount"] += amount
                self._transaction("return" if outcome == "returned" else "refund", row, -amount, 0)
            self.put("payments", row.ref, row)
            if outcome == "succeeded":
                self._cleared(row, dates.utcnow().isoformat())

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
            {"ref": ref, "customer_ref": customer_ref, "kind": kind, "last4": "4242",
             "brand": "visa" if kind == "card" else "Test Bank",
             "exp_month": 12 if kind == "card" else None,
             "exp_year": 2040 if kind == "card" else None, "needs_action": False,
             "created": dates.utcnow().isoformat()}, **values))
        return ref

    def pay_out(self):
        """Pay out every transaction that is still waiting."""
        ref = f"fpo_{secrets.token_hex(12)}"
        rows = [row for row in self.all("transactions") if row.payout_ref is None]
        for row in rows:
            self.put("transactions", row.ref, dict(row, payout_ref=ref))
        self.put("payouts", ref, dict(
            ref=ref, amount=sum(row.net for row in rows), currency=rows[0].currency,
            status="paid", created=dates.utcnow().isoformat()))
        return ref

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
        "hosted_payment", "charge_saved_method", "save_method", "refund", "transactions",
        "payouts"))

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
            "ref", "reference", "customer_ref", "amount", "currency", "status", "method_kind",
            "payment_ref", "returned_amount", "refunded_amount", "failure_code")}
        page = f"https://pay.fake.invalid/{row.ref}" if row.status == "action_required" else None
        cleared = row.cleared_at and datetime.datetime.fromisoformat(row.cleared_at)
        return payment_state(
            account_ref=row.account_ref, mode=row.mode, redirect_url=page, cleared_at=cleared,
            **values)

    def _open(self, reference, status, **values):
        with self.sandbox.lock():
            row = self.sandbox.find("payments", reference=reference)
            if row is None:
                row = self.sandbox.add_payment(
                    status, reference=reference, account_ref=self.sandbox.account_ref,
                    mode=self.mode, **values)
            return self._state(row)

    def start_payment(self, reference, customer_ref, amount, currency, description, return_url,
                      expires_at, guest=False):
        return self._open(reference, "action_required", customer_ref=customer_ref, amount=amount,
                          currency=currency, method_kind="card", guest=guest)

    def charge_saved_method(self, reference, customer_ref, method_ref, amount, currency,
                            description, return_url):
        method = self.sandbox.find("methods", ref=method_ref, customer_ref=customer_ref)
        if method is None:
            raise ProviderRefused()
        status = "submitted" if method.kind == "bank" else "succeeded"
        return self._open(
            reference, "action_required" if method.confirm else status, customer_ref=customer_ref,
            amount=amount, currency=currency, method_kind=method.kind)

    def get_payment(self, ref):
        return self._state(self.sandbox.payment(ref))

    def find_payment(self, reference):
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

    def refund(self, reference, payment_ref, amount, currency):
        found = self.sandbox.find("refunds", reference=reference)
        if found is None:
            paid = self.sandbox.payment(payment_ref)
            if paid is None or paid.currency != currency or paid.status != "succeeded" \
                    or amount + paid.refunded_amount + paid.returned_amount > paid.amount:
                raise ProviderRefused()
            self.sandbox.complete(payment_ref, "refunded", amount)
            ref = f"fre_{secrets.token_hex(12)}"
            found = objict.fromdict(self.sandbox.put("refunds", ref, {
                "ref": ref, "reference": reference, "payment_ref": payment_ref, "amount": amount,
                "currency": currency, "status": "succeeded"}))
        return found

    def get_refund(self, ref=None, reference=None):
        return self.sandbox.find(
            "refunds", **({"ref": ref} if ref else {"reference": reference}))

    def list_transactions(self, since, until):
        return [row for row in self.sandbox.all("transactions")
                if since <= datetime.datetime.fromisoformat(row.created) <= until]

    def list_payouts(self, since):
        return [row for row in self.sandbox.all("payouts")
                if since <= datetime.datetime.fromisoformat(row.created)]

    def get_payout_items(self, ref):
        return [row for row in self.sandbox.all("transactions") if row.payout_ref == ref]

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
