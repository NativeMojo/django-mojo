"""Shipping choices. An invoice keeps its own copy of the one it uses."""
from decimal import Decimal

from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import InvoiceLine, ShippingOption
from mojo.apps.billing.services import inputs, pricing

COPIED = ("name", "speed", "description", "rule", "amount", "unit_amount", "free_over_amount",
          "min_days", "max_days", "tax_category", "accounting_code")


def _serves(option, ship_to):
    country = ship_to.get("country", "").strip().upper()
    region = f"{country}-{ship_to.get('region', '').strip().upper()}"
    return not option.regions or country in option.regions or region in option.regions


def available(account):
    """The active options in the account's currency that serve its address, whatever
    their rule."""
    ship_to = account.shipping_address or account.billing_address
    rows = ShippingOption.objects.filter(
        issuer=account.issuer_id, currency=account.currency, is_active=True)
    return [row for row in rows.order_by("name", "pk") if _serves(row, ship_to)]


def choose(account, ship_to, option=None, weight=None, amount=None):
    """The copy of a shipping option that goes on a draft."""
    row = ShippingOption.objects.filter(
        issuer_id=account.issuer_id, slug=inputs.text(option, "option"), is_active=True).first()
    if row is None:
        raise BillingError("not_found", "Shipping option not found")
    if row.currency != account.currency:
        raise BillingError("invalid_field", "This shipping option is in another currency")
    if not _serves(row, ship_to):
        raise BillingError("invalid_field", "This shipping option does not serve that address")
    if (weight is not None) != (row.rule == "weight"):
        raise BillingError("invalid_field", "weight is for an option priced by weight, which needs it")
    if (amount is not None) != (row.rule == "quoted"):
        raise BillingError("invalid_field", "amount is for a quoted option, which needs it")
    copy = {"option": row.slug, **{name: getattr(row, name) for name in COPIED}}
    if weight is not None:
        copy["weight"] = str(inputs.decimal(weight, "weight"))
    if amount is not None:
        copy["amount"], copy["unit_amount"] = inputs.amount(amount), 0
    return copy


def charged(name=None, amount=None, accounting_code=""):
    """The same copy for what an imported bill charged. It comes from no option."""
    return {"option": "", "name": inputs.text(name, "name"), "speed": "", "description": "",
            "rule": "quoted", "amount": inputs.amount(amount), "unit_amount": 0,
            "free_over_amount": None, "min_days": None, "max_days": None, "tax_category": "",
            "accounting_code": accounting_code}


def line(copy, lines, position):
    """The shipping line of a draft, priced from its copy of the option."""
    units = Decimal(copy.get("weight", 0))
    if copy["rule"] == "quantity":
        units = sum((row.quantity for row in lines if row.kind == "item"), Decimal(0))
    row = InvoiceLine(
        position=position, kind=pricing.SHIPPING, description=copy["name"], quantity="1",
        unit_amount=copy["amount"] + pricing.line_amount(units, copy["unit_amount"]),
        tax_category=copy["tax_category"],
        accounting_code=copy.get("accounting_code", ""))    # an older draft has none
    inputs.clean(row)
    return row
