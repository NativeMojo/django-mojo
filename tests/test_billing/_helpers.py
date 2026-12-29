"""One small world per test: its own issuer, groups, people and keys."""
import time
import uuid

from objict import objict

STAFF = ["view_billing", "manage_billing", "record_payments"]
PAGE = "https://shop.example.com/billing"      # where a customer comes back to
JOBS = "mojo.apps.billing.asyncjobs."
# XA-NO taxes everything, XA-SO taxes no software, XA-ZE has no such tax, XB has VAT.
TAX_RATES = [
    {"region": "XA-NO", "name": "Sales tax", "percent": "8.25"},
    {"region": "XA-SO", "name": "Sales tax", "percent": "10"},
    {"region": "XA-SO", "category": "software", "name": "Sales tax", "percent": "0", "zero_reason": "product_exempt"},
    {"region": "XA-ZE", "name": "Sales tax", "percent": "0", "zero_reason": "no_tax_here"},
    {"region": "XB", "name": "VAT", "percent": "20.00", "reverse_charge": True}]


def new_key():
    return str(uuid.uuid4())


def fresh(row):
    return type(row).objects.get(pk=row.pk)


def reset(name):
    """Delete a test's rows. Every link is PROTECT, so the order matters."""
    from mojo.apps.account.models import Group, User
    from mojo.apps.billing.models import (
        AccountingConnection, AccountingCustomer, AccountingLink, ApprovalRequest, AutopayConsent,
        BillingAccount, BillingEvent,
        BillingProvider, CreditNote, CreditNoteLine, CreditRefund, Discount, Dispute, GuestLink, Invoice, InvoiceLine,
        IssuerProfile, Notice, NumberSequence, Payment, PaymentAllocation, PaymentAttempt, PaymentMethod,
        Payout, PayoutItem, PendingItem, Plan, PlanPrice, ProviderCustomer, ProviderEvent, Refund,
        ShippingOption, Subscription, SubscriptionChange, SubscriptionChangeItem, TaxExemption, TaxRecord)
    issuers = IssuerProfile.objects.filter(slug__startswith=name)
    accounts = BillingAccount.objects.filter(issuer__in=issuers)
    TaxRecord.objects.filter(invoice__account__in=accounts).delete()
    TaxExemption.objects.filter(account__in=accounts).delete()
    Notice.objects.filter(account__in=accounts).delete()
    AccountingLink.objects.filter(connection__issuer__in=issuers).delete()
    AccountingCustomer.objects.filter(connection__issuer__in=issuers).delete()
    BillingEvent.objects.filter(issuer__in=issuers).delete()
    ApprovalRequest.objects.filter(issuer__in=issuers).delete()
    PendingItem.objects.filter(account__in=accounts).delete()
    Discount.objects.filter(account__in=accounts).delete()
    ShippingOption.objects.filter(issuer__in=issuers).delete()
    PaymentAllocation.objects.filter(payment__account__in=accounts).delete()
    PayoutItem.objects.filter(payout__provider__issuer__in=issuers).delete()
    Payout.objects.filter(provider__issuer__in=issuers).delete()
    Refund.objects.filter(account__in=accounts).delete()
    CreditRefund.objects.filter(account__in=accounts).delete()
    CreditNoteLine.objects.filter(credit_note__account__in=accounts).delete()
    CreditNote.objects.filter(account__in=accounts).delete()
    Dispute.objects.filter(account__in=accounts).delete()
    InvoiceLine.objects.filter(invoice__account__in=accounts).delete()
    SubscriptionChangeItem.objects.filter(change__account__in=accounts).delete()
    SubscriptionChange.objects.filter(account__in=accounts).delete()
    Subscription.objects.filter(account__in=accounts).delete()
    PlanPrice.objects.filter(plan__issuer__in=issuers).delete()
    Plan.objects.filter(issuer__in=issuers).delete()
    AutopayConsent.objects.filter(account__in=accounts).delete()
    Payment.objects.filter(account__in=accounts).delete()
    PaymentAttempt.objects.filter(account__in=accounts).delete()
    GuestLink.objects.filter(invoice__account__in=accounts).delete()
    Invoice.objects.filter(account__in=accounts).delete()
    PaymentMethod.objects.filter(account__in=accounts).delete()
    ProviderCustomer.objects.filter(account__in=accounts).delete()
    ProviderEvent.objects.filter(provider__issuer__in=issuers).delete()
    BillingProvider.objects.filter(issuer__in=issuers).delete()
    accounts.delete()
    NumberSequence.objects.filter(issuer__in=issuers).delete()
    AccountingConnection.objects.filter(issuer__in=issuers).delete()
    issuers.delete()
    for group in Group.objects.filter(name__startswith=name).order_by("-id"):
        group.delete()
    User.objects.filter(username__startswith=name).delete()


class Caller:
    """An HTTP caller with its own credential, on the shared test client."""

    def __init__(self, client, token, scheme="bearer"):
        self.client = client
        self.headers = {"Authorization": f"{scheme} {token}"}

    def get(self, path, **params):
        return self.client.get(f"/api/billing/{path}", params=params, headers=self.headers)

    def post(self, path, body):
        return self.client.post(f"/api/billing/{path}", body, headers=self.headers)

    def delete(self, path):
        return self.client.delete(f"/api/billing/{path}", headers=self.headers)


class World:
    def __init__(self, opts, name, tax="", **issuer):
        """With `tax` the business adds it: at its own TAX_RATES (`fixed`), or at the same
        rates by the fake tax service, whose sandbox is `self.tax`."""
        self.name = f"bill-{name}-"
        self.client = opts.client
        self.count = 0
        reset(self.name)
        self.issuer = self.new_issuer(**{"tax_provider": tax, "tax_rates": TAX_RATES if tax else [], **issuer})
        if tax == "fake":
            from mojo.apps.billing.services.tax.fake import TaxSandbox
            row = self.provider().row
            self.tax = TaxSandbox(row.account_ref)
            self.tax.row = row

    def _next(self):
        self.count += 1
        return f"{self.name}{self.count}"

    def new_issuer(self, **fields):
        from mojo.apps.billing.models import IssuerProfile
        # A run on a day far from now would find every reminder late.
        return IssuerProfile.objects.create(slug=self._next(), **{
            "legal_name": "Issuer", "reminder_days": [], "renewal_notice_days": None, **fields})

    def group(self, parent=None, **fields):
        from mojo.apps.account.models import Group
        return Group.objects.create(name=self._next(), parent=parent, **fields)

    def user(self, *perms):
        from mojo.apps.account.models import User
        name = self._next()
        user = User(username=name, email=f"{name}@example.com", display_name=name)
        user.save()
        for perm in perms:
            user.add_permission(perm)
        return user

    def member(self, group, *perms, user=None):
        from mojo.apps.account.models import GroupMember
        user = user or self.user()
        GroupMember.objects.create(user=user, group=group, permissions={p: True for p in perms})
        return user

    def signed_in(self, user, age=0):
        """A session whose login happened `age` seconds ago."""
        from mojo.apps.account.utils.jwtoken import JWToken
        token = JWToken(user.get_auth_key()).create(uid=user.id, auth_time=int(time.time()) - age)
        return Caller(self.client, token.access_token)

    def staff(self, *perms, age=0):
        return self.signed_in(self.user(*(perms or STAFF)), age)

    def key(self, group, *perms, **fields):
        from mojo.apps.account.models import ApiKey
        _, token = ApiKey.create_for_group(group, self._next(), {p: True for p in perms}, **fields)
        return Caller(self.client, token, "apikey")

    def group_token(self, user, group):
        """The person as a page of that group has them."""
        from mojo.apps.account.services import group_token
        return Caller(self.client, group_token.mint(user, group), "grouptoken")

    def account(self, group=None, issuer=None, user=None, **fields):
        from mojo.apps.billing.services import accounts
        payer = {"user": user} if user else {"group": group or self.group()}
        fields = {"name": "Customer", "email": "ap@example.com", **fields}
        return accounts.get_account(issuer=issuer or self.issuer, create=True, **payer, **fields)

    def provider(self, issuer=None):
        """An active fake provider for an issuer's test money. Returns its sandbox,
        with the stored `row` and its webhook `secret`."""
        from mojo.apps.billing.models import BillingProvider, IssuerProfile
        from mojo.apps.billing.services import keys
        from mojo.apps.billing.services.providers import fake
        issuer = issuer or self.issuer
        IssuerProfile.objects.filter(pk=issuer.pk).update(return_origins=["https://shop.example.com"])
        issuer.refresh_from_db()
        made = fake.new_account()
        row = BillingProvider.objects.create(issuer=issuer, kind="fake", mode="test")
        sandbox = fake.Sandbox(made.account_ref)
        sandbox.secret = made.webhook_secret
        sandbox.row = keys.set_keys(row, api_key=made.api_key, webhook_secret=made.webhook_secret,
                                    public_key=made.public_key)
        return sandbox

    def books(self, issuer=None, starts_on="2020-01-01"):
        """The books of a fake accounting connection, with its stored `row` and its
        `connector`. Redis may still hold those of an earlier database, so they start empty."""
        from datetime import date
        from mojo.apps.billing.models import AccountingConnection
        from mojo.apps.billing.services.accounting import fake
        row = AccountingConnection.objects.create(
            issuer=issuer or self.issuer, kind="fake", mode="test", starts_on=date.fromisoformat(starts_on))
        connector = fake.FakeConnector(mode="test", ref=str(row.pk))
        books = connector.books
        books.clear()
        books.row, books.connector = row, connector
        return books

    def start(self, invoice, **fields):
        """Start an online payment, as a customer's request does."""
        from mojo.apps.billing.services import attempts
        return attempts.start_payment(invoice, PAGE, **{"key": new_key(), **fields})

    def draft(self, account, amount=100, **fields):
        from mojo.apps.billing.services import invoices
        return invoices.create_invoice(
            account, [{"description": "Work", "quantity": 1, "unit_amount": amount}], **fields)

    def option(self, slug="ground", **fields):
        from mojo.apps.billing.models import ShippingOption
        return ShippingOption.objects.create(
            issuer=self.issuer, slug=slug, **{"name": "Ground", "currency": self.issuer.currency,
                                              "amount": 750, **fields})

    def plan(self, *prices, issuer=None, **fields):
        """A monthly plan. `prices` are an amount since 2020, or (amount, first day) pairs."""
        from mojo.apps.billing.models import Plan
        from mojo.apps.billing.services import plans
        issuer = issuer or self.issuer
        plan = Plan.objects.create(issuer=issuer, **{
            "slug": self._next(), "name": "Kiosk plan", "interval": "month", **fields})
        for price in prices or (9900,):
            amount, day = price if isinstance(price, tuple) else (price, "2020-01-01")
            plan = plans.add_price(plan, issuer.currency, amount, day)
        return plan

    def subscribe(self, account, plan, starts_on=None, **fields):
        """`today` is the first day, unless it is given."""
        from datetime import date
        from mojo.apps.billing.services import subscriptions
        if starts_on:
            fields.setdefault("today", date.fromisoformat(starts_on))
        return subscriptions.subscribe(account, plan, starts_on=starts_on, **fields)

    def run(self, account, *days):
        """The billing run of one account, as it goes on each of these days. Its events
        get that day too, because autopay counts from the day a payment failed."""
        from datetime import date
        from mojo.apps.billing.models import BillingEvent
        from mojo.apps.billing.services import recurring
        for day in days:
            before = [event.pk for event in BillingEvent.objects.filter(account=account)]
            recurring.run_account(account.pk, date.fromisoformat(day))
            BillingEvent.objects.filter(account=account).exclude(pk__in=before).update(
                created=f"{day}T12:00Z")

    def save_method(self, sandbox, account, kind="card", **values):
        """A method the customer saved. The first one is the default."""
        from mojo.apps.billing.models import PaymentMethod
        from mojo.apps.billing.services import methods
        customer = methods.customer(account, sandbox.row)
        ref = sandbox.add_method(customer.provider_ref, kind, **values)
        methods.sync(customer)
        return PaymentMethod.objects.get(provider_ref=ref)

    def agree(self, account, starts_on="2020-01-01", **fields):
        """Turn autopay on, for invoices due from `starts_on`."""
        from datetime import date
        from mojo.apps.billing.services import autopay
        return autopay.turn_on(account, autopay.text(account)[1], today=date.fromisoformat(starts_on), **fields)

    def issued(self, account, amount=100, **fields):
        from mojo.apps.billing.services import invoices
        return invoices.issue(self.draft(account, amount, **fields))

    def imported(self, account, number, amount=100, **fields):
        """An invoice of one line that another system sent."""
        from mojo.apps.billing.services import invoices
        return invoices.import_issued(account, **{
            "number": number, "issued_on": "2026-01-15", "due_on": "2026-02-14", "lines": lines(amount),
            "total_amount": amount, **fields})

    def pay(self, account, amount, *targets, **fields):
        """Targets are invoices, or (invoice, amount) pairs."""
        from mojo.apps.billing.services import payments
        rows = [{"invoice": t[0].pk, "amount": t[1]} if isinstance(t, tuple) else {"invoice": t.pk}
                for t in targets]
        fields = {"method_kind": "check", "received_on": "2026-12-01", "key": new_key(), **fields}
        return payments.record_payment(account, amount, invoices=rows, **fields)


def action(row, **values):
    """An action's value for the row as it is stored now."""
    return {"idempotency_key": new_key(), "expected_revision": fresh(row).revision, **values}


def payment_body(account, amount, **values):
    return {"account": account.pk, "expected_revision": fresh(account).revision,
            "idempotency_key": new_key(), "amount": amount, "method_kind": "bank",
            "received_on": "2026-12-01", **values}


def lines(*amounts, **values):
    """Item lines as they are posted, one per amount."""
    return [{"description": "Work", "quantity": 1, "unit_amount": amount, **values}
            for amount in amounts]


def refusal(call, *args, **kwargs):
    """The error_code a service call is refused with, or None when it works."""
    from mojo.apps.billing.errors import BillingError
    try:
        call(*args, **kwargs)
    except BillingError as err:
        return err.error_code
    return None


def answer(response):
    """(HTTP status, error_code) of a refusal over REST."""
    body = response.json if isinstance(response.json, dict) else objict()
    return response.status_code, body.get("error_code")


def at_once(count, call):
    """Run `call(0..count-1)` in threads that start together. Returns each
    result, or the error_code of a refusal."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from django.db import connections
    from mojo.apps.billing.errors import BillingError
    barrier = Barrier(count)

    def run(index):
        connections.close_all()
        try:
            barrier.wait(timeout=10)
            return call(index)
        except BillingError as err:
            return err.error_code
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(run, range(count)))


def assert_books(account):
    """Recompute every balance on the account from its allocation rows, and what it owes
    from its accounting documents."""
    from django.db.models import Sum
    from mojo.apps.billing.models import Dispute, Invoice, Payment, PaymentAttempt
    from mojo.apps.billing.services.accounting import documents
    account, credit, all_owed, short = fresh(account), 0, 0, 0
    invoice_attempts = PaymentAttempt.objects.filter(account=account)
    for attempt in invoice_attempts:
        paid = [(p.amount, p.currency) for p in Payment.objects.filter(attempt=attempt)]
        expected = [(attempt.amount, attempt.currency)] if attempt.status == "succeeded" else []
        assert paid == expected, f"a {attempt.status} attempt has the payments {paid}"
    for payment in Payment.objects.filter(account=account):
        rows = payment.allocations.values("invoice", "kind").annotate(net=Sum("amount"))
        assert all(row["net"] >= 0 for row in rows), \
            f"payment {payment.pk} took back more of one kind than it put on an invoice: {list(rows)}"
        net = sum(row["net"] for row in rows)
        refunded = sum(row.amount for row in payment.refunds.exclude(status="failed"))
        returned = sum(row.taken_amount for row in payment.disputes.all())
        if payment.state == "returned" and not payment.attempt_id:
            returned = payment.amount       # by staff, always whole
        assert (payment.refunded_amount, payment.returned_amount) == (refunded, returned), \
            f"payment {payment.pk} says {payment.refunded_amount} and {payment.returned_amount} went back, " \
            f"rows say {refunded} and {returned}"
        assert (payment.state == "returned") == (returned > 0 and refunded + returned >= payment.amount), \
            f"payment {payment.pk} is {payment.state} with {returned} returned and {refunded} refunded"
        left = payment.amount - net - refunded - returned
        assert (payment.unused_amount, payment.shortfall_amount) == (max(left, 0), max(-left, 0)), \
            f"payment {payment.pk} has {payment.unused_amount} unused and is {payment.shortfall_amount} short, " \
            f"rows say {left}"
        credit += payment.unused_amount
        short += payment.shortfall_amount
    billed = []
    for invoice in Invoice.objects.filter(account=account):
        net = invoice.allocations.aggregate(net=Sum("amount"))["net"] or 0
        assert invoice.state == "issued" or net == 0, \
            f"{invoice.state} invoice {invoice.pk} still holds {net}"
        disputed = Dispute.objects.filter(
            payment__allocations__invoice=invoice, kind="dispute", status="open").exists()
        assert invoice.is_disputed == disputed, f"invoice {invoice.pk} says is_disputed {invoice.is_disputed}"
        rows = list(invoice.lines.all())
        goods = [row for row in rows if row.kind != "shipping"]
        assert (invoice.total_amount, invoice.tax_amount) == (
            sum(row.net_amount + row.tax_amount for row in rows), sum(row.tax_amount for row in rows)), \
            f"invoice {invoice.pk} total is {invoice.total_amount}, its lines add up to something else"
        for row in rows if invoice.tax_status == "ready" else ():
            assert row.tax_amount or row.zero_tax_reason, f"line {row.pk} has no tax, and nobody knows why"
        assert (invoice.subtotal_amount, invoice.discount_amount) == (
            sum(row.list_amount for row in goods), sum(row.discount_amount for row in goods)), \
            f"invoice {invoice.pk} subtotal and discount do not match its lines"
        for row in rows:
            assert row.is_void == (invoice.state == "void"), \
                f"line {row.pk} of a {invoice.state} invoice has is_void {row.is_void}"
            if row.subscription_id and not row.is_void:
                billed.append((row.subscription_id, row.period_start, row.period_end))
            assert row.discount_amount == sum(share["amount"] for share in row.discounts), \
                f"line {row.pk} takes off {row.discount_amount}, its shares say {row.discounts}"
        credited = 0
        for note in invoice.credit_notes.all():
            back = list(note.lines.all())
            assert (note.total_amount, note.tax_amount) == (
                sum(row.net_amount + row.tax_amount for row in back), sum(row.tax_amount for row in back)), \
                f"credit note {note.pk} is {note.total_amount}, its lines add up to something else"
            credited += note.total_amount
        assert invoice.credited_amount == credited, \
            f"invoice {invoice.pk} says {invoice.credited_amount} was credited, its notes {credited}"
        pending = invoice_attempts.filter(invoice=invoice, status="submitted").aggregate(
            pending=Sum("amount"))["pending"] or 0
        assert invoice.pending_amount == pending, \
            f"invoice {invoice.pk} waits for {invoice.pending_amount}, its attempts say {pending}"
        expected = invoice.total_amount - credited - net if invoice.state == "issued" else 0
        owed = invoice.balance_amount + invoice.written_off_amount
        assert owed == expected, f"invoice {invoice.pk} owes {owed}, rows say {expected}"
        all_owed += owed
    billed.sort()
    for (one, _, end), (other, start, _) in zip(billed, billed[1:]):
        assert one != other or end <= start, f"a day was billed twice: {billed}"
    assert account.credit_amount == credit, \
        f"account credit is {account.credit_amount}, its payments hold {credit}"
    posted = 0
    for document in documents.read(documents.events(account.issuer, account.mode).filter(account=account)):
        assert document.total_amount == sum(line.amount for line in document.lines), \
            f"the lines of an accounting document do not add up: {document}"
        posted += document.total_amount
    assert posted == all_owed - credit + short, \
        f"accounting says the account owes {posted}, billing says {all_owed - credit + short}"
