"""Credit notes and goodwill: what an issued invoice still owes, and where the money goes."""
from testit import helpers as th
from tests.test_billing import _helpers as bt


def _bill(w, account, *amounts, **values):
    from mojo.apps.billing.services import invoices
    return invoices.issue(invoices.create_invoice(account, bt.lines(*amounts), **values))


def _state(row):
    row = bt.fresh(row)
    return row.shown_status(), row.balance_amount, row.credited_amount, row.applied_amount()


@th.django_unit_test("credit note: lowers what is owed, line by line")
def test_unpaid(opts):
    from mojo.apps.billing.services import credits, invoices
    w = bt.World(opts, "cred", credit_prefix="CR-")
    account = w.account()
    bill = _bill(w, account, 1000, 500)
    first, second = bill.lines.all()
    note = credits.credit(bill, "Damaged", [{"line": first.pk, "amount": 300}], customer_note="Sorry")
    assert (note.number, note.total_amount, note.issued_on) == ("CR-00001", 300, bill.issued_on), \
        f"numbered in its own series: {note.number}"
    assert _state(bill) == ("open", 1200, 300, 0), f"it owes less, and nothing was paid: {_state(bill)}"
    for lines, code in (([{"line": first.pk, "amount": 701}], "over_limit"),
                        ([{"line": first.pk, "amount": 1}] * 2, "invalid_field"),
                        ([{"line": 10 ** 9}], "not_found"), ([{"line": first.pk, "amount": 0}], "over_limit"),
                        ([{"line": first.pk, "amount": 1.5}], "invalid_field"), ([], "over_limit"),
                        ([{"line": first.pk, "amuont": 1}], "invalid_field"), ("all", "invalid_field")):
        got = bt.refusal(credits.credit, bill, "x", lines)
        assert got == code, f"{lines}: expected {code}, got {got}"
    assert bt.refusal(credits.credit, bill, "", None) == "invalid_field", "a reason is required"
    assert bt.refusal(invoices.void, bill, "x") == "wrong_state", "after a credit note it cannot be voided"
    credits.credit(bill, "Rest of it", [{"line": first.pk}])
    credits.credit(bill, "All of it")
    assert _state(bill) == ("credited", 0, 1500, 0), f"credited is not paid: {_state(bill)}"
    status = invoices.status(bill)
    assert not status.is_paid and not status.funds_cleared, "nothing may ship on a credited invoice"
    assert bt.refusal(credits.credit, bill, "More") == "over_limit", "nothing is left"
    assert list(second.credits.values_list("net_amount", flat=True)) == [500], "the last one took the second line"
    for row, why in ((w.draft(account), "a draft"), (invoices.void(w.issued(account), "x"), "a void invoice")):
        assert bt.refusal(credits.credit, row, "x") == "wrong_state", f"{why} has nothing to credit"
    bt.assert_books(account)


@th.django_unit_test("credit note: money already paid becomes credit, goodwill first")
def test_paid(opts):
    from mojo.apps.billing.services import credits, payments
    w = bt.World(opts, "cred-paid")
    account = w.account()
    bill = _bill(w, account, 1000)
    old = w.pay(account, 300, bill, received_on="2026-11-01")
    new = w.pay(account, 400, bill, received_on="2026-11-02")
    gift = w.pay(account, 100, method_kind="goodwill", reason="Outage",
                 received_on="2026-10-01")
    payments.use_credit(bill)
    assert _state(bill) == ("part_paid", 200, 0, 800), f"800 of 1000 is covered: {_state(bill)}"
    credits.credit(bill, "Damaged", [{"line": bill.lines.get().pk, "amount": 250}])
    assert _state(bill) == ("paid", 0, 250, 750), f"200 was owed, 50 comes back: {_state(bill)}"
    assert [bt.fresh(row).unused_amount for row in (old, new, gift)] == [0, 0, 50], "goodwill comes back first"
    credits.credit(bill, "Damaged", [{"line": bill.lines.get().pk, "amount": 150}])
    assert [bt.fresh(row).unused_amount for row in (old, new, gift)] == [0, 100, 100], "then the newest payment"
    assert bt.fresh(account).credit_amount == 200, "and it is the account's credit"
    bt.assert_books(account)
    payments.return_payment(new, "Bounced")
    assert _state(bill) == ("part_paid", 300, 400, 300), \
        f"a return opens only what the invoice still owes: {_state(bill)}"
    bt.assert_books(account)


@th.django_unit_test("credit note: one payment used twice on an invoice comes back by kind")
def test_kinds(opts):
    from mojo.apps.billing.services import credits, payments
    w = bt.World(opts, "cred-kind")
    account = w.account()
    bill = _bill(w, account, 1000)
    both = w.pay(account, 1000, (bill, 600))
    payments.use_credit(bill)
    credits.credit(bill, "x", [{"line": bill.lines.get().pk, "amount": 700}])
    bt.assert_books(account)
    assert bt.fresh(both).unused_amount == 700, "700 is credit again"
    payments.return_payment(both, "Bounced")
    assert _state(bill) == ("open", 300, 700, 0), f"the rest is owed: {_state(bill)}"
    bt.assert_books(account)


@th.django_unit_test("credit note: after a write-off it shrinks the write-off, not the payments")
def test_after_write_off(opts):
    from mojo.apps.billing.services import credits, invoices
    w = bt.World(opts, "cred-off")
    account = w.account()
    bill = _bill(w, account, 1000)
    paid = w.pay(account, 600, bill)
    invoices.write_off(bill, "Gone")
    credits.credit(bill, "x", [{"line": bill.lines.get().pk, "amount": 300}])
    row = bt.fresh(bill)
    assert (row.written_off_amount, bt.fresh(paid).unused_amount) == (100, 0), \
        f"300 of the 400 written off is credited: {row.written_off_amount}"
    assert row.shown_status() == "written_off", f"the rest is still written off: {row.shown_status()}"
    bt.assert_books(account)


@th.django_unit_test("credit note: discounts and free shipping are not credited twice")
def test_net_only(opts):
    from mojo.apps.billing.services import credits
    w = bt.World(opts, "cred-net")
    w.option(amount=700)
    account = w.account()
    bill = _bill(w, account, 1000, shipping={"option": "ground"},
                 discounts=[{"name": "Half", "percent_bps": 5000, "reason": "Deal"}])
    note = credits.credit(bill, "All")
    assert note.total_amount == bill.total_amount == 1200, f"only what was charged: {note.total_amount}"
    assert sorted(note.lines.values_list("net_amount", flat=True)) == [500, 700], "shipping can be credited"


@th.django_unit_test("credit note: a retry returns the first, two at once never pass the limit")
def test_twice(opts):
    from mojo.apps.billing.models import CreditNote
    from mojo.apps.billing.services import credits
    w = bt.World(opts, "cred-twice")
    account = w.account()
    bill, key = _bill(w, account, 1000), bt.new_key()
    asked = [{"line": bill.lines.get().pk, "amount": 400}]
    first = credits.credit(bill, "x", asked, key=key)
    assert credits.credit(bill, "x", asked, key=key).pk == first.pk, "the same request ID, the same note"
    got = bt.at_once(2, lambda i: credits.credit(bill, "x", asked))
    assert "over_limit" in got, f"only one fits: {got}"
    assert CreditNote.objects.filter(invoice=bill).count() == 2, "the refused one left nothing, not even a number"
    assert [n.number for n in CreditNote.objects.filter(invoice=bill).order_by("pk")] == \
        [first.number, first.number[:-1] + "2"], "no gap in the numbers"
    bt.assert_books(account)


@th.django_unit_test("goodwill: credit with a reason, never money received")
def test_goodwill(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import payments
    w = bt.World(opts, "cred-gift")
    account = w.account()
    pay = dict(amount=500, method_kind="goodwill", received_on="2026-12-01")
    assert bt.refusal(payments.record_payment, account, key=bt.new_key(), **pay) == "invalid_field", \
        "goodwill needs a reason"
    gift = payments.record_payment(account, key=bt.new_key(), reason="Outage", **pay)
    event = BillingEvent.objects.get(payment=gift)
    assert (event.kind, event.reason, bt.fresh(account).credit_amount) == ("credit.granted", "Outage", 500), \
        f"its event is not a payment: {event.kind}"
    payments.return_payment(gift, "Mistake")
    assert bt.fresh(account).credit_amount == 0, "it can be taken back"
    kinds = list(BillingEvent.objects.filter(payment=gift).order_by("pk").values_list("kind", flat=True))
    assert kinds == ["credit.granted", "credit.taken_back"], f"which is no returned payment either: {kinds}"
    bt.assert_books(account)
