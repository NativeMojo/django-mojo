"""A second person for money calls at or above the issuer's limit."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing.refunds import _paid

DECIDE = "approve_money"


def _world(opts, name, limit=1000):
    w = bt.World(opts, name, second_approval_amount=limit)
    account = w.account(w.group())
    asker = w.user(*bt.STAFF, DECIDE)
    return w, account, w.signed_in(asker), w.staff(*bt.STAFF, DECIDE)


def _waiting(response):
    """The request a reply names, or None when the call went through."""
    from mojo.apps.billing.models import ApprovalRequest
    assert response.status_code == 200, f"{response.status_code} {response.json}"
    found = response.json["data"].get("approval")
    return found and ApprovalRequest.objects.get(pk=found["id"])


def _decide(caller, row, name="approve", **values):
    return caller.post(f"approval/{row.pk}", {name: bt.action(row, **values)})


def _pay(caller, account, amount, **values):
    return caller.post("payment", bt.payment_body(account, amount, **values))


def _online(w, sandbox, account, amount):
    """An online payment with this much left, because its invoice was credited."""
    from mojo.apps.billing.services import attempts, credits
    bill = w.issued(account, amount)
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempt = attempts.sync(attempt)
    credits.credit(bill, "x")
    return attempt.payment


def _count(model, account):
    return model.objects.filter(account=account).count()


@th.django_unit_test("approval: a payment at the limit waits, and someone else approves it")
def test_payment(opts):
    from mojo.apps.billing.models import BillingEvent, Payment
    from mojo.helpers import dates
    w, account, asker, _ = _world(opts, "appr")
    approver = w.user(*bt.STAFF, DECIDE)
    boss = w.signed_in(approver)
    bill = w.issued(account, 1000)
    assert _waiting(_pay(asker, account, 999)) is None, "below the limit nobody else is needed"
    BillingEvent.objects.filter(account=account, kind="payment.cleared").update(
        created=dates.utcnow() - datetime.timedelta(hours=25))
    body = bt.payment_body(account, 1000, invoices=[{"invoice": bill.pk}], reference="CHK 9")
    before = _count(Payment, account)
    got = asker.post("payment", body)
    row = _waiting(got)
    assert row and {"id", "status", "amount", "expires_at"} <= set(got.json["data"]["approval"]), f"{got.json}"
    assert (row.shown_status(), row.amount, row.kind) == ("waiting", 1000, "manual_payment"), "it waits"
    assert 6 <= (row.expires_at - dates.utcnow()).days <= 7, f"for 7 days: {row.expires_at}"
    assert _count(Payment, account) == before and bt.fresh(bill).balance_amount == 1000, "nothing moved"
    assert _waiting(asker.post("payment", body)).pk == row.pk, "a retry finds the same request"
    assert bt.answer(asker.post("payment", {**body, "amount": 1001})) == (409, "idempotency_conflict"), \
        "the same request ID with another amount is refused"
    assert bt.answer(_decide(asker, row)) == (403, "own_request"), "nobody approves their own request"
    done = _decide(boss, row)
    assert done.status_code == 200 and done.json["data"]["status"] == "approved", f"{done.json}"
    paid = Payment.objects.get(pk=done.json["data"]["result_id"])
    assert (paid.amount, paid.reference, bt.fresh(bill).balance_amount) == (1000, "CHK 9", 0), "now it is done"
    assert BillingEvent.objects.get(payment=paid).data["approval"] == row.pk, "the payment's event names it"
    row = bt.fresh(row)
    assert (row.decided_by_id, row.decided_actor.get("user_id")) == (approver.pk, approver.pk) and row.decided_at, \
        f"who approved it is kept: {row.decided_by_id} {row.decided_actor} {row.decided_at}"
    again = _decide(boss, row)
    assert again.status_code == 200 and _count(Payment, account) == before + 1, "approving twice pays once"
    final = asker.post("payment", body)
    assert final.json["data"].get("id") == paid.pk, f"the asker's retry now gets the payment: {final.json}"
    kinds = list(BillingEvent.objects.filter(account=account, kind__startswith="approval").order_by(
        "pk").values_list("kind", flat=True))
    assert kinds == ["approval.requested", "approval.approved"], f"both steps are on record: {kinds}"
    bt.assert_books(account)


@th.django_unit_test("approval: without a limit nothing waits, and Python calls never do")
def test_no_limit(opts):
    from mojo.apps.billing.models import IssuerProfile
    w, account, asker, _ = _world(opts, "appr-none", limit=None)
    assert _waiting(_pay(asker, account, 10 ** 9)) is None, "no limit is set"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(second_approval_amount=1)
    assert w.pay(account, 5000).amount == 5000, "a project's own call is trusted"
    issuer = bt.fresh(w.issuer)
    issuer.set_expected_revision(issuer.revision)
    issuer.second_approval_amount = 10 ** 6
    issuer.atomic_save()
    assert bt.fresh(issuer).second_approval_amount == 10 ** 6, "and so is its own change of the limit"


@th.django_unit_test("approval: with a limit of zero only what moves nothing goes through")
def test_zero(opts):
    w, account, asker, _ = _world(opts, "appr-zero", limit=0)
    draft = w.draft(account, 5000)
    assert _waiting(asker.post(f"invoice/{draft.pk}", {"issue": bt.action(draft)})) is None, \
        "nothing was added by hand to this draft"
    assert _waiting(_pay(asker, account, 1)), "everything else waits"


@th.django_unit_test("approval: every kind of money call is covered")
def test_every_kind(opts):
    from mojo.apps.billing.models import (
        ApprovalRequest, CreditNote, CreditRefund, Discount, Invoice, Payment, PendingItem, Refund)
    w, _, _, boss = _world(opts, "appr-kinds")
    asker, account = w.staff(*bt.STAFF, "refund_payments"), w.account(w.group(), mode="test")
    sandbox = w.provider()
    online, sold = _online(w, sandbox, account, 1000), w.issued(account, 1000)
    _paid(w, sandbox, sold)
    paid, bill, draft = w.pay(account, 1000), w.issued(account, 1000), w.draft(account, 5000)
    asker.post(f"invoice/{draft.pk}", {"add_discount": bt.action(
        draft, name="Big", fixed_amount=1000, reason="x")})
    new = {"account": account.pk, "reason": "x"}
    calls = {
        "goodwill": ("payment", bt.payment_body(account, 1000, method_kind="goodwill", reason="x")),
        "payment_return": (f"payment/{paid.pk}", {"return_payment": bt.action(paid, reason="x")}),
        "credit_note": (f"invoice/{bill.pk}", {"credit": bt.action(bill, reason="x")}),
        "discount": ("discount", {**new, "idempotency_key": bt.new_key(), "name": "Any", "percent_bps": 1}),
        "pending_item": ("pending_item", {**new, "idempotency_key": bt.new_key(), "description": "x",
                                          "unit_amount": 500, "quantity": 2}),
        "invoice_issue": (f"invoice/{draft.pk}", {"issue": bt.action(draft)}),
        "refund": (f"payment/{online.pk}", {"refund": bt.action(online, reason="x")}),
        "credit_refund": (f"invoice/{sold.pk}", {"credit_refund": bt.action(sold, reason="x")}),
    }

    def stored():
        return [list(model.objects.filter(account=account).order_by("pk").values())
                for model in (Payment, Invoice, CreditNote, Discount, PendingItem, Refund, CreditRefund)]
    before, rows = stored(), {}
    for kind, (path, body) in calls.items():
        rows[kind] = _waiting(asker.post(path, body))
        assert rows[kind] and rows[kind].kind == kind, f"{kind} must wait"
        assert stored() == before, f"{kind} changed something while it waits"
    assert rows["discount"].amount is None, "a percent discount has no amount yet, so it always waits"
    assert [rows[k].amount for k in rows if k != "discount"] == [1000] * 7, "each says what it moves"
    for kind, row in rows.items():
        done = _decide(boss, row)
        assert done.json["data"]["status"] == "approved" and done.json["data"]["result_id"], f"{kind}: {done.json}"
    assert [_count(model, account) for model in (CreditNote, Discount, PendingItem, Refund)] == [3, 1, 1, 2], \
        "all are done"
    assert (bt.fresh(draft).state, bt.fresh(paid).state) == ("issued", "returned"), "and the actions too"
    assert ApprovalRequest.objects.filter(account=account, state="approved").count() == 8, "eight requests"
    bt.assert_books(account)


@th.django_unit_test("approval: small amounts add up over a day, per kind and account")
def test_splitting(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.helpers import dates
    w, account, _, boss = _world(opts, "appr-split")
    asker, sandbox = w.staff(*bt.STAFF, "refund_payments"), w.provider()
    assert _waiting(_pay(asker, account, 600)) is None, "600 is fine"
    row = _waiting(_pay(asker, account, 400))
    assert row and row.amount == 400, "with 400 more it is 1000, so this one waits"
    assert _waiting(_pay(asker, account, 399)) is None, "a waiting request does not count"
    other = w.account(w.group())
    assert _waiting(_pay(asker, other, 600)) is None, "another account counts by itself"
    assert _waiting(_pay(asker, account, 999, method_kind="goodwill", reason="x")) is None, "and another kind"
    third, new = w.account(w.group(), mode="test"), {"reason": "x", "idempotency_key": bt.new_key()}
    fourth = w.account(w.group())
    for kind, first, second in (
            ("discount", *(("discount", {**new, "account": fourth.pk, "name": "Off", "fixed_amount": amount,
                                         "idempotency_key": bt.new_key()}) for amount in (600, 400))),
            ("pending_item", *(("pending_item", {**new, "account": third.pk, "description": "x", "quantity": 1,
                                                 "unit_amount": amount, "idempotency_key": bt.new_key()})
                               for amount in (600, 400))),
            ("credit_note", *((f"invoice/{bill.pk}", {"credit": bt.action(bill, reason="x")})
                              for bill in (w.issued(third, 600), w.issued(third, 400)))),
            ("payment_return", *((f"payment/{paid.pk}", {"return_payment": bt.action(paid, reason="x")})
                                 for paid in (w.pay(third, 600), w.pay(third, 400)))),
            ("refund", *((f"payment/{paid.pk}", {"refund": bt.action(paid, reason="x")})
                         for paid in (_online(w, sandbox, third, 600), _online(w, sandbox, third, 400))))):
        assert _waiting(asker.post(*first)) is None, f"{kind}: 600 is fine"
        found = _waiting(asker.post(*second))
        assert found and found.kind == kind, f"{kind}: 400 more waits"
    BillingEvent.objects.filter(account=account).update(created=dates.utcnow() - datetime.timedelta(hours=25))
    assert _waiting(_pay(asker, account, 600)) is None, "a day later it starts again"
    _decide(boss, row)
    assert _waiting(_pay(asker, account, 399)) is None, "what a second person saw does not count"


@th.django_unit_test("approval: an issue covers only what was added by hand to that draft")
def test_issue(opts):
    from mojo.apps.billing.services import discounts, invoices, pending
    w, account, asker, boss = _world(opts, "appr-issue")
    discounts.add_discount(account, name="Standing", percent_bps=5000, reason="Deal")
    pending.add_pending(account, "Overage", 5000, reason="x")
    bill = invoices.create_invoice(account, bt.lines(90000), include_pending=True)
    assert _waiting(asker.post(f"invoice/{bill.pk}", {"issue": bt.action(bill)})) is None, \
        "a large invoice, a standing discount and a waiting charge need nobody here"
    draft = w.draft(account, 5000)
    helper = w.staff(*bt.STAFF, DECIDE)
    helper.post(f"invoice/{draft.pk}", {"add_line": bt.action(
        draft, description="Rush", quantity=1, unit_amount=1000, reason="x")})
    row = _waiting(asker.post(f"invoice/{draft.pk}", {"issue": bt.action(draft)}))
    assert row and row.amount == 1000, "a charge added by hand counts"
    assert bt.answer(_decide(helper, row)) == (403, "own_request"), "whoever added it cannot approve it"
    helper.post(f"invoice/{draft.pk}", {"add_line": bt.action(
        draft, kind="item", description="More", quantity=1, unit_amount=9000, reason="x")})
    done = _decide(boss, row)
    assert done.json["data"]["status"] == "failed" and done.json["data"]["error"], \
        f"the draft changed after it was asked for, though not the amount: {done.json}"
    assert bt.fresh(draft).state == "draft", "and nothing was issued"

    def ask():
        return _waiting(asker.post(f"invoice/{draft.pk}", {"issue": bt.action(draft)}))
    assert _decide(boss, ask(), "reject", reason="Explain it").json["data"]["status"] == "rejected", "not yet"
    row = ask()
    assert bt.answer(_decide(helper, row)) == (403, "own_request"), "still not whoever added to it"
    assert _decide(boss, row).json["data"]["status"] == "approved" and bt.fresh(draft).state == "issued", \
        "whoever decided an earlier request may approve the next one"


@th.django_unit_test("approval: discounts entered on an invoice count together, however they are split")
def test_hand_discounts(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import discounts
    w, account, asker, boss = _world(opts, "appr-hand")

    def draft(payer, *amounts):
        """A draft made over REST with these discounts on it."""
        got = asker.post("invoice", {
            "account": payer.pk, "idempotency_key": bt.new_key(), "lines": bt.lines(9000),
            "discounts": [{"name": f"Off {i}", "fixed_amount": amount, "reason": "x"}
                          for i, amount in enumerate(amounts)]})
        return Invoice.objects.get(pk=got.json["data"]["id"])

    def add(row, **terms):
        got = asker.post(f"invoice/{row.pk}", {"add_discount": bt.action(
            bt.fresh(row), name="More", reason="x", **terms)})
        assert got.status_code == 200, f"{got.json}"

    def issue(row):
        row = bt.fresh(row)
        return _waiting(asker.post(f"invoice/{row.pk}", {"issue": bt.action(row)}))
    split = draft(account, 400, 300)
    add(split, fixed_amount=300)
    row = issue(split)
    assert row and row.amount == 1000, f"400 + 300 + 300 is the limit, so it waits: {row and row.amount}"
    assert bt.answer(_decide(asker, row)) == (403, "own_request"), "and not one person alone"
    assert _decide(boss, row).json["data"]["status"] == "approved", "someone else can approve it"
    mixed = draft(w.account(w.group()), 550)
    add(mixed, percent_bps=500)
    row = issue(mixed)
    assert row and row.amount == 1000, f"a percent counts for what it takes off: {row and row.amount}"
    other = w.account(w.group())
    assert issue(draft(other, 500, 499)) is None, "999 in all is below the limit"
    row = issue(draft(other, 1))
    assert row and row.amount == 1, "1 more on the next invoice reaches it"
    kept = w.account(w.group())
    discounts.add_discount(kept, name="Standing", fixed_amount=5000, reason="Deal")
    assert issue(draft(kept, 999)) is None, "the account's own discount had its own check"


@th.django_unit_test("approval: what cannot work is refused at once, and what stops working fails")
def test_failures(opts):
    from mojo.apps.billing.models import ApprovalRequest, CreditNote
    from mojo.apps.billing.services import credits
    w, account, asker, boss = _world(opts, "appr-fail")
    bill = w.issued(account, 2000)
    ask = {"credit": bt.action(bill, reason="x", lines=[{"line": bill.lines.get().pk, "amount": 2001}])}
    assert bt.answer(asker.post(f"invoice/{bill.pk}", ask)) == (422, "over_limit"), "nobody is asked for nothing"
    assert not ApprovalRequest.objects.filter(account=account).exists(), "so no request is made"
    row = _waiting(asker.post(f"invoice/{bill.pk}", {"credit": bt.action(bill, reason="x")}))
    assert row.amount == 2000, "all of it"
    credits.credit(bill, "x", [{"line": bill.lines.get().pk, "amount": 500}])
    done = _decide(boss, row).json["data"]
    assert done["status"] == "failed" and "amount changed" in done["error"], f"another amount is not approved: {done}"
    assert CreditNote.objects.filter(invoice=bill).count() == 1, "and nothing was credited"
    assert bt.answer(_decide(boss, row)) == (409, "wrong_state"), "a failed request is over"


@th.django_unit_test("approval: reject, expiry, revision and who may decide")
def test_decide(opts):
    from mojo.apps.billing.models import ApprovalRequest, Payment
    from mojo.apps.billing.services import approvals
    from mojo.helpers import dates
    w, account, asker, boss = _world(opts, "appr-who")
    before = _count(Payment, account)

    def ask(caller=asker):
        return _waiting(_pay(caller, account, 5000))
    row = ask()
    assert bt.answer(_decide(boss, row, "reject")) == (400, "invalid_field"), "a rejection needs a reason"
    assert _decide(boss, row, "reject", reason="No").json["data"]["status"] == "rejected", "rejected"
    assert _decide(boss, row, "reject", reason="No").json["data"]["status"] == "rejected", "a repeat is fine"
    assert bt.fresh(row).decision_reason == "No", "the reason is kept"
    assert bt.answer(_decide(boss, row)) == (409, "wrong_state"), "and then it is over"
    row = ask()
    assert _decide(asker, row, "reject", reason="Oops").json["data"]["status"] == "rejected", \
        "whoever asked may take it back"
    row = ask()
    ApprovalRequest.objects.filter(pk=row.pk).update(expires_at=dates.utcnow())
    assert boss.get(f"approval/{row.pk}").json["data"]["status"] == "expired", "shown as expired"
    assert bt.answer(_decide(boss, row)) == (409, "wrong_state"), "and cannot be approved"
    row = ask()
    assert bt.refusal(approvals.approve, row, None) == "own_request", "nobody in particular cannot approve"
    old = {"approve": {**bt.action(row), "expected_revision": 9}}
    assert bt.answer(boss.post(f"approval/{row.pk}", old)) == (409, "record_changed"), "an old revision"
    for who, caller, expected in (
            ("without the permission", w.staff(*bt.STAFF), 403),
            ("with an old login", w.staff(DECIDE, age=1000), 440),
            ("of another group", w.signed_in(w.member(w.group(), DECIDE)), 403)):
        got = _decide(caller, row).status_code
        assert got == expected, f"someone {who}: expected {expected}, got {got}"
    assert boss.post(f"approval/{row.pk}", {"state": "approved", "expected_revision": 1}).status_code in (
        200, 403) and bt.fresh(row).state == "waiting", "the state is not a field anyone edits"
    assert boss.post("approval", {"account": account.pk, "kind": "goodwill"}).status_code in (403, 404, 405), \
        "a request cannot be posted"
    assert _count(Payment, account) == before, "none of this moved money"
    assert "request_key" not in str(boss.get(f"approval/{row.pk}").json), "the retry receipt stays private"


@th.django_unit_test("approval: a person approves, themselves or with their own key, and never what they asked for")
def test_identity(opts):
    from mojo.apps.account.models import User
    w, account, _, _ = _world(opts, "appr-id")
    group, person, other = account.group, w.user(), w.user()
    for user in (person, other):
        w.member(group, *bt.STAFF, DECIDE, user=user)
    signed_in, colleague = w.signed_in(person), w.signed_in(other)
    linked, theirs = (w.key(group, *bt.STAFF, DECIDE, user=user) for user in (person, other))
    acting, colleague_key = (w.key(group, user=user, override_user=True) for user in (person, other))
    first, second = (w.key(group, *bt.STAFF, DECIDE) for _ in range(2))
    for who, asks, decides, allowed in (
            ("two people", signed_in, colleague, True),
            ("a person and a key of nobody", signed_in, first, False),
            ("a person and a key that acts as a colleague", signed_in, colleague_key, True),
            ("a person's session and their linked key", signed_in, linked, False),
            ("a key acting as a person and that person", acting, signed_in, False),
            ("a person and a key that only names a colleague", signed_in, theirs, False),
            ("a key acting as a person and a key of nobody", acting, second, False),
            ("a key acting as a person and a colleague", acting, colleague, True)):
        row = _waiting(asks.post("payment", {**bt.payment_body(account, 5000), "group": group.pk}))
        got = decides.post(f"approval/{row.pk}", {"approve": bt.action(row), "group": group.pk})
        assert (got.status_code == 200) == allowed, f"{who}: {got.status_code} {got.json}"
        assert allowed or bt.answer(got) == (403, "own_request"), f"{who}: {got.json}"
        assert allowed or bt.fresh(row).state == "waiting", f"{who}: it still waits for someone else"
    row = _waiting(signed_in.post("payment", {**bt.payment_body(account, 5000), "group": group.pk}))
    body = {"approve": bt.action(row), "group": group.pk}
    got = w.group_token(other, group).post(f"approval/{row.pk}", body)
    assert bt.answer(got) == (403, "own_request"), f"a page of the group is not the colleague: {got.json}"
    assert bt.fresh(row).state == "waiting", "it still waits"
    assert colleague.post(f"approval/{row.pk}", body).status_code == 200, "the colleague signs in and approves it"
    root = w.user()
    User.objects.filter(pk=root.pk).update(is_superuser=True)
    boss = w.signed_in(bt.fresh(root))
    row = _waiting(_pay(boss, account, 5000))
    assert bt.answer(_decide(boss, row)) == (403, "own_request"), "a superuser needs a second person too"


@th.django_unit_test("approval: above the limit a person asks, and a key of nobody works below it")
def test_a_person_asks(opts):
    from mojo.apps.billing.models import ApprovalRequest, BillingEvent, Payment
    w, account, _, boss = _world(opts, "appr-asks")
    group, person = account.group, w.user()
    w.member(group, *bt.STAFF, DECIDE, user=person)
    draft = w.draft(account, 5000)
    nobody, linked = w.key(group, *bt.STAFF, DECIDE), w.key(group, *bt.STAFF, DECIDE, user=person)
    acting, page = w.key(group, user=person, override_user=True), w.group_token(person, group)
    hand = nobody.post(f"invoice/{draft.pk}", {"add_line": bt.action(
        draft, description="Rush", quantity=1, unit_amount=1000, reason="x")})
    assert hand.status_code == 200, f"a draft is not money yet: {hand.json}"
    percent = {"account": account.pk, "idempotency_key": bt.new_key(), "name": "Any", "percent_bps": 1,
               "reason": "x"}
    for who, key in (("a key of nobody", nobody), ("a key that only names a person", linked),
                     ("a group token", page)):
        assert _waiting(_pay(key, account, 100)) is None, f"{who}: small amounts go through"
        events = BillingEvent.objects.filter(account=account).count()
        for what, path, body in (
                ("a payment", "payment", bt.payment_body(account, 5000)),
                ("a percentage", "discount", percent),
                ("an issue", f"invoice/{draft.pk}", {"issue": bt.action(draft)})):
            got = key.post(path, body)
            assert bt.answer(got) == (403, "person_needed"), f"{who}, {what}: {got.status_code} {got.json}"
            assert "sign in" in got.json["error"].lower(), f"it says what to do: {got.json}"
        assert BillingEvent.objects.filter(account=account).count() == events, f"{who}: nothing was written"
    assert not ApprovalRequest.objects.filter(account=account).exists(), "and nothing waits"
    body = bt.payment_body(account, 5000)
    assert bt.answer(nobody.post("payment", body)) == (403, "person_needed"), "the key may not ask"
    row = _waiting(acting.post("payment", body))
    assert row and row.requested_by_id == person.pk, "the same request by a key that acts as a person waits"
    assert _decide(boss, row).json["data"]["status"] == "approved", "and someone else approves it"
    done = nobody.post("payment", body)
    assert done.json["data"].get("id") == Payment.objects.get(account=account, amount=5000).pk, \
        f"after that a repeat finds the payment: {done.json}"


@th.django_unit_test("approval: what a key of nobody asked for earlier can only be rejected")
def test_asked_by_nobody(opts):
    from mojo.apps.billing.models import ApprovalRequest, Payment
    w, account, asker, boss = _world(opts, "appr-old")
    before = _count(Payment, account)
    for who, by in (("a key of nobody", None), ("a key that only named a person", w.user().pk)):
        row = _waiting(_pay(asker, account, 5000))
        ApprovalRequest.objects.filter(pk=row.pk).update(requested_by=by, requested_actor={
            "credential_kind": "api_key", "api_key_id": 1, "group_id": account.group_id})
        got = _decide(boss, row)
        assert bt.answer(got) == (403, "person_needed"), f"{who}: {got.status_code} {got.json}"
        assert bt.fresh(row).state == "waiting" and _count(Payment, account) == before, f"{who}: nothing moved"
        assert _decide(boss, row, "reject", reason="Ask again").json["data"]["status"] == "rejected", \
            f"{who}: it can be rejected"


@th.django_unit_test("approval: raising the limit needs a second person, lowering it does not")
def test_limit(opts):
    from mojo.apps.billing.models import ApprovalRequest
    w, _, _, boss = _world(opts, "appr-limit")
    admin = w.staff("configure_billing", DECIDE)
    path = f"issuer/{w.issuer.pk}"

    def limit():
        return bt.fresh(w.issuer).second_approval_amount

    def edit(caller=admin, **fields):
        return caller.post(path, {"expected_revision": bt.fresh(w.issuer).revision, **fields})
    assert edit(second_approval_amount=500).json["data"]["second_approval_amount"] == 500, "lower at once"
    row = _waiting(edit(second_approval_amount=900))
    assert row and row.kind == "limit_change" and limit() == 500, "higher waits"
    assert _waiting(edit(second_approval_amount=900)).pk == row.pk, "asked twice, one request"
    for bad in ([], {}, "abc", -1):
        assert bt.answer(edit(second_approval_amount=bad)) == (400, "invalid_field"), f"{bad!r} is no limit"
    plain = boss.post(f"approval/{row.pk}", {"state": "approved", "expected_revision": 1})
    assert plain.status_code == 200 and bt.fresh(row).state == "waiting", f"no field is edited: {plain.json}"
    assert bt.answer(edit(second_approval_amount=900, legal_name="New")) == (400, "invalid_field"), \
        "it must be an edit of its own"
    assert bt.answer(admin.post(path, {"second_approval_amount": 900, "expected_revision": 1})) == \
        (409, "record_changed"), "from the current revision"
    assert bt.answer(_decide(admin, row)) == (403, "own_request"), "not by whoever asked"
    assert _decide(boss, row).json["data"]["status"] == "approved" and limit() == 900, "someone else can"
    gone = _waiting(edit(second_approval_amount=None))
    assert gone and limit() == 900, "removing it waits too"
    edit(second_approval_amount=100)
    assert _decide(boss, gone).json["data"]["status"] == "failed" and limit() == 100, \
        "a limit that changed meanwhile is not removed"
    assert edit(legal_name="Fine").json["data"]["legal_name"] == "Fine", "other edits are as before"
    assert ApprovalRequest.objects.filter(issuer=w.issuer).count() == 2, "two requests in all"


@th.django_unit_test("approval: two at once make one request, and two waiting payments both work")
def test_at_once(opts):
    from mojo.apps.billing.models import ApprovalRequest, Payment
    w, account, asker, boss = _world(opts, "appr-race")
    body = bt.payment_body(account, 5000)
    got = bt.at_once(3, lambda i: _waiting(asker.post("payment", body)).pk)
    assert len(set(got)) == 1 and ApprovalRequest.objects.filter(account=account).count() == 1, f"one: {got}"
    second = _waiting(_pay(asker, account, 6000))
    first = ApprovalRequest.objects.get(pk=got[0])
    path, decision = f"approval/{first.pk}", {"approve": bt.action(first)}
    assert set(bt.at_once(3, lambda i: boss.post(path, decision).status_code)) == {200}, "approved together"
    assert _decide(boss, second).json["data"]["status"] == "approved", "the first does not spoil the second"
    assert sorted(Payment.objects.filter(account=account).values_list("amount", flat=True)) == [5000, 6000], \
        "each is paid once"
    bt.assert_books(account)
