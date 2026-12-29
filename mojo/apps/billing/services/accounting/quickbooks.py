"""Documents as records of a QuickBooks Online company.

Each record has our reference in its note, and is looked up there before it is made. A tax is
a line like the others, so QuickBooks adds none and every total is ours. Whatever is no bill
and no payment is a journal entry.
"""
import datetime
from decimal import Decimal
from functools import cached_property

from django.db import IntegrityError
from objict import objict

from mojo.apps.billing.models import AccountingCustomer, AccountingLink, BillingAccount
from mojo.apps.billing.services import money, pricing
from . import quickbooks_sign_in
from .base import AccountingConnector, AccountingRefused, AccountingUnavailable
from .quickbooks_api import Api, quoted

# What staff choose in their company, and the types that each may have
ACCOUNTS = {
    "receivable": ("Accounts Receivable",),
    "clearing": ("Bank", "Other Current Asset"),        # money that is still at the provider
    "bank": ("Bank",),                                  # where its payouts arrive
    "manual": ("Bank", "Other Current Asset"),          # checks and wires
    "fees": ("Expense", "Other Expense", "Cost of Goods Sold"),
    "goodwill": ("Income", "Expense", "Other Expense"),
}
PRODUCTS = ("tax_item", "other_item")                   # for a tax, and for a line without a code
PRODUCT_TYPES = ("Service", "NonInventory")
RECORDS = {"invoice": "Invoice", "void": "CreditMemo", "credit_note": "CreditMemo", "payment": "Payment"}
ENTRY = "JournalEntry"
MAX_NUMBER = 21
MAX_NOTE = 3900
MARK = "Billing account "       # in the note of a customer that billing made


def _in(row, *names):
    """A value inside a record. QuickBooks leaves out what is empty."""
    for name in names:
        row = (row or {}).get(name)
    return row


class QuickBooksConnector(AccountingConnector):
    # Live waits until a sandbox company has shown that the records below are booked right.
    modes = ("test",)
    needs_sign_in = True
    makes_customers = True
    posts_to = (*ACCOUNTS, *PRODUCTS)

    def __init__(self, **values):
        super().__init__(**values)
        self._products = {}

    def _api(self):
        company_ref = self.row.company_ref
        self.row = quickbooks_sign_in.fresh(self.row, self.transport)
        if self.row.company_ref != company_ref:
            raise AccountingUnavailable()       # connected to another one meanwhile
        return Api(self.mode, company_ref, self.row.get_secret("access_token"), self.transport)

    def _amount(self, cents):
        return float(money.plain(cents, self._company.currency))

    def _cents(self, value):
        places = money.decimals(self._company.currency)
        return int(round(Decimal(str(value or 0)).scaleb(places)))

    # The company

    def missing(self):
        if not self.row.is_connected():
            return ["Connect QuickBooks"]
        return [f"Choose {name}" for name in self.posts_to if not self.row.posts_to.get(name)]

    def open(self):
        missing = self.missing()
        if missing:
            raise AccountingRefused("; ".join(missing))
        if not self._company.has_our_numbers:
            raise AccountingRefused("Turn on custom transaction numbers in QuickBooks")

    @cached_property
    def _company(self):
        """How it is set up there. `opens_on` is the first day after its closing date."""
        found = self._api().query("Preferences")
        found = found[0] if found else {}
        closed = _in(found, "AccountingInfoPrefs", "BookCloseDate")
        opens_on = closed and datetime.date.fromisoformat(closed[:10]) + datetime.timedelta(days=1)
        return objict(currency=_in(found, "CurrencyPrefs", "HomeCurrency", "value") or "USD",
                      has_our_numbers=bool(_in(found, "SalesFormsPrefs", "CustomTxnNumbers")),
                      opens_on=opens_on.isoformat() if opens_on else "")

    def _signed_in(self):
        if not self.row.is_connected():
            raise AccountingRefused("Connect QuickBooks first")
        return self._api()

    def choices(self):
        api = self._signed_in()

        def rows(record, name, types):
            return [{"id": row["Id"], "name": row.get("FullyQualifiedName") or row["Name"]}
                    for row in found[record] if row.get(name) in types]
        found = {record: api.query(record, "Active = true") for record in ("Account", "Item")}
        return {**{name: rows("Account", "AccountType", types) for name, types in ACCOUNTS.items()},
                **{name: rows("Item", "Type", PRODUCT_TYPES) for name in PRODUCTS}}

    # Customers

    def customer_named(self, name):
        row = self._customer_row(self._signed_in(), name)
        if row is None:
            raise AccountingRefused(f"QuickBooks has no customer named {name}")
        return row["Id"]

    def customer_of(self, remote_ref, number):
        rows = self._signed_in().query("Invoice", f"Id = {quoted(remote_ref)}")
        if not rows:
            raise AccountingRefused(f"QuickBooks has no invoice with ID {remote_ref}")
        if rows[0].get("DocNumber") != number:
            raise AccountingRefused(f"ID {remote_ref} is invoice {rows[0].get('DocNumber')} there, not {number}")
        return _in(rows[0], "CustomerRef", "value")

    def _customer_row(self, api, name):
        rows = api.query("Customer", f"DisplayName = {quoted(name)}")
        return rows[0] if rows else None

    def _known(self, document):
        """Our account, and what QuickBooks calls it, or None before the first record."""
        account = BillingAccount.objects.get(uuid=document.customer_ref)
        return account, AccountingCustomer.objects.filter(
            connection=self.row.pk, account=account).values_list("remote_ref", flat=True).first()

    def _customer(self, document):
        account, remote_ref = self._known(document)
        if remote_ref is None:
            # A colon would make it a customer of another one there.
            name = " ".join(account.name.replace(":", " ").split())
            remote_ref = (self._find_or_make(account, name)
                          or self._find_or_make(account, f"{name} ({account.uuid[:8]})", last=True))
            if remote_ref is None:
                raise AccountingRefused(f"QuickBooks has no free name for the customer {name}")
            self._remember(account, remote_ref)
        return remote_ref

    def _find_or_make(self, account, name, last=False):
        """The customer with this name. None when the name is taken: by another account, a
        supplier or a customer that is not active. One that billing does not know is only ours
        with the same email address, else a person decides."""
        api, mark = self._api(), f"{MARK}{account.uuid}"
        row = self._customer_row(api, name)
        if row is None:
            try:
                # Without an email address, so nothing can be sent to them from there.
                return api.create("Customer", {"DisplayName": name, "Notes": mark})["Id"]
            except AccountingRefused:
                row = self._customer_row(api, name)     # another job was faster
                if row is None:
                    if last:
                        raise
                    return None
        notes = row.get("Notes") or ""
        if mark in notes:
            return row["Id"]
        if MARK in notes or AccountingCustomer.objects.filter(
                connection=self.row.pk, remote_ref=row["Id"]).exists():
            return None
        email = _in(row, "PrimaryEmailAddr", "Address") or ""
        if account.email and email.lower() == account.email.lower():
            return row["Id"]
        raise AccountingRefused(f"QuickBooks has a customer named {name} that billing does not know. "
                                "Say which customer this is.")

    def _remember(self, account, remote_ref):
        try:
            AccountingCustomer.objects.get_or_create(
                connection_id=self.row.pk, account=account, defaults={"remote_ref": remote_ref})
        except IntegrityError:
            raise AccountingRefused(
                "This customer belongs to another account of billing. Say which customer this is.") from None

    # Finding a record

    def _check_currency(self, document):
        if document.currency != self._company.currency:
            raise AccountingRefused(f"This QuickBooks company does not keep {document.currency}")

    def _match(self, document):
        self._check_currency(document)
        rows = self._api().query("Invoice", f"DocNumber = {quoted(document.number)}")
        if not rows:
            raise AccountingRefused(f"There is no invoice {document.number}")
        rows = [row for row in rows if self._cents(row.get("TotalAmt")) == document.total_amount]
        if not rows:
            raise AccountingRefused(f"Invoice {document.number} has another total there")
        if len(rows) > 1:
            raise AccountingRefused(f"There are {len(rows)} invoices {document.number} with this total")
        account, known = self._known(document)
        there = _in(rows[0], "CustomerRef", "value")
        if known is None:
            self._remember(account, there)
        elif known != there:
            raise AccountingRefused(f"Invoice {document.number} is on another customer there")
        return rows[0]["Id"]

    def find(self, document):
        record, number = RECORDS.get(document.kind, ENTRY), self._number(document)
        if record == "Payment":     # it has no number of ours
            customer = self._known(document)[1]
            if customer is None:
                return None         # so nothing was sent for this account
            where = f"CustomerRef = {quoted(customer)} and TxnDate >= {quoted(document.date)}"
        else:
            where = f"DocNumber = {quoted(number)}"
        rows = self._api().query(record, where)
        for row in rows:
            if document.reference in (row.get("PrivateNote") or ""):
                self._check_total(document, record, row)
                return row["Id"]
        if rows and record != "Payment":
            raise AccountingRefused(
                f"QuickBooks has {number} already, with ID {rows[0]['Id']}, and billing did not send it")
        return None

    def _check_total(self, document, record, row):
        """What it is there must be what it is here."""
        if record == ENTRY:
            ours = sum(amount for _, amount in self._sides(document) if amount > 0)
            there = sum(self._cents(line.get("Amount")) for line in row.get("Line", ())
                        if _in(line, "JournalEntryLineDetail", "PostingType") == "Debit")
        else:
            ours, there = abs(document.total_amount), self._cents(row.get("TotalAmt"))
        if ours != there:
            raise AccountingRefused(
                f"{record} {row['Id']} in QuickBooks is {money.plain(there, document.currency)}, not "
                f"{money.plain(ours, document.currency)}. Correct or delete it there, then retry.")

    # Making a record

    def _send(self, document):
        self._check_currency(document)
        found = self.find(document)
        if found:
            return found
        record = RECORDS.get(document.kind, ENTRY)
        day = max(document.date, self._company.opens_on)
        values = {"TxnDate": day, "PrivateNote": self._note(document, day)}
        customer = self._customer(document) if document.customer_ref else None
        if record == ENTRY:
            values.update(self._entry(document, customer))
        elif record == "Payment":
            values.update(self._payment(document, customer))
        else:
            values.update(self._bill(document, customer, day))
        # A retry by a person is a new call. The old one would give its first answer again.
        row = self._api().create(record, values, f"{document.reference}-{document.get('attempt') or 0}")
        self._check_total(document, record, row)
        return row["Id"]

    def _number(self, document):
        """Ours, or a part of our reference when that has none. All of it is in the note."""
        void = f"VOID {document.invoice_number}"
        if document.kind == "void" and len(void) <= MAX_NUMBER:
            return void
        return document.number or document.reference[:MAX_NUMBER]

    def _note(self, document, day):
        numbers = {document.invoice_number, *(line.invoice_number for line in document.lines)} - {""}
        words = [f"Billing {document.kind.replace('_', ' ')} {document.number}".strip()]
        words += [f"{name} {value}" for name, value in (
            ("for", ", ".join(sorted(numbers))), ("PO", document.po_number),
            ("project", document.project_reference), ("payment", document.payment_reference),
            ("provider", document.provider_ref), ("dated", document.date if day != document.date else ""))
            if value]
        return f"{'; '.join(words)[:MAX_NOTE]}; ref {document.reference}"

    def _bill(self, document, customer, day):
        """An invoice, or a credit memo with every amount turned round."""
        sign = 1 if document.kind == "invoice" else -1
        values = {"DocNumber": self._number(document), "CustomerRef": {"value": customer},
                  "Line": [self._line(line, sign) for line in document.lines]}
        if document.due_on:
            values["DueDate"] = max(document.due_on, day)
        return values

    def _line(self, line, sign):
        amount, words = sign * line.amount, [line.description]
        detail = {"ItemRef": {"value": self._product(line)}, "TaxCodeRef": {"value": "NON"}}
        if line.quantity:
            quantity = sign * Decimal(line.quantity)
            if quantity * line.unit_amount == amount:
                detail.update(Qty=float(quantity), UnitPrice=self._amount(line.unit_amount))
            else:       # a part of a month or a discount: the price would give another amount
                words += self._how(line, quantity, sign)
        return {"DetailType": "SalesItemLineDetail", "Amount": self._amount(amount),
                "Description": "; ".join(words), "SalesItemLineDetail": detail}

    def _how(self, line, quantity, sign):
        """How the amount of a line was made, in words."""
        def text(cents):
            return money.plain(cents, self._company.currency)
        words = [f"{quantity:f} x {text(line.unit_amount)}"]
        if pricing.line_amount(quantity, line.unit_amount) != sign * line.list_amount:
            words.append(f"for part of the time {text(sign * line.list_amount)}")
        if line.discount_amount:
            words.append(f"less {text(sign * line.discount_amount)} ({', '.join(line.discounts)})")
        if line.waived_amount:
            words.append(f"{text(sign * line.waived_amount)} waived")
        return words

    def _product(self, line):
        """An accounting code is the exact name of a product. Billing makes none."""
        code = line.accounting_code
        if line.kind == "tax" or not code:
            return self.row.posts_to["tax_item" if line.kind == "tax" else "other_item"]
        if code not in self._products:
            rows = [row for row in self._api().query("Item", f"Name = {quoted(code)}")
                    if row.get("Type") in PRODUCT_TYPES]
            if len(rows) != 1:
                raise AccountingRefused(
                    f"QuickBooks needs one service or non-inventory product named {code}")
            self._products[code] = rows[0]["Id"]
        return self._products[code]

    def _cash(self, document):
        return "clearing" if document.provider_ref else "manual"

    def _payment(self, document, customer):
        """All of the money. What pays no invoice there stays the customer's credit."""
        values = {"CustomerRef": {"value": customer}, "TotalAmt": self._amount(-document.total_amount),
                  "DepositToAccountRef": {"value": self.row.posts_to[self._cash(document)]}}
        links = self._links(document, customer)
        if links:
            values["Line"] = links
        if document.payment_reference:
            values["PaymentRefNum"] = document.payment_reference[:MAX_NUMBER]
        return values

    def _links(self, document, customer):
        """Which invoices it pays. Never more than is still open there, and none that is gone or
        that a person moved to another customer."""
        parts = {}
        for line in document.lines:
            if line.get("invoice_ref"):
                parts[line.invoice_ref] = parts.get(line.invoice_ref, 0) - line.amount
        if not parts:
            return []
        rows = self._api().query("Invoice", f"Id in ({', '.join(map(quoted, parts))})")
        found = {}
        for row in rows:
            if _in(row, "CustomerRef", "value") == customer:
                found[row["Id"]] = min(parts[row["Id"]], self._cents(row.get("Balance")))
                self._check_paid_once(document, row, less=found[row["Id"]] < parts[row["Id"]])
        return [{"Amount": self._amount(amount), "LinkedTxn": [{"TxnId": ref, "TxnType": "Invoice"}]}
                for ref, amount in found.items() if amount > 0]

    def _check_paid_once(self, document, row, less):
        """A payment that somebody entered there by hand is most likely this one, when it has the
        same total or less is open than was paid. The money would be there twice, so a person
        decides. A credit that was matched to the invoice is there as a payment of 0."""
        there = {link["TxnId"] for link in row.get("LinkedTxn", ()) if link["TxnType"] == "Payment"}
        there.difference_update(AccountingLink.objects.filter(
            connection=self.row.pk, event__kind="payment.cleared", remote_ref__in=there).values_list(
            "remote_ref", flat=True))
        if not there:
            return
        for payment in self._api().query("Payment", f"Id in ({', '.join(map(quoted, sorted(there)))})"):
            total = self._cents(payment.get("TotalAmt"))
            if total and (less or total == -document.total_amount):
                raise AccountingRefused(
                    f"Invoice {row.get('DocNumber')} has a payment there, with ID {payment['Id']}, that billing "
                    "did not send. If it is this one, mark this one as booked. If not, enter this one there "
                    "and then mark it.")

    def _sides(self, document):
        """The lines of an entry as (what it posts to, amount). Above zero is a debit."""
        total = document.total_amount
        if document.kind == "payout":
            return [("bank", total), *(("fees" if line.kind == "fee" else "clearing", -line.amount)
                                       for line in document.lines)]
        other = "goodwill" if document.kind.startswith("goodwill") else self._cash(document)
        return [("receivable", total), (other, -total)]

    def _entry(self, document, customer):
        lines = []
        for name, amount in self._sides(document):
            if amount:
                detail = {"PostingType": "Debit" if amount > 0 else "Credit",
                          "AccountRef": {"value": self.row.posts_to[name]}}
                if name == "receivable":
                    detail["Entity"] = {"Type": "Customer", "EntityRef": {"value": customer}}
                lines.append({"DetailType": "JournalEntryLineDetail", "Amount": self._amount(abs(amount)),
                              "JournalEntryLineDetail": detail})
        return {"DocNumber": self._number(document), "Line": lines}
