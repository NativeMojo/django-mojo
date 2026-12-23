"""What every tax service must do, whoever it is.

A driver stands between these checks and one service:

    driver.provider         the TaxProvider object
    driver.goods, .software the categories
    driver.taxed            an address where goods and their shipping have one rate of 8.25%
    driver.exempting        an address where the business collects tax, but not on software
    driver.unregistered     an address where it does not collect tax
    driver.untaxed          an address without any such tax
    driver.vat              an address with 20% VAT, and a number `driver.number` of a business
                            there that accounts for it itself. None when it cannot be tried
    driver.regions          some of the regions where the business collects tax
    driver.problems()       (problem, what is different in the part) pairs
    driver.fail(name)       the next call of this method gets no answer and does nothing
    driver.lose(name)       it does its work, but its answer is lost

They compare the tax of a rate, not of each line: every service shares out the odd cent
in its own way. The checks of records are skipped when the service is not remote.
"""
import datetime
import uuid

from objict import objict

from mojo.helpers import dates

SALE = (("goods", 9333), ("shipping", 1500))


def _part(driver, address, *lines, **values):
    """`lines` are pairs of `goods`, `software` or `shipping`, and an amount."""
    rows = [objict(ref=ref, amount=amount, is_shipping=kind == "shipping",
                   category="" if kind == "shipping" else getattr(driver, kind))
            for ref, (kind, amount) in enumerate(lines, 1)]
    return objict({"currency": "USD", "address": address, "ships_from": {}, "is_goods": True,
                   "is_exempt": False, "tax_number": "", "lines": rows, **values})


def _ask(driver, address, *lines, **values):
    return driver.provider.calculate(_part(driver, address, *lines, **values))


def _figures(answer):
    return [(line.tax, line.taxable, line.percent, line.reason) for line in answer.lines]


def _tax(answer):
    return sum(line.tax for line in answer.lines)


def _error(call, *args):
    from mojo.apps.billing.services.tax.base import TaxProblem, TaxUnavailable
    try:
        call(*args)
    except (TaxProblem, TaxUnavailable) as err:
        return type(err).__name__, err.problem
    return None


def _sold(driver, *lines):
    """A recorded sale: its calculation, and its reference there."""
    answer = _ask(driver, driver.taxed, *(lines or SALE))
    return answer, driver.provider.record(uuid.uuid4().hex, answer.ref, answer.at)


def _back(line, net, tax, is_shipping=False):
    return objict(line_ref=line.line_ref, is_shipping=is_shipping, net=net, tax=tax)


def check_rates(driver):
    from mojo.apps.billing.services.tax.base import region_of
    before = dates.utcnow() - datetime.timedelta(seconds=30)
    answer = _ask(driver, driver.taxed, *SALE)
    assert _tax(answer) == 894, f"8.25% of 10833 is 894: {answer.lines}"
    goods, shipping = answer.lines
    assert abs(goods.tax - 770) <= 1, f"each line has its share: {answer.lines}"
    for line, ref, amount in ((goods, 1, 9333), (shipping, 2, 1500)):
        assert (line.ref, line.taxable, line.percent, line.reason) == (ref, amount, "8.25", ""), f"{line}"
        assert line.name, f"a tax has a name for the bill: {line}"
    assert answer.region == region_of(driver.taxed), f"where: {answer.region}"
    assert before < answer.at <= dates.utcnow() + datetime.timedelta(seconds=30), f"when: {answer.at}"
    remote = driver.provider.is_remote
    assert bool(answer.ref) is remote and bool(goods.line_ref) is remote, \
        f"only a remote service has references: {answer.ref} {goods.line_ref}"


def check_rounding(driver):
    """Once for each rate. Rounded line by line, these would give 24 and 0."""
    answer = _ask(driver, driver.taxed, *[("goods", 100)] * 3)
    assert _tax(answer) == 25 and {line.tax for line in answer.lines} == {8, 9}, f"24.75 is 25: {answer.lines}"
    answer = _ask(driver, driver.taxed, ("goods", 6), ("goods", 6))
    figures = sorted(_figures(answer))
    assert figures == [(0, 6, "8.25", "too_small"), (1, 6, "8.25", "")], f"0.99 is 1, on one of them: {figures}"
    answer = _ask(driver, driver.taxed, *[("goods", 667)] * 3, ("shipping", 667))
    assert _tax(answer) == 220, f"220.11 is 220: {answer.lines}"
    assert {(line.taxable, line.percent) for line in answer.lines} == {(667, "8.25")}, \
        f"shipping that goes with three products is still one amount at one rate: {answer.lines}"


def check_shipping_only(driver):
    answer = _ask(driver, driver.taxed, ("shipping", 1500))
    assert _figures(answer) == [(124, 1500, "8.25", "")], f"the one line, and no other: {answer.lines}"


def check_zero_reasons(driver):
    for why, address, kind, reason in (
            ("not registered there", driver.unregistered, "goods", "not_registered"),
            ("a place without tax", driver.untaxed, "goods", "no_tax_here"),
            ("software is exempt there", driver.exempting, "software", "product_exempt")):
        answer = _ask(driver, address, (kind, 10000))
        assert _figures(answer) == [(0, 0, "0", reason)], f"{why}: {answer.lines}"
    answer = _ask(driver, driver.exempting, ("software", 10000), ("goods", 10000))
    assert [bool(line.tax) for line in answer.lines] == [False, True], f"goods are not: {answer.lines}"


def check_exempt(driver):
    answer = _ask(driver, driver.taxed, *SALE, is_exempt=True)
    assert _figures(answer) == [(0, 0, "0", "customer_exempt")] * 2, f"goods and shipping: {answer.lines}"
    answer = _ask(driver, driver.unregistered, ("goods", 10000), is_exempt=True)
    assert answer.lines[0].reason == "not_registered", f"without a registration it changes nothing: {answer.lines}"


def check_tax_number(driver):
    if driver.vat is None:
        return
    for number, expected in (("", (2000, 10000, "20", "")), (driver.number, (0, 0, "0", "reverse_charge"))):
        answer = _ask(driver, driver.vat, ("software", 10000), is_goods=False, tax_number=number)
        assert _figures(answer) == [expected], f"with the number {number!r}: {answer.lines}"


def check_problems(driver):
    from mojo.apps.billing.services.tax.base import WAITING
    part = _part(driver, driver.taxed, *SALE)
    for problem, changes in driver.problems():
        expected = "TaxUnavailable" if problem in WAITING else "TaxProblem", problem
        found = _error(driver.provider.calculate, objict({**part, **changes}))
        assert found == expected, f"expected {expected}, got {found}"
    assert _tax(driver.provider.calculate(part)) == 894, "and then an ordinary one works"


def check_no_answer(driver):
    provider = driver.provider
    if not provider.is_remote:
        return
    answer, sale = _sold(driver)
    other = _ask(driver, driver.taxed, *SALE)
    calls = {
        "calculate": (_part(driver, driver.taxed, *SALE),),
        "record": (uuid.uuid4().hex, other.ref, other.at),
        "reverse": (uuid.uuid4().hex, sale),
        "registrations": ()}
    for name, args in calls.items():
        driver.fail(name)
        found = _error(getattr(provider, name), *args)
        assert found == ("TaxUnavailable", "no_answer"), f"{name} without an answer: {found}"
        assert getattr(provider, name)(*args), f"{name} works when it is sent again"


def check_registrations(driver):
    found = driver.provider.registrations()
    assert set(driver.regions) <= set(found), f"{driver.regions} are not all in {found}"


def check_record_once(driver):
    provider = driver.provider
    if not provider.is_remote:
        return
    answer, reference = _ask(driver, driver.taxed, *SALE), uuid.uuid4().hex
    refs = {provider.record(reference, answer.ref, answer.at) for _ in range(3)}
    assert len(refs) == 1 and all(refs), f"the same reference must not record a second sale: {refs}"
    assert _error(provider.record, uuid.uuid4().hex, answer.ref, answer.at) == ("TaxProblem", "refused"), \
        "one calculation is one sale"
    other = _ask(driver, driver.taxed, *SALE)
    assert provider.record(reference, other.ref, other.at) in refs, "a reference works once, for ever"
    back = {provider.reverse(f"{reference}-void", *refs).ref for _ in range(2)}
    assert len(back) == 1 and not back & refs, f"nor a second reversal: {back}"
    assert _error(provider.reverse, uuid.uuid4().hex, *refs) == ("TaxProblem", "refused"), \
        "a sale is taken back once"


def check_lost_record(driver):
    provider = driver.provider
    if not provider.is_remote:
        return
    answer, reference = _ask(driver, driver.taxed, *SALE), uuid.uuid4().hex
    driver.lose("record")
    assert _error(provider.record, reference, answer.ref, answer.at) == ("TaxUnavailable", "no_answer"), "lost"
    sale = provider.record(reference, answer.ref, answer.at)
    assert sale and sale == provider.record(reference, answer.ref, answer.at), "the first one is found again"
    assert provider.reverse(uuid.uuid4().hex, sale).ref, "and it is the sale"


def check_lost_reversal(driver):
    provider = driver.provider
    if not provider.is_remote:
        return
    answer, sale = _sold(driver)
    goods, shipping = answer.lines
    lost = uuid.uuid4().hex, sale, [_back(goods, 3111, 257)]
    driver.lose("reverse")
    assert _error(provider.reverse, *lost) == ("TaxUnavailable", "no_answer"), "lost"
    first = provider.reverse(*lost)
    assert provider.reverse(*lost) == first, "found again, with the moment it counts from"
    rest = [_back(goods, 6222, goods.tax - 257), _back(shipping, 1500, shipping.tax, True)]
    assert provider.reverse(uuid.uuid4().hex, sale, rest).ref != first.ref, \
        "it was taken once, so the rest is still there"


def check_partial_then_rest(driver):
    provider = driver.provider
    if not provider.is_remote:
        return
    answer, sale = _sold(driver)
    goods, shipping = answer.lines
    refs = [provider.reverse(uuid.uuid4().hex, sale, lines).ref for lines in (
        [_back(goods, 3111, 257)],
        [_back(shipping, 500, 41, True)],
        [_back(goods, 6222, goods.tax - 257), _back(shipping, 1000, shipping.tax - 41, True)])]
    assert len(set(refs)) == 3, f"three reversals of one sale: {refs}"
    for line in (_back(goods, 1, 0), _back(goods, 0, 1), _back(shipping, 1, 0, True), _back(shipping, 0, 1, True)):
        assert _error(provider.reverse, uuid.uuid4().hex, sale, [line]) == ("TaxProblem", "refused"), \
            f"nothing is left: {line}"


def check_reversal_date(driver):
    """It counts from the moment the service gets it. Nobody can send another one."""
    provider = driver.provider
    if not provider.is_remote:
        return
    answer, sale = _sold(driver)
    before = dates.utcnow() - datetime.timedelta(seconds=30)
    found = provider.reverse(uuid.uuid4().hex, sale)
    assert before < found.posted_at <= dates.utcnow() + datetime.timedelta(seconds=30), \
        f"now, and with a time zone: {found.posted_at}"
    assert found.posted_at >= answer.at, "never before the sale"


def check_not_in_transaction(driver):
    from django.db import transaction
    provider = driver.provider
    calls = {"calculate": (_part(driver, driver.taxed, *SALE),), "record": ("a", "b", dates.utcnow()),
             "reverse": ("a", "b"), "registrations": ()}
    with transaction.atomic():
        if not provider.is_remote:
            assert _tax(provider.calculate(*calls["calculate"])) == 894, "rates of our own work inside one"
            return
        for name, args in calls.items():
            stopped = False
            try:
                getattr(provider, name)(*args)
            except RuntimeError:
                stopped = True
            assert stopped, f"{name} must never be called inside a transaction"


CHECKS = [check_rates, check_rounding, check_shipping_only, check_zero_reasons, check_exempt, check_tax_number,
          check_problems, check_no_answer, check_registrations, check_record_once, check_lost_record,
          check_lost_reversal, check_partial_then_rest, check_reversal_date, check_not_in_transaction]
