"""Draft, issued, paid, void and written off."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt


@th.django_unit_test("invoice: draft, issued, paid, reopened, void")
def test_whole_life(opts):
    from mojo.apps.billing.services import invoices, payments
    w = bt.World(opts, "life", payment_instructions="Wire here", terms_days=10)
    account = w.account(billing_address={"line1": "1 Main St", "country": "US"})
    invoice = w.draft(account, 100)
    assert (invoice.state, invoice.number, invoice.balance_amount) == ("draft", None, 0), \
        "a draft has no number and owes nothing"
    invoice = invoices.issue(invoice)
    assert invoice.state == "issued" and invoice.number == "INV-00001", "issuing assigns the number"
    assert invoice.balance_amount == 100, "an issued invoice owes its total"
    assert invoice.due_on - invoice.issued_on == datetime.timedelta(days=10), \
        "the due date uses the issuer's terms when the account has none"
    assert invoice.payment_instructions == "Wire here", "blank instructions take the issuer's"
    assert w.issued(account, payment_instructions="Cash").payment_instructions == "Cash", \
        "the draft's own instructions win"
    assert invoice.bill_to["address"]["line1"] == "1 Main St", "the customer's address is frozen"
    assert invoice.issued_by_profile["name"] == "Issuer", "the issuer's name is frozen"
    payment = w.pay(account, 100, invoice)
    assert invoices.status(invoice).is_paid, "a full payment pays the invoice"
    assert bt.refusal(invoices.void, invoice, "x") == "wrong_state", \
        "an invoice with payment money on it cannot be voided"
    payments.return_payment(payment, "Bounced")
    assert bt.fresh(invoice).balance_amount == 100, "returning the payment opens the invoice again"
    invoices.void(invoice, "Sent by mistake")
    invoice = bt.fresh(invoice)
    assert (invoice.state, invoice.number, invoice.balance_amount) == ("void", "INV-00001", 0), \
        "a void invoice keeps its number and owes nothing"
    for call in (invoices.void, invoices.write_off):
        assert bt.refusal(call, invoice, "x") == "wrong_state", "nothing more can happen to a void invoice"
    assert bt.refusal(invoices.issue, invoice) == "wrong_state", "a void invoice cannot be issued"
    assert bt.refusal(w.pay, account, 10, invoice) == "wrong_state", "a void invoice cannot be paid"
    bt.assert_books(account)


@th.django_unit_test("invoice: due date rules at issue")
def test_due_date(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "due")
    account = w.account(terms_days=0)
    same_day = w.issued(account)
    assert same_day.due_on == same_day.issued_on, "terms of 0 days on the account mean due today"
    later = str(same_day.issued_on + datetime.timedelta(days=5))
    assert str(w.issued(account, due_on=later).due_on) == later, "the draft's due date is used"
    assert str(invoices.issue(w.draft(account, due_on="2099-01-01"), due_on=later).due_on) == later, \
        "a due date sent with issue wins"
    draft = w.draft(account)
    for bad in ("2020-01-01", "20991231", "2099-W01-1", "soon", 5, True):
        assert bt.refusal(invoices.issue, draft, due_on=bad) == "invalid_field", \
            f"due_on {bad!r} must be refused"
    assert bt.fresh(draft).state == "draft", "a refused issue leaves the draft alone"


@th.django_unit_test("invoice: a zero total is paid at issue")
def test_zero_total(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "zero")
    assert invoices.status(w.issued(w.account(), 0)).is_paid, "nothing is owed on a zero invoice"


@th.django_unit_test("invoice: an edit racing an issue cannot undo it")
def test_edit_racing_issue(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "race")
    account = w.account()

    def edit(pk):
        row = Invoice.objects.get(pk=pk)
        row.set_expected_revision(1)
        row.po_number = "EDIT"
        row.on_rest_pre_save({"po_number": ""}, False)
        row.atomic_save()
        return "saved"
    for _ in range(8):
        draft = w.draft(account)
        edited, issued = bt.at_once(2, lambda n: invoices.issue(draft, expected_revision=1).state
                                    if n else edit(draft.pk))
        row = bt.fresh(draft)
        if issued == "issued":
            assert edited in ("record_changed", "wrong_state"), f"the late edit was not refused: {edited}"
            assert row.state == "issued" and row.number and not row.po_number, \
                "an edit that lost the race changed an issued invoice"
        else:
            assert (edited, issued) == ("saved", "record_changed"), \
                f"exactly one of the two must win: {edited}, {issued}"
            assert row.state == "draft" and row.po_number == "EDIT", "the winning edit must be stored"


@th.django_unit_test("write-off: not paid, shrinks when money arrives, stays owed when it bounces")
def test_write_off(opts):
    from mojo.apps.billing.services import invoices, payments
    w = bt.World(opts, "writeoff")
    account = w.account()
    invoice = w.issued(account, 100)
    invoices.write_off(invoice, "Gone out of business")
    status = invoices.status(invoice)
    assert status.status == "written_off" and not status.is_paid and not status.funds_cleared, \
        "forgiving a debt must never read as paid"
    assert bt.refusal(invoices.write_off, invoice, "again") == "wrong_state", "there is no balance left"
    w.pay(account, 30, invoice)
    row = bt.fresh(invoice)
    assert (row.written_off_amount, row.balance_amount) == (70, 0), "late money shrinks the write-off"
    rest = w.pay(account, 70, invoice)
    assert invoices.status(invoice).is_paid, "a fully recovered invoice is paid"
    payments.return_payment(rest, "Bounced")
    row = bt.fresh(invoice)
    assert (row.written_off_amount, row.balance_amount) == (0, 70), \
        "a recovered payment that bounces leaves its part owed"
    again = w.issued(account, 100)
    invoices.write_off(again, "x")
    payments.return_payment(w.pay(account, 30, again), "Bounced")
    row = invoices.write_off(again, "Still gone")
    assert (row.written_off_amount, row.balance_amount) == (100, 0), \
        "a second write-off adds to the first"
    bt.assert_books(account)


@th.django_unit_test("PO number: defaults, edits on the draft, freezes at issue")
def test_po_number(opts):
    from mojo.apps.billing.models import BillingAccount
    w = bt.World(opts, "po")
    account = w.account(po_number="PO-1")
    assert w.draft(account).po_number == "PO-1", "the account's PO number is the default"
    assert w.draft(account, po_number="PO-2").po_number == "PO-2", "a PO number sent with the draft wins"
    issued = w.issued(account)
    BillingAccount.objects.filter(pk=account.pk).update(po_number="PO-9")
    assert bt.fresh(issued).po_number == "PO-1", "changing the account does not change an issued invoice"


@th.django_unit_test("recipients: the main address plus extras, without repeats")
def test_recipients(opts):
    from mojo.apps.billing.services import accounts
    w = bt.World(opts, "mail")
    account = w.account(email="AP@example.com", extra_emails=["ap@example.com", "cfo@example.com"])
    assert accounts.recipients(account) == ["AP@example.com", "cfo@example.com"], \
        "a repeat in another case is sent once"
    for bad in (["nope"], ["a@example.com", "A@example.com"], "a@example.com", [5], [None],
                [f"u{n}@example.com" for n in range(21)]):
        assert bt.refusal(w.account, extra_emails=bad) == "invalid_field", f"extra_emails {bad!r} must be refused"


@th.django_unit_test("accounts: found or created once, one per payer, currency and mode")
def test_get_account(opts):
    from mojo.apps.billing.services import accounts
    w = bt.World(opts, "acct")
    group, person = w.group(), w.user()
    assert accounts.get_account(group=group, issuer=w.issuer) is None, "a missing account is None"
    account = w.account(group)
    again = accounts.get_account(group=group, issuer=w.issuer.slug, create=True, name="Other")
    assert again.pk == account.pk and again.name == "Customer", "an existing account comes back unchanged"
    assert w.account(group, mode="test").pk != account.pk, "test mode is a separate account"
    assert w.account(user=person).user_id == person.pk, "a person can own an account"
    for bad in ({}, {"group": group, "user": person}):
        assert bt.refusal(accounts.get_account, issuer=w.issuer, create=True, name="x", **bad) \
            == "invalid_field", "exactly one payer is required"
    assert bt.refusal(accounts.get_account, group=group, issuer="no-such-issuer") == "invalid_field", \
        "an unknown issuer is refused"
    closed = w.new_issuer(is_active=False)
    w.new_issuer()
    for why, named in (("several issuers are active", {}), ("the issuer is closed", {"issuer": closed.slug})):
        assert bt.refusal(accounts.get_account, group=group, **named) == "invalid_field", f"refused when {why}"
    for field, bad in (("currency", "usd"), ("currency", ""), ("currency", "US"), ("mode", ""),
                       ("mode", "demo"), ("name", ""), ("billing_address", {"zip": "1"}),
                       ("billing_address", {"line1": 5}), ("terms_days", -1)):
        assert bt.refusal(w.account, **{field: bad}) == "invalid_field", f"{field}={bad!r} must be refused"
    twin = w.group()
    made = bt.at_once(4, lambda n: w.account(twin).pk)
    assert len(set(made)) == 1, f"four requests at once made {len(set(made))} accounts"


@th.django_unit_test("invoice over REST: a draft can be edited, an issued one cannot")
def test_edit_over_rest(opts):
    from mojo.apps.billing.models import BillingEvent, Invoice
    w = bt.World(opts, "life-rest")
    account, boss = w.account(), w.staff()
    draft = w.draft(account)
    path = f"invoice/{draft.pk}"
    fields = ("reference", "po_number", "customer_note", "internal_notes", "payment_instructions")
    for field in fields:
        got = boss.post(path, {field: f"new {field}", "expected_revision": bt.fresh(draft).revision})
        assert got.status_code == 200 and got.json["data"][field] == f"new {field}", \
            f"{field} must be editable on a draft: {got.json}"
        event = BillingEvent.objects.filter(account=account).order_by("-pk").first()
        assert (event.kind, event.data) == ("invoice.updated", {"fields": [field]}), \
            f"an edit's event names the field, never its value: {event.kind} {event.data}"
    issued = boss.post(path, {"issue": bt.action(draft)})
    assert issued.status_code == 200 and issued.json["data"]["number"] == "INV-00001", f"issue: {issued.json}"
    before = Invoice.objects.filter(pk=draft.pk).values().get()
    for field in fields:
        got = boss.post(path, {field: "late", "expected_revision": before["revision"]})
        assert bt.answer(got) == (409, "wrong_state"), f"{field} must be fixed after issue: {got.json}"
    for field, value in (("total_amount", 1), ("balance_amount", 0), ("state", "draft"), ("number", "X"),
                         ("due_on", "2030-01-01"), ("account", 1), ("bill_to", {}), ("lines", [])):
        boss.post(path, {field: value, "expected_revision": before["revision"]})
    assert Invoice.objects.filter(pk=draft.pk).values().get() == before, "an issued invoice changed"
