"""What a signed-in customer sees of their own bills, and that it is all they see."""
from testit import helpers as th
from tests.test_billing import _helpers as bt

SEE = "view_account_billing"
SECRETS = ("NOTE-SECRET", "REFERENCE-SECRET", "WHY-SECRET", "STAFF-SECRET", "EXEMPT-SECRET", "PAPER-SECRET")


def _bills(w, account):
    """One invoice of each kind. Everything planted here must stay private."""
    from mojo.apps.billing.models import BillingAccount
    from mojo.apps.billing.services import invoices, payments
    BillingAccount.objects.filter(pk=account.pk).update(internal_notes="NOTE-SECRET")
    paid = w.issued(account, 100, reference="JOB-7", customer_note="Thank you", internal_notes="NOTE-SECRET")
    w.pay(account, 60, paid, reference="REFERENCE-SECRET", received_on="2026-11-02")
    w.pay(account, 10, paid, reference="REFERENCE-SECRET", received_on="2026-11-01")
    bounced = w.pay(account, 5, paid, reference="REFERENCE-SECRET")
    payments.return_payment(bounced, "WHY-SECRET")
    void, dropped, forgiven = w.issued(account), w.draft(account), w.issued(account)
    invoices.void(void, "WHY-SECRET")
    invoices.void(dropped, "WHY-SECRET")
    invoices.write_off(forgiven, "WHY-SECRET")
    return dict(shown=[paid, void, forgiven], hidden=[w.draft(account), dropped])


def _priced(w, account):
    """An issued invoice with a discount, shipping, a charge and a credit note."""
    from mojo.apps.billing.services import credits, discounts, drafts, invoices
    w.option(description="NOTE-SECRET")
    discounts.add_discount(account, name="Ten", percent_bps=1000, reason="WHY-SECRET")
    bill = invoices.create_invoice(account, bt.lines(1000), shipping={"option": "ground"},
                                   ship_to={"country": "US"})
    drafts.add_line(bill, "WHY-SECRET", description="Rush", quantity=1, unit_amount=50)
    invoices.issue(bill)
    credits.credit(bill, "WHY-SECRET", [{"line": bill.lines.first().pk, "amount": 400}],
                   customer_note="Sorry")
    return bill


def _world(opts, name):
    w = bt.World(opts, name, legal_name="Issuer Ltd")
    top = w.group()
    own = w.group(top)
    closed = w.group()
    groups = dict(own=own, child=w.group(own), parent=top, other=w.group(), closed=closed,
                  under_closed=w.group(closed))
    accounts = {key: w.account(group) for key, group in groups.items()}
    person = w.user()
    accounts["person"] = w.account(user=person)
    bills = {key: _bills(w, account) for key, account in accounts.items()}
    closed.is_active = False
    closed.save()
    return w, groups, accounts, bills, person


@th.django_unit_test("customer: each caller sees exactly their own bills")
def test_who_sees_what(opts):
    from mojo.apps.account.models.user_api_key import UserAPIKey
    w, groups, accounts, bills, person = _world(opts, "cust-who")
    own, child = groups["own"], groups["child"]
    member = w.member(own, SEE)
    twice = w.member(own, SEE)
    w.member(groups["other"], SEE, user=twice)
    w.member(own, user=person)
    callers = {
        "a member": (w.signed_in(member), {"own"}),
        "a member without the permission": (w.signed_in(w.member(own)), set()),
        "a member with staff permissions only": (w.signed_in(w.member(own, *bt.STAFF)), set()),
        "a child's member": (w.signed_in(w.member(child, SEE)), {"child"}),
        "a parent's member": (w.signed_in(w.member(groups["parent"], SEE)), {"parent"}),
        "a member of two": (w.signed_in(twice), {"own", "other"}),
        "a member of a closed group": (w.signed_in(w.member(groups["closed"], SEE)), set()),
        "a member under a closed group": (w.signed_in(w.member(groups["under_closed"], SEE)), set()),
        "global staff": (w.staff(), set()),
        "a person with their own account": (w.signed_in(person), {"person"}),
        "that person's own API key": (
            bt.Caller(opts.client, UserAPIKey.create_for_user(person, label="billing").token), {"person"}),
        "a group's key": (w.key(own, SEE), {"own"}),
        "a key without the permission": (w.key(own), set()),
        "a parent's key": (w.key(groups["parent"], SEE), {"parent"}),
        "a key acting as a member of two": (w.key(own, user=twice, override_user=True), {"own"}),
        "a key linked to the person": (w.key(own, SEE, user=person), {"own"}),
        "a key acting as the person": (w.key(own, user=person, override_user=True), set()),
    }
    for who, (caller, expected) in callers.items():
        got = caller.get("my/accounts", size=100)
        assert got.status_code == 200, f"{who} listing accounts: {got.status_code} {got.json}"
        seen = {row["uuid"] for row in got.json["data"]}
        assert seen == {accounts[name].uuid for name in expected}, \
            f"{who} must see the accounts of {sorted(expected)}"
        seen = {row["uuid"] for row in caller.get("my/invoices", size=100).json["data"]}
        assert seen == {bill.uuid for name in expected for bill in bills[name]["shown"]}, \
            f"{who} must see the numbered invoices of {sorted(expected)}"
        for name, account in accounts.items():
            one = caller.get("my/invoices", account=account.uuid)
            if name in expected:
                assert one.json["count"] == 3, f"{who} narrowing to {name}: {one.json}"
            else:
                assert bt.answer(one) == (404, "not_found"), f"{who} must not open the {name} account"
            shown = caller.get(f"my/invoice/{bills[name]['shown'][0].uuid}")
            assert (shown.status_code == 200) == (name in expected) and shown.status_code in (200, 404), \
                f"{who} reading an invoice of {name}: {shown.status_code}"
            hidden = caller.get(f"my/invoice/{bills[name]['hidden'][0].uuid}")
            assert bt.answer(hidden) == (404, "not_found"), f"{who} must not see a draft of {name}"
    key = callers["a parent's key"][0]
    got = key.get("my/accounts", group=child.pk)
    seen = {row["uuid"] for row in got.json["data"]} if got.status_code == 200 else set()
    assert accounts["child"].uuid not in seen, "a parent's key must not reach the child by naming it"


@th.django_unit_test("customer: billed by two companies, both show, and only their own bills")
def test_two_billers(opts):
    w = bt.World(opts, "cust-billers")
    group = w.group()
    mine = [w.account(group), w.account(group, issuer=w.new_issuer())]
    w.issued(w.account(issuer=mine[1].issuer))
    bills = {w.issued(account).uuid for account in mine}
    caller = w.signed_in(w.member(group, SEE))
    assert {row["uuid"] for row in caller.get("my/accounts").json["data"]} == {a.uuid for a in mine}, \
        "an account with each company"
    assert {row["uuid"] for row in caller.get("my/invoices").json["data"]} == bills, "and the bills of both"


@th.django_unit_test("customer: the newest membership decides, as in the framework")
def test_two_memberships(opts):
    w = bt.World(opts, "cust-two")
    group = w.group()
    w.account(group)
    for first, second, count in (((SEE,), (), 0), ((), (SEE,), 1)):
        person = w.member(group, *first)
        w.member(group, *second, user=person)
        assert group.get_member_for_user(person).permissions == {p: True for p in second}, \
            "the framework uses the newest membership"
        assert w.signed_in(person).get("my/accounts").json["count"] == count, "and so must billing"


@th.django_unit_test("customer: unknown, malformed and foreign ids get one answer")
def test_one_not_found(opts):
    w = bt.World(opts, "cust-404")
    group = w.group()
    caller = w.signed_in(w.member(group, SEE))
    w.account(group)
    foreign = w.account()
    bill = w.issued(foreign)
    bodies = set()
    for bad in ("0" * 32, "nope", "%00", "a%00" * 8, "a" * 3000, bill.uuid, bill.uuid.upper(), str(bill.pk)):
        got = caller.get(f"my/invoice/{bad}")
        assert bt.answer(got) == (404, "not_found"), f"invoice {bad[:12]!r}: {got.status_code} {got.json}"
        bodies.add(str(got.json))
    assert len(bodies) == 1, f"the answers differ, so an id can be probed: {bodies}"
    for bad in ("0" * 32, "nope", "\x00", foreign.uuid, str(foreign.pk), ""):
        assert bt.answer(caller.get("my/invoices", account=bad)) == (404, "not_found"), f"account {bad[:12]!r}"


@th.django_unit_test("customer: private text never appears, whatever is asked for")
def test_nothing_private(opts):
    from mojo.apps.account.models import User
    from mojo.apps.billing.models import TaxExemption
    w = bt.World(opts, "cust-priv")
    group = w.group()
    account = w.account(group)
    clerk = w.user(*bt.STAFF)
    User.objects.filter(pk=clerk.pk).update(display_name="STAFF-SECRET")
    bills = _bills(w, account)
    bills["shown"].append(_priced(w, account))
    TaxExemption.objects.create(account=account, region="US-TX", reason="EXEMPT-SECRET",
                                certificate_number="PAPER-SECRET", starts_on="2020-01-01")
    done = w.signed_in(clerk).post("payment", bt.payment_body(
        account, 5, reference="REFERENCE-SECRET", invoices=[{"invoice": bills["shown"][0].pk}]))
    assert done.status_code == 200, f"the clerk records a payment: {done.json}"
    caller = w.signed_in(w.member(group, SEE))
    asks = ({}, {"graph": "default"}, {"graph": "list"}, {"state": "draft"}, {"internal_notes": "NOTE-SECRET"},
            {"_mode": "count"}, {"_mode": "stats"}, {"download_format": "csv"}, {"search": "SECRET"},
            {"sort": "internal_notes"}, {"group": group.pk, "graph": "default"})
    paths = ["my/accounts", "my/invoices"] + [f"my/invoice/{bill.uuid}" for bill in bills["shown"]]
    for path in paths:
        plain = caller.get(path)
        for ask in asks:
            got = caller.get(path, **ask)
            text = str(got.response)
            found = [word for word in (*SECRETS, clerk.username) if word in text]
            assert not found, f"{path} with {ask} shows {found}"
            assert got.json == plain.json, f"{path} with {ask} must answer as if nothing was added"
        assert "'id'" not in str(plain.json), f"{path} shows a database id"
        assert caller.post(path, {"customer_note": "x"}).status_code in (403, 404, 405), f"{path} is read only"


@th.django_unit_test("customer: the shape of an account and an invoice")
def test_shapes(opts):
    from mojo.apps.billing.models import BillingAccount, IssuerProfile
    w = bt.World(opts, "cust-shape", legal_name="Issuer Ltd", address={"city": "Old"}, email="old@example.com")
    group = w.group()
    account = w.account(group, po_number="PO-5")
    paid, void, forgiven = _bills(w, account)["shown"]
    caller = w.signed_in(w.member(group, SEE))
    row = caller.get("my/accounts").json["data"][0]
    assert set(row) == {
        "uuid", "name", "mode", "currency", "credit_amount", "group", "can", "billing_address", "shipping_address",
        "tax_number", "tax_number_confirmed", "tax_exemptions"}, f"account fields: {sorted(row)}"
    listed = {"uuid", "number", "status", "mode", "currency", "tax_amount", "total_amount", "balance_amount", "issued_on",
              "due_on", "revision", "needs_approval", "charge_on"}
    rows = {row["uuid"]: row for row in caller.get("my/invoices").json["data"]}
    assert all(set(row) == listed for row in rows.values()), "invoice list fields"
    assert [rows[bill.uuid]["status"] for bill in (paid, void, forgiven)] == ["part_paid", "void", "closed"], \
        "a customer never reads that a debt was written off"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(legal_name="New", address={}, email="")
    BillingAccount.objects.filter(pk=account.pk).update(name="New", email="")
    full = caller.get(f"my/invoice/{paid.uuid}").json["data"]
    assert set(full) == listed | {
        "subtotal_amount", "discount_amount", "shipping_amount", "credited_amount", "paid_amount",
        "po_number", "reference", "bill_to", "ship_to", "shipping_name", "issuer", "customer_note",
        "payment_instructions", "lines", "payments", "credit_notes", "can_pay_online", "pay_with", "account",
        "is_disputed", "refunds", "transfer", "taxes", "tax_notes", "replaces", "replaced_by", "pay_by"}, \
        f"invoice fields: {sorted(full)}"
    assert full["po_number"] == "PO-5" and full["issuer"] == {
        "name": "Issuer Ltd", "address": {"city": "Old"}, "email": "old@example.com", "timezone": "UTC",
        "logo_url": "", "brand_color": "", "footer": "", "tax_ids": []}, \
        f"the issuer is shown as it was at issue: {full['issuer']}"
    assert full["bill_to"] == {"name": "Customer", "address": {}, "email": "ap@example.com", "tax_number": ""}, \
        f"and so is the customer: {full['bill_to']}"
    assert set(full["lines"][0]) == {
        "row", "kind", "title", "description", "count", "quantity", "unit_amount", "each_amount", "interval",
        "is_part", "list_amount", "discount_amount", "waived_amount", "net_amount", "tax_amount", "tax_name",
        "tax_percent", "zero_tax_reason", "detail", "period_start", "period_end"}, f"line fields: {sorted(full['lines'][0])}"
    assert set(full["payments"][0]) == {"uuid", "status", "amount", "currency", "method_kind", "paid_with", "brand",
                                        "last4", "received_on"}, "payment fields"
    assert [full["payments"][0][name] for name in ("paid_with", "brand", "last4")] == ["", "", ""], \
        f"staff recorded this one by hand: {full['payments'][0]}"
    assert [p["amount"] for p in full["payments"]] == [10, 60] and full["paid_amount"] == 70, \
        f"payments are oldest first, without the returned one: {full['payments']}"
    assert full["payments"][0]["received_on"] == "2026-11-01", "dates are plain text"
    full = caller.get(f"my/invoice/{_priced(w, account).uuid}").json["data"]
    assert [full[name] for name in ("subtotal_amount", "discount_amount", "shipping_amount", "total_amount",
                                    "credited_amount", "balance_amount", "paid_amount")] == \
        [1050, 100, 750, 1700, 400, 1300, 0], f"the amounts add up: {full}"
    assert (full["shipping_name"], full["ship_to"], full["status"]) == ("Ground", {"country": "US"}, "open"), \
        f"how and where it ships: {full}"
    note = full["credit_notes"][0]
    assert set(note) == {"number", "issued_on", "tax_amount", "total_amount", "customer_note"} and \
        (note["total_amount"], note["customer_note"]) == (400, "Sorry"), f"credit note fields: {note}"


@th.django_unit_test("customer: pages are bounded")
def test_paging(opts):
    w = bt.World(opts, "cust-page")
    group = w.group()
    account = w.account(group)
    bills = [w.issued(account) for _ in range(3)]
    caller = w.signed_in(w.member(group, SEE))
    page = caller.get("my/invoices", size=2, start=1).json
    assert (page["count"], page["start"], page["size"]) == (3, 1, 2), f"page details: {page}"
    assert [row["uuid"] for row in page["data"]] == [bills[1].uuid, bills[0].uuid], "newest first"
    for size, used in ((1000, 100), (0, 1), (-5, 1), ("abc", 10)):
        assert caller.get("my/invoices", size=size).json["size"] == used, f"size={size} must become {used}"
    assert caller.get("my/invoices", start=-3).status_code == 200, "a negative start is the first page"
    for path in ("my/accounts", "my/invoices"):
        far = caller.get(path, start=10 ** 30)
        assert far.status_code == 200, f"{path}: a huge start must not fail: {far.status_code}"
        assert far.json["data"] == [], f"{path}: a start past the last row is an empty page"
