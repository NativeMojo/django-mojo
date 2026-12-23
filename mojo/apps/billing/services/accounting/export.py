"""The same documents as a spreadsheet, for a business without an accounting connection."""
import csv
import io

from django.db.models import BigIntegerField, Count, F, Sum
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce

from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import CreditNote, Payout
from mojo.apps.billing.services import inputs, money
from . import documents
from .base import AccountingConnector

# A later column goes at the end, so that nobody's import breaks.
COLUMNS = (
    "mode", "kind", "reference", "recorded_on", "date", "due_on", "number", "invoice_number",
    "corrects", "customer_ref", "customer_name", "currency", "document_total", "line_kind",
    "description", "quantity", "unit_amount", "list_amount", "discount_amount", "waived_amount",
    "amount", "discounts", "accounting_code", "period_start", "period_end", "method_kind",
    "payment_reference", "provider_ref", "po_number", "project_reference", "reason",
    "tax_name", "tax_percent", "taxable_amount", "zero_tax_reason")
AMOUNTS = {"document_total", "unit_amount", "list_amount", "discount_amount", "waived_amount",
           "amount", "taxable_amount"}
MAX_DAYS = 366


def _cell(name, value, currency):
    if value is None:
        return ""
    if name in AMOUNTS:
        return money.plain(value, currency)
    # A spreadsheet would run a text that starts like this as a formula.
    if name != "quantity" and value.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return f"'{value}"
    return value


class CsvExport(AccountingConnector):
    """One row for each line. What belongs to the document is on each of them, but its
    total only on the first, so that the column adds up."""

    calls_out = False

    def __init__(self, mode, ref=""):
        super().__init__(mode, ref)
        self.rows = {}

    def _send(self, document):
        self.rows.setdefault(document.reference, [
            self._row(document, line, first=not i) for i, line in enumerate(document.lines)])
        return document.reference

    def _row(self, document, line, first):
        values = {**document, **line, "kind": document.kind, "line_kind": line.kind,
                  "invoice_number": document.invoice_number or line.invoice_number,
                  "document_total": document.total_amount if first else None,
                  "discounts": "; ".join(line.discounts)}
        return [_cell(name, values[name], document.currency) for name in COLUMNS]

    def find(self, reference):
        return reference if reference in self.rows else None

    def text(self):
        out = io.StringIO()
        out.write("\ufeff")         # or Excel shows names with accents wrong
        writer = csv.writer(out)
        writer.writerow(COLUMNS)
        for rows in self.rows.values():
            writer.writerows(rows)
        return out.getvalue()


def _events(issuer, mode, starts_on, ends_on):
    since, until = inputs.day(starts_on, "starts_on"), inputs.day(ends_on, "ends_on")
    if not 0 <= (until - since).days < MAX_DAYS:
        raise BillingError("invalid_field", f"ends_on must be within {MAX_DAYS} days of starts_on")
    return documents.events(issuer, mode, since, until)


def export(issuer, mode, starts_on, ends_on):
    """The file, as text. A document that does not add up stops it."""
    book = CsvExport(mode)
    for document in documents.read(_events(issuer, mode, starts_on, ends_on)):
        book.send(document)
    return book.text()


def totals(issuer, mode, starts_on, ends_on):
    """What the file must add up to: count and total for each kind and currency. It reads
    the stored amounts, not the documents."""
    events, found = _events(issuer, mode, starts_on, ends_on), []
    for kind, (name, sign) in documents.KINDS.items():
        rows = events.filter(kind=kind).order_by()
        if name in ("credit_note", "payout"):
            ids = list(rows.values_list(f"data__{name}", flat=True))
            rows = (CreditNote if name == "credit_note" else Payout).objects.filter(pk__in=ids)
            currency, amount = "currency", "total_amount" if name == "credit_note" else "amount"
        else:
            currency = "account__currency"
            amount = "invoice__total_amount" if name in ("invoice", "void") else Coalesce(
                Cast(KT("data__amount"), BigIntegerField()), F("payment__amount"))
        for row in rows.values(currency).annotate(
                count=Count("pk"), total=Sum(amount)).order_by(currency):
            found.append({"kind": name, "currency": row[currency], "count": row["count"],
                          "total_amount": sign * row["total"]})
    return found
