"""Stripe Tax: https://docs.stripe.com/tax/custom

A recorded sale is in Stripe's tax reports. A Stripe payment must never carry the tax or
its calculation as well: Stripe would report that sale twice.
"""
import datetime
import re
from decimal import Decimal

from objict import objict

from mojo.apps.billing.services.stripe_api import StripeApi, StripeRefused, StripeUnavailable
from .base import TaxProblem, TaxProvider, TaxUnavailable, line_tax, region_of

GOODS = "txcd_99999999"         # general, tangible goods
EU = set("AT BE BG CY CZ DE DK EE EL ES FI FR HR HU IE IT LT LU LV MT NL PL PT RO SE SI SK".split())
# Why Stripe takes no tax, in our words. Every other word is a rate that came to nothing.
REASONS = {
    "not_collecting": "not_registered",
    "product_exempt_holiday": "product_exempt",
    "portion_product_exempt": "product_exempt",
    **{word: word for word in (
        "product_exempt", "not_supported", "customer_exempt", "reverse_charge", "zero_rated")},
}
MADE_BEFORE = re.compile(r"already created (?:a )?tax transaction (tax_\w+)")


def _moment(seconds):
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc)


def _address(address):
    return {"line1": address.get("line1") or None, "line2": address.get("line2") or None,
            "city": address.get("city") or None, "state": address.get("region") or None,
            "postal_code": address.get("postal_code") or None, "country": address.get("country")}


def _tax_ids(number):
    number = number.replace(" ", "").upper()
    kind = "gb_vat" if number[:2] == "GB" else "eu_vat" if number[:2] in EU else None
    return [{"type": kind, "value": number}] if kind else []


def _taxable(amount, rows):
    """The part of a line that is taxed. Each place has a row with the same amount. Only
    shipping can have several for one place, each with a share, when it goes with several
    goods. A district can really be there twice, each time with the full amount."""
    levels = [sum(row["taxable_amount"] for row in rows if row["jurisdiction"]["level"] == level)
              for level in ("country", "state", "county", "city")]
    return min(amount, max(levels) or max(row["taxable_amount"] for row in rows))


def _percent(taxable, rows):
    """All rates together. Each row counts by its share of what is taxed."""
    tax = sum(Decimal(row["tax_rate_details"]["percentage_decimal"]) * row["taxable_amount"]
              for row in rows if row["tax_rate_details"])
    return tax / taxable if taxable else 0


def _reason(rows):
    """The state or the country comes first. A place without such a tax says nothing."""
    words = [row["taxability_reason"] for row in rows
             if row["taxability_reason"] != "not_subject_to_tax"]
    return REASONS.get(words[0], "too_small") if words else "no_tax_here"


class StripeTax(TaxProvider):
    needs_category = True
    max_lines = 100

    def __init__(self, **values):
        super().__init__(**values)
        self.api = StripeApi(self.row.get_secret("api_key"), transport=values.get("transport"))

    def _call(self, call, path, **params):
        try:
            return call(path, **params)
        except StripeUnavailable as err:
            raise TaxUnavailable("not_set_up" if err.status in (401, 403) else "no_answer")

    def _read(self, call, path, **params):
        try:
            return self._call(call, path, **params)
        except StripeRefused as err:
            raise TaxProblem("refused", err.message)

    def _all(self, path, **params):
        return list(self.api.pages(path, **params))

    def _calculate(self, part):
        self._check_address(part.address)
        lines = [line for line in part.lines if not line.is_shipping]
        shipping = next((line for line in part.lines if line.is_shipping), None)
        details = {
            "address": _address(part.address), "tax_ids": _tax_ids(part.tax_number),
            "address_source": "shipping" if part.is_goods else "billing"}
        if part.is_exempt:
            details["taxability_override"] = "customer_exempt"
        params = {
            "currency": part.currency.lower(), "customer_details": details,
            "line_items": [{"reference": str(line.ref), "amount": line.amount,
                            "tax_code": line.category, "tax_behavior": "exclusive"}
                           for line in lines],
            "expand": ["line_items.data.tax_breakdown"]}
        if part.is_goods and part.ships_from:
            params["ship_from_details"] = {"address": _address(part.ships_from)}
        if shipping:
            params["shipping_cost"] = {
                "amount": shipping.amount, "tax_code": shipping.category or None,
                "tax_behavior": "exclusive"}
            params["expand"].append("shipping_cost.tax_breakdown")
        if not lines:       # Stripe wants one, and taxes the shipping like it
            params["line_items"] = [{"reference": "none", "amount": 0, "tax_code": GOODS,
                                     "tax_behavior": "exclusive"}]
        try:
            found = self._call(self.api.post, "tax/calculations", **params)
        except StripeRefused as err:
            raise self._problem(err)
        rows = {row["reference"]: row for row in found["line_items"]["data"]}
        answers = [self._line(part, line, found["shipping_cost"] if line.is_shipping
                              else rows[str(line.ref)]) for line in part.lines]
        if sum(line.tax for line in answers) != found["tax_amount_exclusive"]:
            raise TaxProblem("refused", "Stripe adds a tax that belongs to none of the lines")
        return objict(ref=found["id"], at=_moment(found["tax_date"]),
                      region=region_of(part.address), lines=answers)

    def _check_address(self, address):
        country, region = region_of(address)[:2], (address.get("region") or "").strip()
        if not country or country == "US" and not (
                re.fullmatch(r"[A-Za-z]{2}", region) and address.get("postal_code")):
            raise TaxProblem("address_incomplete")

    def _line(self, part, line, found):
        rows = found["tax_breakdown"]
        region = region_of(part.address)
        for place in (row["jurisdiction"] for row in rows):
            # A postal code of another state gives the tax of that state.
            if len(region) == 5 and place["country"] == region[:2] and place["state"] \
                    and place["state"] != region[3:]:
                raise TaxProblem("place_mismatch")
        taxable = _taxable(line.amount, rows)
        names = dict.fromkeys(row["tax_rate_details"]["display_name"] for row in rows
                              if row["tax_rate_details"])
        return line_tax(
            line.ref, tax=found["amount_tax"], taxable=taxable, name=" + ".join(names)[:64],
            percent=_percent(taxable, rows), reason="" if found["amount_tax"] else _reason(rows),
            line_ref=found.get("id", ""))

    def _problem(self, err):
        """What a refused calculation means."""
        param = err.param or ""
        if err.code == "tax_id_invalid":
            return TaxProblem("tax_number_invalid", err.message)
        if param == "customer_details[address][postal_code]":
            return TaxProblem("address_incomplete", err.message)
        if param.startswith("customer_details[address]"):
            return TaxProblem("address_unknown", err.message)
        if param.endswith("[tax_code]"):
            return TaxProblem("category_unknown", err.message)
        if not err.code and not param and self._read(
                self.api.get, "tax/settings")["status"] != "active":
            return TaxUnavailable("not_set_up")     # there is no head office yet
        return TaxProblem("refused", err.message)

    def _record(self, reference, calculation_ref, posted_at):
        try:
            found = self._call(
                self.api.post, "tax/transactions/create_from_calculation", reference=reference,
                calculation=calculation_ref, posted_at=int(posted_at.timestamp()))
        except StripeRefused as err:
            if err.param == "posted_at":        # our clock is ahead of Stripe's
                raise TaxUnavailable()
            found = self._made_before(err, reference)
        return found["id"]

    def _reverse(self, reference, sale_ref, lines):
        params = {"mode": "full"} if lines is None else {
            "mode": "partial",
            "line_items": [{"original_line_item": line.line_ref, "reference": line.line_ref,
                            "amount": -line.net, "amount_tax": -line.tax}
                           for line in lines if not line.is_shipping],
            "shipping_cost": next(({"amount": -line.net, "amount_tax": -line.tax}
                                   for line in lines if line.is_shipping), None)}
        try:
            found = self._call(self.api.post, "tax/transactions/create_reversal",
                               reference=reference, original_transaction=sale_ref, **params)
        except StripeRefused as err:
            found = self._made_before(err, reference)
        return objict(ref=found["id"], posted_at=_moment(found["posted_at"]))

    def _made_before(self, err, reference):
        """The record of an earlier try whose answer was lost. A reference works once, for
        ever. An idempotency key would not do: Stripe keeps a refusal under it for a day."""
        named = MADE_BEFORE.search(err.message)
        if named:
            found = self._read(self.api.get, f"tax/transactions/{named[1]}")
            if found["reference"] == reference:
                return found
        raise TaxProblem("refused", err.message)

    def _registrations(self):
        rows = self._read(self._all, "tax/registrations", status="active")
        return sorted({region_of({
            "country": row["country"],
            "region": (row["country_options"].get(row["country"].lower()) or {}).get("state")})
            for row in rows})
