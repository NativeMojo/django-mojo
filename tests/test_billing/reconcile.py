"""The daily check: what no webhook told us, and what the provider paid out."""
import datetime

from objict import objict
from testit import helpers as th
from tests.test_billing import _helpers as bt

MISMATCH, INCOMPLETE, REFUSED = (
    "billing:check_mismatch", "billing:payout_incomplete", "billing:key_refused")
READ = "get_payment"


def _world(opts, name, **issuer):
    """The last check was a week ago."""
    w = bt.World(opts, name, **{"bank_transfer_min_amount": 0, **issuer})
    sandbox = w.provider()
    _set_last_check(sandbox, days=7)
    return w, sandbox, w.account(mode="test")


def _set_last_check(sandbox, days=None):
    from mojo.apps.billing.models import BillingProvider
    from mojo.helpers import dates
    BillingProvider.objects.filter(pk=sandbox.row.pk).update(
        checked_through=days and dates.utcnow() - datetime.timedelta(days=days))


def _check(sandbox):
    """One day's run. Returns the calls it made, and where it is now."""
    from mojo.apps.billing.services import reconcile
    before = len(sandbox.calls())
    reconcile.run(bt.fresh(sandbox.row))
    return sandbox.calls()[before:], bt.fresh(sandbox.row).checked_through


def _missed(w, sandbox, bill, outcome="succeeded", **fields):
    """A payment at the provider that nobody told us of."""
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, outcome, **fields)
    return attempt


def _paid(w, sandbox, bill, **fields):
    """A payment we know, from two hours ago."""
    from mojo.apps.billing.models import Payment
    from mojo.apps.billing.services import attempts
    from mojo.helpers import dates
    payment = attempts.sync(_missed(w, sandbox, bill, **fields)).payment
    Payment.objects.filter(pk=payment.pk).update(created=dates.utcnow() - datetime.timedelta(hours=2))
    return payment


def _row(sandbox, **match):
    return sandbox.find("transactions", **match)


def _change_row(sandbox, row, **values):
    sandbox.put("transactions", row.ref, {**row, **values})


def _incidents(sandbox, category, **metadata):
    from mojo.apps.incident.models import Event
    return Event.objects.filter(category=category, metadata__provider=sandbox.row.pk, **{
        f"metadata__{name}": value for name, value in metadata.items()}).count()


def _owes(bill):
    row = bt.fresh(bill)
    return row.shown_status(), row.balance_amount


def _payout(sandbox, ref):
    from mojo.apps.billing.models import Payout
    row = Payout.objects.get(provider=sandbox.row, provider_ref=ref)
    return row.status, row.contents, row.amount


def _news(w):
    """The payouts that projects were told of."""
    from mojo.apps.billing.models import BillingEvent
    return [event.data for event in BillingEvent.objects.filter(issuer=w.issuer, kind="payout.paid").order_by("pk")]


@th.django_unit_test("daily check, case 9: a payout with everything in it")
def test_payout_with_everything(opts):
    from mojo.apps.billing.models import BillingEvent, Payment, Payout
    from mojo.apps.billing.services.accounting import documents, export
    w, sandbox, account = _world(opts, "rec-payout")
    card = _paid(w, sandbox, w.issued(account, 5000))
    debit = _paid(w, sandbox, w.issued(account, 21000), method_kind="bank")
    failed = _missed(w, sandbox, w.issued(account, 13000), "submitted", method_kind="bank")
    sandbox.complete(failed.provider_ref, "failed")
    sandbox.complete(debit.attempt.provider_ref, "refunded", 2000)
    sandbox.dispute(card.attempt.provider_ref)
    for gross, fee in ((5000, 175), (21000, 168), (13000, 104), (-13000, 296), (-5000, 1500)):
        _change_row(sandbox, _row(sandbox, gross=gross), fee=fee, net=gross - fee)
    everything = sandbox.pay_out(status="pending")
    sandbox.take_fee(300)
    by_hand = sandbox.pay_out("not_listed")
    sandbox.take_fee(100)
    moving = sandbox.pay_out("waiting")

    _, friday = _check(sandbox)
    assert _payout(sandbox, everything) == ("pending", "complete", 16757), f"{_payout(sandbox, everything)}"
    assert _payout(sandbox, by_hand) == ("paid", "not_listed", -300), "made by hand, so nobody can read it"
    assert _payout(sandbox, moving) == ("pending", "waiting", -100), "its contents come later"
    assert _news(w) == [], "nothing is both at the bank and explained"
    row = Payout.objects.get(provider=sandbox.row, provider_ref=everything)
    items = list(row.items.order_by("kind", "gross_amount").values_list(
        "kind", "payment", "gross_amount", "fee_amount", "net_amount"))
    assert items == [
        ("payment", None, -13000, 296, -13296), ("payment", card.pk, 5000, 175, 4825),
        ("payment", None, 13000, 104, 12896), ("payment", debit.pk, 21000, 168, 20832),
        ("refund", debit.pk, -2000, 0, -2000), ("return", card.pk, -5000, 1500, -6500)], \
        f"everything but the payout's own row: {items}"

    sandbox.change_payout(everything, status="paid")
    _, tuesday = _check(sandbox)
    assert _news(w) == [{"payout": row.pk, "mode": "test", "amount": 16757, "currency": "USD"}], f"{_news(w)}"
    calls, last = _check(sandbox)
    assert len(_news(w)) == 1 and "get_payout_items" not in calls, f"said once, and never read again: {calls}"
    assert friday < tuesday < last, "each day goes on from the last one"
    assert _incidents(sandbox, INCOMPLETE) == 1, "one, for the payout made by hand"
    assert _incidents(sandbox, MISMATCH) == 0, "every payment is what the provider has"

    boss = w.staff("view_billing")
    shown = boss.get(f"payout/{row.pk}").json["data"]
    assert (shown["contents"], len(shown["items"]), shown["provider"]["id"]) == ("complete", 6, sandbox.row.pk), f"{shown}"
    found = boss.get("payout_item", payout=row.pk, payment=card.pk).json["data"]
    assert sorted(item["net_amount"] for item in found) == [-6500, 4825], f"what a payment brought in: {found}"
    waits = boss.get("payout", provider=sandbox.row.pk, contents="not_listed").json["data"]
    assert [each["provider_ref"] for each in waits] == [by_hand], f"what a person looks at: {waits}"
    assert boss.get(f"provider/{sandbox.row.pk}").json["data"]["checked_through"], "staff see how far it came"

    event = BillingEvent.objects.get(issuer=w.issuer, kind="payout.paid")
    document = documents.build([event])[0]
    lines = [(line.kind, line.amount) for line in document.lines]
    assert (document.total_amount, lines) == (16757, [
        ("payment", 26000), ("refund", -2000), ("return", -5000), ("fee", -2243)]), f"{document}"
    day = w.issuer.local_day().isoformat()
    totals = [row for row in export.totals(w.issuer, "test", day, day) if row["kind"] == "payout"]
    assert totals == [{"kind": "payout", "currency": "USD", "count": 1, "total_amount": 16757}], f"{totals}"
    assert not documents.events(w.issuer, "live").exists(), "test money is in no live books"
    assert Payment.objects.filter(account=account).count() == 2, "the failed debit is no payment"
    bt.assert_books(account)


@th.django_unit_test("daily check: a payout that does not add up, one that is late, and one that fails after all")
def test_payout_that_changes(opts):
    w, sandbox, account = _world(opts, "rec-change")
    _paid(w, sandbox, w.issued(account, 5000))
    sandbox.take_fee(300)
    ref = sandbox.pay_out()
    fee = _row(sandbox, kind="fee")
    _change_row(sandbox, fee, payout_ref="elsewhere")
    for _ in range(2):
        _check(sandbox)
        assert _payout(sandbox, ref) == ("paid", "mismatch", 4550), f"300 is missing: {_payout(sandbox, ref)}"
    assert (_incidents(sandbox, INCOMPLETE), _news(w)) == (1, []), "one incident, and no news"
    _change_row(sandbox, fee, payout_ref=ref)
    _check(sandbox)
    assert _payout(sandbox, ref) == ("paid", "complete", 4550) and len(_news(w)) == 1, "read again until it adds up"
    sandbox.change_payout(ref, status="failed")
    for _ in range(2):
        _check(sandbox)
    assert _payout(sandbox, ref)[0] == "failed", "the bank sent it back"
    assert (_incidents(sandbox, MISMATCH), len(_news(w))) == (1, 1), "a person corrects the accounting"


@th.django_unit_test("daily check: a payment, a dashboard refund and a dispute that no webhook told us of")
def test_missed_webhook(opts):
    from mojo.apps.billing.models import Dispute
    from mojo.apps.billing.services import invoices
    w, sandbox, account = _world(opts, "rec-missed")
    first, second = w.issued(account, 5000), w.issued(account, 7000)
    refunded, disputed = _missed(w, sandbox, first), _missed(w, sandbox, second)
    assert _owes(first) == ("open", 5000), "nobody knows yet"
    _check(sandbox)
    assert (_owes(first), _owes(second)) == (("paid", 0), ("paid", 0)), "both are found by our reference"
    assert invoices.status(first).funds_cleared, "and the goods may leave"

    sandbox.complete(refunded.provider_ref, "refunded", 2000)       # case 13d
    dispute = sandbox.dispute(disputed.provider_ref)
    _check(sandbox)
    now = invoices.status(first)
    assert (now.is_paid, now.has_shortfall, now.funds_cleared) == (True, True, False), \
        f"found by its payment, because it has no reference of ours: {now}"
    assert _owes(second) == ("open", 7000), "the bank took it back"
    sandbox.settle_dispute(dispute, "won")
    _check(sandbox)
    assert _owes(second) == ("paid", 0) and Dispute.objects.get(account=account).status == "won", "and gave it back"
    assert _incidents(sandbox, MISMATCH) == 0, "nothing of it is wrong"
    bt.assert_books(account)


@th.django_unit_test("daily check: a dispute that only its own status shows, and a transfer taken back")
def test_missed_without_payment_row(opts):
    from mojo.apps.billing.models import Dispute
    from mojo.apps.billing.services import attempts
    w, sandbox, account = _world(opts, "rec-other")
    asked, moved = w.issued(account, 5000), w.issued(account, 7000)
    question = _missed(w, sandbox, asked)
    ref = sandbox.dispute(question.provider_ref, is_question=True)
    attempts.sync(question)
    assert bt.fresh(asked).is_disputed, "the bank only asks, so no money moved"
    sandbox.settle_dispute(ref, "won")
    transfer = _missed(w, sandbox, moved, "transfer")
    sandbox.fund(attempts.sync(transfer).customer.provider_ref, 7000)
    _check(sandbox)
    assert not bt.fresh(asked).is_disputed, "an open dispute is always read again"
    assert _owes(moved) == ("paid", 0), "a transfer that arrived is found too"
    sandbox.take_back(bt.fresh(transfer).customer.provider_ref, 7000)
    calls, _ = _check(sandbox)
    assert "get_funds" in calls and _owes(moved) == ("open", 7000), "the row names only the customer"
    assert Dispute.objects.filter(account=account, kind="return", taken_amount=7000).count() == 1, "once"
    bt.assert_books(account)


@th.django_unit_test("daily check: a payment that is not in the provider's balance, or not with that amount")
def test_payment_not_listed(opts):
    from mojo.helpers import dates
    w, sandbox, account = _world(opts, "rec-gone")
    gone, less, euro, new = (_paid(w, sandbox, w.issued(account, amount)) for amount in (5000, 7000, 8000, 9000))
    row = _row(sandbox, gross=5000)
    sandbox.redis.hdel(f"{sandbox.key}:transactions", row.ref)
    sandbox.change(gone.attempt.provider_ref, transaction_ref="")
    _change_row(sandbox, _row(sandbox, gross=7000), gross=6900)
    _change_row(sandbox, _row(sandbox, gross=8000), gross=8100, currency="EUR")
    row = _row(sandbox, gross=9000)
    sandbox.redis.hdel(f"{sandbox.key}:transactions", row.ref)
    sandbox.change(new.attempt.provider_ref, transaction_ref="")
    type(new).objects.filter(pk=new.pk).update(created=dates.utcnow())
    for _ in range(2):
        calls, _ = _check(sandbox)
        assert calls.count(READ) == 2, f"only what does not fit is read again: {calls}"
    found = [_incidents(sandbox, MISMATCH, payment=each.pk) for each in (gone, less, euro, new)]
    assert found == [1, 1, 0, 0], f"once each, not for another currency, nor for one of a moment ago: {found}"
    assert bt.fresh(gone).state == "cleared", "no money moved because of it"
    bt.assert_books(account)


@th.django_unit_test("daily check: a debit whose row is older than the days that are read")
def test_early_debit_row(opts):
    from mojo.helpers import dates
    w, sandbox, account = _world(opts, "rec-early")
    _paid(w, sandbox, w.issued(account, 5000), method_kind="bank")
    row = _row(sandbox, gross=5000)
    _change_row(sandbox, row, created=dates.utcnow() - datetime.timedelta(days=11))
    calls, _ = _check(sandbox)
    assert calls.count(READ) == 1 and _incidents(sandbox, MISMATCH) == 0, \
        f"it is read again, and names its row: {calls}"


@th.django_unit_test("daily check: what the business sells elsewhere with the same provider is left alone")
def test_other_sales(opts):
    from mojo.apps.billing.models import Dispute, Payment, PayoutItem, Refund
    w, sandbox, account = _world(opts, "rec-else")
    row = {"payment_ref": "fpi_elsewhere", "customer_ref": "fcus_elsewhere", "currency": "USD"}
    for kind, gross, reference in (("payment", 900, ""), ("payment", 800, "their-own-id"), ("refund", -300, ""),
                                   ("return", -500, ""), ("other", -5, "")):
        sandbox._move(kind, row, gross, reference=reference)
    sandbox._move("return", {**row, "payment_ref": ""}, -200)
    ref = sandbox.pay_out()
    calls, _ = _check(sandbox)
    assert calls == ["check_connection", "list_transactions", "list_payouts", "get_payout_items"], f"{calls}"
    for model in (Payment, Refund, Dispute):
        assert not model.objects.filter(account=account).exists(), f"no {model.__name__} is made of it"
    assert _payout(sandbox, ref) == ("paid", "complete", 695), "a payout has it all"
    assert not PayoutItem.objects.filter(payout__provider=sandbox.row).exclude(payment=None).exists(), \
        "and says that none of it is ours"
    assert _incidents(sandbox, MISMATCH) == 0, "nobody has to look at it"


@th.django_unit_test("daily check: without an answer it starts from the same point the next day")
def test_no_answer_keeps_the_date(opts):
    from mojo.apps.billing.services import reconcile
    w, sandbox, account = _world(opts, "rec-down")
    _set_last_check(sandbox)
    bill = w.issued(account, 5000)
    _missed(w, sandbox, bill)
    sandbox.pay_out()
    for call in ("check_connection", "list_transactions", READ, "list_payouts", "get_payout_items"):
        sandbox.fail_next(call, "timeout_before")
        assert bt.refusal(reconcile.run, sandbox.row) == "provider_unavailable", f"{call} had no answer"
        assert bt.fresh(sandbox.row).checked_through is None, f"{call}: the day is not done"
    assert (_owes(bill), _news(w)) == (("paid", 0), []), "what was read by then is kept"
    _, first = _check(sandbox)
    assert first and len(_news(w)) == 1, "and the next run does the rest"
    assert _incidents(sandbox, REFUSED) == 0, "no answer says nothing about the key"

    old = _missed(w, sandbox, w.issued(account, 100))
    late = _missed(w, sandbox, w.issued(account, 200))
    for gross, days in ((100, 5), (200, 2)):
        _change_row(sandbox, _row(sandbox, gross=gross), created=first - datetime.timedelta(days=days))
    _check(sandbox)
    assert (bt.fresh(old).status, bt.fresh(late).status) == ("action_required", "succeeded"), \
        "three days before the last run are read again, because a row can come late"
    _set_last_check(sandbox, days=4)
    _check(sandbox)
    assert bt.fresh(old).status == "succeeded", "and everything since a run that never came"


@th.django_unit_test("daily check: a key that the provider refuses, or that is for another account")
def test_refused_key(opts):
    from mojo.apps.billing.models import BillingProvider
    w, sandbox, account = _world(opts, "rec-key")
    _set_last_check(sandbox)
    bill = w.issued(account, 5000)
    _missed(w, sandbox, bill)
    for _ in range(2):
        sandbox.fail_next("check_connection", "other")
        calls, done = _check(sandbox)
        assert (calls, done) == (["check_connection"], None), f"nothing else is asked: {calls}"
    assert _incidents(sandbox, REFUSED) == 1, "one incident a day"
    BillingProvider.objects.filter(pk=sandbox.row.pk).update(account_ref="facct_other")
    assert _check(sandbox) == (["check_connection"], None), "nor of an account that is not ours"
    assert _owes(bill) == ("open", 5000), "no money moved"


@th.django_unit_test("daily check: one switched off is still read while its money moves, and one job for each")
def test_switched_off_provider(opts):
    from mojo.apps.billing import asyncjobs, cronjobs
    from mojo.apps.billing.models import BillingProvider, Payment
    from mojo.helpers import dates
    w = bt.World(opts, "rec-off")
    worlds = {name: w.provider(w.new_issuer()) for name in ("active", "off", "old", "unused")}
    rows = {name: sandbox.row for name, sandbox in worlds.items()}
    rows["no keys"] = BillingProvider.objects.create(issuer=w.new_issuer(), kind="fake", mode="test")
    for name in ("off", "old"):
        _paid(w, worlds[name], w.issued(w.account(issuer=rows[name].issuer, mode="test"), 100))
    Payment.objects.filter(attempt__provider=rows["old"]).update(
        created=dates.utcnow() - datetime.timedelta(days=91))
    BillingProvider.objects.filter(pk__in=[rows[name].pk for name in ("off", "old", "unused")]).update(
        is_active=False)
    names = {row.pk: name for name, row in rows.items()}
    job = bt.JOBS + "check_provider"
    with th.capture_publishes(lambda call: call["func"] == job) as calls:
        asyncjobs.check_providers(objict(payload={}))
        asyncjobs.check_providers(objict(payload={}))
    mine = [call for call in calls if call["payload"]["provider"] in names]
    found = {names[call["payload"]["provider"]] for call in mine}
    assert found == {"active", "off"}, f"active, or with a payment in the last 90 days: {found}"
    assert len({call["idempotency_key"] for call in mine}) == 2, "a second run on the same day starts nothing new"
    asyncjobs.check_provider(objict(payload={"provider": rows["off"].pk}))
    assert bt.fresh(rows["off"]).checked_through, "the job runs the check"
    with th.capture_publishes(lambda call: call["func"] == bt.JOBS + "check_providers") as calls:
        cronjobs.check_billing_providers()
    assert len(calls) == 1, "the schedule starts it"


@th.django_unit_test("daily check: the fake provider remembers what the check still compares")
def test_fake_remembers(opts):
    from mojo.apps.billing.services import reconcile
    w, sandbox, account = _world(opts, "rec-keep")
    _paid(w, sandbox, w.issued(account, 5000))
    oldest = reconcile.OVERLAP + datetime.timedelta(days=1)
    for table in ("payments", "transactions"):
        kept = sandbox.redis.ttl(f"{sandbox.key}:{table}")
        assert kept > oldest.total_seconds(), f"{table} are gone after {kept} seconds, and then look wrong"


@th.django_unit_test("daily check: one bad answer does not stop the others")
def test_one_bad_answer(opts):
    w, sandbox, account = _world(opts, "rec-bad")
    bad, good = w.issued(account, 5000), w.issued(account, 7000)
    broken = _missed(w, sandbox, bad)
    _missed(w, sandbox, good)
    sandbox.change(broken.provider_ref, refunds=[{"status": "x"}])
    _, done = _check(sandbox)
    assert (_owes(bad), _owes(good)) == (("open", 5000), ("paid", 0)) and done, "the next one is read"
