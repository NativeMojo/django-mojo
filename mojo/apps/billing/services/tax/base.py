"""What billing asks of a tax service.

A remote service is never called inside a database transaction. `TaxUnavailable`
means that nobody knows, so try again later. `TaxProblem` means that a person must
fix something first. A service's own words stay in its module.

A `part` is what goes to one place: `currency`, `address`, `ships_from`, `is_goods`,
`is_exempt`, `tax_number` (empty unless staff confirmed it) and `lines`, each with
`ref`, `amount`, `category` and `is_shipping`. No line has an amount of 0, and one
at most is shipping.
"""
from decimal import Decimal

from django.db import connection
from objict import objict

from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.services import inputs

# Why a line has no tax. `nontaxable` and `no_amount` are lines no service is asked about.
REASONS = ("not_registered", "not_supported", "no_tax_here", "nontaxable", "product_exempt",
           "customer_exempt", "reverse_charge", "zero_rated", "too_small", "no_amount")
WAITING = {
    "no_answer": "The tax service did not answer. Try again later.",
    "not_set_up": "The tax service is not set up",
}
HELD = {
    "address_incomplete": "The address is not complete enough to work out the tax",
    "address_unknown": "The tax service does not know this address",
    "place_mismatch": "The state and the postal code of the address do not belong together",
    "category_missing": "A line has no tax category",
    "category_unknown": "The tax service does not know the tax category of a line",
    "tax_number_invalid": "The customer's tax number does not have the right form",
    "refused": "The tax service refused the request",
}


class TaxUnavailable(BillingError):
    """`problem` is one of WAITING."""

    def __init__(self, problem="no_answer"):
        super().__init__("tax_unavailable", WAITING[problem])
        self.problem = problem


class TaxProblem(BillingError):
    """`problem` is one of HELD. `detail` is what the service said, for staff only."""

    def __init__(self, problem, detail=""):
        super().__init__("tax_problem", HELD[problem])
        self.problem = problem
        self.detail = detail


def region_of(address):
    """`XX-YY`, or the country alone when its region is not a short code. Empty when the
    country is not a code either."""
    country = (address.get("country") or "").strip().upper()
    region = f"{country}-{(address.get('region') or '').strip().upper()}"
    return next((code for code in (region, country) if inputs.REGION.fullmatch(code)), "")


def percent_text(value):
    """`8.25`, `20` or `0`, with at most four decimals."""
    return f"{round(Decimal(value), 4).normalize():f}"


def line_tax(ref, tax=0, taxable=0, name="", percent=0, reason="", line_ref=""):
    """The answer for one line. `reason` is one of REASONS when there is no tax."""
    return objict(ref=ref, tax=tax, taxable=taxable, name=name, percent=percent_text(percent),
                  reason=reason, line_ref=line_ref)


class TaxProvider:
    is_remote = True
    needs_category = False
    max_lines = None            # in one part, without the shipping line

    def __init__(self, rates=(), row=None, transport=None):
        self.rates = rates
        self.row = row          # the BillingProvider whose key it uses

    def _check(self):
        if self.is_remote and connection.in_atomic_block:
            raise RuntimeError("A tax service was called inside a database transaction")

    def calculate(self, part):
        """`ref`, `at` (when it was worked out), `region` and `lines`, one `line_tax` for
        each line in the same order. `ref` and `line_ref` are what `record` and `reverse`
        take. A shipping line may have no `line_ref`."""
        self._check()
        return self._calculate(part)

    def record(self, reference, calculation_ref, posted_at):
        """Report a sale. Its reference there. The same `reference` never makes a second
        one. `posted_at` is never before the calculation's own `at`."""
        self._check()
        return self._record(reference, calculation_ref, posted_at)

    def reverse(self, reference, sale_ref, lines=None):
        """Take a recorded sale back. The reversal's `ref`, and `posted_at`, the moment the
        service counts it from. The same `reference` never makes a second one. `lines` have
        `line_ref`, `is_shipping`, `net` and `tax`, all zero or more. None reverses a whole
        sale that has no reversal yet."""
        self._check()
        return self._reverse(reference, sale_ref, lines)

    def registrations(self):
        """The regions where the business collects tax."""
        self._check()
        return self._registrations()

    def _calculate(self, part):
        raise NotImplementedError

    def _record(self, reference, calculation_ref, posted_at):
        raise NotImplementedError

    def _reverse(self, reference, sale_ref, lines):
        raise NotImplementedError

    def _registrations(self):
        raise NotImplementedError
