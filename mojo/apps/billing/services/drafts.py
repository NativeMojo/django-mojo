"""Pricing and changing an invoice before it is issued.

A draft holds its own copy of each discount and of the shipping choice. So
pricing it again never depends on a record that changed since, and `issue`
sends exactly what staff saw.
"""
import json

from django.db import transaction

from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import Discount, Invoice, InvoiceLine, PendingItem
from mojo.apps.billing.services import (
    discounts, inputs, ledger, pending, pricing, shipping, sources, taxes)

PRICES = ["list_amount", "discount_amount", "waived_amount", "net_amount", "discounts",
          *taxes.LINE_FIELDS]


def _line(position, values):
    # quantity goes in as text, because JSON gives a float: 1.15 x 10 is 12, not 11.
    values = inputs.only(values, "kind", "description", "quantity", "unit_amount",
                         "tax_category", "accounting_code", "detail")
    if values.get("kind") == pricing.SHIPPING:
        raise BillingError("invalid_field", "Shipping is set with a shipping option")
    line = InvoiceLine(
        position=position, kind=values.get("kind", "item"),
        description=values.get("description", ""), quantity=str(values.get("quantity")),
        tax_category=values.get("tax_category", ""), detail=values.get("detail", {}),
        accounting_code=values.get("accounting_code", ""),
        unit_amount=inputs.amount(values.get("unit_amount"), "unit_amount"))
    inputs.clean(line)
    return line


def _next(rows, field):
    return max([row[field] if isinstance(row, dict) else getattr(row, field) for row in rows],
               default=0) + 1


def _copy(discount, taken):
    """A discount as a draft keeps it. `discount` is empty when it was added by hand."""
    copy = {"key": _next(taken, "key"), "discount": discount.pk,
            **{name: getattr(discount, name) for name in discounts.TERMS}}
    if discount.subscription_id:
        copy.update(subscription=discount.subscription_id, starts_on=_iso(discount.starts_on),
                    ends_on=_iso(discount.ends_on))
    return copy


def _iso(day):
    return day and day.isoformat()


def _priced(lines, copies, free_over=None):
    return pricing.price(
        [{"kind": line.kind, "amount": line.list_amount, "subscription": line.subscription_id,
          "start": _iso(line.period_start)} for line in lines], copies, free_over)


def alone(invoice, lines):
    """What each of these lines would cost before tax when no other were on the bill. A fixed
    discount is shared by all lines, so a line can cost more because of the others."""
    return [found["net"] for found in _priced(lines, invoice.discounts)]


def price(invoice, lines):
    """Set every amount on a draft, before tax. Returns its lines, shipping last."""
    lines = [line for line in lines if line.kind != pricing.SHIPPING]
    if invoice.shipping:
        lines.append(shipping.line(invoice.shipping, lines, _next(lines, "position")))
    # What a dearer plan costs until the next period was worked out when it was asked for.
    open_lines = [line for line in lines if line.change_item_id is None]
    for line in open_lines:
        if line.subscription_id is None:    # a period's line has its share of the price
            line.list_amount = pricing.line_amount(line.quantity, line.unit_amount)
    priced = _priced(open_lines, invoice.discounts, invoice.shipping.get("free_over_amount"))
    for line, found in zip(open_lines, priced):
        line.waived_amount, line.net_amount = found["waived"], found["net"]
        line.discount_amount = found["discount"]
        line.discounts = [{"key": row["key"], "name": row["name"], "amount": share}
                          for row, share in zip(invoice.discounts, found["shares"]) if share]
    goods = [line for line in lines if line.kind != pricing.SHIPPING]
    invoice.subtotal_amount = sum(line.list_amount for line in goods)
    invoice.discount_amount = sum(line.discount_amount for line in goods)
    invoice.shipping_amount = sum(line.net_amount for line in lines[len(goods):])
    taxes.reset(invoice, lines)
    inputs.clean(invoice)
    return lines


def build(account, lines=None, discounts=None, shipping=None, ship_to=None, include_pending=False,
          made=(), day=None, **fields):
    """A priced draft and its lines, not saved. It takes the discounts in force on
    `day`, or today, and with `include_pending` what waits for the next invoice.
    `made` are ready lines for periods and for changes of plan. They come first, and with
    `include_pending` the project's own lines for the periods follow."""
    invoice = Invoice(account=account, issuer=account.issuer, mode=account.mode,
                      currency=account.currency, ship_to={} if ship_to is None else ship_to, **fields)
    include_pending = inputs.flag(include_pending, "include_pending")
    rows = list(made)
    for position, line in enumerate(rows, 1):
        line.position = position
    periods = [line for line in rows if line.subscription_id]
    added = sources.lines(account, day, periods) if periods and include_pending else ()
    for values in [*added, *inputs.rows(lines, "lines")]:
        rows.append(_line(len(rows) + 1, values))
    for item in pending.waiting(account) if include_pending else ():
        rows.append(InvoiceLine(
            position=len(rows) + 1, kind="charge", description=item.description,
            quantity=item.quantity, unit_amount=item.unit_amount, detail=item.detail,
            tax_category=item.tax_category, accounting_code=item.accounting_code))
        rows[-1].pending = item
    if not rows:
        raise BillingError("invalid_field", "lines must be a list with at least one line")
    invoice.discounts = _discounts(account, discounts, include_pending, made, day)
    if shipping is not None:
        choose_shipping(account, invoice, ship_to, **inputs.only(shipping, "option", "weight", "amount"))
    return invoice, price(invoice, rows)


def _charged(values):
    return shipping.charged(**inputs.only(values, "name", "amount", "accounting_code"))


def build_imported(account, lines=None, shipping=None, ship_to=None, **fields):
    """A bill that was sent from somewhere else, and its lines, not saved. It has only what
    is posted: none of the account's discounts or waiting charges, and no tax."""
    invoice = Invoice(account=account, issuer=account.issuer, mode=account.mode,
                      currency=account.currency, ship_to={} if ship_to is None else ship_to, **fields)
    rows = [_line(position, values)
            for position, values in enumerate(inputs.rows(lines, "lines"), 1)]
    if not rows:
        raise BillingError("invalid_field", "lines must be a list with at least one line")
    if shipping is not None:
        invoice.shipping = _charged(shipping)
    rows = price(invoice, rows)
    invoice.tax_status = ""         # nobody is asked, also when the business adds tax
    return invoice, rows


def _discounts(account, posted, include_pending, made, day):
    found = discounts.in_force(account, day or account.issuer.local_day(), include_pending, made)
    for values in inputs.rows(posted, "discounts"):
        found.append(discounts.read(account, **inputs.only(values, *discounts.TERMS)))
    copies = []
    for discount in found:
        copies.append(_copy(discount, copies))
        skips = _skips(discount, made)
        if skips:
            copies[-1]["skips"] = skips
    return copies


def _skips(discount, made):
    """The subscriptions it covers no more, each with the first day of that."""
    rows = {line.subscription_id: line.subscription for line in made if line.subscription_id
            and discount.subscription_id in (None, line.subscription_id)}
    days = {pk: discounts.stops_on(discount, row) for pk, row in rows.items()}
    return {str(pk): _iso(day) for pk, day in days.items() if day}


def choose_shipping(account, invoice, ship_to, **choice):
    invoice.ship_to = ship_to or account.shipping_address or account.billing_address
    inputs.clean(invoice)
    invoice.shipping = shipping.choose(account, invoice.ship_to, **choice)


def save_new(invoice, lines):
    """Save a built draft, and mark what it used up. One that replaces an invoice uses up
    nothing: what it has was used on that one."""
    invoice.save()
    for line in lines:
        line.invoice = invoice
    InvoiceLine.objects.bulk_create(lines)
    for line in lines:
        if hasattr(line, "pending"):
            line.pending.line = line
            ledger.save(line.pending)
    if invoice.replaces_id:
        return
    for discount in Discount.objects.filter(
            pk__in=[row["discount"] for row in invoice.discounts], next_invoice_only=True):
        discount.used_on = invoice
        ledger.save(discount)


def keep_unused(invoice):
    """A one-time discount that took nothing off waits for the next invoice."""
    used = {share["key"] for line in invoice.lines.all() for share in line.discounts}
    for copy in [row for row in invoice.discounts if row["key"] not in used]:
        for discount in Discount.objects.filter(pk=copy["discount"], used_on=invoice):
            discount.used_on = None
            ledger.save(discount)
            invoice.discounts.remove(copy)


def release(invoice):
    """Put back what a draft or voided invoice used up."""
    for item in PendingItem.objects.filter(line__invoice=invoice):
        item.line = None
        ledger.save(item)
    for discount in Discount.objects.filter(used_on=invoice):
        discount.used_on = None
        ledger.save(discount)


def by_hand(invoice, billed=()):
    """What the discounts added by hand to this invoice take off, and the full price of its
    charges but for the `billed`."""
    keys = {row["key"] for row in invoice.discounts if row["discount"] is None}
    lines = list(invoice.lines.all())
    return (sum(share["amount"] for line in lines for share in line.discounts
                if share["key"] in keys),
            sum(line.list_amount for line in lines
                if line.kind == "charge" and line.pk not in billed))


def manual_amount(invoice):
    """Discounts and charges added by hand to this invoice. Those copied from a
    standing discount or a waiting charge had their own check."""
    return sum(by_hand(invoice, set(PendingItem.objects.filter(
        line__invoice=invoice).values_list("line", flat=True))))


@transaction.atomic
def _edit(invoice, kind, change, values, key, expected_revision, request, reason=""):
    """Change a draft and price it again. `values` is what was asked for."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, kind, key,
        {"invoice": invoice.pk, "reason": reason, "values": values})
    if event:
        return event.invoice
    row = Invoice.objects.get(pk=invoice.pk)
    ledger.check(row, expected_revision, "draft")
    lines = list(row.lines.exclude(kind=pricing.SHIPPING))
    change(account, row, lines)
    lines = price(row, lines)
    row.lines.filter(kind=pricing.SHIPPING).delete()
    InvoiceLine.objects.bulk_update([line for line in lines if line.pk], PRICES)
    for line in lines:
        line.invoice = row
    InvoiceLine.objects.bulk_create([line for line in lines if not line.pk])
    ledger.save(row)
    ledger.finish(account, kind, fingerprint, key, request, reason=reason, invoice=row,
                  total_amount=row.total_amount,
                  values=json.loads(json.dumps(values, default=str)))
    return row


def add_line(invoice, reason=None, key=None, expected_revision=None, request=None, **values):
    """Add a line to a draft. It is a `charge` unless `kind` says otherwise."""
    reason = inputs.text(reason, "reason")

    def change(account, row, lines):
        lines.append(_line(_next(lines, "position"), {**values, "kind": values.get("kind") or "charge"}))
    return _edit(invoice, "invoice.line_added", change, values, key, expected_revision, request,
                 reason)


def remove_line(invoice, line=None, key=None, expected_revision=None, request=None):
    """Take a line off a draft. A waiting charge goes back to waiting."""
    line = inputs.pk(line, "line")

    def change(account, row, lines):
        found = next((each for each in lines if each.pk == line), None)
        if found is None:
            raise BillingError("not_found", "Line not found. Shipping is changed with set_shipping.")
        for item in PendingItem.objects.filter(line=found):
            item.line = None
            ledger.save(item)
        lines.remove(found)
        found.delete()
    return _edit(invoice, "invoice.line_removed", change, {"line": line}, key, expected_revision,
                 request)


def add_discount(invoice, reason=None, key=None, expected_revision=None, request=None, **terms):
    """Add a one-invoice discount to a draft."""
    reason = inputs.text(reason, "reason")

    def change(account, row, lines):
        row.discounts.append(_copy(discounts.read(account, reason=reason, **terms), row.discounts))
    return _edit(invoice, "invoice.discount_added", change, terms, key, expected_revision, request,
                 reason)


def remove_discount(invoice, discount=None, key=None, expected_revision=None, request=None):
    """Take a discount off a draft. `discount` is its `key` there."""
    discount = inputs.pk(discount, "discount")

    def change(account, row, lines):
        found = next((each for each in row.discounts if each["key"] == discount), None)
        if found is None:
            raise BillingError("not_found", "Discount not found on this draft")
        for used in Discount.objects.filter(pk=found["discount"], used_on=row):
            used.used_on = None
            ledger.save(used)
        row.discounts.remove(found)
    return _edit(invoice, "invoice.discount_removed", change, {"discount": discount}, key,
                 expected_revision, request)


def set_shipping(invoice, option=None, weight=None, amount=None, ship_to=None, key=None,
                 expected_revision=None, request=None):
    """Choose how a draft ships. Without an option it has no shipping."""
    def change(account, row, lines):
        if option is None:
            row.shipping, row.ship_to = {}, {} if ship_to is None else ship_to
        else:
            choose_shipping(account, row, ship_to or row.ship_to, option=option, weight=weight,
                            amount=amount)
    return _edit(invoice, "invoice.shipping_set", change,
                 {"option": option, "weight": weight, "amount": amount, "ship_to": ship_to},
                 key, expected_revision, request)
