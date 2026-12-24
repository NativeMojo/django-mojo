"""Reminders for unpaid bills: the days, what is left out, and what the email says.

A bill cannot be issued with a due date that is over, so a test moves it into the past. The
email is only sent on the day of its event, so these use real days."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing.notices import _event, _notices, _says, _tell, _tokens, _world

DAY = datetime.timedelta(days=1)
DAYS = [-3, 0, 7, 14, 30]


def _shop(opts, name, **issuer):
    return _world(opts, name, **{"reminder_days": DAYS, "auto_issue_days": 0, **issuer})


def _bill(w, account, due, amount=100):
    """A bill due that many days from today, with the reminders of the days before behind it."""
    from mojo.apps.billing.services import schedule
    bill, today = w.issued(account, amount), account.issuer.local_day()
    due_on = today + DAY * due
    type(bill).objects.filter(pk=bill.pk).update(
        issued_on=due_on - DAY * 10, due_on=due_on, remind_from=due_on,
        remind_on=schedule._next(due_on, w.issuer.reminder_days, today - DAY))
    return bt.fresh(bill)


def _on(bill):
    """The day of its next reminder, counted from its due date."""
    bill = bt.fresh(bill)
    return bill.remind_on and (bill.remind_on - bill.due_on).days


def _run(account, days=0):
    """The run of a day. Returns the event of that day, or None."""
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import schedule
    today = account.issuer.local_day() + DAY * days
    schedule.remind(account.pk, today)
    return BillingEvent.objects.filter(
        account=account, kind="account.reminder_due", data__day=today.isoformat()).first()


def _mail(account):
    """The only email of today's run, or None."""
    event = _run(account)
    mails = _tell(event) if event else []
    assert len(mails) < 2, f"one email for all of them: {mails}"
    return mails[0] if mails else None


def _named(mail):
    """The bills with a link in an email."""
    from mojo.apps.billing.services import links
    return [links.find(token).invoice_id for token in _tokens(mail)]


def _long(day):
    return f"{day.day} {day:%B %Y}"


@th.django_unit_test("reminder: one on each day of the list, and then a person has to call")
def test_days(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import schedule
    w = _shop(opts, "rem-days", terms_days=10)
    account = w.account()
    bill = w.issued(account)
    assert (bill.remind_from, _on(bill)) == (bill.due_on, -3), f"3 days before: {bill.remind_on}"
    told = [day - 10 for day in range(0, 45) if _run(account, day)]
    assert told == DAYS, f"the days of the list, counted from the due date: {told}"
    assert _on(bill) is None, "there is no other one"
    last = BillingEvent.objects.get(invoice=bill, kind="invoice.final_notice")
    assert last.data["balance_amount"] == 100, f"the project hears of the last one: {last.data}"

    short = w.issued(account, due_on=account.issuer.local_day().isoformat())
    assert _on(short) == 7, "due at once: the bill is news enough on its first day"
    none = _shop(opts, "rem-none", reminder_days=[])
    bill = _bill(none, none.account(), -7)
    assert (_on(bill), _run(bill.account)) == (None, None), "an empty list sends none"
    assert not schedule.over().filter(pk=bill.pk).exists(), "and nobody has to follow it up"


@th.django_unit_test("reminder: what the email says before, on and after the due date")
def test_words(opts):
    w = _shop(opts, "rem-words")
    today = w.issuer.local_day()

    def check(due, subject, *words, not_said=()):
        account = w.account()
        bill = _bill(w, account, due, 357225)
        mail = _mail(account)
        assert mail.subject == subject, f"{due}: {mail.subject}"
        _says(mail, "Hello Customer,", "$3,572.25", f"Invoice {bill.number}", *words)
        assert _named(mail) == [bill.pk], "with its link"
        for word in ("switched off", "suspend", *not_said):
            assert word not in mail.body_text, f"{due}: not {word!r}: {mail.body_text}"
        assert [(row.invoice_id, row.shown_kind()) for row in _notices(account)] == [(bill.pk, "reminder")], "noted"
    ignore = "Paid in the last few days? You can ignore this email."
    check(3, "Your Acme Ltd bill is due in 3 days", "A friendly reminder.",
          f"$3,572.25 due {_long(today + DAY * 3)}", f"Due {_long(today + DAY * 3)}", not_said=[ignore, "late"])
    check(0, "Your Acme Ltd bill is due today", "A friendly reminder.", "$3,572.25 due today", not_said=[ignore])
    check(-7, "Your Acme Ltd bill is overdue", "We have not received your payment yet.",
          f"$3,572.25 was due {_long(today - DAY * 7)}", "7 days late", ignore, not_said=["last automatic"])
    check(-30, "Last reminder: your Acme Ltd bill is overdue", "30 days late", "Trouble paying? Reply and we will help.",
          "This is our last automatic reminder. Someone from our team may contact you.", not_said=[ignore])
    type(w.issuer).objects.filter(pk=w.issuer.pk).update(reminder_days=[-1])
    w.issuer.refresh_from_db()
    check(1, "Your Acme Ltd bill is due tomorrow", "A friendly reminder.", not_said=["last"])


@th.django_unit_test("reminder: one email a day for all bills, with the credit that is left")
def test_together(opts):
    w = _shop(opts, "rem-many")
    account = w.account()
    old, late, now, later = (_bill(w, account, due, amount) for due, amount in (
        (-30, 1000), (-7, 200), (0, 30), (2, 5)))
    mail = _mail(account)
    assert mail.subject == "You have 3 Acme Ltd bills to pay", f"{mail.subject}"
    assert _named(mail) == [old.pk, late.pk, now.pk], "the oldest first, and not one that is not due"
    _says(mail, "We have not received these payments yet.", "$12.30 to pay in total", "30 days late, last reminder",
          "7 days late", "Due today", "Open a bill to see it and pay it.")
    assert "credit" not in mail.body_text and _on(later) == 7 - 7, f"no credit, and its own day: {_on(later)}"
    assert _run(account) and len(_notices(account)) == 1, "a second run of that day records nothing"

    account = w.account()
    w.pay(account, 20000)
    first, other = _bill(w, account, -7, 500), _bill(w, account, -5, 700)
    mail = _mail(account)
    assert _named(mail) == [first.pk, other.pk], "one that is due is listed too, on the day of another"
    _says(mail, "You have $200.00 of credit with us. Reply to this email if you want to use it for these bills.")
    assert _on(other) == 7, "and still has its own day"


@th.django_unit_test("reminder: none for what is paid, on its way, disputed or gone, before or after the run")
def test_left_out(opts):
    from mojo.apps.billing.services import attempts, credits, invoices, payments
    w = _shop(opts, "rem-out")
    sandbox = w.provider()

    def on_its_way(account, bill):
        attempt = w.start(bill)
        sandbox.complete(attempt.provider_ref, "submitted", method_kind="bank")
        attempts.sync(attempt)

    def disputed(account, bill):
        type(bill).objects.filter(pk=bill.pk).update(is_disputed=True)

    ways = {
        "paid": lambda account, bill: w.pay(account, 100, bill),
        "with credit": lambda account, bill: (w.pay(account, 100), payments.use_credit(bill)),
        "void": lambda account, bill: invoices.void(bill, "x"),
        "written off": lambda account, bill: invoices.write_off(bill, "x"),
        "credited": lambda account, bill: credits.credit(bill, "x"),
        "on its way": on_its_way, "disputed": disputed}
    for name, end in ways.items():
        account = w.account(mode="test")
        end(account, _bill(w, account, -7))
        assert _run(account) is None, f"{name}: no event"
        account = w.account(mode="test")
        bill = _bill(w, account, -7)
        event = _run(account)
        end(account, bill)
        assert _tell(event) == [], f"{name} after the run: no email"
        account = w.account(mode="test")
        bill, left = _bill(w, account, -7), _bill(w, account, -7)
        event = _run(account)
        end(account, bill)
        mail, = _tell(event)
        assert _named(mail) == [left.pk], f"{name}: the email has only the other one"

    account = w.account(mode="test")
    bill = _bill(w, account, -7)
    w.pay(account, 40, bill)
    _says(_mail(account), "$0.60 was due")
    imported = w.issued(account)
    type(imported).objects.filter(pk=imported.pk).update(remind_from=None, remind_on=None)
    assert _run(account, 60) is not None and _on(imported) is None, "an imported bill has none"


@th.django_unit_test("reminder: after an outage only the newest one is sent, and only on its day")
def test_outage(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import schedule
    w = _shop(opts, "rem-late")
    account = w.account()
    bill = _bill(w, account, -20)
    type(bill).objects.filter(pk=bill.pk).update(remind_on=bill.due_on - DAY * 3)    # none went out since
    first = _run(account)
    assert first and _on(bill) == 30, "one for the three that were missed, and then the next day"
    second = _run(account, 10)
    assert _tell(first) == [], "a newer one knows better"
    assert _tell(second) == [], "and the newer one is not for today"
    BillingEvent.objects.filter(pk=second.pk).delete()
    mail, = _tell(first)
    _says(mail, "20 days late")
    today = account.issuer.local_day()
    BillingEvent.objects.filter(pk=first.pk).update(data={**first.data, "day": (today - DAY).isoformat()})
    _notices(account)[0].delete()
    assert _tell(first) == [], "yesterday's is not sent today"
    assert not schedule.due(account.issuer, today).filter(account=account).exists(), "nor recorded again"


@th.django_unit_test("reminder: the last one waits for what is in the way, and then somebody follows it up")
def test_last(opts):
    from mojo.apps.billing.services import attempts, schedule
    w = _shop(opts, "rem-last")
    sandbox, account = w.provider(), w.account(mode="test")
    bill = _bill(w, account, -14)
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "submitted", method_kind="bank")
    attempts.sync(attempt)
    assert _run(account) is None and _on(bill) == 30, "one on the list is passed over"
    for days in (16, 17):
        assert _run(account, days) is None and _on(bill) == 30, f"{days}: the last one is not"

    def listed():
        return {row.pk for row in schedule.over()} & {bill.pk}
    assert not listed(), "nobody has to call yet"
    sandbox.complete(attempt.provider_ref, "failed")
    attempts.sync(attempt)
    from mojo.apps.billing.models import BillingEvent
    BillingEvent.objects.filter(account=account, kind="payment.failed").update(created="2026-01-01T12:00Z")
    event = _run(account, 18)
    assert event and event.data["last"] == [bill.pk] and _on(bill) is None, "it goes out when that failed"
    assert listed(), "then it is on the list of the staff"
    staff = w.staff()
    found = staff.get("account", follow_up=1, issuer=w.issuer.pk)
    assert [row["id"] for row in found.json["data"]] == [account.pk], f"{found.json}"
    w.pay(account, 100, bill)
    assert not listed(), "and off it when it is paid"
    off = _bill(w, w.account(), -30)
    type(off).objects.filter(pk=off.pk).update(remind_from=None, remind_on=None)
    assert not schedule.over().filter(pk=off.pk).exists(), "an imported bill is not on it"


@th.django_unit_test("reminder: autopay speaks for itself, until it gives up or waits for an OK")
def test_autopay(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import autopay, recurring
    w = _shop(opts, "rem-auto", terms_days=5)
    sandbox = w.provider()
    today = w.issuer.local_day()

    def customer(limit=None):
        account = w.account(mode="test")
        w.save_method(sandbox, account)
        w.agree(account, max_amount=limit)
        w.subscribe(account, w.plan(100), (today - DAY).isoformat())
        recurring.run_account(account.pk, today)
        bill = _event(account, "invoice.issued").invoice
        type(bill).objects.filter(pk=bill.pk).update(due_on=today, remind_from=today, remind_on=today)
        return bt.fresh(account), bt.fresh(bill)
    account, bill = customer()
    assert autopay.will_charge(bill) == today and _run(account) is None, "it is charged today"
    assert _on(bill) == 7, "and has its next day"

    account, bill = customer(limit=50)
    mail = _mail(account)
    _says(mail, "waits for your OK", "See and pay")
    assert mail.subject == "Your Acme Ltd bill is due today", f"{mail.subject}"

    account, bill = customer()
    sandbox.fail_next("charge_saved_method", "insufficient_funds")
    recurring.run_account(account.pk, today)
    assert _event(bill, "payment.failed"), "it was tried"
    assert autopay.will_charge(bill) > today and _run(account, 7) is None, "a try to come is in the way"
    type(bill).objects.filter(pk=bill.pk).update(autopay_state="failed", remind_on=today)
    BillingEvent.objects.filter(account=account, kind="account.reminder_due").delete()
    assert _run(account) is None and _on(bill) == 7, "the email of today about the failed payment is enough"
    BillingEvent.objects.filter(invoice=bill, kind="payment.failed").update(
        created=account.issuer.end_of_day(today - DAY) - DAY / 24)
    type(bill).objects.filter(pk=bill.pk).update(remind_on=today)
    assert _run(account), "without one that day there is a reminder"


@th.django_unit_test("reminder: a payment that is taken back starts the days again")
def test_taken_back(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import attempts, payments
    w = _shop(opts, "rem-back")
    sandbox = w.provider()
    today = w.issuer.local_day()
    account = w.account()
    bill = _bill(w, account, -40)
    paid = w.pay(account, 100, bill)
    payments.return_payment(paid, "No money")
    row = bt.fresh(bill)
    assert (row.remind_from, row.remind_on) == (today, today + DAY), "from today, and the first one tomorrow"
    type(bill).objects.filter(pk=bill.pk).update(remind_from=today - DAY, remind_on=today)
    mail = _mail(account)
    assert mail.subject == "Your Acme Ltd bill is open again", f"staff may have corrected a mistake: {mail.subject}"
    _says(mail, "A payment for this bill was taken back, so it is open again.", "$1.00 to pay", "Was due")
    assert "Your bank" not in mail.body_text, "a bank tells billing itself"
    row = bt.fresh(bill)
    assert row.remind_on == today - DAY + DAY * 7, "then the days of the list"
    type(bill).objects.filter(pk=bill.pk).update(remind_on=today)
    BillingEvent.objects.filter(pk=_event(account, "account.reminder_due").pk).update(
        data={"day": "2026-01-01", "invoices": [bill.pk], "last": []})
    assert _mail(account).subject == "Your Acme Ltd bill is overdue", "it says so once"

    account = w.account()
    bill = _bill(w, account, 5)
    payments.return_payment(w.pay(account, 100, bill, method_kind="cash"), "Typed twice")
    row = bt.fresh(bill)
    assert (row.remind_from, row.remind_on) == (row.due_on, today + DAY), "never before it is due"
    type(bill).objects.filter(pk=bill.pk).update(remind_on=today)
    mail = _mail(account)
    assert mail.subject == "Your Acme Ltd bill is open again", f"no bank did it: {mail.subject}"
    _says(mail, "A payment for this bill was taken back, so it is open again.")

    account = w.account(mode="test")
    bill = _bill(w, account, -40)
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempts.sync(attempt)
    sandbox.complete(attempt.provider_ref, "returned")
    attempts.sync(attempt)
    row = bt.fresh(bill)
    assert (row.remind_from, row.remind_on) == (today, today + DAY * 7), "an email says so at once already"
    account = w.account(mode="test")
    bill = _bill(w, account, -40)
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempts.sync(attempt)
    ref = sandbox.dispute(attempt.provider_ref)
    attempts.sync(attempt)
    type(bill).objects.filter(pk=bill.pk).update(remind_on=today)
    assert _run(account) is None, "a dispute is not reminded of"
    sandbox.settle_dispute(ref, "lost")
    attempts.sync(attempt)
    row = bt.fresh(bill)
    assert (row.is_disputed, row.remind_from, row.remind_on) == (False, today, today + DAY * 7), \
        f"lost: they count again: {row.remind_from} {row.remind_on}"
    type(bill).objects.filter(pk=bill.pk).update(remind_on=today)
    mail = _mail(account)
    assert mail.subject == "Your Acme Ltd bill is open again", f"it was paid once: {mail.subject}"
    assert "not received" not in mail.body_text and "Your bank" not in mail.body_text, f"{mail.body_text}"
    account = w.account(mode="test")
    bill = _bill(w, account, -40)
    attempt = w.start(bill, amount=40)
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempts.sync(attempt)
    ref = sandbox.dispute(attempt.provider_ref)
    attempts.sync(attempt)
    sandbox.settle_dispute(ref, "won")
    attempts.sync(attempt)
    assert bt.fresh(bill).balance_amount == 60, "won, so that part is paid again"
    type(bill).objects.filter(pk=bill.pk).update(remind_on=today)
    mail = _mail(account)
    assert mail.subject.endswith("bill is overdue"), f"nothing was taken back in the end: {mail.subject}"


@th.django_unit_test("reminder: a bank transfer that arrived a little short is asked for the rest")
def test_short(opts):
    from mojo.apps.billing.services import attempts
    w = _shop(opts, "rem-short", bank_transfer_min_amount=0)
    sandbox = w.provider()
    account = w.account(mode="test")
    bill = _bill(w, account, -7, 5000000)
    attempt = w.start(bill, transfer=True)
    sandbox.fund(attempt.customer.provider_ref, 4997500)
    attempts.sync(attempt)
    mail = _mail(account)
    assert mail.subject == "A part of your payment to Acme Ltd is missing", f"{mail.subject}"
    _says(mail, "We have received $49,975.00 of your bank transfer. The rest is still missing.", "$25.00 to pay",
          "See the invoice")
    assert "See and pay" not in mail.body_text, f"that would ask for all of it: {mail.body_text}"
    assert "not received" not in mail.body_text and "$50,000.00" not in mail.body_text, f"{mail.body_text}"
    other = _bill(w, account, -7, 300)
    type(bill).objects.filter(pk__in=[bill.pk, other.pk]).update(remind_on=account.issuer.local_day())
    event = _event(account, "account.reminder_due")
    type(event).objects.filter(pk=event.pk).update(data={"day": "2026-01-01", "invoices": [bill.pk], "last": []})
    _says(_mail(account), "$28.00 to pay in total", "$25.00", "7 days late, $49,975.00 received")


@th.django_unit_test("reminder: other days count for the unpaid bills too, over REST")
def test_changed(opts):
    w = _shop(opts, "rem-new")
    account = w.account()
    bill, old = _bill(w, account, -5), _bill(w, account, -50)
    staff = w.staff("configure_billing", "view_billing")
    path = f"issuer/{w.issuer.pk}"
    def save(**values):
        return staff.post(path, {**values, "expected_revision": bt.fresh(w.issuer).revision})
    for wrong in (["a"], [1.5], "7", {"a": 1}, [True], [400], [-91]):
        got = save(reminder_days=wrong)
        assert bt.answer(got) == (400, "invalid_field"), f"{wrong}: {got.json}"
    got = save(reminder_days=[60, 5, 10, 5])
    assert got.status_code == 200 and got.json["data"]["reminder_days"] == [5, 10, 60], f"{got.json}"
    assert (_on(bill), _on(old)) == (10, 60), f"from tomorrow on: {_on(bill)} {_on(old)}"
    assert save(reminder_days=[]).status_code == 200 and _on(bill) is None, "none any more"
    type(bill).objects.filter(pk=bill.pk).update(remind_on=bill.due_on)
    got = save(legal_name="Other")
    assert got.status_code == 200 and _on(bill) == 0, "another change leaves them"


@th.django_unit_test("reminder: from 8 in the morning where the business is")
def test_morning(opts):
    from mojo.apps.billing.services import recurring
    w = _shop(opts, "rem-hour", timezone="America/Los_Angeles")
    account = w.account()
    bill = _bill(w, account, 0)
    noon = bill.due_on.isoformat()

    def has_job(hour):
        return account.pk in recurring.due_accounts(datetime.datetime.fromisoformat(f"{noon}T{hour}+00:00"))
    summer = w.issuer.local_time(datetime.datetime.fromisoformat(f"{noon}T18:00+00:00")).hour == 11
    before, after = ("14:59", "15:00") if summer else ("15:59", "16:00")
    assert not has_job(before) and has_job(after), "not in the night"
    _run(account)
    assert not has_job(after), "and once"


@th.django_unit_test("hold: no reminder and no charge until the day is over, but bills are made")
def test_hold(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import accounts, autopay, recurring
    w = _shop(opts, "rem-hold", terms_days=5)
    sandbox, today = w.provider(), w.issuer.local_day()
    account = w.account(mode="test")
    bill = _bill(w, account, -7)
    accounts.hold(account, "Pays on Friday", (today + DAY * 2).isoformat())
    assert _run(account) is None and _on(bill) == 14, "nothing goes out"
    assert _run(account, 3) is None, "nor for one that was passed over"
    assert _run(account, 7), "after it the list goes on"
    last = _bill(w, w.account(), -30)
    accounts.hold(last.account, "Talks to us")
    assert _run(last.account) is None and _on(last) == 30, "the last one waits"
    accounts.release_hold(last.account)
    assert _run(last.account), "for the end of the hold"

    account = w.account(mode="test")
    event = _run(_bill(w, account, -7).account)
    accounts.hold(account, "Called")
    assert _tell(event) == [], "a hold after the run stops the email too"

    account = w.account(mode="test")
    w.save_method(sandbox, account)
    w.agree(account)
    accounts.hold(account, "Promised", (today + DAY * 9).isoformat())
    w.subscribe(account, w.plan(100), (today - DAY).isoformat())
    recurring.run_account(account.pk, today)
    bill = _event(account, "invoice.issued").invoice
    assert bill.state == "issued", "the bill is made and sent"
    assert autopay.will_charge(bill) == today + DAY * 10, f"charged after it: {autopay.will_charge(bill)}"
    type(bill).objects.filter(pk=bill.pk).update(due_on=today - DAY)
    recurring.run_account(account.pk, today)
    assert not _event(bill, "payment.started"), "not today"
    accounts.release_hold(bt.fresh(account), "Paid by card now")
    assert autopay.will_charge(bt.fresh(bill)) == today, "without it, at once"
    recurring.run_account(account.pk, today)
    assert bt.fresh(bill).balance_amount == 0, "and it is"
    kinds = BillingEvent.objects.filter(account=account, kind__startswith="account.h").order_by("pk")
    assert [(row.kind, row.reason) for row in kinds] == [
        ("account.held", "Promised"), ("account.hold_released", "Paid by card now")], "both are on record"


@th.django_unit_test("hold: over REST, by who manages billing")
def test_hold_rest(opts):
    w = _shop(opts, "rem-who")
    account = w.account()
    today, path = w.issuer.local_day(), f"account/{account.pk}"
    good = {"reason": "Promised", "until": today.isoformat()}
    for perms in (["view_billing"], ["view_billing", "record_payments"]):
        assert w.staff(*perms).post(path, {"hold": bt.action(account, **good)}).status_code == 403, f"{perms}"
    member = w.signed_in(w.member(account.group, "view_account_billing", "pay_account_billing"))
    assert member.post(path, {"hold": bt.action(account, **good)}).status_code == 403, "nor the customer"
    staff = w.staff("manage_billing", "view_billing")
    for wrong in ({}, {"reason": ""}, {"reason": "x", "until": (today - DAY).isoformat()}, {"reason": "x", "until": "x"}):
        got = staff.post(path, {"hold": bt.action(account, **wrong)})
        assert bt.answer(got) == (400, "invalid_field"), f"{wrong}: {got.json}"
    body = {"hold": bt.action(account, **good)}
    for _ in range(2):
        got = staff.post(path, body)
        assert (got.status_code, got.json["data"]["hold_reason"], got.json["data"]["hold_until"]) == (
            200, "Promised", today.isoformat()), f"{got.json}"
    got = member.get("my/accounts")
    assert "Promised" not in str(got.json) and "hold" not in str(got.json), f"the customer never reads it: {got.json}"
    assert bt.answer(staff.post(path, {"release_hold": {**bt.action(account), "expected_revision": 0}}))[0] == 409, \
        "an old page"
    got = staff.post(path, {"release_hold": bt.action(account)})
    assert (got.status_code, got.json["data"]["hold_reason"]) == (200, ""), f"{got.json}"
    assert bt.answer(staff.post(path, {"release_hold": bt.action(account)})) == (409, "wrong_state"), "there is none"
    staff.post(path, {"hold_reason": "x", "expected_revision": bt.fresh(account).revision})
    assert bt.fresh(account).hold_reason == "", "only by the action"
