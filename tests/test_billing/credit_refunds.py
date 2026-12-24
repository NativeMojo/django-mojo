"""A credit note and the refund of its money as one step: now, or when the goods are back."""
from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing.approvals import DECIDE, _decide, _waiting
from tests.test_billing.refunds import MAY, _credit, _credit_of, _job, _kinds, _look, _paid, _refund, _sent, _world
from tests.test_billing.tax import NORTH

BOTH = ["manage_billing", MAY]


def _bill(w, sandbox, account, *amounts, how="card"):
    """A bill with one line per amount, paid online. Its lines, and the payment."""
    from mojo.apps.billing.services import invoices
    bill = invoices.issue(invoices.create_invoice(account, bt.lines(*amounts)))
    return bill, list(bill.lines.order_by("pk")), _paid(w, sandbox, bill, how)


def _start(bill, *parts, **fields):
    """`parts` are lines, or (line, amount) pairs."""
    from mojo.apps.billing.services import credit_refunds
    rows = [{"line": part[0].pk, "amount": part[1]} if isinstance(part, tuple) else {"line": part.pk}
            for part in parts]
    return credit_refunds.start(bill, "Returned", rows or None, **{"key": bt.new_key(), **fields})


def _refunds(row):
    return list(row.refunds.order_by("pk"))


def _stored(account):
    """Everything about this account's money, as it is stored."""
    from mojo.apps.billing.models import CreditNote, Invoice, Payment, Refund
    return [list(model.objects.filter(account=account).order_by("pk").values())
            for model in (Invoice, Payment, CreditNote, Refund)] + [_credit_of(account)]


@th.django_unit_test("credit and refund: an item with its tax goes back to the card in one step")
def test_now(opts):
    from mojo.apps.billing.models import BillingEvent, CreditNote, CreditRefund
    from mojo.apps.billing.services import credit_refunds, emails, invoices
    w, sandbox, _ = _world(opts, "cr-now", tax="fixed")
    account = w.account(mode="test", billing_address=NORTH)
    bill, (first, second), payment = _bill(w, sandbox, account, 10000, 4000)
    before, stored, key = len(_kinds(account)), _stored(account), bt.new_key()
    shown = credit_refunds.preview(bill, [{"line": second.pk}])
    assert shown == {
        "currency": "USD", "lines": [{"line": second.pk, "amount": 4000}], "tax_amount": 330, "credit_amount": 4330,
        "refund_amount": 4330, "kept_amount": 0, "refunds": [{
            "payment": payment.pk, "amount": 4330, "paid_with": "card", "brand": payment.brand, "last4": "4242"}]}, \
        f"what would happen, before anybody decides: {shown}"
    assert _stored(account) == stored and len(_kinds(account)) == before, "looking changes nothing"
    assert not CreditRefund.objects.filter(account=account).exists(), "and leaves no record"

    row = _start(bill, second, key=key)
    assert (row.credit_amount, row.refund_amount, row.shown_status()) == (4330, 4330, "refunding"), \
        f"both amounts have the tax: {row.credit_amount} {row.refund_amount} {row.shown_status()}"
    assert row.credit_note.total_amount == 4330 and row.credit_note.reason == "Returned", "a credit note is made"
    assert _credit_of(account) == 0 and _sent(sandbox, payment) == [], "saved together, before the provider is asked"
    assert _start(bill, second, key=key).pk == row.pk, "the same request finds the same record"
    assert bt.refusal(_start, bill, first, key=key) == "idempotency_conflict", "and no other one"
    (refund,) = _refunds(row)
    assert _job(refund).status == "succeeded" and bt.fresh(row).shown_status() == "refunded", "then it is sent"
    assert _sent(sandbox, payment) == [(refund.uuid, 4330)], "once"
    assert credit_refunds.go_ahead(row).pk == row.pk and CreditNote.objects.filter(invoice=bill).count() == 1, \
        "it cannot be done a second time"
    kinds = _kinds(account, before)
    assert kinds == ["credit_note.issued", "refund.started", "credit_refund.asked", "credit_refund.credited",
                     "refund.succeeded"], f"each step is on record: {kinds}"
    event = BillingEvent.objects.get(account=account, kind="refund.succeeded")
    assert (event.invoice_id, event.data["credit_refund"]) == (bill.pk, row.pk), f"it says which one: {event.data}"
    assert emails.write(event).context["amount"] == 4330, "the customer is told"
    assert invoices.status(bill).funds_cleared is True, "the rest of the bill is still paid for"


@th.django_unit_test("credit and refund: with wait nothing moves until the goods are back")
def test_waits(opts):
    from mojo.apps.billing.services import credit_refunds
    w, sandbox, account = _world(opts, "cr-wait")
    bill, (first, second), payment = _bill(w, sandbox, account, 6000, 4000)
    stored = _stored(account)
    assert bt.refusal(_start, bill, (first, 6001), wait=True) == "over_limit", "what cannot work is refused now"
    row = _start(bill, second, wait=True)
    assert (row.credit_amount, row.refund_amount, row.shown_status()) == (4000, 4000, "waiting"), "both amounts are set"
    assert _stored(account) == stored and _refunds(row) == [], "nothing moved"
    assert _kinds(account)[-1] == "credit_refund.asked", "a project hears of it, also when it was approved later"
    assert bt.refusal(credit_refunds.go_ahead, row, row.revision + 1) == "record_changed", "an old copy"
    row = credit_refunds.go_ahead(row, row.revision)
    assert row.shown_status() == "refunding" and _job(_refunds(row)[0]).amount == 4000, "now it is done"
    assert credit_refunds.go_ahead(row).pk == row.pk and len(_refunds(row)) == 1, "a repeat does nothing"
    assert bt.refusal(credit_refunds.cancel, row, "Oops") == "wrong_state", "and it cannot be canceled any more"

    changed = _start(bill, first, wait=True)
    w.pay(account, 1)
    assert credit_refunds.go_ahead(changed).shown_status() == "refunding", "other money of the account changes nothing"
    _job(_refunds(changed)[0])
    bt.assert_books(account)


@th.django_unit_test("credit and refund: another amount than was asked for moves nothing")
def test_amount_changed(opts):
    from mojo.apps.billing.models import CreditNote
    from mojo.apps.billing.services import credit_refunds, credits
    w, sandbox, _ = _world(opts, "cr-other", tax="fixed")
    account = w.account(mode="test", billing_address=NORTH)
    bill, (line,), _ = _bill(w, sandbox, account, 5000)
    assert bill.tax_amount == 413, f"an odd cent of tax: {bill.tax_amount}"
    one, two = (_start(bill, (line, 2500), wait=True) for _ in range(2))
    assert (one.credit_amount, two.credit_amount) == (2707, 2707), "each half was asked for by itself"
    credit_refunds.go_ahead(one)
    stored = _stored(account)
    assert bt.refusal(credit_refunds.go_ahead, two) == "record_changed", "the other half has a cent less tax"
    assert _stored(account) == stored and bt.fresh(two).shown_status() == "waiting", "so nothing moves"
    two = credit_refunds.cancel(two, "Ask again")
    assert (two.shown_status(), credit_refunds.cancel(two, "x").pk) == ("canceled", two.pk), "it is dropped, once"
    assert bt.refusal(credit_refunds.go_ahead, two) == "wrong_state", "and stays dropped"
    assert _start(bill, (line, 2500)).credit_amount == 2706, "asked again it has the right amount"

    bill, (line,), _ = _bill(w, sandbox, account, 5000)
    row = _start(bill, line, wait=True)
    credits.credit(bill, "x")
    assert bt.refusal(credit_refunds.go_ahead, row) == "over_limit", "what was credited meanwhile is gone"
    assert CreditNote.objects.filter(invoice=bill).count() == 1, "and not credited twice"
    bt.assert_books(account)


@th.django_unit_test("credit and refund: a refund that fails is tried again, with no second credit")
def test_refund_fails(opts):
    from mojo.apps.billing.models import CreditNote
    from mojo.apps.billing.services import credit_refunds, payments, refunds
    w, sandbox, account = _world(opts, "cr-fail")
    bill, (first, second), payment = _bill(w, sandbox, account, 6000, 4000)
    row = _start(bill, second)
    sandbox.fail_next("refund", "method_unusable")
    failed = _job(_refunds(row)[0])
    row = bt.fresh(row)
    assert (row.shown_status(), _credit_of(account)) == ("refund_failed", 4000), \
        f"it is credited, and the money is the account's credit: {row.shown_status()} {_credit_of(account)}"
    row = credit_refunds.retry(row, row.revision)
    assert row.shown_status() == "refunding" and _credit_of(account) == 0, "the money is off again"
    assert credit_refunds.retry(row, row.revision - 1).pk == row.pk and len(_refunds(row)) == 2, \
        "pressed twice it is one refund"
    again = _refunds(row)[1]
    sandbox.fail_next("refund", "timeout_after")
    assert _job(again).status == "created", "nobody knows whether it was sent"
    credit_refunds.retry(row)
    assert len(_refunds(row)) == 2, "so it is not sent again by hand"
    refunds.send(again)
    assert _sent(sandbox, payment) == [(again.uuid, 4000)] and failed.status == "failed", "it was sent once"
    assert bt.fresh(row).shown_status() == "refunded", "and that settles it"
    assert CreditNote.objects.filter(invoice=bill).count() == 1, "there was one credit note all the time"

    sandbox.settle_refund(bt.fresh(again).provider_ref, "failed")
    assert _look(again) == "failed" and bt.fresh(row).shown_status() == "refund_failed", "it can still fail days later"
    other = w.issued(account, 1000)
    payments.use_credit(other)
    assert bt.refusal(credit_refunds.retry, row) == "over_limit", "money that was used meanwhile is not sent"
    assert len(_refunds(row)) == 2 and _credit_of(account) == 3000, "none of it"
    _job(_refund(payment, amount=3000))
    assert bt.refusal(credit_refunds.retry, row) == "wrong_state", "somebody has sent it in another way"
    row = credit_refunds.cancel(row, "Paid by check")
    assert row.shown_status() == "closed" and _kinds(account)[-1] == "credit_refund.closed", "so it is closed"
    assert bt.refusal(credit_refunds.retry, row) == "wrong_state", "and never sent again"
    assert bt.refusal(credit_refunds.go_ahead, row) == "wrong_state", "in no way"
    bt.assert_books(account)


@th.django_unit_test("credit and refund: a check and goodwill stay credit, and each card gets its own part")
def test_other_money(opts):
    from mojo.apps.billing.services import attempts, credit_refunds, invoices
    w, sandbox, account = _world(opts, "cr-mixed")
    bill = invoices.issue(invoices.create_invoice(account, bt.lines(10000)))
    w.pay(account, 1000, bill, method_kind="goodwill", reason="Late")
    w.pay(account, 2000, bill)
    cards = []
    for amount in (3000, 4000):
        attempt = w.start(bt.fresh(bill), amount=amount)
        sandbox.complete(attempt.provider_ref, "succeeded")
        cards.append(attempts.sync(attempt).payment)
    shown = credit_refunds.preview(bill)
    assert (shown["credit_amount"], shown["refund_amount"], shown["kept_amount"]) == (10000, 7000, 3000), \
        f"staff see what is really sent: {shown}"
    row = _start(bill)
    assert (row.credit_amount, row.refund_amount) == (10000, 7000), "and so does whoever approves it"
    assert {r.payment_id: r.amount for r in _refunds(row)} == {cards[0].pk: 3000, cards[1].pk: 4000}, "each its own"
    assert _credit_of(account) == 3000, "the check and the goodwill are credit"
    sandbox.fail_next("refund", "method_unusable")
    _job(_refunds(row)[0])
    assert bt.fresh(row).shown_status() == "refund_failed", "one of them failed"
    _job(_refunds(row)[1])
    assert credit_refunds.retry(row).shown_status() == "refunding" and len(_refunds(row)) == 3, "only that one again"
    assert _job(_refunds(row)[2]).amount == _refunds(row)[0].amount, "with its own amount"
    assert bt.fresh(row).shown_status() == "refunded", "then both are sent"

    by_check, unpaid = w.issued(account, 500), w.issued(account, 500)
    w.pay(account, 500, by_check)
    stored = _stored(account)
    for why, other in (("paid by check", by_check), ("not paid", unpaid)):
        assert bt.refusal(_start, other) == "over_limit", f"{why}: nothing can be sent back"
        assert _stored(account) == stored, f"{why}: so it is not credited either"
    bt.assert_books(account)


@th.django_unit_test("credit and refund: money that paid another bill first is told about the right one")
def test_right_invoice(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import payments
    w, sandbox, account = _world(opts, "cr-which")
    old, _, payment = _bill(w, sandbox, account, 6000)
    _credit(old, 6000)
    bill = w.issued(account, 6000)
    payments.use_credit(bill)
    _job(_refunds(_start(bt.fresh(bill)))[0])
    events = BillingEvent.objects.filter(account=account, kind__startswith="refund.")
    assert {event.invoice_id for event in events} == {bill.pk}, "the refund is about the bill that was credited"
    assert [row["amount"] for row in bt.fresh(bill).sent_back()] == [6000], "the customer sees it there"
    assert bt.fresh(old).sent_back() == [], "and not on the first one"
    assert payment.refunds.count() == 1, "it left the payment once"


@th.django_unit_test("credit and refund: refused while the money can still be taken back")
def test_not_while_unsure(opts):
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "cr-hold", bank_hold_days=5)
    held, _, _ = _bill(w, sandbox, account, 5000, how="bank")
    disputed, _, payment = _bill(w, sandbox, account, 5000)
    sandbox.dispute(payment.provider_ref, 1000)
    attempts.sync(payment.attempt)
    stored = _stored(account)
    for why, bill, code in (("a debit on hold", held, "wrong_state"), ("a dispute", disputed, "dispute_open")):
        for wait in (False, True):
            assert bt.refusal(_start, bill, wait=wait) == code, f"{why}, wait={wait}"
    assert _stored(account) == stored, "and no credit note is left behind"


@th.django_unit_test("credit and refund: two at once make one credit note and one refund")
def test_two_at_once(opts):
    from mojo.apps.billing.models import CreditNote
    from mojo.apps.billing.services import credit_refunds
    w, sandbox, account = _world(opts, "cr-race")
    bill, _, _ = _bill(w, sandbox, account, 5000)
    row = _start(bill, wait=True)
    assert bt.at_once(3, lambda i: credit_refunds.go_ahead(row).pk) == [row.pk] * 3, "all get the same record"
    assert (CreditNote.objects.filter(invoice=bill).count(), len(_refunds(row))) == (1, 1), "done once"
    failed = _refunds(row)[0]
    sandbox.fail_next("refund", "method_unusable")
    _job(failed)
    bt.at_once(3, lambda i: credit_refunds.retry(row).pk)
    assert len(_refunds(row)) == 2, "and tried again once"
    bt.assert_books(account)


@th.django_unit_test("credit and refund: it takes both permissions, and a login of the last 15 minutes")
def test_permissions(opts):
    from mojo.apps.billing.models import CreditRefund
    w, sandbox, _ = _world(opts, "cr-who")
    group = w.group()
    account = w.account(group, mode="test")
    bill, (first, second), _ = _bill(w, sandbox, account, 6000, 4000)
    lines = [{"line": first.pk, "amount": 100}]

    def ask(caller, **fields):
        return caller.post(f"invoice/{bill.pk}", {"credit_refund": bt.action(
            bill, **{"lines": lines, "reason": "Returned", **fields})})

    def look(caller):
        return caller.post("credit_refund/preview", {"invoice": bill.pk, "lines": lines})
    wrong = (("only manage_billing", w.staff("manage_billing")), ("only refund_payments", w.staff(MAY)),
             ("who records payments", w.staff("record_payments", MAY)),
             ("another group's member", w.signed_in(w.member(w.group(), *BOTH))),
             ("another group's key", w.key(w.group(), *BOTH)),
             ("the customer", w.signed_in(w.member(group, "view_account_billing", "pay_account_billing"))))
    for who, caller in wrong:
        for name, call in (("ask", ask), ("look", look)):
            got = call(caller)
            assert got.status_code in (403, 404), f"{who} can {name}: {got.status_code} {got.json}"
    assert ask(w.staff(*BOTH, age=1000)).status_code == 440, "an old login has to sign in again"
    assert not CreditRefund.objects.filter(account=account).exists(), "nothing was made"
    for who, caller in (("staff", w.staff(*BOTH)), ("a member of the group", w.signed_in(w.member(group, *BOTH))),
                        ("a key of the group", w.key(group, *BOTH))):
        assert look(caller).json["data"]["refund_amount"] == 100, f"{who} sees what it would do"
        got = ask(caller)
        assert got.status_code == 200 and got.json["data"]["status"] == "refunding", f"{who}: {got.json}"
        assert got.json["data"]["refunds"][0]["amount"] == 100 and got.json["data"]["credit_note"], \
            f"the answer is the new record: {got.json}"

    row = CreditRefund.objects.get(pk=ask(w.staff(*BOTH), wait=True, lines=[{"line": second.pk}]).json["data"]["id"])

    def act(caller, name, **values):
        return caller.post(f"credit_refund/{row.pk}", {name: bt.action(row, **values)})
    for who, caller in wrong:
        assert act(caller, "go_ahead").status_code in (403, 404), f"{who} cannot go ahead"
    for who, caller in wrong[1:]:
        assert act(caller, "cancel", reason="x").status_code in (403, 404), f"{who} cannot cancel"
    assert act(w.staff(*BOTH, age=1000), "go_ahead").status_code == 440, "nor with an old login"
    assert bt.fresh(row).state == "waiting" and not row.refunds.exists(), "it still waits"
    done = act(w.staff(*BOTH), "go_ahead").json["data"]
    assert (done["status"], done["refund_amount"]) == ("refunding", 4000), f"{done}"
    sandbox.fail_next("refund", "method_unusable")
    _job(row.refunds.get())
    for who, caller in (wrong[0], *wrong[3:]):
        assert act(caller, "retry").status_code in (403, 404), f"{who} cannot send it again"
    assert act(w.staff(MAY, age=1000), "retry").status_code == 440, "nor with an old login"
    assert act(w.staff(MAY), "retry").json["data"]["status"] == "refunding", "who may refund can"
    reader = w.staff("view_billing")
    assert reader.get(f"credit_refund/{row.pk}").json["data"]["invoice_number"] == bill.number, "staff can read it"
    assert [r["id"] for r in reader.get("credit_refund", invoice=bill.pk, sort="-id").json["data"]][0] == row.pk, \
        "and find it by its invoice"
    got = w.staff(*BOTH).post(
        f"credit_refund/{row.pk}", {"refund_amount": 1, "expected_revision": bt.fresh(row).revision})
    assert bt.fresh(row).refund_amount == 4000, f"no amount can be typed over: {got.status_code}"


@th.django_unit_test("credit and refund: a second person sees and approves both amounts")
def test_approval(opts):
    from mojo.apps.billing.models import CreditRefund
    from mojo.apps.billing.services import attempts, credit_refunds
    w, sandbox, _ = _world(opts, "cr-appr", second_approval_amount=1000)
    account = w.account(w.group(), mode="test")
    asker, boss = (w.staff(*BOTH, DECIDE) for _ in range(2))

    def ask(bill, **fields):
        return _waiting(asker.post(f"invoice/{bill.pk}", {"credit_refund": bt.action(bill, reason="Back", **fields)}))
    bill = w.issued(account, 5000)
    w.pay(account, 1000, bill)
    payment = _paid(w, sandbox, bt.fresh(bill))
    stored = _stored(account)
    row = ask(bill, wait=True)
    assert (row.kind, row.amount, row.refund_amount) == ("credit_refund", 5000, 4000), "it waits, with both amounts"
    for graph in ("basic", "list", "default"):
        shown = boss.get(f"approval/{row.pk}", graph=graph).json["data"]
        assert (shown["amount"], shown["refund_amount"]) == (5000, 4000), f"{graph} shows both: {shown}"
    assert _stored(account) == stored, "nothing moved"
    assert not CreditRefund.objects.filter(account=account).exists(), "and nothing is made yet"
    assert bt.answer(_decide(asker, row)) == (403, "own_request"), "nobody approves their own"
    made = CreditRefund.objects.get(pk=_decide(boss, row).json["data"]["result_id"])
    assert (made.shown_status(), made.credit_amount, made.refund_amount) == ("waiting", 5000, 4000), \
        "approved, and it waits for the goods"
    assert _stored(account) == stored, "nothing moved yet"
    credit_refunds.go_ahead(made)
    assert _job(_refunds(made)[0]).amount == 4000 and _sent(sandbox, payment)[0][1] == 4000, "one approval is enough"

    bill = w.issued(account, 5000)
    paid = _paid(w, sandbox, bill)
    row = ask(bill)
    sandbox.complete(paid.provider_ref, "refunded", 1000)
    attempts.sync(paid.attempt)
    stored = _stored(account)
    done = _decide(boss, row).json["data"]
    assert (done["status"], "amount changed" in done["error"]) == ("failed", True), \
        f"the credit is the same, but less would be sent back: {done}"
    assert _stored(account) == stored, "so nothing moves"
    bt.assert_books(account)


@th.django_unit_test("credit and refund: the 24-hour limit counts it with plain credits and refunds")
def test_splitting(opts):
    from tests.test_billing.approvals import _online
    w, sandbox, _ = _world(opts, "cr-split", second_approval_amount=1000)
    asker = w.staff(*BOTH)

    def call(kind, account, amount):
        """The request it needs, or None when it went through."""
        if kind == "refund":
            row = _online(w, sandbox, account, amount)
            return _waiting(asker.post(f"payment/{row.pk}", {"refund": bt.action(row, reason="x")}))
        bill, _, _ = _bill(w, sandbox, account, amount)
        return _waiting(asker.post(f"invoice/{bill.pk}", {kind: bt.action(bill, reason="x")}))
    for first, second, waits in (
            ("credit_refund", "credit", True), ("credit_refund", "refund", True), ("credit", "credit_refund", True),
            ("refund", "credit_refund", True), ("credit_refund", "credit_refund", True), ("credit", "refund", False)):
        account = w.account(w.group(), mode="test")
        assert call(first, account, 600) is None, f"{first}: 600 is below the limit"
        assert bool(call(second, account, 400)) is waits, f"400 more by {second} after {first}"
