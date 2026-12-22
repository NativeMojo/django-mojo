"""Who reaches which billing records: their own group and its children, nothing else."""
from testit import helpers as th
from tests.test_billing import _helpers as bt


def _rows(w, account):
    """One of each record on an account, enough to try every request once."""
    w.pay(account, 50)
    return dict(draft=w.draft(account), bill=w.issued(account), second=w.issued(account),
                payment=w.pay(account, 10))


def _requests(account, rows, group):
    """Every staff request on one account, as (name, path, body). No body is a read."""
    where = {"group": group.pk} if group else {}
    draft, bill, second, payment = rows["draft"], rows["bill"], rows["second"], rows["payment"]
    yield "read account", f"account/{account.pk}", None
    yield "read invoice", f"invoice/{bill.pk}", None
    yield "read payment", f"payment/{payment.pk}", None
    yield "edit account", f"account/{account.pk}", {
        **where, "name": "Changed", "expected_revision": bt.fresh(account).revision}
    yield "edit invoice", f"invoice/{draft.pk}", {
        **where, "po_number": "Changed", "expected_revision": bt.fresh(draft).revision}
    yield "create invoice", "invoice", {
        **where, "account": account.pk, "idempotency_key": bt.new_key(),
        "lines": [{"quantity": 1, "unit_amount": 5}]}
    yield "record payment", "payment", {**where, **bt.payment_body(account, 5)}
    yield "issue", f"invoice/{draft.pk}", {**where, "issue": bt.action(draft)}
    yield "use_credit", f"invoice/{bill.pk}", {**where, "use_credit": bt.action(bill, amount=5)}
    yield "void", f"invoice/{bill.pk}", {**where, "void": bt.action(bill, reason="x")}
    yield "write_off", f"invoice/{second.pk}", {**where, "write_off": bt.action(second, reason="x")}
    yield "return_payment", f"payment/{payment.pk}", {
        **where, "return_payment": bt.action(payment, reason="x")}


def _send(caller, path, body, group):
    if body is None:
        return caller.get(path, **({"group": group.pk} if group else {}))
    return caller.post(path, body)


def _stored(account):
    from mojo.apps.billing.models import BillingAccount, BillingEvent, Invoice, Payment
    return [list(BillingAccount.objects.filter(pk=account.pk).values())] + [
        list(model.objects.filter(account=account).order_by("pk").values())
        for model in (Invoice, Payment, BillingEvent)]


def _family(w):
    """The caller's group, its child, and every group they must not reach."""
    top = w.group()
    own = w.group(top)
    closed = w.group(is_active=False)
    groups = dict(own=own, child=w.group(own), parent=top, sibling=w.group(top),
                  other=w.group(), inactive=closed, under_inactive=w.group(closed))
    billers = {"other": w.new_issuer()}
    return groups, {name: w.account(group, issuer=billers.get(name)) for name, group in groups.items()}


def _callers(w, own):
    person = w.member(own, *bt.STAFF)
    return dict(member=w.signed_in(person), key=w.key(own, *bt.STAFF),
                key_as_member=w.key(own, user=person, override_user=True))


@th.django_unit_test("access: members and keys reach their own group and its children")
def test_own_and_child(opts):
    w = bt.World(opts, "acc-own")
    groups, accounts = _family(w)
    for who, caller in _callers(w, groups["own"]).items():
        for name in ("own", "child"):
            rows = _rows(w, accounts[name])
            for what, path, body in _requests(accounts[name], rows, groups[name]):
                got = _send(caller, path, body, groups[name])
                assert got.status_code == 200, \
                    f"{who} must be able to {what} in {name}: {got.status_code} {got.json}"
            bt.assert_books(accounts[name])


@th.django_unit_test("access: parent, sibling, other and inactive groups are refused, unchanged")
def test_foreign_groups(opts):
    w = bt.World(opts, "acc-foreign")
    groups, accounts = _family(w)
    person = w.account(user=w.user())
    callers = _callers(w, groups["own"])
    foreign = {name: accounts[name] for name in accounts if name not in ("own", "child")}
    for name, account in {**foreign, "person": person}.items():
        rows = _rows(w, account)
        before = _stored(account)
        for who, caller in callers.items():
            for sent in filter(None, (groups["own"], groups.get(name))):
                for what, path, body in _requests(account, rows, sent):
                    got = _send(caller, path, body, sent)
                    assert got.status_code in (403, 404), \
                        f"{who} must not {what} on the {name} account sending group {sent.name}: {got.status_code}"
        assert _stored(account) == before, f"a refused request changed the {name} account"


@th.django_unit_test("access: lists show only reachable rows")
def test_lists(opts):
    w = bt.World(opts, "acc-list")
    groups, accounts = _family(w)
    accounts["person"] = w.account(user=w.user())
    names = {account.pk: name for name, account in accounts.items()}
    for account in accounts.values():
        _rows(w, account)

    def seen(caller, path, **params):
        got = caller.get(path, size=100, **params)
        rows = got.json["data"] if got.status_code == 200 else []
        return {names.get(row["id" if path == "account" else "account_id"]) for row in rows}
    for who, caller in _callers(w, groups["own"]).items():
        for path in ("account", "invoice", "payment", "event"):
            mine = seen(caller, path)
            assert "own" in mine and mine <= {"own", "child"}, f"{who} listing {path} saw {mine}"
            assert seen(caller, path, group=groups["child"].pk) == {"child"}, \
                f"{who} listing {path} for the child must see exactly the child"
            for name, group in groups.items():
                found = seen(caller, path, group=group.pk)
                assert found <= {"own", "child"}, f"{who} listing {path} for {name} saw {found}"
        issuers = caller.get("issuer")
        assert issuers.status_code == 403 or not issuers.json["data"], f"{who} must not list issuers"
        assert caller.get(f"issuer/{w.issuer.pk}").status_code == 403, f"{who} must not read an issuer"
    staff = w.staff("view_billing")
    everything = set().union(*(seen(staff, "account", issuer=issuer) for issuer in (
        w.issuer.pk, accounts["other"].issuer_id)))
    assert everything == set(accounts), f"global staff see every account, got {everything}"


@th.django_unit_test("access: creating an account needs the permission on that payer")
def test_create_account(opts):
    from mojo.apps.billing.models import BillingAccount
    w = bt.World(opts, "acc-new")
    groups, _ = _family(w)
    person = w.user()
    for who, caller in _callers(w, groups["own"]).items():
        slug = w.new_issuer().slug
        for name, group in groups.items():
            got = caller.post("account", {"group": group.pk, "name": "New", "issuer": slug})
            allowed = name in ("own", "child")
            assert (got.status_code == 200) == allowed and got.status_code in (200, 403, 404), \
                f"{who} creating an account in {name}: {got.status_code} {got.json}"
        real = caller.post("account", {"user": person.pk, "name": "New", "issuer": slug})
        fake = caller.post("account", {"user": 10 ** 9, "name": "New", "issuer": slug})
        assert real.status_code == fake.status_code == 403, \
            f"{who} must get the same refusal for a real and an unknown person"
        assert BillingAccount.objects.filter(issuer__slug=slug).count() == 2, f"{who} made extra accounts"
    slug = w.new_issuer().slug
    staff = w.staff("manage_billing")
    assert staff.post("account", {"user": person.pk, "name": "New", "issuer": slug}).status_code == 200, \
        "global staff can bill a person"


@th.django_unit_test("access: each permission opens only its own part")
def test_each_permission(opts):
    w = bt.World(opts, "acc-perm")
    group = w.group()
    account = w.account(group)
    rows = _rows(w, account)
    reads = {"read account", "read invoice", "read payment"}
    money_in = {"record payment", "return_payment"}
    before = _stored(account)
    for perms, allowed in ((["view_billing"], reads), (["record_payments"], reads | money_in),
                           (["manage_billing"], None), (["billing"], set()),
                           (["view_account_billing"], set()), ([], set())):
        caller = w.signed_in(w.member(group, *perms))
        for what, path, body in _requests(account, rows, group):
            if allowed is None:
                if what not in money_in:
                    continue
            elif what in allowed:
                if body is None:
                    got = _send(caller, path, body, group)
                    assert got.status_code == 200, f"{perms} must {what}: {got.status_code}"
                continue
            got = _send(caller, path, body, group)
            assert got.status_code in (403, 404), f"{perms} must not {what}: {got.status_code}"
    assert _stored(account) == before, "a refused request changed something"
    nobody = opts.client.get(f"/api/billing/account/{account.pk}", headers={"Authorization": ""})
    assert nobody.status_code in (401, 403), f"a signed-out caller must be refused: {nobody.status_code}"


@th.django_unit_test("access: nothing can be deleted or changed in bulk")
def test_no_delete(opts):
    w = bt.World(opts, "acc-del")
    account = w.account()
    rows = _rows(w, account)
    boss = w.staff(*bt.STAFF, "configure_billing")
    before = _stored(account)
    for path in (f"account/{account.pk}", f"invoice/{rows['draft'].pk}",
                 f"payment/{rows['payment'].pk}", f"issuer/{w.issuer.pk}"):
        assert boss.delete(path).status_code in (403, 404, 405), f"DELETE {path} must be refused"
    event = boss.get("event", account=account.pk).json["data"][0]["id"]
    assert boss.post(f"event/{event}", {"reason": "x"}).status_code in (403, 404, 405), \
        "an event cannot be edited"
    assert boss.post("event", {"kind": "x"}).status_code in (403, 404, 405), "an event cannot be posted"
    assert _stored(account) == before, "a refused request changed something"
