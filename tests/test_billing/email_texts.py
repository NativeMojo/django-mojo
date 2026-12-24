"""What the emails say about lines, payments and changes of plan. How they are sent is in
notices.py, and reminders and renewals have files of their own."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing.notices import _event, _notices, _says, _tell, _world

DAY = datetime.timedelta(days=1)


def _long(day):
    return f"{day.day} {day:%B %Y}"


def _not(mail, *words):
    for word in words:
        assert word not in mail.body_text and word not in mail.body_html, f"it must not say {word!r}: {mail.body_text}"


@th.django_unit_test("email text: amounts have their sign, or their code when a sign is not clear")
def test_money(opts):
    from mojo.apps.billing.services import money
    for amount, currency, text in (
            (180000, "USD", "$1,800.00"), (-1050, "USD", "−$10.50"), (0, "USD", "$0.00"), (123456789, "EUR", "€1,234,567.89"),
            (500, "JPY", "JPY 500"), (1200, "CAD", "CAD 12.00"), (-1200, "CAD", "−CAD 12.00"), (1234, "KWD", "KWD 1.234")):
        assert money.short(amount, currency) == text, f"{amount} {currency}: {money.short(amount, currency)}"


@th.django_unit_test("email text: the same plan many times is one line, and all lines add up")
def test_lines(opts):
    from mojo.apps.billing.services import discounts, invoices, pending
    w = _world(opts, "text-lines", tax="fixed", auto_issue_days=0)
    pro, large = (w.plan(price, name=name, calendar_month=True) for price, name in ((1200, "Pro"), (3000, "Pro + <Ads>")))
    account = w.account(billing_address={"country": "XA", "region": "NO"})
    for number in range(3):
        w.subscribe(account, pro, "2037-04-01", reference=f"Kiosk {number}", quantity=number + 1)
    w.subscribe(account, large, "2037-04-01", reference="Kiosk 9")
    discounts.add_discount(account, name="Ten off", percent_bps=1000, starts_on="2020-01-01", reason="x")
    w.run(account, "2037-04-01")
    first = _event(account, "invoice.issued").invoice
    for number in range(2):
        w.subscribe(account, pro, "2037-04-16", reference=f"New {number}")
    pending.add_pending(account, "Setup", 700, reason="x")
    w.run(account, "2037-05-01")
    bill = _event(account, "invoice.issued").invoice
    mail, = _tell(_event(first, "invoice.issued"))
    _says(mail, "6 × Pro", "$12.00 each", "$72.00", "Pro + <Ads>: Kiosk 9", "$30.00", "Discount", "−$10.20", "Tax",
          "$7.57", "Total", "$99.37")
    _not(mail, "Kiosk 1", "Ten off")
    assert "<Ads>" not in mail.body_html, "a name is never markup"
    mail, = _tell(_event(bill, "invoice.issued"))
    _says(mail, "8 × Pro", "2 × Pro", "$6.00 each, 16 April 2037 to 30 April 2037", "Setup", "$7.00")

    many = invoices.issue(invoices.create_invoice(account, [
        {"description": f"Thing {number}", "quantity": 2, "unit_amount": 100} for number in range(13)]))
    w.pay(account, 1000)
    from mojo.apps.billing.services import payments
    payments.use_credit(many)
    mail, = _tell(_event(many, "invoice.issued"))
    _says(mail, "2 × Thing 9", "$1.00 each", "And 3 more kinds of lines", "$6.00", "Already paid", "−$10.00")
    _not(mail, "Thing 10")
    left = bt.fresh(many).balance_amount
    _says(mail, f"${left / 100:.2f} due")
    assert mail.subject.endswith(f": ${many.total_amount / 100:.2f}"), f"the subject has the whole bill: {mail.subject}"


@th.django_unit_test("email text: a charge that failed says when it is tried again, and when it is not")
def test_failed(opts):
    from mojo.apps.billing.models import PaymentAttempt
    w = _world(opts, "text-fail", auto_issue_days=0, terms_days=5000)
    sandbox = w.provider()

    def due(kind="card", code="declined", **method):
        account = w.account(mode="test")
        w.save_method(sandbox, account, kind, **method)
        w.agree(account)
        w.subscribe(account, w.plan(100), "2037-02-19")
        w.run(account, "2037-02-19")
        bill = _event(account, "invoice.issued").invoice
        type(bill).objects.filter(pk=bill.pk).update(due_on="2037-03-01")
        sandbox.fail_next("charge_saved_method", code)
        w.run(account, "2037-03-01")
        return account, bill
    account, bill = due()
    mail, = _tell(_event(bill, "payment.failed"))
    assert mail.subject == "We couldn't charge Visa ending 4242", f"{mail.subject}"
    _says(mail, f"Your payment for invoice {bill.number} did not go through. The bank declined the card.",
          "$1.00 still to pay", "Pay now",
          "We try again on 4 March 2037. You can also pay now, or sign in to use another card.")
    _notices(account)[0].delete()
    type(bill).objects.filter(pk=bill.pk).update(autopay_state="failed")
    mail, = _tell(_event(bill, "payment.failed"))
    _says(mail, "did not go through. We will not try this card again.", "Please pay now, or sign in to use another card.")
    _not(mail, "We try again", "declined")

    account, bill = due(kind="bank", code="insufficient_funds", brand="Chase", last4="6789")
    if _event(bill, "payment.failed"):
        mail, = _tell(_event(bill, "payment.failed"))
        assert mail.subject == "We couldn't charge Chase bank account ending 6789", f"{mail.subject}"
        _says(mail, "another bank account")
        _not(mail, "the card", "another card")
    assert PaymentAttempt.objects.filter(invoice=bill).count() == 1, "it was tried once"


@th.django_unit_test("email text: a bill that is much higher than usual asks for an OK")
def test_unusual(opts):
    w = _world(opts, "text-high", auto_issue_days=0, terms_days=5000)
    sandbox, account = w.provider(), w.account(mode="test")
    w.save_method(sandbox, account)
    w.agree(account)
    w.subscribe(account, w.plan(100), "2037-02-19")
    w.run(account, "2037-02-19")
    w.subscribe(account, w.plan(90000), "2037-02-20")
    w.run(account, "2037-02-20")
    bill = _event(account, "invoice.issued").invoice
    mail, = _tell(_event(bill, "invoice.issued"))
    assert mail.subject == "Your bill from Acme Ltd needs your OK", f"{mail.subject}"
    _says(mail, f"Your invoice {bill.number} is a lot higher than usual. We have not charged Visa ending 4242.",
          "Sign in to say OK, or pay it another way.")


@th.django_unit_test("email text: a change of plan that waits is told once, with what each month costs")
def test_change(opts):
    from mojo.apps.billing.services import plan_changes, subscriptions
    w = _world(opts, "text-plan", tax="fixed", auto_issue_days=0, customer_url="https://shop.example.com/plans",
               return_origins=["https://shop.example.com"], customer_can_change=True, customer_can_cancel=True)
    today = w.issuer.local_day()
    small, large = (w.plan(price, name=name, customer_can_choose=True) for price, name in ((1500, "Pro + Ads"), (1000, "Pro")))
    yearly = w.plan(9000, name="Pro", interval="year")

    def change(count, asked, by_customer=True, **fields):
        account = w.account(billing_address={"country": "XA", "region": "NO"})
        rows = [w.subscribe(account, small, today.isoformat()) for _ in range(count)]
        w.run(account, today.isoformat())
        rows = [bt.fresh(row) for row in rows]
        made = plan_changes.start(
            account, [{"subscription": str(row.uuid) if by_customer else row.pk, **asked} for row in rows[:25]],
            by_customer=by_customer, key=bt.new_key(), **fields)
        mails = _tell(_event(account, "subscription.change_scheduled"))
        return account, made, mails, rows[0].bills_on
    account, made, (mail,), on = change(26, {"plan": large.slug})
    assert mail.subject == f"Your Acme Ltd plan changes on {_long(on)}", f"{mail.subject}"
    _says(mail, f"25 subscriptions move from Pro + Ads to Pro on {_long(on)}. Nothing is charged today.",
          "Each month now", "$390.00", f"From {_long(on)}", "$265.00", "Plus tax", "See your subscriptions",
          "You can undo this until it starts. Did not ask for it? Reply to this email.")
    assert w.issuer.customer_url in mail.body_html and "Whoever has" not in mail.body_text, "it opens no bill"
    assert [(row.shown_kind(), row.invoice_id) for row in _notices(account)] == [("plan_change", None)], "it is noted"
    _notices(account)[0].delete()
    plan_changes.undo(made)
    assert _tell(_event(account, "subscription.change_scheduled")) == [], "taken back by then, it says nothing"

    account, made, (mail,), on = change(1, {"ends": True})
    assert mail.subject == f"Your Acme Ltd service ends on {_long(on - DAY)}", f"{mail.subject}"
    _says(mail, f"Service for 1 subscription ends on {_long(on - DAY)}. You are not billed for it after that.",
          "$0.00", f"You can undo this until {_long(on - DAY)}.")
    _not(mail, "Plus tax", "charged today")

    _, _, (mail,), on = change(2, {"quantity": 1, "custom_unit_amount": 1200}, by_customer=False, when="next_period")
    _says(mail, f"The price of 2 subscriptions to Pro + Ads changes from $15.00 to $12.00 on {_long(on)}.",
          "Did not ask for it? Reply to this email.")
    _not(mail, "You can undo")
    _, _, (mail,), on = change(1, {"plan": yearly.slug}, by_customer=False)
    _says(mail, "1 subscription moves from Pro + Ads to Pro, yearly on", "Each month now", "Each year now", "$90.00")
    _, _, (mail,), on = change(2, {"quantity": 3}, by_customer=False, when="next_period")
    _says(mail, f"2 subscriptions move from 1 × Pro + Ads to 3 × Pro + Ads on {_long(on)}.", "$90.00")
    _, _, mails, _ = change(1, {"quantity": 3}, by_customer=False)
    assert mails == [], "what starts at once is on the bill"
    row = w.subscribe(account, small, today.isoformat())
    before = len(_notices(account))
    subscriptions.cancel(row)
    assert len(_notices(account)) == before, "an end that staff set has no email"


@th.django_unit_test("email text: seats that were added are counted once")
def test_seats(opts):
    from mojo.apps.billing.services import plan_changes
    w = _world(opts, "text-seats", auto_issue_days=0)
    account = w.account()
    row = w.subscribe(account, w.plan(3000, name="Pro", calendar_month=True), "2037-02-01", quantity=3)
    w.run(account, "2037-02-01")
    plan_changes.start(account, [{"subscription": row.pk, "quantity": 5}], today=datetime.date(2037, 2, 15),
                       key=bt.new_key())
    w.run(account, "2037-03-01")
    mail, = _tell(_event(account, "invoice.issued"))
    _says(mail, "2 × Extra seat of Pro", "$15.00 each, 15 February 2037 to 28 February 2037", "$30.00", "5 × Pro")
    _not(mail, "2 more seats")


@th.django_unit_test("email text: what each month costs counts other changes that wait, and names discounts")
def test_change_totals(opts):
    from mojo.apps.billing.services import discounts, plan_changes
    w = _world(opts, "text-totals", auto_issue_days=0)
    today, pro, basic = w.issuer.local_day(), w.plan(1200, name="Pro"), w.plan(600, name="Basic")

    def ask(account, rows, **asked):
        plan_changes.start(account, [{"subscription": row.pk, **asked} for row in rows], when="next_period",
                           key=bt.new_key())
        mail, = _tell(_event(account, "subscription.change_scheduled"))
        return mail
    for first, second in ((0, 1), (1, 0)):
        account = w.account()
        rows = [w.subscribe(account, pro, today.isoformat()) for _ in range(10)]
        w.run(account, today.isoformat())
        rows = [bt.fresh(row) for row in rows]
        asked = [(rows[:5], {"plan": basic.slug}), (rows[5:6], {"ends": True})]
        ask(account, asked[first][0], **asked[first][1])
        mail = ask(account, asked[second][0], **asked[second][1])
        _says(mail, "$120.00", "$78.00")
        _not(mail, "Before discounts")
    account = w.account()
    discounts.add_discount(account, name="Ten off", percent_bps=1000, reason="x")
    row = w.subscribe(account, pro, today.isoformat(), quantity=25)
    w.run(account, today.isoformat())
    mail = ask(account, [bt.fresh(row)], plan=basic.slug)
    _says(mail, "$300.00", "$150.00", "Before discounts")
    _not(mail, "Ten off")
    account = w.account()
    row = w.subscribe(account, pro, today.isoformat(), quantity=25)
    discounts.add_discount(account, name="Ten off", percent_bps=1000, reason="x", subscription=row.pk)
    w.run(account, today.isoformat())
    _says(ask(account, [bt.fresh(row)], plan=basic.slug), "$300.00", "$150.00", "Before discounts")

    account = w.account()
    first, second = (w.subscribe(account, pro, today.isoformat(), quantity=5) for _ in range(2))
    w.run(account, today.isoformat())
    plan_changes.start(account, [{"subscription": first.pk, "quantity": 10}], key=bt.new_key())
    mail = ask(account, [bt.fresh(second)], quantity=3)
    _says(mail, "$180.00", "$156.00")       # 10 and 5 seats now, 10 and 3 then
    account = w.account()
    row = w.subscribe(account, pro, today.isoformat(), quantity=5)
    w.run(account, today.isoformat())
    w.subscribe(account, pro, (today + datetime.timedelta(days=400)).isoformat(), quantity=50)
    _says(ask(account, [bt.fresh(row)], quantity=3), "$60.00", "$36.00")


@th.django_unit_test("email text: a credit note, goodwill and an amount that was let go are not money that was paid")
def test_credited(opts):
    from mojo.apps.billing.services import credits, notices
    w = _world(opts, "text-credit")
    account = w.account()
    bill = w.issued(account, 100000)
    w.pay(account, 30000, bill)
    credits.credit(bt.fresh(bill), "Mistake", lines=[{"line": bill.lines.get().pk, "amount": 20000}])
    w.pay(account, 5000, bill, method_kind="goodwill", reason="Sorry")
    notices.send_invoice(bt.fresh(bill), key=bt.new_key(), enabled=True)
    mail, = _tell(_event(bill, "invoice.send_requested"))
    _says(mail, "$450.00 due", "Already paid", "−$300.00", "Credit notes", "−$200.00", "Credit from Acme Ltd", "−$50.00")
