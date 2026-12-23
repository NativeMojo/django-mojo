"""What the staff pages need from a list: the customer, who did it, and no test money."""
from testit import helpers as th
from tests.test_billing import _helpers as bt

UNDER_AN_ACCOUNT = ("invoice", "payment", "discount", "pending_item", "credit_note", "approval", "attempt")


def _rows(w, account):
    """One of each record under an account. Returns the invoice they are about."""
    from mojo.apps.billing.models import ApprovalRequest, BillingProvider, PaymentAttempt
    from mojo.apps.billing.services import credits, discounts, pending
    from mojo.helpers import dates
    bill = w.issued(account, 1000)
    w.pay(account, 5)
    credits.credit(bill, "x", [{"line": bill.lines.get().pk, "amount": 5}])
    discounts.add_discount(account, name="Off", percent_bps=1, reason="x")
    pending.add_pending(account, "Overage", 5, reason="x")
    provider, _ = BillingProvider.objects.get_or_create(issuer=w.issuer, kind="fake", mode="test")
    PaymentAttempt.objects.create(account=account, invoice=bill, provider=provider, amount=5,
                                  currency="USD", status="failed", expires_at=dates.utcnow())
    ApprovalRequest.objects.create(issuer=w.issuer, account=account, invoice=bill, kind="credit_note",
                                   expires_at=dates.utcnow())
    return bill


@th.django_unit_test("staff lists: every record is found by its customer, and names them")
def test_customer(opts):
    w = bt.World(opts, "staff-find")
    group = w.group()
    mine = w.account(group, name="Bluebird Cafe")
    bill = _rows(w, mine)
    _rows(w, w.account(w.group(group), name="Redwood Gym"))
    _rows(w, w.account(name="Bluebird Bakery"))
    for who, caller in (("a member", w.signed_in(w.member(group, *bt.STAFF))), ("a key", w.key(group, *bt.STAFF))):
        for path in UNDER_AN_ACCOUNT:
            got = caller.get(path, search="bluebird")
            assert got.status_code == 200, f"{who} searching {path}: {got.status_code} {got.json}"
            found = got.json["data"]
            assert [row["account_id"] for row in found] == [mine.pk], \
                f"{who} finds the {path} of that customer, and none outside the group: {found}"
            assert (found[0]["account"]["name"], found[0]["account"]["id"]) == ("Bluebird Cafe", mine.pk), \
                f"a row of {path} names its customer: {found[0]}"
            if path in ("approval", "attempt"):
                one = caller.get(f"{path}/{found[0]['id']}").json["data"]
                assert found[0]["invoice_number"] == one["invoice_number"] == bill.number, \
                    f"{path} says which invoice it is about: {found[0]}"


@th.django_unit_test("staff lists: who did it, by name")
def test_names(opts):
    from mojo.apps.account.models import ApiKey
    from mojo.apps.billing.models import ApprovalRequest
    w = bt.World(opts, "staff-names", second_approval_amount=100)
    group = w.group()
    account = w.account(group)
    clerk, boss = w.member(group, *bt.STAFF), w.user("approve_money", "view_billing")
    caller, key = w.signed_in(clerk), w.key(group, *bt.STAFF, "approve_money")
    row, other = (ApprovalRequest.objects.get(pk=caller.post("payment", bt.payment_body(
        account, 100, group=group.pk)).json["data"]["approval"]["id"]) for _ in range(2))
    done = w.signed_in(boss).post(f"approval/{row.pk}", {"approve": bt.action(row)})
    key.post(f"approval/{other.pk}", {"reject": bt.action(other, reason="No")})
    assert done.json["data"]["decided_by_name"] == boss.display_name, f"the reply names them: {done.json}"
    w.pay(account, 5)
    label = f"API key {ApiKey.objects.get(group=group).pk}"

    def names(path, *fields):
        rows = caller.get(path, account=account.pk, sort="id").json["data"]
        for row in rows:
            one = caller.get(f"{path}/{row['id']}").json["data"]
            assert [one[name] for name in fields] == [row[name] for name in fields], \
                f"one {path} says the same as the list: {one}"
        return [tuple(row[name] for name in fields) for row in rows]
    asks = names("approval", "requested_by_name", "decided_by_name", "invoice_number")
    assert asks == [(clerk.display_name, boss.display_name, None), (clerk.display_name, label, None)], \
        f"requests: {asks}"
    events = names("event", "kind", "actor_name")
    assert events == [
        ("account.created", None), *[("approval.requested", clerk.display_name)] * 2,
        ("payment.cleared", boss.display_name), ("approval.approved", boss.display_name),
        ("approval.rejected", label), ("payment.cleared", None)], f"a person, a key, and nobody for billing itself: {events}"
    boss.pii_anonymize()
    asks = names("approval", "requested_by_name", "decided_by_name", "decided_by_id")
    assert asks[0] == (clerk.display_name, None, boss.pk), f"an erased person has no name: {asks}"


@th.django_unit_test("staff lists: which card or bank account paid, for who may see payments")
def test_paid_with(opts):
    from mojo.apps.billing.services import attempts
    w = bt.World(opts, "staff-paid-with")
    sandbox, group = w.provider(), w.group()
    account = w.account(group, mode="test")
    attempt = w.start(w.issued(account))
    sandbox.complete(attempt.provider_ref, "succeeded")
    payment = attempts.sync(attempt).payment
    expected = {"paid_with": "card", "brand": "visa", "last4": "4242"}
    staff = w.signed_in(w.member(group, *bt.STAFF))
    for path, row in (("payment", payment), ("attempt", attempt)):
        listed = staff.get(path, account=account.pk).json["data"][0]
        one = staff.get(f"{path}/{row.pk}").json["data"]
        for found in (listed, one):
            assert {name: found[name] for name in expected} == expected, f"{path} says what was used: {found}"
        staff.post(f"{path}/{row.pk}", {"expected_revision": bt.fresh(row).revision, "paid_with": "bank_debit",
                                        "brand": "Other", "last4": "0000"})
        row = bt.fresh(row)
        assert {name: getattr(row, name) for name in expected} == expected, f"nobody can change it: {path}"
        for who, caller in (("a member without billing permissions", w.signed_in(w.member(group))),
                            ("another group's staff", w.signed_in(w.member(w.group(), *bt.STAFF)))):
            got = caller.get(f"{path}/{row.pk}")
            assert got.status_code in (403, 404), f"{who} reading {path}: {got.status_code} {got.json}"


@th.django_unit_test("staff lists: a business can leave out its test money")
def test_test_money(opts):
    w = bt.World(opts, "staff-mode")
    group = w.group()
    live, test = w.account(group), w.account(group, mode="test")
    w.pay(live, 700)
    w.pay(test, 5)
    for who, caller in (("a member", w.signed_in(w.member(group, "view_billing"))), ("a key", w.key(group, "view_billing"))):
        for mode, amount in (("live", 700), ("test", 5)):
            got = caller.get("payment", account__mode=mode)
            assert got.status_code == 200 and [row["amount"] for row in got.json["data"]] == [amount], \
                f"{who} listing {mode} payments: {got.status_code} {got.json}"
        total = caller.get("payment", account__mode="live", _mode="top", _field="currency", _agg="sum",
                           _agg_field="amount")
        assert total.status_code == 200 and [
            (row["key"], row["value"]) for row in total.json["data"]] == [("USD", 700)], \
            f"{who} adding up live payments: {total.status_code} {total.json}"
