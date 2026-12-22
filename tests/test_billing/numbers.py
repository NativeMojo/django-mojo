"""Invoice numbers: in sequence, no gaps, no repeats."""
from testit import helpers as th
from tests.test_billing import _helpers as bt


@th.django_unit_test("numbers: 8 accounts issuing at once get 1 to 8")
def test_concurrent_numbers(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "num-many")
    drafts = [w.draft(w.account()) for _ in range(8)]
    numbers = bt.at_once(8, lambda n: invoices.issue(drafts[n]).number)
    assert sorted(numbers) == [f"INV-{n:05d}" for n in range(1, 9)], f"got {sorted(numbers)}"


@th.django_unit_test("numbers: one invoice issued twice at once gets one number")
def test_issued_twice(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "num-twice")
    draft = w.draft(w.account())
    got = bt.at_once(4, lambda n: invoices.issue(draft).number)
    assert sorted(got) == ["INV-00001"] + ["wrong_state"] * 3, f"got {got}"
    assert w.issued(w.account()).number == "INV-00002", "the refused attempts used no number"


@th.django_unit_test("numbers: a failed issue leaves no gap")
def test_no_gap(opts):
    from django.db import transaction
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "num-gap")
    draft = w.draft(w.account())
    try:
        with transaction.atomic():
            invoices.issue(draft)
            raise RuntimeError("rolled back")
    except RuntimeError:
        pass
    assert bt.fresh(draft).state == "draft", "the rollback undid the issue"
    assert invoices.issue(draft).number == "INV-00001", "the rolled back number is used again"


@th.django_unit_test("numbers: test, live, credit notes and issuers count separately")
def test_separate_sequences(opts):
    from django.db import transaction
    from mojo.apps.billing.services import ledger
    w = bt.World(opts, "num-kinds")
    group = w.group()
    assert w.issued(w.account(group)).number == "INV-00001", "live starts at 1"
    assert w.issued(w.account(group, mode="test")).number == "TEST-INV-00001", "test has its own numbers"
    assert w.issued(w.account(issuer=w.new_issuer(invoice_prefix="ACME-"))).number == "ACME-00001", \
        "another issuer has its own prefix and numbers"
    with transaction.atomic():
        got = [ledger.next_number(w.issuer, mode, "credit_note") for mode in ("live", "live", "test")]
    assert got == ["CN-00001", "CN-00002", "TEST-CN-00001"], f"credit notes count separately: {got}"
    assert w.issued(w.account()).number == "INV-00002", "credit notes used no invoice number"
