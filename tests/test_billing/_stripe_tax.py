"""Stripe Tax for the stand-in, with the shapes and the refusals seen in Stripe's sandbox.

    tax = TaxStandIn()
    api = StripeApi(KEY, transport=tax.stripe)

`tax.transactions` is what Stripe holds. `tax.clock` moves its time, `tax.has_head_office`
and `tax.registered` are its settings. The rates are made up to be easy to check.
"""
import re
import time
from decimal import ROUND_HALF_UP, Decimal

from tests.test_billing._stripe_stand_in import PAGING, StandIn, StripeError, new_id, page

GOODS, SOFTWARE, SHIPPING = "txcd_99999999", "txcd_10103001", "txcd_92010001"
STATES = {"78701": "TX", "90012": "CA", "98104": "WA", "97204": "OR"}     # by postal code
# What each place takes, from the state down: level, name, percent. None is no tax there.
PLACES = {
    "TX": [("state", "Texas", "6.25"), ("county", "Travis", None), ("city", "Austin (Travis)", "1.0"),
           ("district", "Austin Metropolitan Transit Authority", "1.0")],
    # The same district twice, as Stripe has it: both rates count.
    "CA": [("state", "California", "6.0"), ("county", "Sacramento", "1.25"), ("city", "Los Angeles", None),
           ("district", "Los Angeles County Metro Transportation Authority", "0.5"),
           ("district", "Los Angeles County Metro Transportation Authority", "0.5")],
    "WA": [("state", "Washington", "6.5"), ("county", "King", "3.85")],
    "OR": [("state", "Oregon", None), ("county", "Multnomah", None)],
    "GB": [("country", "United Kingdom", "20.0")],
    "DE": [("country", "Germany", "19.0")],
}
EXEMPT = {("CA", SOFTWARE), ("CA", SHIPPING)}
BASIS = {("TX", SOFTWARE): Decimal("0.8")}       # the part of a price that is taxed
NUMBERS = {"gb_vat": r"GB\d{9}(\d{3})?", "eu_vat": r"[A-Z]{2}[0-9A-Z]{8,12}"}
ADDRESS = tuple(f"[address][{name}]" for name in ("line1", "line2", "city", "state", "postal_code", "country"))
CALCULATION = (
    "currency", *(f"customer_details{name}" for name in ADDRESS), "customer_details[address_source]",
    "customer_details[tax_ids][][type]", "customer_details[tax_ids][][value]",
    "customer_details[taxability_override]", *(f"ship_from_details{name}" for name in ADDRESS),
    *(f"line_items[][{name}]" for name in ("reference", "amount", "tax_code", "tax_behavior")),
    *(f"shipping_cost[{name}]" for name in ("amount", "tax_code", "tax_behavior")))
REVERSAL = (
    "mode", "original_transaction", "reference",
    *(f"line_items[][{name}]" for name in ("original_line_item", "reference", "amount", "amount_tax")),
    "shipping_cost[amount]", "shipping_cost[amount_tax]")


def _whole(value):
    return int(Decimal(value).quantize(Decimal(1), ROUND_HALF_UP))


def _share(total, weights):
    """`total` over the weights. Of equal ones the last gets the odd cent, as at Stripe. Billing gives
    it to the first."""
    whole = sum(weights) or 1
    exact = [Decimal(total) * weight / whole for weight in weights]
    shares = [int(share) for share in exact]
    for index in sorted(range(len(exact)), key=lambda i: (shares[i] - exact[i], -i))[:total - sum(shares)]:
        shares[index] += 1
    return shares


def _amount(params, name, sign=1):
    """A whole number as Stripe reads it: from 0 up, and in a reversal from 0 down."""
    try:
        value = int(params["amount" if name.endswith("[amount]") else "amount_tax"])
    except ValueError:
        raise StripeError(400, "Invalid integer", code="parameter_invalid_integer", param=name)
    if value * sign < 0:
        if sign > 0:
            raise StripeError(400, "Invalid non-negative integer", param=name)
        raise StripeError(400, f"This value must be less than or equal to 0 (it currently is '{value}').",
                          code="parameter_invalid_integer", param=name)
    return value


class TaxStandIn:
    def __init__(self):
        self.stripe = StandIn()
        self.has_head_office = True
        self.registered = ["TX", "CA"]
        self.clock = 0              # seconds that Stripe's time is ahead of ours
        self.fee = 0                # a flat fee on the delivery, which is in no line
        self.calculations, self.transactions = {}, []
        route = self.stripe.route
        route("GET tax/settings", self._settings)
        route("GET tax/registrations", self._registrations, (*PAGING, "status"))
        route("POST tax/calculations", self._calculate, CALCULATION)
        route("POST tax/transactions/create_from_calculation", self._record,
              ("calculation", "reference", "posted_at"))
        route("POST tax/transactions/create_reversal", self._reverse, REVERSAL)
        route("GET tax/transactions/{id}", self._read)

    def _now(self):
        return int(time.time()) + self.clock

    def _settings(self, params):
        return {"object": "tax.settings", "livemode": False,
                "head_office": {"address": {"country": "US", "state": "CA"}} if self.has_head_office else None,
                "status": "active" if self.has_head_office else "pending"}

    def _registrations(self, params):
        rows = []
        for place in self.registered:
            country = place if place in ("GB", "DE") else "US"
            options = {"state": place, "type": "state_sales_tax"} if country == "US" else {"type": "standard"}
            rows.append({"id": f"taxreg_{place}", "object": "tax.registration", "status": "active",
                         "country": country, "country_options": {country.lower(): options}})
        return page(rows, params)

    # Calculations

    def _calculate(self, params):
        if not self.has_head_office:
            raise StripeError(400, "You must have a valid head office address to enable automatic tax calculation "
                                   "in test mode. Visit https://dashboard.stripe.com/test/settings/tax to update it.")
        details = params.get("customer_details", {})
        place = self._place(details)
        lines, shipping = self._lines(params), params.get("shipping_cost")
        for index, number in enumerate(details.get("tax_ids", [])):
            if not re.fullmatch(NUMBERS[number["type"]], number["value"]):
                raise StripeError(400, f"Invalid value for {number['type']}.", code="tax_id_invalid",
                                  param=f"customer_details[tax_ids][{index}][value]")
        rows = [self._row(place, details, line, [line["amount"]]) for line in lines]
        if shipping:
            shipping = {**shipping, "amount": _amount(shipping, "shipping_cost[amount]"),
                        "tax_code": shipping.get("tax_code", SHIPPING)}
            if not shipping["tax_code"].startswith("txcd_9201"):
                raise StripeError(400, f"The tax code {shipping['tax_code']} is not for shipping.",
                                  param="shipping_cost[tax_code]")
            # It goes with the goods: one row for each of them, for each place.
            goods = [line["amount"] for line in lines if line["tax_code"] == GOODS and line["amount"]]
            rows.append(self._row(place, details, shipping, _share(shipping["amount"], goods or [1])))
        self._tax(rows)
        made = {
            "id": new_id("taxcalc"), "object": "tax.calculation", "currency": params["currency"],
            "customer_details": details, "tax_date": self._now(), "livemode": False,
            "tax_amount_exclusive": sum(row["amount_tax"] for row in rows) + self.fee, "tax_amount_inclusive": 0,
            "line_items": {"object": "list", "has_more": False, "data": [
                {"id": new_id("tax_li"), "object": "tax.calculation_line_item", **row} for row in rows[:len(lines)]]},
            "shipping_cost": rows[-1] if shipping else None}
        self.calculations[made["id"]] = made
        return self._shown(made, params.get("expand", []))

    def _shown(self, made, expand):
        """Without `expand` there are no lines, and no line has its rates."""
        def row(values, wanted):
            return {name: value for name, value in values.items() if name != "tax_breakdown" or wanted}
        shown = dict(made, line_items=None)
        if any(name.startswith("line_items") for name in expand):
            shown["line_items"] = dict(made["line_items"], data=[
                row(line, "line_items.data.tax_breakdown" in expand) for line in made["line_items"]["data"]])
        if made["shipping_cost"]:
            shown["shipping_cost"] = row(made["shipping_cost"], "shipping_cost.tax_breakdown" in expand)
        return shown

    def _place(self, details):
        address, where = details.get("address", {}), "customer_details[address]"
        if address and "address_source" not in details:
            raise StripeError(400, "You must provide an `address_source` when providing `address` in the "
                                   "`customer_details`.", param="customer_details[address_source]")
        country = address.get("country", "").upper()
        if not re.fullmatch("[A-Z]{2}", country):
            raise StripeError(400, f"Country '{country}' is unknown.", param=f"{where}[country]")
        if country != "US":
            if country not in PLACES:
                raise StripeError(400, "Tax calculation failed.", code="failed_tax_calculation", param=where)
            return country
        if "postal_code" not in address:
            raise StripeError(400, "For addresses with country=US, you must provide `postal_code`.",
                              param=f"{where}[postal_code]")
        if address["postal_code"] not in STATES:
            raise StripeError(400, "We could not determine the customer's tax location based on the provided "
                                   "customer address.", code="customer_tax_location_invalid", param=where)
        return STATES[address["postal_code"]]       # whatever the state in the address is

    def _lines(self, params):
        lines, seen = params.get("line_items", []), set()
        if not lines:
            raise StripeError(400, "Missing required param: line_items.", code="parameter_missing",
                              param="line_items")
        if len(lines) > 100:
            raise StripeError(400, "Array line_items exceeded maximum 100 allowed elements.", param="line_items")
        for index, line in enumerate(lines):
            name = f"line_items[{index}]"
            assert line.get("tax_behavior") == "exclusive", "without it Stripe goes by the currency"
            if line["reference"] in seen:
                raise StripeError(400, "Each line item must have a unique `reference`.", param=f"{name}[reference]")
            seen.add(line["reference"])
            if line.get("tax_code") not in (GOODS, SOFTWARE):
                raise StripeError(400, f"Invalid tax code `{line.get('tax_code')}`.", param=f"{name}[tax_code]")
            line["amount"] = _amount(line, f"{name}[amount]")
        return lines

    def _row(self, place, details, line, shares):
        """A line with its rates and no tax yet: a row for each place, and for each of `shares`."""
        country = place if place in ("GB", "DE") else "US"
        word, basis = self._word(place, details, line["tax_code"])
        breakdown = []
        for level, name, percent in PLACES[place]:
            taxed = percent is not None and basis is not None
            for share in shares if taxed else [0]:
                breakdown.append({
                    "amount": 0, "sourcing": "destination", "taxable_amount": _whole(share * (basis or 0)),
                    "taxability_reason": "not_subject_to_tax" if percent is None else word,
                    "jurisdiction": {"country": country, "display_name": name, "level": level,
                                     "state": place if country == "US" else None},
                    "tax_rate_details": {
                        "display_name": "Sales Tax" if country == "US" else "Value added tax (VAT)",
                        "percentage_decimal": percent, "tax_type": "sales_tax"} if taxed else None})
        return {"amount": line["amount"], "amount_tax": 0, "tax_behavior": "exclusive",
                "tax_code": line["tax_code"], "reference": line.get("reference"), "tax_breakdown": breakdown}

    def _word(self, place, details, code):
        """The reason, and the part of the price that is taxed. None is no tax."""
        if place not in self.registered:
            return "not_collecting", None
        if details.get("taxability_override") == "customer_exempt":
            return "customer_exempt", None
        if details.get("tax_ids") and place in ("GB", "DE"):
            return "reverse_charge", None
        if (place, code) in EXEMPT:
            return "product_exempt", None
        basis = BASIS.get((place, code))
        return ("taxable_basis_reduced", basis) if basis else ("standard_rated", 1)

    def _tax(self, rows):
        """Rounded once for each reason, over all lines and shipping, then shared out."""
        for word in ("standard_rated", "taxable_basis_reduced"):
            taxed = [[row for row in line["tax_breakdown"] if row["taxability_reason"] == word] for line in rows]
            exact = [[Decimal(row["tax_rate_details"]["percentage_decimal"]) * row["taxable_amount"] / 100
                      for row in one] for one in taxed]
            weights = [sum(one) for one in exact]
            for line, places, parts, tax in zip(rows, taxed, exact, _share(_whole(sum(weights)), weights)):
                line["amount_tax"] += tax
                for row, share in zip(places, _share(tax, parts)):
                    row["amount"] = share

    # Records

    def _find(self, ref):
        return next((row for row in self.transactions if row["id"] == ref), None)

    def _read(self, params, ref):
        row = self._find(ref)
        if row is None:
            raise StripeError(404, f"No such tax transaction: '{ref}'", code="resource_missing", param="transaction")
        return row

    def _check_reference(self, reference):
        for row in self.transactions:
            if row["reference"] == reference:
                raise StripeError(400, f"You have already created a tax transaction {row['id']} with the reference "
                                       f"'{reference}'. `reference` must be unique across all tax transactions.",
                                  param="reference")

    def _keep(self, kind, reference, posted_at, lines, shipping, **values):
        self.transactions.append({
            "id": new_id("tax"), "object": "tax.transaction", "type": kind, "reference": reference,
            "posted_at": posted_at, "livemode": False, "created": self._now(), "reversal": None,
            "shipping_cost": shipping, "line_items": {"object": "list", "has_more": False, "data": lines}, **values})
        return self.transactions[-1]

    def _record(self, params):
        made = self.calculations.get(params["calculation"])
        if made is None:
            raise StripeError(400, f"No such calculation: '{params['calculation']}'", code="resource_missing",
                              param="calculation")
        for row in self.transactions:
            if row.get("calculation") == made["id"]:
                raise StripeError(400, f"You already created tax transaction {row['id']} from tax calculation "
                                       f"{made['id']}.", param="calculation")
        self._check_reference(params["reference"])
        posted_at = int(params.get("posted_at", self._now()))
        if not made["tax_date"] <= posted_at <= self._now():
            raise StripeError(400, f"The field `posted_at` must be between {made['tax_date']} (the calculation "
                                   "`tax_date`) and now.", param="posted_at")
        return self._keep("transaction", params["reference"], posted_at, made["line_items"]["data"],
                          made["shipping_cost"], calculation=made["id"])

    def _left(self, sale):
        """{line id, or None for shipping: [amount, tax]} that is not reversed yet."""
        left = {line["id"]: [line["amount"], line["amount_tax"]] for line in sale["line_items"]["data"]}
        if sale["shipping_cost"]:
            left[None] = [sale["shipping_cost"]["amount"], sale["shipping_cost"]["amount_tax"]]
        for row in self._reversals(sale):
            for line in [*row["line_items"]["data"], *filter(None, [row["shipping_cost"]])]:
                found = left[line.get("original_line_item")]
                found[0] += line["amount"]
                found[1] += line["amount_tax"]
        return left

    def _reversals(self, sale):
        return [row for row in self.transactions
                if row["reversal"] == {"original_transaction": sale["id"]}]

    def _reverse(self, params):
        self._check_reference(params["reference"])
        sale = self._find(params["original_transaction"])
        if sale is None or sale["type"] != "transaction":
            raise StripeError(400, f"No such tax transaction: '{params['original_transaction']}'",
                              code="resource_missing", param="original_transaction")
        left, before = self._left(sale), self._reversals(sale)
        if params["mode"] == "full":
            if before:
                raise StripeError(400, f"You can't reverse the sale transaction '{sale['id']}' because it has been "
                                       "reversed, fully or in part.", param="original_transaction")
            lines = [{"original_line_item": key, "amount": -net, "amount_tax": -tax}
                     for key, (net, tax) in left.items()]
        else:
            lines = [dict(line, amount=_amount(line, f"line_items[{index}][amount]", -1),
                          amount_tax=_amount(line, f"line_items[{index}][amount_tax]", -1))
                     for index, line in enumerate(params.get("line_items", []))]
            if "shipping_cost" in params:
                lines.append({"original_line_item": None,
                              "amount": _amount(params["shipping_cost"], "shipping_cost[amount]", -1),
                              "amount_tax": _amount(params["shipping_cost"], "shipping_cost[amount_tax]", -1)})
            for index, line in enumerate(lines):
                for name, rest in zip(("amount", "amount_tax"), left[line["original_line_item"]]):
                    if -line[name] > rest:
                        raise StripeError(400, f"The refund `{name}` ('{-line[name]}') is greater than the remaining "
                                               f"unrefunded amount ('{rest}')", param=f"line_items[{index}][{name}]")
        return self._keep(
            "reversal", params["reference"], self._now(),
            [line for line in lines if line["original_line_item"]],
            next((line for line in lines if line["original_line_item"] is None), None),
            reversal={"original_transaction": sale["id"]})
