"""Live money needs a project that says who may give out the staff permissions."""
import datetime
from unittest import mock

from testit import helpers as th
from tests.test_billing import _helpers as bt


@th.django_unit_test("live money: a payment is recorded only when each of the two settings names what it should")
def test_needs_both_settings(opts):
    from mojo.apps.account.models import GroupMember
    from mojo.apps.billing.models import BillingProvider, Payment
    w = bt.World(opts, "live")
    group = w.group()
    live, test = w.account(group), w.account(group, mode="test")
    member = w.member(group, *bt.STAFF, "manage_group", "pay_account_billing")
    caller, key, office = w.signed_in(member), w.key(group, *bt.STAFF), w.staff("configure_billing")

    def pay(who, account):
        return who.post("payment", bt.payment_body(account, 500, group=group.pk))
    five = {name: "sys.manage_users" for name in (
        "view_billing", "manage_billing", "record_payments", "refund_payments", "approve_money")}
    more = ("groups", "manage_groups", "users", "manage_users")
    for why, members, keys, told in (
            ("the one for keys names only the five", five, five,
             f"APIKEY_PERMS_PROTECTION must name {', '.join(more)}"),
            ("neither names one", {}, {},
             f"MEMBER_PERMS_PROTECTION must name {', '.join(five)}; "
             f"APIKEY_PERMS_PROTECTION must name {', '.join((*five, *more))}")):
        with th.server_settings(MEMBER_PERMS_PROTECTION=members, APIKEY_PERMS_PROTECTION=keys):
            for who, one in (("a member", caller), ("a key", key)):
                got = pay(one, live)
                assert bt.answer(got) == (400, "not_supported"), f"{why}, {who}: {got.status_code} {got.json}"
                assert pay(one, test).status_code == 200, f"{why}, {who} and test money: it moves nothing"
            assert not Payment.objects.filter(account=live).exists(), f"{why}: nothing was recorded"
            off = caller.post("my/autopay", {"account": live.uuid, "enabled": False, "idempotency_key": bt.new_key()})
            assert off.status_code == 200, f"a customer can always say no to autopay: {off.status_code} {off.json}"
            for mode, words in (("live", told), ("test", "api_key")):
                BillingProvider.objects.filter(issuer=w.issuer, mode=mode).delete()
                made = office.post("provider", {"issuer": w.issuer.slug, "kind": "fake", "mode": mode}).json["data"]
                row = BillingProvider.objects.get(pk=made["id"])
                got = office.post(f"provider/{row.pk}", {"set_keys": bt.action(row, api_key="x")})
                assert got.status_code == 400 and words in got.json["error"], \
                    f"{why}, the keys of {mode} money: {got.json}"
    for who, one in (("a member", caller), ("a key", key)):
        assert pay(one, live).status_code == 200, f"{who}, in a project that has both"
    row = GroupMember.objects.get(user=member, group=group)
    got = opts.client.post(f"/api/group/member/{row.pk}", {"permissions": {"refund_payments": True}},
                           headers=caller.headers)
    assert got.status_code == 403, f"the settings decide who gives them out: {got.status_code}"
    for name in more:
        got = opts.client.post("/api/group/apikey", {"group": group.pk, "name": "Made here", "permissions": {name: True}},
                               headers=caller.headers)
        assert got.status_code == 403, f"and who makes a key with {name}: {got.status_code}"
    bt.assert_books(live)


@th.django_unit_test("live money: until then nothing new starts, and what the provider says is still recorded")
def test_what_waits(opts):
    from mojo.apps.billing.models import BillingAccount, Dispute, Invoice, Payment
    from mojo.apps.billing.services import attempts, autopay, live, recurring, subscriptions
    from mojo.apps.billing.services.providers.base import STARTS, BillingProviderBase
    w = bt.World(opts, "live-waits", auto_issue_days=0)
    sandbox, account = w.provider(), w.account(mode="test")
    bill = w.issued(account, 5000)
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempts.sync(attempt)
    due = w.account(w.group())
    plan = w.subscribe(due, w.plan())

    class Everything(BillingProviderBase):
        capabilities = frozenset(("hosted_payment", "charge_saved_method", "save_method", "refund", "bank_transfer"))
    provider = Everything(mode="live", api_key="x", live_enabled=True)
    refused = {name for name in STARTS if bt.refusal(provider.check, name)}
    assert not refused, f"a project that is set up can start each of them: {refused}"
    # The fake provider has no live money, so this account becomes live after it was paid.
    BillingAccount.objects.filter(pk=account.pk).update(mode="live")
    Invoice.objects.filter(pk=bill.pk).update(mode="live")
    with mock.patch.object(live, "missing", return_value=["record_payments"]):
        for name in STARTS:
            assert bt.refusal(provider.check, name) == "not_supported", f"{name} waits"
        assert bt.refusal(provider.check, "get_payment") is None, "what is open can be read"
        assert bt.refusal(w.pay, bt.fresh(due), 500) == "not_supported", "no payment by hand"
        assert bt.refusal(recurring.run_account, due.pk) == "not_supported", "no billing run"
        assert not Invoice.objects.filter(account=due).exists(), "it left nothing half done"
        assert bt.refusal(autopay.turn_off, bt.fresh(due)) is None, "stopping is always possible"
        later = plan.starts_on + datetime.timedelta(days=60)
        assert bt.refusal(subscriptions.cancel, plan, ends_on=later) is None, "and so is setting an end"
        sandbox.complete(attempt.provider_ref, "returned")
        attempts.sync(bt.fresh(attempt))
    assert Payment.objects.get(attempt=attempt).state == "returned", "the bank took it back, and that is recorded"
    assert Dispute.objects.filter(account=account, status="lost").exists() and bt.fresh(bill).balance_amount == 5000, \
        "so the invoice is open again"
    assert bt.refusal(subscriptions.undo_cancel, bt.fresh(plan)) is None, "set up, it can go on"
    recurring.run_account(due.pk)
    assert Invoice.objects.filter(account=due).exists(), "and the run bills it"


@th.django_unit_test("live money: switched off, nothing starts and nothing is closed for it")
def test_switched_off(opts):
    from mojo.apps.billing.models import BillingProvider, IssuerProfile, PaymentAttempt
    from mojo.apps.billing.services import funds, invoices, live, taxes
    w = bt.World(opts, "live-off", bank_transfer_min_amount=0)
    sandbox, account, group = w.provider(), w.account(mode="test"), w.group()
    bill = w.issued(account, 5000)
    attempt = w.start(bill, transfer=True)
    sandbox.fund(attempt.customer.provider_ref, 3000)
    taxed = w.new_issuer(tax_provider="stripe", default_tax_category="txcd_99999999")
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(return_origins=["https://shop.example.com"])
    mine, caller = w.issued(w.account(group)), w.signed_in(w.member(group, "view_account_billing"))
    made = [BillingProvider(issuer=issuer, kind="stripe", mode="live") for issuer in (w.issuer, taxed)]
    try:
        for row in made:
            row.set_secret("api_key", "sk_live_stand_in")
            row.save()

        def button():
            return caller.get(f"my/invoice/{mine.uuid}").json["data"]["can_pay_online"]
        assert button() is True, "live keys are enough"
        with th.server_settings(BILLING_LIVE_ENABLED=False):
            assert button() is False, "a copy of this database offers no payment"
        with mock.patch.object(live, "is_on", return_value=False):
            assert bt.refusal(w.start, mine) == "not_supported", "no payment starts"
            draft = taxes.prepare(w.draft(w.account(issuer=taxed, billing_address={
                "line1": "1100 Congress Ave", "city": "Austin", "region": "TX", "postal_code": "78701",
                "country": "US"}), 10000))
            assert (draft.tax_status, draft.tax_problem) == ("waiting", "not_set_up"), \
                f"no tax is asked for: {draft.tax_status} {draft.tax_problem}"
            assert bt.refusal(invoices.issue, draft) == "tax_unavailable", "and the bill waits"
            BillingProvider.objects.filter(pk=made[0].pk).delete()
            BillingProvider.objects.filter(pk=sandbox.row.pk).update(kind="stripe", mode="live")
            assert bt.refusal(funds.use_transfer, bill, key=bt.new_key()) == "not_supported", "it says so first"
        assert bt.fresh(attempt).status == "action_required", "the customer's transfer still waits"
        assert PaymentAttempt.objects.filter(invoice=bill).count() == 1, "and no new payment is in its way"
    finally:
        BillingProvider.objects.filter(pk__in=[row.pk for row in made]).delete()
