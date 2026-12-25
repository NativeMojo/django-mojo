"""An updated bill in place of one that was paid: only the difference is owed."""
from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing.approvals import DECIDE, _decide, _waiting
from tests.test_billing.credit_refunds import _stored
from tests.test_billing.customer import SEE
from tests.test_billing.refunds import _kinds, _paid, _refund, _world
from tests.test_billing.tax import NORTH, SOUTH

WHY = "The customer moved"


def _bill(account, *amounts, **fields):
    from mojo.apps.billing.services import invoices
    return invoices.issue(invoices.create_invoice(account, bt.lines(*amounts), **fields))


def _start(bill, **fields):
    """The draft of the updated bill, with its tax."""
    from mojo.apps.billing.services import replacements, taxes
    return taxes.prepare(replacements.start(bill, **fields))


def _issue(draft, **fields):
    from mojo.apps.billing.services import invoices
    row = invoices.issue(draft, **{"reason": WHY, "key": bt.new_key(), **fields})
    bt.assert_books(row.account)
    return bt.fresh(row)


def _money(bill):
    row = bt.fresh(bill)
    return row.total_amount, row.applied_amount(), row.balance_amount, row.shown_status()


def _paid_by(bill):
    from mojo.apps.billing.services import ledger
    return [(row["payment"], row["net"]) for row in ledger.net_rows(bill)]


@th.django_unit_test("updated bill: another address on a paid order leaves only the difference to pay")
def test_address(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import invoices
    w, sandbox, _ = _world(opts, "rp-address", tax="fixed")
    w.option(amount=1000)
    account = w.account(mode="test", billing_address=NORTH)
    first = _bill(account, 10000, shipping={"option": "ground"}, ship_to=NORTH, reference="order-7",
                  po_number="PO-1", back_url="https://shop.example.com/orders/7", back_label="Your order")
    payment = _paid(w, sandbox, first)
    assert _money(first) == (11908, 11908, 0, "paid"), f"8.25% of goods and shipping: {_money(first)}"
    stored, before = _stored(account), len(_kinds(account))

    draft = _start(first, ship_to=SOUTH)
    assert (draft.total_amount, draft.what_changes()) == (12100, {
        "paid_amount": 11908, "due_amount": 192, "credit_amount": 0, "waive_amount": 192}), \
        f"10% there, and what is left to pay: {draft.total_amount} {draft.what_changes()}"
    assert [row for row in _stored(account)[0] if row["id"] == first.pk] == stored[0] and \
        _stored(account)[1:] == stored[1:], "a draft moves nothing"
    assert invoices.status(first).funds_cleared is True, "and the first bill still counts"

    new = _issue(draft, expected_revision=draft.revision)
    assert _money(new) == (12100, 11908, 192, "part_paid"), f"only the difference is owed: {_money(new)}"
    assert _money(first) == (11908, 0, 0, "credited"), f"the first one stays on record, credited: {_money(first)}"
    assert _paid_by(new) == [(payment.pk, 11908)] and bt.fresh(account).credit_amount == 0, "by the same payment"
    same = {name: (getattr(new, name), getattr(bt.fresh(first), name)) for name in (
        "reference", "po_number", "back_url", "back_label")}
    assert all(one == other for one, other in same.values()), f"what the project put on it comes along: {same}"
    assert (first.ship_to, new.ship_to) == (NORTH, SOUTH) and new.number != first.number, "each has its own place"
    assert (first.new_bill(), new.first_bill()) == (None, {"id": first.pk, "number": first.number}), "an old copy"
    assert bt.fresh(first).new_bill() == {"id": new.pk, "number": new.number}, "each one names the other"
    note = first.credit_notes.get()
    assert (note.total_amount, note.tax_amount, note.reason, note.customer_note) == (
        11908, 908, WHY, f"Replaced by invoice {new.number}"), "all of it, with the tax of the first place"

    kinds = _kinds(account, before)
    assert kinds == ["invoice.created", "invoice.issued", "credit_note.issued", "invoice.replaced"], \
        f"it never looks unpaid or refunded: {kinds}"
    event = BillingEvent.objects.get(account=account, kind="invoice.replaced")
    assert (event.invoice_id, event.reason, event.data) == (first.pk, WHY, {
        "replaced_by": new.pk, "credit_note": note.pk, "paid_amount": 11908, "waived_amount": 0,
        "due_amount": 192, "credit_amount": 0}), f"a project can move its order over: {event.data}"

    status = invoices.status(new)
    assert (status.is_paid, status.funds_cleared) == (False, False), "nothing ships yet"
    assert invoices.status(first).funds_cleared is False, "also not for the first bill"
    _paid(w, sandbox, new)
    assert invoices.status(new).funds_cleared is True, "the difference is paid"
    bt.assert_books(account)


@th.django_unit_test("updated bill: with waive the customer pays no difference, and nothing more is given")
def test_waive(opts):
    from mojo.apps.billing.models import BillingEvent, Payment
    from mojo.apps.billing.services import invoices
    w, sandbox, _ = _world(opts, "rp-waive", tax="fixed")
    account = w.account(mode="test", billing_address=NORTH)
    first = _bill(account, 10000, ship_to=NORTH)
    _paid(w, sandbox, first)
    new = _issue(_start(first, ship_to=SOUTH), waive=True)
    assert _money(new) == (11000, 11000, 0, "paid"), f"nothing is left: {_money(new)}"
    gift = Payment.objects.get(account=account, method_kind="goodwill")
    assert (gift.amount, bt.fresh(account).credit_amount) == (175, 0), f"the difference only: {gift.amount}"
    event = BillingEvent.objects.get(account=account, kind="credit.granted")
    assert event.reason == WHY, "with the reason"
    assert BillingEvent.objects.get(account=account, kind="invoice.replaced").data["waived_amount"] == 175, "on record"
    assert BillingEvent.objects.filter(invoice=new, kind="invoice.paid").count() == 1, "projects hear that it is paid"
    assert invoices.status(new).funds_cleared is True, "so it can ship"

    unpaid = _bill(account, 10000, ship_to=NORTH)
    new = _issue(_start(unpaid, ship_to=SOUTH), waive=True)
    assert _money(new) == (11000, 175, 10825, "part_paid"), \
        f"what was still owed on the first one stays owed: {_money(new)}"
    cheaper = _issue(_start(new, ship_to=NORTH), waive=True)
    assert _money(cheaper) == (10825, 175, 10650, "part_paid"), f"a lower total has nothing to waive: {_money(cheaper)}"


@th.django_unit_test("updated bill: a lower total leaves credit that can go back to the card")
def test_lower(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import drafts
    w, sandbox, account = _world(opts, "rp-lower")
    first = _bill(account, 6000, 4000)
    w.pay(account, 1000, (first, 1000), method_kind="goodwill", reason="Sorry")
    payment = _paid(w, sandbox, first)
    draft = _start(first)
    assert draft.total_amount == 10000, "the same bill"
    draft = drafts.remove_line(draft, draft.lines.get(net_amount=4000).pk)
    assert draft.what_changes() == {
        "paid_amount": 10000, "due_amount": 0, "credit_amount": 4000, "waive_amount": 0}, "staff see it first"
    new = _issue(draft)
    assert _money(new) == (6000, 6000, 0, "paid") and bt.fresh(account).credit_amount == 4000, "the rest is credit"
    assert BillingEvent.objects.filter(invoice=new, kind="invoice.paid").count() == 1, "projects hear that it is paid"
    payment = bt.fresh(payment)
    assert (payment.amount, payment.unused_amount) == (9000, 3000), \
        f"the goodwill comes off first, as with a credit note: {payment.unused_amount}"
    assert _refund(payment, amount=3000).amount == 3000 and bt.fresh(account).credit_amount == 1000, \
        "a refund sends back what came from the card"
    assert _money(new)[3] == "paid", "and the bill stays paid"
    bt.assert_books(account)


@th.django_unit_test("updated bill: it has the same prices, and a one-time discount is not used up twice")
def test_same_prices(opts):
    from mojo.apps.billing.models import Discount
    from mojo.apps.billing.services import discounts, drafts, invoices, pending
    w = bt.World(opts, "rp-prices")
    w.option(amount=900, free_over_amount=20000)
    account = w.account()
    standing = discounts.add_discount(account, name="Partner", percent_bps=1000, reason="x")
    once = discounts.add_discount(account, name="Once", fixed_amount=700, next_invoice_only=True, reason="x")
    pending.add_pending(account, description="Setup", quantity=1, unit_amount=2500, reason="x")
    draft = invoices.create_invoice(account, bt.lines(3333, 4444), include_pending=True,
                                    shipping={"option": "ground"})
    drafts.add_discount(draft, "Late", name="By hand", percent_bps=500, covers=["charge"])
    first = invoices.issue(draft)
    discounts.end_discount(standing, reason="x")
    drafted = _start(first)

    def shown(row):
        return [(line.kind, line.description, line.quantity, line.list_amount, line.net_amount,
                 [share["amount"] for share in line.discounts]) for line in row.lines.all()]
    assert shown(drafted) == shown(first) and drafted.total_amount == first.total_amount, \
        f"what the records say today changes nothing: {shown(drafted)} {shown(first)}"
    assert Discount.objects.get(pk=once.pk).used_on_id == first.pk, "the first bill used it"
    dropped = invoices.void(drafted, "Not needed")
    assert dropped.state == "void" and Discount.objects.get(pk=once.pk).used_on_id == first.pk, \
        "dropping the draft does not give it back"

    draft = drafts.add_line(_start(first), "Forgot one", kind="item", description="More", quantity=1, unit_amount=1000)
    assert draft.total_amount == first.total_amount + 900, "another item has the discount of the bill"
    new = _issue(draft)
    assert _money(new)[:3] == (first.total_amount + 900, 0, first.total_amount + 900), "nothing was paid, all is owed"
    assert not Discount.objects.filter(used_on=new).exists(), "and no discount is used up again"
    again = _issue(_start(new))
    assert _money(new)[3] == "credited" and _money(again)[2] == again.total_amount, "it can be updated again"


@th.django_unit_test("updated bill: when anything is refused the first bill stands as it was")
def test_refused(opts):
    from mojo.apps.billing.services import credits, invoices, replacements
    w, sandbox, account = _world(opts, "rp-refused")
    first = _bill(account, 5000)
    _paid(w, sandbox, first)
    draft, other = _start(first), _start(first)
    stored = _stored(account)
    assert bt.refusal(invoices.issue, draft) == "invalid_field", "it needs a reason"
    assert bt.refusal(invoices.issue, draft, reason=WHY, expected_revision=99) == "record_changed", "an old copy"
    assert _stored(account) == stored, "no number, no credit and no money moved"
    assert bt.refusal(invoices.issue, w.draft(account), waive=True) == "invalid_field", "an ordinary draft has no first"

    key = bt.new_key()
    new = _issue(draft, key=key)
    count = len(_kinds(account))
    assert _issue(draft, key=key).pk == new.pk and len(_kinds(account)) == count, "a repeat does nothing"
    assert bt.refusal(invoices.issue, draft, key=key, reason="Other") == "idempotency_conflict", "nor another request"
    stored = _stored(account)
    assert bt.refusal(invoices.issue, other, reason=WHY) == "wrong_state", "a second draft comes too late"
    assert _stored(account) == stored and invoices.status(new).funds_cleared is True, "and changes nothing"

    part = _bill(account, 5000)
    waiting = _start(part)
    credits.credit(part, "x", [{"line": part.lines.get().pk, "amount": 1}])
    assert bt.refusal(replacements.start, part) == "wrong_state", "one with a credit note"
    assert bt.refusal(invoices.issue, waiting, reason=WHY) == "wrong_state", "also when that came later"
    assert bt.refusal(replacements.start, w.draft(account)) == "wrong_state", "a draft is just changed"
    stored = _stored(account)
    assert bt.refusal(invoices.void, new, "x") == "wrong_state", "the new one is paid too, so it cannot just be voided"
    assert _stored(account) == stored, "the money stays where it is"
    void = invoices.void(_bill(account, 5000), "x")
    assert bt.refusal(replacements.start, void) == "wrong_state", "a void one is over"
    assert bt.refusal(replacements.start, _bill(account, 0)) == "wrong_state", "one of zero has nothing to credit"
    bt.assert_books(account)


@th.django_unit_test("updated bill: the day the goods were supplied stays, and the day it is due is new")
def test_days(opts):
    import datetime
    w = bt.World(opts, "rp-days", tax="fixed")
    account = w.account(billing_address=NORTH)
    today = account.issuer.local_day()
    supplied = today - datetime.timedelta(days=9)
    new = _issue(_start(_bill(account, 5000, supplied_on=supplied.isoformat(), due_on=today.isoformat())))
    assert (new.supplied_on, new.issued_on) == (supplied, today), f"the tax date stays: {new.supplied_on}"
    assert new.due_on == today + datetime.timedelta(days=30), f"it is due as any new bill: {new.due_on}"
    plain = _bill(account, 5000)
    type(plain).objects.filter(pk=plain.pk).update(issued_on=supplied, supplied_on=supplied)
    assert _issue(_start(bt.fresh(plain))).supplied_on == today, "without one it is the day of issue"


@th.django_unit_test("updated bill: it can ship another way, to another place")
def test_shipping(opts):
    w = bt.World(opts, "rp-ship", tax="fixed")
    w.option(amount=1000)
    w.option("express", amount=1500)
    first = _bill(w.account(billing_address=NORTH), 10000, shipping={"option": "ground"}, ship_to=NORTH)
    new = _issue(_start(first, ship_to=SOUTH, shipping={"option": "express"}))
    assert (first.shipping_amount, new.shipping_amount, new.total_amount) == (1000, 1500, 12650), \
        f"the new price, and the tax of the new place: {new.shipping_amount} {new.total_amount}"


@th.django_unit_test("updated bill: not while the bank has the money, and an open payment page is closed")
def test_payment_open(opts):
    from mojo.apps.billing.services import attempts, invoices, replacements
    w, sandbox, account = _world(opts, "rp-open", bank_hold_days=5)
    first = _bill(account, 5000)
    draft, attempt = _start(first), w.start(first)
    new = _issue(draft)
    assert bt.fresh(attempt).status == "canceled" and _money(new)[2] == 5000, \
        f"nobody can pay the first one any more: {bt.fresh(attempt).status}"

    attempt = w.start(new)
    sandbox.complete(attempt.provider_ref, "submitted", method_kind="bank")
    attempts.sync(attempt)
    draft, stored = _start(new), None
    stored = _stored(account)
    assert bt.refusal(invoices.issue, draft, reason=WHY) == "payment_in_progress", "a bank payment is on its way"
    assert _stored(account) == stored, "nothing moved"
    sandbox.complete(attempt.provider_ref, "succeeded", method_kind="bank")
    payment = attempts.sync(attempt).payment
    paid = _issue(draft)
    assert _paid_by(paid) == [(payment.pk, 5000)], "once it is here it moves over"
    status = invoices.status(paid)
    assert (status.is_paid, status.funds_cleared, status.hold_until) == (True, False, payment.hold_until), \
        f"goods still wait as long as for any bank payment: {status}"

    sandbox.dispute(payment.provider_ref, 5000)
    attempts.sync(attempt)
    assert bt.refusal(replacements.start, paid) == "dispute_open", "the bank took it back"
    bt.assert_books(account)


@th.django_unit_test("updated bill: two at once replace it once")
def test_at_once(opts):
    from mojo.apps.billing.models import CreditNote, Invoice
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "rp-once")
    account = w.account()
    first = _bill(account, 5000)
    w.pay(account, 5000, first)
    drafts, key = [_start(first), _start(first)], bt.new_key()
    found = bt.at_once(2, lambda i: invoices.issue(drafts[i], reason=WHY).pk)
    assert sorted(map(str, found))[1] == "wrong_state" and len(set(found)) == 2, f"one of the two drafts: {found}"
    new = Invoice.objects.get(replaces=first, state="issued")
    assert _money(new) == (5000, 5000, 0, "paid"), f"with all the money: {_money(new)}"
    draft = _start(new)
    found = bt.at_once(3, lambda _: invoices.issue(draft, reason=WHY, key=key).pk)
    assert found == [draft.pk] * 3 and CreditNote.objects.filter(account=account).count() == 2, f"one request: {found}"
    bt.assert_books(account)


@th.django_unit_test("updated bill: a subscription's bill is not replaced")
def test_subscription(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import replacements
    w = bt.World(opts, "rp-plan", auto_issue_days=0)
    account = w.account()
    w.subscribe(account, w.plan(calendar_month=True), "2037-01-01")
    w.run(account, "2037-01-01")
    bill = Invoice.objects.get(account=account, state="issued")
    assert bt.refusal(replacements.start, bill) == "not_supported", "its periods are billed once"


@th.django_unit_test("updated bill over REST: who may make one, waive the difference and read it")
def test_rest(opts):
    w = bt.World(opts, "rp-rest", tax="fixed")
    group = w.group()
    account = w.account(group, billing_address=NORTH)
    first = _bill(account, 10000, ship_to=NORTH)
    w.pay(account, 10825, first)
    path, staff = f"invoice/{first.pk}", w.staff("manage_billing")
    reader, customer = w.staff("view_billing"), w.signed_in(w.member(group, SEE))
    for caller in (reader, customer):
        assert caller.post(path, {"replace": bt.action(first)}).status_code == 403, "only who manages billing"
    assert bt.answer(staff.post(path, {"replace": bt.action(first, amount=5)})) == (400, "invalid_field"), "no such value"
    asked = {"replace": bt.action(first, ship_to=SOUTH)}
    answer = staff.post(path, asked)
    data = answer.json["data"]
    assert staff.post(path, asked).json["data"]["id"] == data["id"], "pressed twice it is one draft"
    assert answer.status_code == 200 and data["state"] == "draft", f"the answer is the draft: {answer.json}"
    assert (data["replaces"], data["change"]) == (
        {"id": first.pk, "number": first.number},
        {"paid_amount": 10825, "due_amount": 175, "credit_amount": 0, "waive_amount": 175}), \
        f"with what it would do: {data['replaces']} {data['change']}"
    draft = first.__class__.objects.get(pk=data["id"])
    path = f"invoice/{draft.pk}"
    changed = staff.post(path, {"replaces": None, "customer_note": "Hi"})
    assert bt.fresh(draft).replaces_id == first.pk, f"what it replaces is fixed: {changed.status_code}"
    assert staff.post(path, {"issue": bt.action(draft, reason=WHY, waive=True)}).status_code == 403, \
        "to waive is goodwill, which needs its own permission"
    both = ("manage_billing", "record_payments")
    assert staff.get(path).json["data"]["state"] == "draft", "nothing happened"
    assert w.staff(*both, age=3600).post(path, {"issue": bt.action(draft, reason=WHY, waive=True)}).status_code == 440, \
        "and a recent login"
    done = w.staff(*both).post(path, {"issue": bt.action(draft, reason=WHY, waive=True)})
    assert done.status_code == 200 and done.json["data"]["status"] == "paid", f"{done.status_code} {done.json}"
    assert done.json["data"]["change"] is None, "once issued there is nothing more to decide"
    shown = staff.get(f"invoice/{first.pk}").json["data"]
    assert (shown["status"], shown["replaced_by"]) == ("credited", {"id": draft.pk, "number": bt.fresh(draft).number}), \
        f"the first one leads to it: {shown['replaced_by']}"
    listed = staff.get("invoice", account=account.pk).json["data"]
    assert {row["id"]: row["replaces_id"] for row in listed} == {first.pk: None, draft.pk: first.pk}, "also in a list"

    old = customer.get(f"my/invoice/{first.uuid}").json["data"]
    new = customer.get(f"my/invoice/{draft.uuid}").json["data"]
    assert old["replaced_by"] == {"uuid": draft.uuid, "number": bt.fresh(draft).number}, f"the customer too: {old}"
    assert new["replaces"] == {"uuid": first.uuid, "number": first.number}, f"without our ids: {new['replaces']}"
    bt.assert_books(account)


@th.django_unit_test("updated bill: a second person looks at what is given away, not at a difference that is billed")
def test_approval(opts):
    from mojo.apps.billing.services import drafts, invoices, taxes
    w = bt.World(opts, "rp-approve", tax="fixed", second_approval_amount=500)
    account = w.account(billing_address=NORTH)
    both = ("manage_billing", "record_payments", DECIDE)
    maker, other = w.staff(*both), w.staff(*both)

    def paid(amount=20000, ship_to=NORTH):
        bill = _bill(account, amount, ship_to=ship_to)
        w.pay(account, bill.total_amount, bill)
        return bill

    def issue(draft, caller=maker, **values):
        return _waiting(caller.post(f"invoice/{draft.pk}", {"issue": bt.action(draft, reason=WHY, **values)}))
    billed = _start(paid(100000), ship_to=SOUTH)
    assert issue(billed) is None and _money(billed)[2] == 1750, "a difference that the customer pays"
    waived = _start(paid(100000), ship_to=SOUTH)
    stored = _stored(account)
    waiting = issue(waived, waive=True)
    assert waiting and (waiting.kind, waiting.amount, waiting.reason) == ("invoice_issue", 1750, WHY), \
        f"one that is waived: {waiting and waiting.amount}"
    assert _stored(account) == stored, "nothing moved yet"
    assert bt.answer(_decide(maker, waiting)) == (403, "own_request"), "not by who asked"
    assert _decide(other, waiting).status_code == 200 and _money(waived)[3] == "paid", "someone else allows it"

    more = _start(paid())
    drafts.add_line(more, "More", description="Late fee", quantity=1, unit_amount=600)
    waiting = issue(taxes.prepare(more))
    assert waiting and waiting.amount == 600, f"a charge typed in by hand, as on any bill: {waiting and waiting.amount}"
    lower = _start(paid(ship_to=SOUTH), ship_to=NORTH)
    assert issue(lower) is None and bt.fresh(account).credit_amount == 350, "a small difference in the customer's favor"
    lower = _start(paid())
    waiting = issue(taxes.prepare(drafts.add_discount(lower, "Sorry", name="Less", fixed_amount=1000)))
    assert waiting and waiting.amount == 1082, f"a lower bill, with its tax: {waiting and waiting.amount}"
    even = _start(paid())
    drafts.add_line(even, "More", kind="item", description="Free", quantity=1, unit_amount=1000)
    waiting = issue(taxes.prepare(drafts.add_discount(even, "Sorry", name="Free", fixed_amount=1000)))
    assert waiting and waiting.amount == 1000, f"a discount by hand that another item hides: {waiting and waiting.amount}"
    fee = invoices.issue(drafts.add_line(
        w.draft(account, 5000), "Fee", description="Fee", quantity=1, unit_amount=1000))
    swap = _start(fee)
    drafts.remove_line(swap, swap.lines.get(kind="charge").pk)
    drafts.add_line(swap, "More", kind="item", description="More", quantity=1, unit_amount=2000)
    waiting = issue(taxes.prepare(drafts.add_discount(swap, "Sorry", name="Off", fixed_amount=1000)))
    assert waiting and waiting.amount == 1000, \
        f"or that takes the place of a charge: {waiting and waiting.amount}"
    bt.assert_books(account)


@th.django_unit_test("updated bill: with every other way to let a customer pay less it counts as one amount a day")
def test_one_limit(opts):
    from mojo.apps.billing.services import drafts, taxes
    w = bt.World(opts, "rp-limit", tax="fixed", second_approval_amount=1000)
    maker = w.staff("manage_billing", "record_payments")

    def bill(account, amount=20000):
        return _bill(account, amount, ship_to=NORTH)

    def issue(draft, **values):
        draft = taxes.prepare(draft)
        why = {"reason": WHY} if draft.replaces_id else {}
        return f"invoice/{draft.pk}", {"issue": bt.action(draft, **why, **values)}

    def updated(account):
        return issue(drafts.add_discount(_start(bill(account)), "Sorry", name="Less", fixed_amount=800))

    def waived(account):
        first = bill(account, 50000)
        w.pay(account, first.total_amount, first)
        return issue(_start(first, ship_to=SOUTH), waive=True)

    def noted(account):
        first = bill(account)
        return f"invoice/{first.pk}", {"credit": bt.action(
            first, reason=WHY, lines=[{"line": first.lines.get().pk, "amount": 800}])}

    def goodwill(account):
        return "payment", bt.payment_body(account, 800, method_kind="goodwill", reason=WHY)

    def typed(account):
        return issue(drafts.add_discount(w.draft(account, 5000), "Sorry", name="Less", fixed_amount=800))

    def standing(account):
        return "discount", {"account": account.pk, "idempotency_key": bt.new_key(), "name": "Less",
                            "fixed_amount": 800, "reason": WHY}

    def charged(account):
        return issue(drafts.add_line(w.draft(account, 5000), "Fee", description="Fee", quantity=1, unit_amount=800))

    def charged_later(account):
        return issue(drafts.add_line(_start(bill(account)), "Fee", description="Fee", quantity=1, unit_amount=100))

    def money(account):
        return "payment", bt.payment_body(account, 800)
    less = [updated, waived, noted, goodwill, typed, standing]
    for first, second in [*zip(less, less[1:] + less[:1]), *zip(less, less[-1:] + less[:-1]), (typed, noted)]:
        account, why = w.account(billing_address=NORTH), f"{first.__name__}, then {second.__name__}"
        assert _waiting(maker.post(*first(account))) is None, f"{why}: the first is below the limit"
        waiting = _waiting(maker.post(*second(account)))
        assert waiting and 800 <= waiting.amount < 900, f"{why}: together they are not: {waiting and waiting.amount}"
        bt.assert_books(account)
    account = w.account(billing_address=NORTH)
    for call in (charged, charged_later, money, noted):
        assert _waiting(maker.post(*call(account))) is None, f"{call.__name__}: a fee or a check lets nobody pay less"
    account = w.account(billing_address=NORTH)
    for call in (goodwill, charged, money):
        assert _waiting(maker.post(*call(account))) is None, f"{call.__name__}: nor do they add to what did"
