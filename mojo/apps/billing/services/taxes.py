"""The tax of an invoice: worked out on the draft, fixed at issue, given back later.

A draft keeps a fingerprint of the question that was asked: the day, the places, the
amounts and all else that the tax depends on. It can be issued only while the question
is still the same. A tax service is never called inside a transaction, so `issue` and a
void only write a `TaxRecord` of what it must be told. tax_records.py sends those.
"""
import datetime

from django.db import connection, transaction
from django.db.models import F, Q
from objict import objict

from mojo.helpers import dates, logit
from mojo.apps.billing.errors import BillingError, TaxNeeded
from mojo.apps.billing.models import Invoice, InvoiceLine, TaxExemption, TaxRecord
from mojo.apps.billing.services import inputs, ledger, money, pricing, tax
from mojo.apps.billing.services.tax.base import WAITING, TaxProblem, TaxUnavailable, region_of

NONTAXABLE = "nontaxable"       # our own category. No service is asked about it
WARNINGS = ("not_registered", "not_supported")
GOODS = ("item", pricing.SHIPPING)
NO_TAX = {"tax_amount": 0, "taxable_amount": 0, "tax_name": "", "tax_percent": "",
          "zero_tax_reason": "", "tax_part": "", "tax_line_ref": ""}
LINE_FIELDS = [*NO_TAX, "tax_category"]
QUIET = datetime.timedelta(minutes=5)
MAX_DRAFTS = 200


# ---- what is asked ----

def _category(line, issuer):
    """The line of a plan has what that plan has today, any other its own. Without one it
    is the business's, but not for shipping: a tax service knows what shipping is."""
    if line.kind == pricing.SHIPPING:
        return line.tax_category
    source = plan_of(line) or line
    return source.tax_category or issuer.default_tax_category


def plan_of(line):
    """What a line for a period, or for a change of plan, was billed for."""
    return line.plan or line.subscription and line.subscription.plan


def _exemptions(account, day):
    """{region: id} of what counts on this day. The oldest of a region."""
    rows = TaxExemption.objects.filter(
        Q(expires_on=None) | Q(expires_on__gte=day), account=account, is_active=True,
        starts_on__lte=day)
    return {row.region: row.pk for row in rows.order_by("-pk")}


def shown_exemptions(accounts):
    """{account id: the exemptions that count today}, as customers read them."""
    days = {account.pk: account.issuer.local_day() for account in accounts}
    found = {pk: [] for pk in days}
    for row in TaxExemption.objects.filter(account__in=days, is_active=True).order_by("pk"):
        if row.starts_on <= days[row.account_id] <= (row.expires_on or datetime.date.max):
            found[row.account_id].append({
                "region": row.region, "expires_on": row.expires_on and row.expires_on.isoformat()})
    return found


def _same(one, other):
    return {key: value for key, value in one.items() if value} == {
        key: value for key, value in other.items() if value}


def _split(rows, max_lines):
    """At most so many lines in each part, and shipping with the first ones."""
    lines = [line for line in rows if not line.is_shipping]
    size = max_lines or len(lines) or 1
    found = [lines[start:start + size] for start in range(0, len(lines), size)] or [[]]
    found[0] += [line for line in rows if line.is_shipping]
    return [each for each in found if each]


def _parts(invoice, asked, day, max_lines):
    """One calculation is for one place. `asked` are (line kind, line) pairs."""
    issuer, account = invoice.issuer, invoice.account
    places = {"goods": invoice.ship_to or account.shipping_address or account.billing_address,
              "service": account.billing_address or account.shipping_address}
    goods = [line for kind, line in asked if kind in GOODS]
    service = [line for kind, line in asked if kind not in GOODS]
    if goods and _same(places["goods"], places["service"]):
        goods, service = [line for _, line in asked], []
    exemptions, parts = _exemptions(account, day), []
    for name, rows in (("goods", goods), ("service", service)):
        region = region_of(places[name])
        exemption = exemptions.get(region) or exemptions.get(region[:2])
        for number, lines in enumerate(_split(rows, max_lines), 1):
            parts.append(objict(
                key=name if number == 1 else f"{name}-{number}", currency=invoice.currency,
                address=places[name], ships_from=issuer.ships_from, is_goods=name == "goods",
                exemption=exemption, is_exempt=exemption is not None,
                tax_number=account.tax_number if account.tax_number_confirmed else "",
                lines=lines))
    return parts


def question(invoice, lines, day):
    """What the tax of these lines depends on, or None when the business adds none.

    `known` are the lines that no service is asked about, `parts` the calculations, and
    `problem` is what makes asking useless."""
    issuer = invoice.issuer
    if not issuer.tax_provider:
        return None
    service, known, asked = tax.find_class(issuer.tax_provider), {}, []
    for line in lines:
        category = _category(line, issuer)
        if not line.net_amount or category == NONTAXABLE:
            known[line.position] = NONTAXABLE if line.net_amount else "no_amount"
        else:
            asked.append((line.kind, objict(
                ref=line.position, amount=line.net_amount, category=category,
                is_shipping=line.kind == pricing.SHIPPING)))
    parts, problem = _parts(invoice, asked, day, service.max_lines), ""
    if not all(region_of(part.address) for part in parts):
        problem = "address_incomplete"
    elif service.needs_category and not all(
            line.category or line.is_shipping for _, line in asked):
        problem = "category_missing"
    return objict(
        issuer=issuer, mode=invoice.mode, known=known, parts=parts, problem=problem,
        fingerprint=ledger.fingerprint_of(
            "tax", [day, issuer.tax_provider, issuer.tax_rates, known, parts]))


def ask(asked, transport=None):
    """The answer for each part. Raises `TaxUnavailable` or `TaxProblem`."""
    if asked.problem:
        raise TaxProblem(asked.problem)
    if not asked.parts:
        return []
    service, answers = tax.connect(asked.issuer, asked.mode, transport=transport), []
    for part in asked.parts:
        found = service.calculate(part)
        if not all(line.tax or line.reason for line in found.lines):
            raise TaxProblem("refused", "A line has no tax and no reason")
        found.provider = service.row and service.row.pk
        answers.append(found)
    return answers


# ---- the figures on an invoice, not saved ----

def answer(call):
    """Run a call that makes a bill and issues it in one transaction. When that needs its
    tax, the call is rolled back and runs again with the `answered` question. Inside a
    transaction that only works for a business with tax rates of its own."""
    try:
        return call()
    except TaxNeeded as need:
        asked = need.question
        if connection.in_atomic_block and tax.find_class(asked.issuer.tax_provider).is_remote:
            raise
        # The invoice it names is gone. The next one asks the same question.
        return call((asked, ask(asked)))


def _set_tax(invoice, amount):
    invoice.tax_amount = amount
    invoice.total_amount = (invoice.subtotal_amount - invoice.discount_amount
                            + invoice.shipping_amount + amount)


def reset(invoice, lines):
    """No tax, and nobody was asked. It also sets the total."""
    for line in lines:
        for name, value in NO_TAX.items():
            setattr(line, name, value)
    _set_tax(invoice, 0)
    invoice.tax_status = "needed" if invoice.issuer.tax_provider else ""
    invoice.tax_problem = invoice.tax_provider = invoice.tax_fingerprint = ""
    invoice.tax_warning, invoice.tax_tried_at, invoice.tax_facts = False, None, {}


def apply(invoice, lines, asked, answers):
    reset(invoice, lines)
    rows, parts = {line.position: line for line in lines}, []
    for line in lines:
        if plan_of(line):                 # it may have been corrected since
            line.tax_category = plan_of(line).tax_category
    for position, reason in asked.known.items():
        rows[position].zero_tax_reason = reason
    for part, answer in zip(asked.parts, answers):
        for found in answer.lines:
            line = rows[found.ref]
            line.tax_amount, line.taxable_amount = found.tax, found.taxable
            line.tax_name, line.tax_percent = found.name, found.percent
            line.zero_tax_reason = found.reason
            line.tax_part, line.tax_line_ref = part.key, found.line_ref
        parts.append({
            "key": part.key, "region": answer.region, "calculation_ref": answer.ref,
            "calculated_at": answer.at.isoformat(), "provider": answer.provider,
            "exemption": part.exemption})
    _set_tax(invoice, sum(line.tax_amount for line in lines))
    invoice.tax_status, invoice.tax_fingerprint = "ready", asked.fingerprint
    invoice.tax_provider = asked.issuer.tax_provider
    invoice.tax_warning = any(line.zero_tax_reason in WARNINGS for line in lines)
    invoice.tax_facts = {"parts": parts}


def set_problem(invoice, asked, problem):
    """It changes no figure. A held draft is not asked about again until its question
    changes."""
    invoice.tax_status = "waiting" if problem in WAITING else "held"
    invoice.tax_problem, invoice.tax_fingerprint = problem, asked.fingerprint


def is_taxed(line):
    """It has a rate, also when that is 0 or came to nothing."""
    return bool(line.tax_amount or line.taxable_amount and line.tax_name)


def summary(lines):
    """The tax of each name and percent."""
    found = {}
    for line in lines:
        if is_taxed(line):
            row = found.setdefault((line.tax_name, line.tax_percent), {
                "name": line.tax_name, "percent": line.tax_percent, "taxable_amount": 0,
                "amount": 0})
            row["taxable_amount"] += line.taxable_amount
            row["amount"] += line.tax_amount
    return list(found.values())


# ---- a stored draft ----

def _read(invoice):
    """The invoice as it is stored, its lines, and what would be asked now."""
    row = Invoice.objects.select_related("issuer", "account").get(pk=invoice.pk)
    lines = list(row.lines.select_related("plan", "subscription__plan"))
    return row, lines, question(row, lines, row.issuer.local_day())


def _fingerprint(asked):
    return asked and asked.fingerprint


def _is_ready(invoice, asked, must=False):
    """With `must`, one with a warning is not."""
    if asked is None:
        return not invoice.tax_status
    return (invoice.tax_status == "ready" and invoice.tax_fingerprint == asked.fingerprint
            and not (must and invoice.tax_warning))


def _unanswered(invoice):
    """The problem of another draft that just got no answer, or None."""
    return Invoice.objects.filter(
        issuer=invoice.issuer_id, mode=invoice.mode, state="draft", tax_status="waiting",
        tax_tried_at__gte=dates.utcnow() - QUIET).exclude(pk=invoice.pk).values_list(
        "tax_problem", flat=True).first()


def prepare(invoice, must=False, quick=False):
    """Work out the tax of a draft, unless that was done for today and for all that is on
    it now. Returns the draft as it is stored then. Any other invoice is left alone.

    Without an answer the draft is saved as `waiting` or `held`. `must` also asks for a
    held one, and for one with a warning, because the business may have registered since.
    It raises what is wrong. `quick` is for a job with many drafts: when another one just
    got no answer, this one is not asked for.

    Not inside a transaction, unless the business has rates of its own."""
    row, _, asked = _read(invoice)
    if row.state != "draft" or _is_ready(row, asked, must) or (
            not must and row.tax_status == "held" and row.tax_fingerprint == _fingerprint(asked)):
        return row
    answers, error, tried_at = [], None, dates.utcnow()
    problem = _unanswered(row) if quick and asked else None
    if problem:
        tried_at = row.tax_tried_at
    elif asked:
        try:
            answers = ask(asked)
        except (TaxProblem, TaxUnavailable) as err:
            error, problem = err, err.problem
    row = _save(row, asked, answers, problem, tried_at, must)
    if error and must:
        raise error
    return row


@transaction.atomic
def _save(invoice, asked, answers, problem, tried_at, must=False):
    """Save an answer, unless the draft changed since it was asked for. The revision rises
    only with a figure, so whoever saw another total is told to look again."""
    ledger.lock_account(invoice.account_id)
    row, lines, now = _read(invoice)
    if row.state != "draft" or _is_ready(row, now, must) or (
            _fingerprint(now) != _fingerprint(asked)):
        return row
    was = [line.tax_amount for line in lines]
    if problem:
        set_problem(row, asked, problem)
    elif asked:
        apply(row, lines, asked, answers)
    else:
        reset(row, lines)
    row.tax_tried_at = tried_at
    InvoiceLine.objects.bulk_update(lines, LINE_FIELDS)
    if was != [line.tax_amount for line in lines]:
        row.revision += 1
    row.save()
    return row


def retry(issuer):
    """Ask again for the drafts that wait, the longest untried first. Test and live each
    stop at the first one without an answer. Returns whether there was one."""
    stopped = False
    for mode in ("live", "test"):
        rows = Invoice.objects.filter(
            issuer=issuer, mode=mode, state="draft", tax_status="waiting").order_by(
            F("tax_tried_at").asc(nulls_first=True), "pk")
        for row in rows[:MAX_DRAFTS]:
            # First, so a draft that always fails goes to the back of the line.
            Invoice.objects.filter(pk=row.pk).update(tax_tried_at=dates.utcnow())
            try:
                if prepare(row).tax_status == "waiting":
                    stopped = True
                    break
            except Exception:
                logit.exception(f"billing: the tax of invoice {row.pk} could not be worked out")
    return stopped


def unfinished():
    """The ids of the businesses with a draft or a record that waits, or needs a person."""
    drafts = Invoice.objects.filter(state="draft", tax_status__in=("waiting", "held"))
    records = TaxRecord.objects.filter(status__in=("waiting", "failed"))
    return sorted({*drafts.values_list("issuer", flat=True).distinct(),
                   *records.values_list("invoice__issuer", flat=True).distinct()})


# ---- issue, credit and void. The caller has the lock ----

def check(invoice, day, answered=None):
    """Refuse to issue a draft whose tax is not the tax of this day. `answered` is a
    question with its answers, from before this draft was saved."""
    if not invoice.issuer.tax_provider and not invoice.tax_status:
        return
    lines = list(invoice.lines.select_related("plan", "subscription__plan"))
    asked = question(invoice, lines, day)
    if answered and _fingerprint(asked) == answered[0].fingerprint:
        apply(invoice, lines, asked, answered[1])
        InvoiceLine.objects.bulk_update(lines, LINE_FIELDS)
    elif not _is_ready(invoice, asked):
        raise TaxNeeded(invoice, asked)


def freeze(invoice):
    """What an issued invoice keeps about its tax, and the sales to record. The rest of
    what is frozen is on it already."""
    issuer = invoice.issuer
    invoice.issued_by_profile["tax_ids"] = issuer.tax_ids
    invoice.bill_to["tax_number"] = invoice.account.tax_number
    invoice.supplied_on = invoice.supplied_on or invoice.issued_on
    if not invoice.tax_status:
        return
    lines, now = list(invoice.lines.all()), dates.utcnow()
    is_reversed = any(line.zero_tax_reason == "reverse_charge" for line in lines)
    invoice.tax_facts.update(
        notes=[issuer.reverse_charge_note] if is_reversed and issuer.reverse_charge_note else [],
        converted=_converted(invoice, lines))
    TaxRecord.objects.bulk_create([
        TaxRecord(
            invoice=invoice, provider_id=part["provider"], part=part["key"], kind="sale",
            reference=f"{invoice.uuid}-{part['key']}", calculation_ref=part["calculation_ref"],
            posted_at=max(now, datetime.datetime.fromisoformat(part["calculated_at"])))
        for part in invoice.tax_facts["parts"] if part["calculation_ref"]])


def _converted(invoice, lines):
    """The tax of a country in its own currency, where it wants that on the bill."""
    countries = {part["key"]: part["region"][:2] for part in invoice.tax_facts["parts"]}
    found = []
    for rate in invoice.issuer.tax_exchange_rates:
        amount = sum(line.tax_amount for line in lines
                     if countries.get(line.tax_part) == rate["country"])
        if amount and rate["from"] == invoice.currency:
            found.append({
                "country": rate["country"], "currency": rate["to"], "rate": rate["rate"],
                "amount": money.convert(amount, rate["from"], rate["to"], rate["rate"])})
    return found


def reversals(invoice, note=None):
    """Give back the tax of a credit note, or of a void invoice: one record for each sale
    that it takes from."""
    sales = TaxRecord.objects.filter(invoice=invoice, kind="sale")
    if note is not None:
        sales = sales.filter(part__in=note.lines.values("invoice_line__tax_part"))
    TaxRecord.objects.bulk_create([
        TaxRecord(
            invoice=invoice, credit_note=note, provider_id=sale.provider_id, part=sale.part,
            kind="reversal", reference=f"{note.uuid}-{sale.part}" if note
            else f"{invoice.uuid}-{sale.part}-void")
        for sale in sales])


@transaction.atomic
def confirm_number(account, reason=None, key=None, expected_revision=None, request=None):
    """Staff looked the customer's tax number up. From now on it can change the tax."""
    account, event, fingerprint = ledger.begin(
        account.pk, "account.tax_number_confirmed", key, {"reason": reason})
    if event:
        return account
    reason = inputs.text(reason, "reason")
    ledger.check(account, expected_revision)
    if not account.tax_number:
        raise BillingError("wrong_state", "This account has no tax number")
    account.tax_number_confirmed = True
    ledger.save(account)
    ledger.finish(account, "account.tax_number_confirmed", fingerprint, key, request,
                  reason=reason, tax_number=account.tax_number)
    return account
