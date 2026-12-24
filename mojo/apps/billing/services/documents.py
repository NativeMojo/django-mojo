"""An issued invoice and its receipt as HTML, for a screen and for paper.

`values` is all that a template sees. Never edit a template that has been released:
add the next version and raise VERSION, so that an old invoice keeps its look.
"""
import datetime

from django.template.loader import render_to_string
from objict import objict

from mojo.apps.billing.models import PaymentAttempt
from mojo.apps.billing.models.payment import METHODS
from mojo.apps.billing.services import bill_lines, methods, pricing, taxes

VERSION = 3


def render(invoice):
    """`invoice` and `receipt`. The receipt is empty until money was paid."""
    template = f"billing/invoice_v{invoice.template_version}.html"
    shown = values(invoice)
    return {"invoice": render_to_string(template, {**shown, "is_receipt": False}),
            "receipt": render_to_string(template, {**shown, "is_receipt": True})
            if shown["paid_amount"] else ""}


def taken_off(invoice):
    """What stands between the total and the balance."""
    found = {True: 0, False: 0}
    for row in invoice.customer_payments():
        found[row["method_kind"] == "goodwill"] += row["amount"]
    return {"credited_amount": invoice.credited_amount, "goodwill_amount": found[True],
            "paid_amount": found[False], "closed_amount": invoice.written_off_amount}


def listed(invoice):
    """See bill_lines.about. A bill from before version 3 shows each line."""
    return bill_lines.about(bill_lines.of(invoice)) if invoice.template_version > 2 else None


def values(invoice):
    """What was agreed comes from the invoice's own copies, never from the account
    or the issuer. Total less credited, goodwill, paid and closed is the balance.
    `on_its_way` is not in any of these yet."""
    issuer = invoice.issued_by_profile
    lines = list(bill_lines.of(invoice))
    is_old = invoice.template_version < 3
    subscriptions = None if is_old else bill_lines.about(lines)
    paid = [row for row in invoice.customer_payments() if row["method_kind"] != "goodwill"]
    color = issuer.get("brand_color", "")
    return {
        "number": invoice.number, "status": invoice.page_status(),
        "is_test": invoice.mode == "test", "currency": invoice.currency,
        "issued_on": invoice.issued_on, "due_on": invoice.due_on, "tax_date": invoice.supplied_on,
        "po_number": invoice.po_number, "reference": invoice.reference,
        "customer_note": invoice.customer_note,
        "payment_instructions": invoice.payment_instructions,
        "business": {
            "name": issuer["name"], "address": _address(issuer["address"]),
            "email": issuer["email"], "footer": issuer.get("footer", ""),
            "logo_url": issuer.get("logo_url", ""), "brand_color": color,
            "text_color": text_on(color), "tax_ids": issuer.get("tax_ids", [])},
        "bill_to": {"name": invoice.bill_to["name"],
                    "address": _address(invoice.bill_to["address"]),
                    "tax_number": invoice.bill_to.get("tax_number", "")},
        "ship_to": _address(invoice.ship_to), "shipping_name": invoice.shipping_label(),
        "lines": [_line(row) for row in lines if row.kind != pricing.SHIPPING] if is_old else [
            _row(row) for row in bill_lines.groups(lines) if row["kind"] != pricing.SHIPPING],
        "subscriptions": subscriptions and subscriptions["count"],
        "subtotal_amount": invoice.subtotal_amount, "discount_amount": invoice.discount_amount,
        "shipping_list_amount": sum(
            row.list_amount for row in lines if row.kind == pricing.SHIPPING),
        "shipping_amount": invoice.shipping_amount, "tax_amount": invoice.tax_amount,
        "taxes": taxes.summary(lines), "tax_notes": invoice.tax_words(),
        "tax_converted": invoice.tax_facts.get("converted", []),
        "total_amount": invoice.total_amount,
        **taken_off(invoice), "balance_amount": invoice.balance_amount,
        "payments": [{"received_on": datetime.date.fromisoformat(row["received_on"]),
                      "method": dict(METHODS)[row["method_kind"]], "amount": row["amount"],
                      "name": _name(objict(row), dict(METHODS)[row["method_kind"]])} for row in paid],
        "on_its_way": [{"received_on": invoice.issuer.local_day(row.created), "amount": row.amount,
                        "name": _name(row, "Online")} for row in PaymentAttempt.objects.filter(
                            invoice=invoice, status="submitted").order_by("pk")],
        "credit_notes": [{"number": row.number, "issued_on": row.issued_on,
                          "tax_amount": row.tax_amount, "total_amount": row.total_amount,
                          "customer_note": row.customer_note}
                         for row in invoice.credit_notes.order_by("pk")],
    }


def _line(row):
    """`tax_percent` is empty when the line has no tax. 0 is a rate."""
    period = None
    if row.period_start:        # `period_end` is the first day after it
        period = {"first": row.period_start,
                  "last": row.period_end - datetime.timedelta(days=1)}
    return {"description": row.description, "period": period,
            "quantity": f"{row.quantity.normalize():f}", "unit_amount": row.unit_amount,
            "list_amount": row.list_amount, "discount_amount": row.discount_amount,
            "net_amount": row.net_amount, "tax_amount": row.tax_amount,
            "tax_percent": row.tax_percent if taxes.is_taxed(row) else ""}


def _row(row):
    """The same of a row for many. The price is what one costs in these days, and None when
    that is no whole amount."""
    period = row["period_start"] and {
        "first": datetime.date.fromisoformat(row["period_start"]),
        "last": datetime.date.fromisoformat(row["period_end"]) - datetime.timedelta(days=1)}
    return {"description": row["description"], "period": period, "quantity": row["quantity"],
            "unit_amount": row["each_amount" if row["is_part"] else "unit_amount"],
            **{name: row[name] for name in (
                "list_amount", "discount_amount", "net_amount", "tax_amount", "tax_percent")}}


def _name(payment, otherwise):
    """What it was made with, such as `Visa ending 4242`."""
    name = methods.name_of(payment) or otherwise
    return name[:1].upper() + name[1:]


def _address(value):
    """An address as the lines to print."""
    place = " ".join(filter(None, (value.get("region"), value.get("postal_code"))))
    town = ", ".join(filter(None, (value.get("city"), place)))
    return [line for line in (value.get("line1"), value.get("line2"), town, value.get("country"))
            if line]


def text_on(color):
    """Black or white, whichever is easier to read on this colour."""
    if not color:
        return ""
    parts = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    red, green, blue = (part / 12.92 if part <= 0.04045 else ((part + 0.055) / 1.055) ** 2.4
                        for part in parts)
    return "#000000" if 0.2126 * red + 0.7152 * green + 0.0722 * blue > 0.179 else "#ffffff"
