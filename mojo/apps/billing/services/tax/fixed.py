"""Tax with rates the business typed in itself. It calls nobody and records nothing."""
from decimal import Decimal

from objict import objict

from mojo.helpers import dates
from mojo.apps.billing.services import pricing
from .base import TaxProvider, line_tax, region_of


class FixedTax(TaxProvider):
    is_remote = False

    def _rate(self, region, category):
        """The most exact row: a region before its country, then a category before any."""
        for place in (region, region[:2]):
            for kind in (category, ""):
                for row in self.rates:
                    if (row["region"], row.get("category", "")) == (place, kind):
                        return row
        return None

    def _line(self, part, line, region):
        row = self._rate(region, line.category)
        if row is None:
            return line_tax(line.ref, reason="not_registered")
        percent = Decimal(row["percent"])
        reason = "" if percent else row["zero_reason"]
        if part.is_exempt:
            reason = reason or "customer_exempt"
        elif row.get("reverse_charge") and part.tax_number:
            reason = reason or "reverse_charge"
        return line_tax(line.ref, taxable=line.amount if reason in ("", "zero_rated") else 0,
                        name=row["name"], percent=0 if reason else percent, reason=reason)

    def _calculate(self, part):
        region = region_of(part.address)
        lines = [self._line(part, line, region) for line in part.lines]
        rates = {}
        for line in lines:
            if not line.reason:
                rates.setdefault((line.name, line.percent), []).append(line)
        for (_, percent), taxed in rates.items():       # rounded once for each rate
            amounts = [line.taxable for line in taxed]
            tax = pricing.ratio(sum(amounts), int(Decimal(percent) * 10000), 1000000)
            for line, share in zip(taxed, pricing.split(tax, amounts)):
                line.tax = share
                line.reason = "" if share else "too_small"
        return objict(ref="", at=dates.utcnow(), region=region, lines=lines)

    def _registrations(self):
        return sorted({row["region"] for row in self.rates})
