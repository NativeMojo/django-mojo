"""QuickBooks Online without a network. An instance is the `transport` of quickbooks_api.

    qbo = StandIn()
    row = qbo.connect(w.issuer)         # a connection that is signed in, with every choice made
    connector = accounting.connect(row, transport=qbo)

It is strict: a field, a filter or an ID that it does not know is refused. `qbo.calls` has every
request, `qbo.records` what the company holds, and `qbo.balance` what its books say. `qbo.answers`
is what QuickBooks keeps by request ID: clear it to play a later day.

Not seen in a real company yet, only read in Intuit's documents or assumed: ASSUMED below.
"""
import json
import random
import re
import threading
from decimal import Decimal

import requests

ASSUMED = """
- An entry on Accounts Receivable moves the balance of its customer.
- TaxCodeRef NON on every line leaves the tax at 0, also in a company with automatic sales tax.
- A request ID also gives a refusal again, and is kept for some days.
- DocNumber, PrivateNote, CustomerRef and TxnDate come back in a query as they were sent.
- A record on or before the closing date is refused.
- An invoice in a query has every payment on it in LinkedTxn. A credit memo that was matched to it is
  there as a payment of 0.
- A name is taken when a supplier or a customer that is not active has it, and a query for customers
  shows neither.
- CompanyInfo of the other system answers with an error, and Country is "US".
"""
HOST = "https://sandbox-quickbooks.api.intuit.com"
TOKENS = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
CALLBACK = "http://localhost:9009/api/billing/accounting/callback"
APP = ("test-client", "test-client-secret")         # as in bin/create_testproject
NO_ANSWER = "HTTPSConnectionPool(host='quickbooks.api.intuit.com', port=443): Read timed out."
AUTO_TAX = Decimal("0.0825")

ACCOUNTS = {        # id: (name, type)
    "11": ("Accounts Receivable", "Accounts Receivable"), "12": ("Card clearing", "Other Current Asset"),
    "13": ("Checking", "Bank"), "14": ("Undeposited funds", "Other Current Asset"),
    "15": ("Card fees", "Expense"), "16": ("Goodwill", "Expense"), "17": ("Sales", "Income"),
    "18": ("Shipping income", "Income"), "19": ("Sales tax", "Other Current Liability"),
}
ITEMS = {           # id: (name, type, account)
    "31": ("4000", "Service", "17"), "32": ("4900", "NonInventory", "18"), "33": ("Sales tax", "Service", "19"),
    "34": ("Other", "Service", "17"), "35": ("Boxes", "Inventory", "17"), "36": ("4100", "Service", "17"),
    "37": ("4200", "Service", "17"),
}
POSTS_TO = {"receivable": "11", "clearing": "12", "bank": "13", "manual": "14", "fees": "15",
            "goodwill": "16", "tax_item": "33", "other_item": "34"}
# What may be sent, and what a query may filter by
FIELDS = {
    "Customer": ("DisplayName", "Notes"),
    "Invoice": ("DocNumber", "CustomerRef", "TxnDate", "DueDate", "PrivateNote", "Line"),
    "CreditMemo": ("DocNumber", "CustomerRef", "TxnDate", "PrivateNote", "Line"),
    "Payment": ("CustomerRef", "TxnDate", "PrivateNote", "TotalAmt", "DepositToAccountRef",
                "PaymentRefNum", "Line"),
    "JournalEntry": ("DocNumber", "TxnDate", "PrivateNote", "Line"),
}
FILTERS = {
    "Account": ("Active",), "Item": ("Active", "Name"), "Customer": ("DisplayName",),
    "Invoice": ("DocNumber", "Id"), "CreditMemo": ("DocNumber",), "JournalEntry": ("DocNumber",),
    "Payment": ("Id", "CustomerRef", "TxnDate"), "Preferences": (), "CompanyInfo": (),
}
LENGTHS = {"DocNumber": 21, "PaymentRefNum": 21, "PrivateNote": 4000, "DisplayName": 500, "Notes": 2000}


class Refused(Exception):
    """What QuickBooks answers with status 400."""


def answer(status, body):
    """What requests returns. Text instead of a dict is an answer nobody can read."""
    response = requests.Response()
    response.status_code = status
    response.headers["intuit_tid"] = "1-stand-in"
    response._content = (body if isinstance(body, str) else json.dumps(body)).encode()
    return response


def fault(text):
    return answer(400, {"Fault": {"type": "ValidationFault", "Error": [
        {"Message": "Invalid", "Detail": text, "code": "6000"}]}})


def check(right, text):
    if not right:
        raise Refused(text)


def cents(value):
    found = Decimal(str(value)) * 100
    check(found == found.to_integral_value(), f"{value} has a part of a cent")
    return int(found)


def ref(row, name):
    return (row.get(name) or {}).get("value")


class StandIn:
    def __init__(self, country="US"):
        self.company_ref = str(random.randrange(10 ** 15, 10 ** 16))
        self.calls, self.answers, self.moves = [], {}, []
        self.code, self.access, self.refresh = "code-1", "access-1", "refresh-1"
        self.expires_in = 3600
        self.suppliers = []             # their names
        self._plans, self._lock, self._last_id = [], threading.RLock(), 100
        self.records = {name: {} for name in FILTERS}
        self.records["CompanyInfo"]["1"] = {"Id": "1", "CompanyName": "Sandbox Company", "Country": country}
        self.prefs = {"AccountingInfoPrefs": {}, "CurrencyPrefs": {"HomeCurrency": {"value": "USD"}},
                      "SalesFormsPrefs": {"CustomTxnNumbers": True}}
        self.records["Preferences"]["1"] = self.prefs
        for key, (name, kind) in ACCOUNTS.items():
            self.records["Account"][key] = {"Id": key, "Name": name, "AccountType": kind, "Active": True}
        for key, (name, kind, account) in ITEMS.items():
            self.records["Item"][key] = {"Id": key, "Name": name, "Type": kind, "Active": True,
                                         "IncomeAccountRef": {"value": account}}

    # For tests

    def connect(self, issuer, **fields):
        import time
        from datetime import date
        from mojo.apps.billing.models import AccountingConnection
        row = AccountingConnection(**{
            "issuer": issuer, "kind": "quickbooks", "mode": "test", "starts_on": date(2020, 1, 1),
            "company_ref": self.company_ref, "company_name": "Sandbox Company", "posts_to": dict(POSTS_TO),
            **fields})
        row.set_secret("access_token", self.access)
        row.set_secret("refresh_token", self.refresh)
        row.set_secret("expires_at", int(time.time()) + 3600)
        row.save()
        return row

    def fail(self, status, on="", body=""):
        """The next request whose name has `on` in it gets this status, and does nothing."""
        self._plans.append((on, "fail", answer(status, body)))

    def lose(self, on="", arrived=True):
        """The next such request gets no answer. It arrived, or not."""
        self._plans.append((on, "lose" if arrived else "drop", None))

    def names(self, start="create"):
        """The name of every request that starts with this, oldest first."""
        return [name for name, _ in self.calls if name.startswith(start)]

    def made(self, record):
        """What billing made of this kind, oldest first."""
        return [row for row in self.records[record].values() if row.get("byBilling")]

    def add(self, record, **values):
        """A record that a person entered there."""
        with self._lock:
            return self._keep(record, values)

    def add_invoice(self, number, total, customer=None, **values):
        customer = customer or self.add("Customer", DisplayName=f"Older {self._last_id}")["Id"]
        return self.add("Invoice", DocNumber=number, CustomerRef={"value": customer}, TxnDate="2026-01-15",
                        TotalAmt=total / 100, Balance=total / 100, **values)

    def add_payment(self, invoice, amount):
        """A payment that a person entered there, on the whole or a part of an invoice."""
        customer = ref(invoice, "CustomerRef")
        with self._lock:
            row = self._keep("Payment", {"CustomerRef": {"value": customer}, "TxnDate": "2026-01-20",
                                         "TotalAmt": amount / 100})
            self._pay(invoice, row["Id"], amount)
            self.moves += [(row["Id"], "13", "", amount), (row["Id"], "11", customer, -amount)]
        return row

    def match_credit(self, invoice, amount):
        """A person, or a setting there, uses an open credit memo for a part of an invoice."""
        with self._lock:
            row = self._keep("Payment", {"CustomerRef": invoice["CustomerRef"], "TxnDate": "2026-01-20",
                                         "TotalAmt": 0})
            self._pay(invoice, row["Id"], amount)

    def _pay(self, invoice, key, amount):
        invoice["Balance"] = (cents(invoice["Balance"]) - amount) / 100
        invoice.setdefault("LinkedTxn", []).append({"TxnId": key, "TxnType": "Payment"})

    def delete(self, record, key):
        del self.records[record][key]
        self.moves = [move for move in self.moves if move[0] != key]

    def balance(self, name, customer=None):
        """What an account of POSTS_TO, or of ACCOUNTS by its ID, stands at. Above zero is a debit."""
        account = POSTS_TO.get(name, name)
        return sum(amount for _, there, whose, amount in self.moves
                   if there == account and customer in (None, whose))

    # As the transport

    def __call__(self, method, url, timeout, **fields):
        with self._lock:
            name = self._name(method, url, fields)
            self.calls.append((name, fields))
            how, given = self._plan(name)
            if how == "drop":
                raise requests.ConnectionError(NO_ANSWER)
            if how == "fail":
                return given
            try:
                response = self._answer(url, name, fields)
            except Refused as err:
                response = fault(str(err))
            if name.startswith("create") and fields["params"].get("requestid"):
                self.answers[fields["params"]["requestid"]] = response
            if how == "lose":
                raise requests.ReadTimeout(NO_ANSWER)
            return response

    def _name(self, method, url, fields):
        if url == TOKENS:
            return f"token {fields['data']['grant_type']}"
        base = f"{HOST}/v3/company/"
        assert url.startswith(base), f"no address of the sandbox: {url}"
        path = url.removeprefix(base).split("/", 1)[1]
        if path == "query":
            return f"query {fields['params']['query'].split()[3]}"
        assert method == "POST", f"{method} {url}"
        return f"create {next(name for name in FIELDS if name.lower() == path)}"

    def _plan(self, name):
        for plan in self._plans:
            if plan[0] in name:
                self._plans.remove(plan)
                return plan[1:]
        return None, None

    def _answer(self, url, name, fields):
        if name.startswith("token"):
            return self._tokens(fields)
        assert fields["params"]["minorversion"] == "75", "every call names its version"
        if fields["headers"]["Authorization"] != f"Bearer {self.access}":
            return answer(401, {"fault": {"type": "AUTHENTICATION"}})
        if url.split("/company/")[1].split("/")[0] != self.company_ref:
            return answer(403, {"fault": {"type": "AuthorizationFault"}})
        if name.startswith("query"):
            return answer(200, {"QueryResponse": self._query(fields["params"]["query"])})
        request_id = fields["params"].get("requestid", "")
        assert len(request_id) <= 50, f"a request ID has at most 50 characters: {request_id}"
        if request_id in self.answers:
            return self.answers[request_id]
        record = name.split()[1]
        return answer(200, {record: self._create(record, fields["json"])})

    # Signing in

    def _tokens(self, fields):
        form = fields["data"]
        if fields["auth"] != APP:
            return answer(401, {"error": "invalid_client"})
        if form["grant_type"] == "refresh_token":
            good = form["refresh_token"] == self.refresh
        else:
            good = form["code"] == self.code and form["redirect_uri"] == CALLBACK
            self.code = None            # it works once
        if not good:
            return answer(400, {"error": "invalid_grant"})
        self.turn()
        return answer(200, {"access_token": self.access, "refresh_token": self.refresh,
                            "expires_in": self.expires_in, "x_refresh_token_expires_in": 8726400,
                            "token_type": "bearer"})

    def turn(self):
        """New tokens. The ones from before stop."""
        number = int(self.access.split("-")[1]) + 1
        self.access, self.refresh = f"access-{number}", f"refresh-{number}"

    # Reading

    def _query(self, text):
        text.encode("latin-1")
        found = re.fullmatch(r"select \* from (\w+)(?: where (.+?))? maxresults (\d+)", text)
        assert found, f"no query: {text}"
        record, where, most = found.groups()
        rows = list(self.records[record].values())
        for part in re.split(r" and (?=\w+ (?:=|>=|in) )", where or ""):
            if part:
                rows = self._filter(record, rows, part)
        rows = rows[:int(most)]
        return {record: rows} if rows else {}

    def _filter(self, record, rows, part):
        name, how, value = re.fullmatch(r"(\w+) (=|>=|in) (.+)", part).groups()
        assert name in FILTERS[record], f"{record} cannot be filtered by {name}"
        if value == "true":
            return [row for row in rows if row[name]]
        values = [re.sub(r"\\(.)", r"\1", each) for each in re.findall(r"'((?:[^'\\]|\\.)*)'", value)]
        assert values, f"no value: {part}"

        def fits(row):
            there = ref(row, name) if name.endswith("Ref") else row.get(name, "")
            if how == ">=":
                return there >= values[0]
            return there.lower() in [each.lower() for each in values]
        return [row for row in rows if fits(row)]

    # Making

    def _keep(self, record, values):
        self._last_id += 1
        row = {**json.loads(json.dumps(values)), "Id": str(self._last_id), "SyncToken": "0"}
        self.records[record][row["Id"]] = row
        return row

    def _create(self, record, values):
        for name, value in values.items():
            check(name in FIELDS[record], f"{name} is not a field of {record}")
            check(len(value) <= LENGTHS[name] if name in LENGTHS else True, f"{name} is too long")
        json.dumps(values, ensure_ascii=False).encode("latin-1")
        if "TxnDate" in FIELDS[record]:
            closed = self.prefs["AccountingInfoPrefs"].get("BookCloseDate", "")
            check(values["TxnDate"] > closed, "The account period has closed")
            check(values.get("DueDate", "9999") >= values["TxnDate"], "It is due before its date")
        if "CustomerRef" in FIELDS[record]:
            check(ref(values, "CustomerRef") in self.records["Customer"], "Invalid Reference Id: CustomerRef")
        extra, moves = getattr(self, f"_make_{record.lower()}")(values)
        row = self._keep(record, {**values, **extra, "byBilling": True})
        self.moves += [(row["Id"], *move) for move in moves]
        for line in values.get("Line", ()) if record == "Payment" else ():
            self._pay(self.records["Invoice"][line["LinkedTxn"][0]["TxnId"]], row["Id"], cents(line["Amount"]))
        assert sum(move[2] for move in moves) == 0, f"the books must balance: {moves}"
        return {name: value for name, value in row.items() if name != "byBilling"}

    def _make_customer(self, values):
        name = values["DisplayName"]
        check(name and not re.search(r"[:\t\n]", name), "The name has a character that it may not have")
        taken = [*self.suppliers, *(row["DisplayName"] for row in self.records["Customer"].values())]
        check(name.lower() not in [each.lower() for each in taken],
              "The name supplied already exists")
        return {"Active": True}, []

    def _bill(self, values, sign):
        """Its total and what it moves. A line without a product counts for nothing, and a line
        that does not say NON is taxed."""
        customer, total, moves = ref(values, "CustomerRef"), 0, []
        for line in values["Line"]:
            check(line["DetailType"] == "SalesItemLineDetail", "Unknown line")
            check(set(line) <= {"DetailType", "Amount", "Description", "SalesItemLineDetail"}, "Unknown field")
            check(len(line.get("Description", "")) <= 4000, "Description is too long")
            detail = line["SalesItemLineDetail"]
            check(set(detail) <= {"ItemRef", "TaxCodeRef", "Qty", "UnitPrice"}, "Unknown field")
            if "Qty" in detail:
                check(Decimal(str(detail["Qty"])) * Decimal(str(detail["UnitPrice"])) == Decimal(
                    str(line["Amount"])), "Amount is not equal to UnitPrice * Qty")
            if "ItemRef" not in detail:
                continue
            item = self.records["Item"].get(ref(detail, "ItemRef"))
            check(item, "Invalid Reference Id: ItemRef")
            amount = cents(line["Amount"])
            tax = 0 if ref(detail, "TaxCodeRef") == "NON" else int(amount * AUTO_TAX)
            total += amount + tax
            moves += [(ref(item, "IncomeAccountRef"), "", -sign * amount), ("19", "", -sign * tax)]
        check(total >= 0, "The total cannot be below zero")
        return total, [("11", customer, sign * total), *moves]

    def _make_invoice(self, values):
        total, moves = self._bill(values, 1)
        return {"TotalAmt": total / 100, "Balance": total / 100}, moves

    def _make_creditmemo(self, values):
        total, moves = self._bill(values, -1)
        return {"TotalAmt": total / 100, "RemainingCredit": total / 100}, moves

    def _make_payment(self, values):
        customer, total = ref(values, "CustomerRef"), cents(values["TotalAmt"])
        account = ref(values, "DepositToAccountRef")
        check(account in ACCOUNTS and ACCOUNTS[account][1] in ("Bank", "Other Current Asset"),
              "Invalid Reference Id: DepositToAccountRef")
        paid = {}
        for line in values.get("Line", ()):
            (link,) = line["LinkedTxn"]
            invoice = self.records["Invoice"].get(link["TxnId"])
            check(link["TxnType"] == "Invoice" and invoice, "Invalid Reference Id: TxnId")
            check(ref(invoice, "CustomerRef") == customer, "The invoice has another customer")
            check(0 < cents(line["Amount"]) <= cents(invoice["Balance"]), "More than what is open")
            paid[link["TxnId"]] = cents(line["Amount"])
        check(sum(paid.values()) <= total, "More than what was received")
        return {"UnappliedAmt": (total - sum(paid.values())) / 100}, [
            (account, "", total), ("11", customer, -total)]

    def _make_journalentry(self, values):
        moves = []
        for line in values["Line"]:
            check(line["DetailType"] == "JournalEntryLineDetail", "Unknown line")
            detail, amount = line["JournalEntryLineDetail"], cents(line["Amount"])
            account, entity = ref(detail, "AccountRef"), detail.get("Entity", {})
            check(amount > 0, "An amount in an entry is above zero")
            check(account in ACCOUNTS, "Invalid Reference Id: AccountRef")
            customer = ref(entity, "EntityRef") or ""
            if ACCOUNTS[account][1] == "Accounts Receivable":
                check(entity.get("Type") == "Customer" and customer in self.records["Customer"],
                      "An entry on Accounts Receivable needs a customer")
            sign = {"Debit": 1, "Credit": -1}[detail["PostingType"]]
            moves.append((account, customer, sign * amount))
        check(len(moves) > 1 and sum(move[2] for move in moves) == 0, "Debits and credits are not the same")
        return {"TotalAmt": 0}, moves


def run_out(row):
    """Its access token does not last any more."""
    stored = type(row).objects.get(pk=row.pk)
    stored.set_secret("expires_at", 0)
    stored.save(update_fields=["mojo_secrets", "modified"])
    return stored


class Office:
    """A business with a signed-in company, and the queue that sends to it."""

    def __init__(self, opts, name, **issuer):
        from tests.test_billing import _helpers as bt
        self.w = bt.World(opts, name, **issuer)
        self.qbo = StandIn()
        self.row = self.qbo.connect(self.w.issuer)

    def account(self, name="Harbor Kiosks", **fields):
        return self.w.account(name=name, mode="test", **fields)

    def connector(self):
        from mojo.apps.billing.services import accounting
        self.row.refresh_from_db()
        return accounting.connect(self.row, transport=self.qbo)

    def run(self):
        """One run of the queue. Returns what staff must do first, or None."""
        from mojo.apps.billing.services.accounting import queue
        connector = self.connector()
        return queue.run(self.row, connector=connector)

    def later(self):
        """Eleven minutes pass, so what had no answer is asked again."""
        import datetime
        from mojo.apps.billing.models import AccountingLink
        from mojo.helpers import dates
        AccountingLink.objects.filter(connection=self.row, status="unknown").update(
            tried_at=dates.utcnow() - datetime.timedelta(minutes=11))

    def links(self, **match):
        from mojo.apps.billing.models import AccountingLink
        return AccountingLink.objects.filter(connection=self.row, **match).order_by("event")

    def states(self):
        return list(self.links().values_list("status", flat=True))

    def error(self):
        """Why the one failed document was refused."""
        return self.links(status="failed").get().error

    def retry(self):
        from mojo.apps.billing.services.accounting import queue
        for link in self.links(status="failed"):
            queue.retry(link)
        return self.run()
