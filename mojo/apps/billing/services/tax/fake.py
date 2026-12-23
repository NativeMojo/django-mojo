"""A tax service that reports to nobody, for tests and for trying billing out.

It works out tax with the business's own rates, as `fixed` does. Its records are in
Redis for a week, next to the fake payments of the same keys."""
import datetime
import secrets

from objict import objict

from mojo.helpers import dates
from mojo.apps.billing.services.providers.fake import Sandbox
from .base import HELD, TaxProblem, TaxUnavailable
from .fixed import FixedTax


class TaxSandbox(Sandbox):
    """`TaxSandbox(row.account_ref)`: what the service stores, and what a test can make
    happen. `fail_next(name, how)` is for one call: `timeout_before`, `timeout_after` or a
    word of HELD. The names are `calculate`, `record`, `reverse` and `registrations`."""

    def set_down(self, is_down=True):
        """No call gets an answer, until it is up again."""
        if is_down:
            self.redis.set(f"{self.key}:tax_down", 1, ex=86400)
        else:
            self.redis.delete(f"{self.key}:tax_down")

    def is_down(self):
        return bool(self.redis.exists(f"{self.key}:tax_down"))

    def records(self):
        """Every sale and reversal, oldest first. The amounts of a reversal are negative."""
        return self.all("tax_records")

    def left(self, sale):
        """{line: [net, tax]} that is not reversed yet."""
        left = {}
        for row in self.records():
            if sale.ref in (row.ref, row.sale_ref):
                for line in row.lines:
                    found = left.setdefault(line.key, [0, 0])
                    found[0] += line.net
                    found[1] += line.tax
        return left


class FakeTax(FixedTax):
    is_remote = True

    def __init__(self, **values):
        super().__init__(**values)
        self.sandbox = TaxSandbox(self.row.account_ref)

    def _play(self, name, work, *args):
        self.sandbox.note_call(name)
        how = "timeout_before" if self.sandbox.is_down() else self.sandbox.failure(name)
        if how == "timeout_before":
            raise TaxUnavailable()
        if how in HELD:
            raise TaxProblem(how, "Told to fail")
        with self.sandbox.lock():
            answer = work(*args)
        if how == "timeout_after":
            raise TaxUnavailable()
        return answer

    def _calculate(self, part):
        return self._play("calculate", self._new_calculation, part)

    def _new_calculation(self, part):
        answer = super()._calculate(part)
        answer.ref = f"ftaxcalc_{secrets.token_hex(12)}"
        rows = []
        for line, asked in zip(answer.lines, part.lines):
            if not asked.is_shipping:       # named by what it is, not by a reference
                line.line_ref = f"ftaxli_{secrets.token_hex(7)}"
            rows.append({"key": line.line_ref or "shipping", "net": asked.amount, "tax": line.tax})
        self.sandbox.put("tax_calculations", answer.ref, {
            "ref": answer.ref, "at": answer.at.isoformat(), "lines": rows})
        return answer

    def _record(self, reference, calculation_ref, posted_at):
        return self._play("record", self._new_sale, reference, calculation_ref, posted_at)

    def _new_sale(self, reference, calculation_ref, posted_at):
        found = self.sandbox.find("tax_records", reference=reference)
        if found is not None:
            return found.ref
        calculation = self.sandbox.find("tax_calculations", ref=calculation_ref)
        if calculation is None or posted_at < datetime.datetime.fromisoformat(calculation.at):
            raise TaxProblem("refused", "No such calculation, or it is newer than the sale")
        if self.sandbox.find("tax_records", calculation_ref=calculation_ref):
            raise TaxProblem("refused", "This calculation was recorded before")
        return self._store(
            reference, posted_at, calculation.lines, calculation_ref=calculation_ref).ref

    def _reverse(self, reference, sale_ref, lines):
        return self._play("reverse", self._new_reversal, reference, sale_ref, lines)

    def _new_reversal(self, reference, sale_ref, lines):
        found = self.sandbox.find("tax_records", reference=reference)
        if found is None:
            sale = self.sandbox.find("tax_records", ref=sale_ref)
            if sale is None:
                raise TaxProblem("refused", "No such sale")
            found = self._store(
                reference, dates.utcnow(), self._taken(sale, lines), sale_ref=sale.ref)
        return objict(ref=found.ref, posted_at=datetime.datetime.fromisoformat(found.posted_at))

    def _taken(self, sale, lines):
        left = self.sandbox.left(sale)
        if lines is None:
            if any(left[line.key] != [line.net, line.tax] for line in sale.lines):
                raise TaxProblem("refused", "A part of this sale was reversed before")
            return [{"key": line.key, "net": -line.net, "tax": -line.tax} for line in sale.lines]
        rows = []
        for line in lines:
            key = "shipping" if line.is_shipping else line.line_ref
            net, tax = left.get(key, (0, 0))
            if line.net > net or line.tax > tax:
                raise TaxProblem("refused", "More than is left on this line")
            rows.append({"key": key, "net": -line.net, "tax": -line.tax})
        return rows

    def _store(self, reference, posted_at, lines, calculation_ref="", sale_ref=""):
        ref = f"ftax_{secrets.token_hex(12)}"
        return objict.fromdict(self.sandbox.put("tax_records", ref, {
            "ref": ref, "reference": reference, "calculation_ref": calculation_ref,
            "sale_ref": sale_ref, "posted_at": posted_at.isoformat(), "lines": lines,
            "created": dates.utcnow().isoformat()}))

    def _registrations(self):
        return self._play("registrations", super()._registrations)
