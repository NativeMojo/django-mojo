"""Who reaches which billing records: their own group and its children, nothing else."""
import datetime
import itertools

from testit import helpers as th
from tests.test_billing import _helpers as bt


DECIDE = "approve_money"


def _rows(w, account):
    """One of each record on an account, enough to try every request once."""
    from mojo.apps.billing.models import (
        AccountingConnection, AccountingLink, ApprovalRequest, AutopayConsent, BillingAccount, BillingEvent,
        BillingProvider, CreditRefund, Dispute, GuestLink, InvoiceView, Notice, PaymentAttempt, Payout, PayoutItem, Refund,
        TaxExemption, TaxRecord)
    from mojo.apps.billing.services import (
        credits, discounts, invoices, pending, plan_changes, subscriptions)
    from mojo.helpers import dates
    paid, now = w.pay(account, 50), dates.utcnow()
    third = w.issued(account)
    subscription = w.subscribe(account, w.plan(issuer=account.issuer))
    waits = w.subscribe(account, subscription.plan)
    changed = plan_changes.start(account, [{"subscription": waits.pk, "quantity": 2}], when="next_period",
                                 key=bt.new_key())
    AutopayConsent.objects.create(account=account, text="x", starts_on="2020-01-01")
    GuestLink.objects.create(invoice=third, token_hash=bt.new_key(), expires_at=dates.utcnow())
    provider, _ = BillingProvider.objects.get_or_create(issuer_id=account.issuer_id, kind="fake", mode="test")
    books, _ = AccountingConnection.objects.get_or_create(
        issuer_id=account.issuer_id, kind="fake", mode="test", starts_on="2020-01-01")
    issued = BillingEvent.objects.get(invoice=third, kind="invoice.issued")
    BillingAccount.objects.filter(pk=account.pk).update(tax_number="XB1")
    payout, _ = Payout.objects.get_or_create(provider=provider, provider_ref="x", defaults=dict(
        amount=50, currency="USD", status="paid", arrives_on=now.date()))
    return dict(
        exemption=TaxExemption.objects.create(account=account, region="US-TX", reason="x", starts_on="2020-01-01"),
        told=TaxRecord.objects.create(invoice=third, provider=provider, part="goods", kind="sale",
                                      reference=bt.new_key(), status="failed"),
        # Neither moved any money of the payment.
        refund=Refund.objects.create(account=account, payment=paid, amount=5, currency="USD", status="failed"),
        both=CreditRefund.objects.create(account=account, invoice=third, currency="USD", reason="x", credit_amount=5,
                                         refund_amount=5),
        dispute=Dispute.objects.create(account=account, payment=paid, provider=provider, amount=5, currency="USD",
                                       provider_ref=bt.new_key(), kind="dispute", status="won"),
        item=PayoutItem.objects.create(payout=payout, provider_ref=bt.new_key(), kind="payment", payment=paid,
                                       gross_amount=50, fee_amount=0, net_amount=50),
        books=books, sent=AccountingLink.objects.create(connection=books, event=issued),
        attempt=PaymentAttempt.objects.create(account=account, invoice=third, provider=provider, amount=5,
                                              currency="USD", status="failed", expires_at=dates.utcnow()),
        draft=w.draft(account), old=w.imported(account, bt.new_key()), bill=w.issued(account), second=w.issued(account), third=third,
        notice=Notice.objects.create(account=account, invoice=third, recipient="ap@example.com", event=issued),
        view=InvoiceView.objects.create(invoice=third, way="staff"),
        payment=w.pay(account, 10), note=credits.credit(third, "x", [{"line": third.lines.get().pk, "amount": 5}]),
        discount=discounts.add_discount(account, name="Off", fixed_amount=1, starts_on="2099-01-01", reason="x"),
        charge=pending.add_pending(account, "Overage", 5, reason="x"),
        subscription=subscription, change=changed,
        void=invoices.void(subscriptions.bill(account, [subscription], subscription.starts_on), "x"),
        ask=ApprovalRequest.objects.create(issuer_id=account.issuer_id, account=account, kind="goodwill",
                                           expires_at=dates.utcnow() + datetime.timedelta(days=1)))


def _requests(account, rows, group):
    """Every staff request on one account, as (name, path, body). No body is a read."""
    where = {"group": group.pk} if group else {}
    draft, bill, second, payment = rows["draft"], rows["bill"], rows["second"], rows["payment"]
    yield "read account", f"account/{account.pk}", None
    yield "read invoice", f"invoice/{bill.pk}", None
    yield "read payment", f"payment/{payment.pk}", None
    yield "read attempt", f"attempt/{rows['attempt'].pk}", None
    yield "read discount", f"discount/{rows['discount'].pk}", None
    yield "read charge", f"pending_item/{rows['charge'].pk}", None
    subscription = rows["subscription"]
    yield "read subscription", f"subscription/{subscription.pk}", None
    changes = [{"subscription": subscription.pk, "quantity": 3}]
    yield "read change", f"subscription_change/{rows['change'].pk}", None
    yield "preview change", "subscription_change/preview", {**where, "account": account.pk, "changes": changes}
    yield "change plans", "subscription_change", {
        **where, "account": account.pk, "idempotency_key": bt.new_key(), "changes": changes}
    yield "undo", f"subscription_change/{rows['change'].pk}", {**where, "undo": bt.action(rows["change"])}
    yield "read credit note", f"credit_note/{rows['note'].pk}", None
    yield "read approval", f"approval/{rows['ask'].pk}", None
    yield "read notice", f"notice/{rows['notice'].pk}", None
    yield "read view", f"invoice_view/{rows['view'].pk}", None
    exemption, told = rows["exemption"], rows["told"]
    yield "read exemption", f"tax_exemption/{exemption.pk}", None
    yield "read tax record", f"tax_record/{told.pk}", None
    yield "read refund", f"refund/{rows['refund'].pk}", None
    yield "read dispute", f"dispute/{rows['dispute'].pk}", None
    yield "read credit refund", f"credit_refund/{rows['both'].pk}", None
    new = {**where, "account": account.pk, "reason": "x"}
    yield "create exemption", "tax_exemption", {**new, "region": "US-TX", "starts_on": "2020-01-01"}
    yield "edit exemption", f"tax_exemption/{exemption.pk}", {
        **where, "reason": "Changed", "expected_revision": bt.fresh(exemption).revision}
    yield "retry", f"tax_record/{told.pk}", {**where, "retry": True}
    yield "calculate_tax", f"invoice/{draft.pk}", {**where, "calculate_tax": True}
    yield "confirm_tax_number", f"account/{account.pk}", {
        **where, "confirm_tax_number": bt.action(account, reason="x")}
    yield "read options", f"options?account={account.pk}", None
    yield "preview", "preview", {**where, "account": account.pk, "lines": bt.lines(5)}
    yield "create discount", "discount", {
        **new, "idempotency_key": bt.new_key(), "name": "Off", "fixed_amount": 1, "starts_on": "2099-01-01"}
    yield "create charge", "pending_item", {
        **new, "idempotency_key": bt.new_key(), "description": "Overage", "unit_amount": 5}
    yield "create subscription", "subscription", {
        **where, "account": account.pk, "idempotency_key": bt.new_key(), "plan": subscription.plan.slug}
    yield "edit subscription", f"subscription/{subscription.pk}", {
        **where, "reference": "Changed", "expected_revision": bt.fresh(subscription).revision}
    yield "cancel", f"subscription/{subscription.pk}", {
        **where, "cancel": bt.action(subscription, ends_on="2099-01-01")}
    yield "undo_cancel", f"subscription/{subscription.pk}", {
        **where, "undo_cancel": bt.action(subscription)}
    yield "end", f"discount/{rows['discount'].pk}", {**where, "end": bt.action(rows["discount"], reason="x")}
    yield "remove", f"pending_item/{rows['charge'].pk}", {**where, "remove": bt.action(rows["charge"], reason="x")}
    yield "credit", f"invoice/{rows['third'].pk}", {**where, "credit": bt.action(rows["third"], reason="x")}
    yield "revoke_links", f"invoice/{rows['third'].pk}", {**where, "revoke_links": bt.action(rows["third"])}
    yield "reject", f"approval/{rows['ask'].pk}", {**where, "reject": bt.action(rows["ask"], reason="x")}
    yield "add_line", f"invoice/{draft.pk}", {**where, "add_line": bt.action(
        draft, description="Rush", quantity=1, unit_amount=5, reason="x")}
    yield "edit account", f"account/{account.pk}", {
        **where, "name": "Changed", "expected_revision": bt.fresh(account).revision}
    yield "stop_autopay", f"account/{account.pk}", {**where, "stop_autopay": bt.action(account, reason="x")}
    yield "hold", f"account/{account.pk}", {**where, "hold": bt.action(account, reason="x")}
    yield "release_hold", f"account/{account.pk}", {**where, "release_hold": bt.action(account)}
    yield "edit invoice", f"invoice/{draft.pk}", {
        **where, "po_number": "Changed", "expected_revision": bt.fresh(draft).revision}
    yield "create invoice", "invoice", {
        **where, "account": account.pk, "idempotency_key": bt.new_key(),
        "lines": [{"quantity": 1, "unit_amount": 5}]}
    yield "import invoice", "invoice/import", {
        **where, "account": account.pk, "idempotency_key": bt.new_key(), "number": bt.new_key(), "total_amount": 5,
        "issued_on": "2026-01-15", "due_on": "2026-02-14", "lines": bt.lines(5)}
    yield "undo import", f"invoice/{rows['old'].pk}", {**where, "undo_import": bt.action(rows["old"], reason="x")}
    yield "record payment", "payment", {**where, **bt.payment_body(account, 5)}
    yield "issue", f"invoice/{draft.pk}", {**where, "issue": bt.action(draft)}
    yield "use_credit", f"invoice/{bill.pk}", {**where, "use_credit": bt.action(bill, amount=5)}
    yield "rebill", f"invoice/{rows['void'].pk}", {**where, "rebill": bt.action(rows["void"])}
    yield "void", f"invoice/{bill.pk}", {**where, "void": bt.action(bill, reason="x")}
    yield "write_off", f"invoice/{second.pk}", {**where, "write_off": bt.action(second, reason="x")}
    yield "return_payment", f"payment/{payment.pk}", {
        **where, "return_payment": bt.action(payment, reason="x")}


def _online_requests(rows, group):
    """What needs an online payment. Here only for who must be refused before that matters."""
    where = {"group": group.pk} if group else {}
    bill, payment, dispute = rows["bill"], rows["payment"], rows["dispute"]
    yield "refund", f"payment/{payment.pk}", {**where, "refund": bt.action(payment, reason="x")}
    both = rows["both"]
    yield "credit and refund", f"invoice/{bill.pk}", {**where, "credit_refund": bt.action(bill, reason="x")}
    yield "go_ahead", f"credit_refund/{both.pk}", {**where, "go_ahead": bt.action(both)}
    yield "retry refund", f"credit_refund/{both.pk}", {**where, "retry": bt.action(both)}
    yield "cancel refund", f"credit_refund/{both.pk}", {**where, "cancel": bt.action(both, reason="x")}
    yield "set_payment", f"dispute/{dispute.pk}", {**where, "set_payment": bt.action(dispute, payment=payment.pk)}
    yield "use_transfer", f"invoice/{bill.pk}", {**where, "use_transfer": bt.action(bill)}


def _send(caller, path, body, group):
    if body is None:
        return caller.get(path, **({"group": group.pk} if group else {}))
    return caller.post(path, body)


def _stored(account):
    from mojo.apps.billing.models import (
        AccountingLink, ApprovalRequest, AutopayConsent, BillingAccount, BillingEvent, CreditNote, CreditRefund,
        Discount, Dispute, GuestLink, Invoice, Notice, Payment, PendingItem, Refund, Subscription,
        SubscriptionChange, TaxExemption, TaxRecord)
    return [list(BillingAccount.objects.filter(pk=account.pk).values()),
            list(AccountingLink.objects.filter(event__account=account).order_by("pk").values()),
            list(TaxRecord.objects.filter(invoice__account=account).order_by("pk").values()),
            list(GuestLink.objects.filter(invoice__account=account).order_by("pk").values())] + [
        list(model.objects.filter(account=account).order_by("pk").values())
        for model in (Invoice, Payment, BillingEvent, Discount, PendingItem, CreditNote, ApprovalRequest,
                      Subscription, SubscriptionChange, AutopayConsent, Notice, Refund, CreditRefund, Dispute, TaxExemption)]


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
    person = w.member(own, *bt.STAFF, DECIDE)
    return dict(member=w.signed_in(person), key=w.key(own, *bt.STAFF, DECIDE),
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
    from mojo.apps.billing.models import InvoiceView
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
                for what, path, body in itertools.chain(
                        _requests(account, rows, sent), _online_requests(rows, sent)):
                    got = _send(caller, path, body, sent)
                    assert got.status_code in (403, 404), \
                        f"{who} must not {what} on the {name} account sending group {sent.name}: {got.status_code}"
        assert _stored(account) == before, f"a refused request changed the {name} account"
        seen = InvoiceView.objects.filter(invoice__account=account)
        assert [view.pk for view in seen] == [rows["view"].pk], f"who was refused saw no {name} invoice"


@th.django_unit_test("access: lists show only reachable rows")
def test_lists(opts):
    from mojo.apps.billing.models import Plan
    w = bt.World(opts, "acc-list")
    groups, accounts = _family(w)
    accounts["person"] = w.account(user=w.user())
    names = {account.pk: name for name, account in accounts.items()}
    for account in accounts.values():
        _rows(w, account)

    def seen(caller, path, **params):
        got = caller.get(path, size=100, **params)
        rows = got.json["data"] if got.status_code == 200 else []
        return {names.get(row["id"] if path == "account" else (
            row["invoice"] if path == "tax_record" else row)["account_id"]) for row in rows}
    for who, caller in _callers(w, groups["own"]).items():
        for path in ("account", "invoice", "payment", "event", "discount", "pending_item", "credit_note",
                     "approval", "attempt", "subscription", "subscription_change", "notice", "refund", "credit_refund", "dispute",
                     "tax_exemption", "tax_record"):
            mine = seen(caller, path)
            assert "own" in mine and mine <= {"own", "child"}, f"{who} listing {path} saw {mine}"
            assert seen(caller, path, group=groups["child"].pk) == {"child"}, \
                f"{who} listing {path} for the child must see exactly the child"
            for name, group in groups.items():
                found = seen(caller, path, group=group.pk)
                assert found <= {"own", "child"}, f"{who} listing {path} for {name} saw {found}"
        for path in ("issuer", "plan", "shipping_option", "provider", "provider_event", "accounting",
                     "accounting_link", "payout", "payout_item"):
            hidden = caller.get(path)
            assert hidden.status_code == 403 or not hidden.json["data"], f"{who} must not list {path}"
        assert caller.get(f"issuer/{w.issuer.pk}").status_code == 403, f"{who} must not read an issuer"
        plan = Plan.objects.filter(issuer=w.issuer).first()
        for got in (caller.get(f"plan/{plan.pk}"), caller.post("plan", {"slug": "x", "name": "x", "interval": "month"}),
                    caller.post(f"plan/{plan.pk}", {"add_price": bt.action(
                        plan, currency="USD", unit_amount=1, starts_on="2027-01-01")})):
            assert got.status_code == 403, f"{who} must not read or change a plan: {got.status_code}"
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
    back = {"read payment", "read approval", "read refund", "read dispute"}
    reads = back | {"read account", "read invoice", "read attempt"}
    office = reads | {"read discount", "read charge", "read credit note", "read subscription", "read change", "read notice", "read view",
                      "read exemption", "read tax record", "read credit refund"}
    needs_both = {"credit and refund", "go_ahead"}
    money_in = {"record payment", "return_payment", "set_payment"}
    before = _stored(account)
    for perms, allowed in ((["view_billing"], office), (["record_payments"], reads | money_in),
                           (["refund_payments"], back | {"refund", "read credit refund", "retry refund"}),
                           ([DECIDE], {"read approval", "reject"}),
                           (["manage_billing"], None), (["billing"], set()),
                           (["view_account_billing"], set()), ([], set())):
        caller = w.signed_in(w.member(group, *perms))
        for what, path, body in itertools.chain(_requests(account, rows, group), _online_requests(rows, group)):
            if allowed is None:
                if what not in money_in | needs_both | {"reject", "refund", "retry refund"}:
                    continue
            elif what in allowed:
                if body is None:
                    got = _send(caller, path, body, group)
                    assert got.status_code == 200, f"{perms} must {what}: {got.status_code}"
                continue
            got = _send(caller, path, body, group)
            assert got.status_code in (403, 404), f"{perms} must not {what}: {got.status_code}"
    listed = w.signed_in(w.member(group, DECIDE)).get("approval", group=group.pk).json["data"]
    assert [row["account"] for row in listed] == [
        {"id": account.pk, "uuid": account.uuid, "name": account.name, "mode": account.mode}], \
        f"who approves sees whose it is, and no more of the account: {listed}"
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
                 f"payment/{rows['payment'].pk}", f"issuer/{w.issuer.pk}", f"discount/{rows['discount'].pk}",
                 f"pending_item/{rows['charge'].pk}", f"credit_note/{rows['note'].pk}",
                 f"approval/{rows['ask'].pk}", f"notice/{rows['notice'].pk}", f"invoice_view/{rows['view'].pk}",
                 f"shipping_option/{w.option().pk}",
                 f"plan/{rows['subscription'].plan_id}", f"subscription/{rows['subscription'].pk}",
                 f"subscription_change/{rows['change'].pk}",
                 f"accounting/{rows['books'].pk}", f"accounting_link/{rows['sent'].pk}",
                 f"refund/{rows['refund'].pk}", f"credit_refund/{rows['both'].pk}", f"dispute/{rows['dispute'].pk}",
                 f"payout/{rows['item'].payout_id}", f"payout_item/{rows['item'].pk}",
                 f"tax_exemption/{rows['exemption'].pk}", f"tax_record/{rows['told'].pk}"):
        assert boss.delete(path).status_code in (403, 404, 405), f"DELETE {path} must be refused"
    event = boss.get("event", account=account.pk).json["data"][0]["id"]
    assert boss.post(f"event/{event}", {"reason": "x"}).status_code in (403, 404, 405), \
        "an event cannot be edited"
    assert boss.post("event", {"kind": "x"}).status_code in (403, 404, 405), "an event cannot be posted"
    assert boss.post("credit_note", {"account": account.pk, "invoice": rows["third"].pk, "total_amount": 5}
                     ).status_code in (403, 404, 405), "a credit note is made by its invoice only"
    assert boss.post(f"credit_note/{rows['note'].pk}", {"reason": "y"}).status_code in (403, 404, 405), \
        "and is never edited"
    assert boss.post("tax_record", {"invoice": rows["third"].pk, "kind": "sale", "reference": "x"}
                     ).status_code in (403, 404, 405), "a tax record is made by its invoice only"
    for path in ("notice", f"notice/{rows['notice'].pk}", "invoice_view", f"invoice_view/{rows['view'].pk}", "accounting_link", "refund", "credit_refund", "dispute",
                 "payout", "payout_item", f"refund/{rows['refund'].pk}", f"payout/{rows['item'].payout_id}"):
        got = boss.post(path, {"account": account.pk, "recipient": "x@example.com", "sent_at": "2026-12-01T00:00Z"})
        assert got.status_code in (403, 404, 405), f"only billing writes a {path}: {got.status_code}"
    assert _stored(account) == before, "a refused request changed something"


@th.django_unit_test("access: the framework's permission page lists every billing record and permission")
def test_permission_page(opts):
    from pathlib import Path
    from django.apps import apps
    page = Path(__file__).resolve().parents[2] / "docs/django_developer/core/permissions.md"
    listed = {}
    for line in page.read_text().splitlines():
        cells = [cell.strip() for cell in line.split("|")[1:-1]]
        for name in cells[0].split(", ") if cells else ():
            listed[name] = cells
    inside_another = {"PaymentAllocation", "InvoiceLine", "CreditNoteLine", "PlanPrice", "SubscriptionChangeItem"}
    used = set()
    for model in apps.get_app_config("billing").get_models():
        meta, name = getattr(model, "RestMeta", None), model.__name__
        if meta is None or name in inside_another:
            continue
        changes = any(getattr(meta, can, True) for can in ("CAN_CREATE", "CAN_UPDATE")) or meta.POST_SAVE_ACTIONS
        used.update(meta.VIEW_PERMS, meta.SAVE_PERMS)
        assert listed.get(name, [])[1:3] == [
            ", ".join(meta.VIEW_PERMS), ", ".join(meta.SAVE_PERMS) if changes else "(read-only)"], \
            f"{name} is not as the page says: {listed.get(name)}"
    assert {f"`{perm}`" for perm in used} <= set(listed), f"a permission without a row: {used}"
