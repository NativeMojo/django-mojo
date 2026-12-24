"""What every action and create checks before it does anything."""
from testit import helpers as th
from tests.test_billing import _helpers as bt

CHARGE = {"description": "Rush", "quantity": 1, "unit_amount": 50}
ACTIONS = {
    "issue": {}, "void": {"reason": "x"}, "write_off": {"reason": "x"}, "use_credit": {"amount": 5},
    "return_payment": {"reason": "x"}, "credit": {"reason": "x"},
    "add_line": {**CHARGE, "reason": "x"}, "remove_line": lambda row: {"line": row.lines.first().pk},
    "add_discount": {"name": "Off", "percent_bps": 5000, "reason": "x"},
    "remove_discount": {"discount": 1}, "set_shipping": {"option": "ground"}, "rebill": {},
    "end": {"reason": "x"}, "remove": {"reason": "x"},
    "cancel": {"reason": "x", "ends_on": "2099-01-01"}, "undo_cancel": {"reason": "x"},
    "stop_autopay": {"reason": "x"}, "undo": {"reason": "x"},
    "hold": {"reason": "x", "until": "2099-01-01"}, "release_hold": {"reason": "x"}}
ON_ACCOUNT = ("stop_autopay", "hold", "release_hold")
AUDIT = {   # the event each action writes, and what its data must hold
    "credit": ("credit_note.issued", {"amount": 100}),
    "add_line": ("invoice.line_added", {"total_amount": 150, "values": CHARGE}),
    "remove_line": ("invoice.line_removed", {"total_amount": 0}),
    "add_discount": ("invoice.discount_added", {"total_amount": 50}),
    "remove_discount": ("invoice.discount_removed", {"total_amount": 100, "values": {"discount": 1}}),
    "set_shipping": ("invoice.shipping_set", {"total_amount": 850}),
    "rebill": ("invoice.created", {"total_amount": 9900}),
    "end": ("discount.ended", {}), "remove": ("pending_item.removed", {}),
    "cancel": ("subscription.end_set", {"ends_on": "2099-01-01"}),
    "undo_cancel": ("subscription.end_cleared", {"ends_on": None}),
    "stop_autopay": ("autopay.turned_off", {"max_amount": 50}),
    "hold": ("account.held", {"until": "2099-01-01"}), "release_hold": ("account.hold_released", {}),
    "undo": ("subscription.change_ended", {"counts": {"canceled": 1}}),
    "issue": ("invoice.issued", {"total_amount": 100}), "void": ("invoice.voided", {}),
    "write_off": ("invoice.written_off", {"amount": 100}),
    "use_credit": ("invoice.credit_used", {"amount": 5}),
    "return_payment": ("payment.returned", {"amount": 10})}


def _target(w, account, name):
    from mojo.apps.billing.models import AutopayConsent
    from mojo.apps.billing.services import (
        accounts, discounts, drafts, invoices, pending, plan_changes, subscriptions)
    if name in ("issue", "add_line", "remove_line", "add_discount", "remove_discount", "set_shipping"):
        row = w.draft(account)
        if name == "remove_discount":
            drafts.add_discount(row, "x", name="Off", percent_bps=5000)
    elif name == "return_payment":
        row = w.pay(account, 10)
    elif name == "end":
        row = discounts.add_discount(account, name="Old", fixed_amount=1, starts_on="2099-01-01", reason="x")
    elif name == "remove":
        row = pending.add_pending(account, "Overage", 5, reason="x")
    elif name in ("cancel", "undo_cancel"):
        row = w.subscribe(account, w.plan())
        if name == "undo_cancel":
            subscriptions.cancel(row, ends_on="2099-01-01")
    elif name == "undo":
        row = plan_changes.start(account, [{"subscription": w.subscribe(account, w.plan()).pk, "quantity": 2}],
                                 when="next_period", key=bt.new_key())
    elif name == "stop_autopay":
        row = account
        if not AutopayConsent.objects.filter(account=account, revoked_at=None).exists():
            AutopayConsent.objects.create(account=account, max_amount=50, text="x", starts_on="2020-01-01")
    elif name in ("hold", "release_hold"):
        row = account
        if name == "release_hold":
            accounts.hold(account, "Promised")
    elif name == "rebill":
        row = w.subscribe(account, w.plan())
        row = invoices.void(subscriptions.bill(account, [row], row.starts_on), "x")
    else:
        row = w.issued(account)
        if name == "use_credit":
            w.pay(account, 50)
    path = {"return_payment": "payment", "end": "discount", "remove": "pending_item",
            "cancel": "subscription", "undo_cancel": "subscription", "undo": "subscription_change",
            **dict.fromkeys(ON_ACCOUNT, "account")}.get(name, "invoice")
    return row, f"{path}/{row.pk}"


def _values(name, row):
    values = ACTIONS[name]
    return values(row) if callable(values) else values


def _events(account):
    from mojo.apps.billing.models import BillingEvent
    return BillingEvent.objects.filter(account=account).order_by("-pk")


@th.django_unit_test("actions: request ID, revision and a body of their own are required")
def test_every_action(opts):
    w = bt.World(opts, "act")
    w.option()
    account = w.account(w.group())
    person = w.user(*bt.STAFF)
    boss, key = w.signed_in(person), w.key(account.group, *bt.STAFF)
    assert _events(account).get().kind == "account.created", "creating an account writes an event"
    for name in ACTIONS:
        row, path = _target(w, account, name)
        values = _values(name, row)
        good = bt.action(row, **values)
        revision, before = good["expected_revision"], _events(account).count()
        no_key = {k: v for k, v in good.items() if k != "idempotency_key"}
        no_revision = {k: v for k, v in good.items() if k != "expected_revision"}
        for why, body, expected in (
                ("no request ID", {name: no_key}, (400, "idempotency_key_required")),
                ("no revision", {name: no_revision}, (400, "invalid_field")),
                ("an old revision", {name: {**good, "expected_revision": revision - 1}}, (409, "record_changed")),
                ("an unknown field", {name: {**good, "resaon": "x"}}, (400, "invalid_field")),
                ("another field beside it", {name: good, "po_number": "MIX", "expected_revision": revision},
                 (400, "invalid_field")),
                ("true instead of an object", {name: True}, (400, "invalid_field")),
                ("a list instead of an object", {name: [1]}, (400, "invalid_field")),
                ("null", {name: None}, (400, "invalid_field"))):
            got = bt.answer(boss.post(path, body))
            assert got == expected, f"{name} with {why}: expected {expected}, got {got}"
        assert _events(account).count() == before and bt.fresh(row).revision == revision, \
            f"a refused {name} changed something"
        done = boss.post(path, {name: good})
        assert done.status_code == 200, f"{name} must work: {done.json}"
        if name == "rebill":
            assert done.json["data"]["id"] != row.pk, "a rebill returns the new draft"
        else:
            assert done.json["data"]["revision"] == bt.fresh(row).revision > revision, \
                f"{name} must return the record as it is now"
        event = _events(account).first()
        assert _events(account).count() == before + 1 and event.user_id == person.pk, \
            f"{name} must write one event with the person who did it"
        kind, held = AUDIT[name]
        assert (event.kind, {**event.data, **held}, event.reason) == (
            kind, event.data, values.get("reason", "")) and row.pk in (
            event.invoice_id, event.payment_id, event.data.get("discount"), event.data.get("pending_item"),
            event.data.get("subscription"), event.data.get("rebill_of"), event.data.get("change"),
            event.account_id if name in ON_ACCOUNT else None), \
            f"{name} wrote the wrong event: {event.kind} {event.data} {event.reason!r}"
        again = boss.post(path, {name: good})
        assert again.status_code == 200 and again.json["data"] == done.json["data"], \
            f"a repeated {name} must return the same record"
        assert _events(account).count() == before + 1, f"a repeated {name} must write no second event"
        row, path = _target(w, account, name)
        values = _values(name, row)
        assert key.post(path, {name: bt.action(row, **values)}).status_code == 200, f"a key must {name}"
        event = _events(account).first()
        assert event.user_id is None and event.actor.get("api_key_id") and "user_id" not in event.actor, \
            f"{name} by a key must name the key, not a person: {event.actor}"
        if name == "use_credit":
            assert done.json["data"]["paid_amount"] == 5, f"only the amount asked for is used: {done.json}"
    bt.assert_books(account)


@th.django_unit_test("actions: a reason is required")
def test_reason(opts):
    w = bt.World(opts, "act-why")
    account, boss = w.account(), w.staff()
    for name in ("void", "write_off", "return_payment", "credit", "add_line", "add_discount", "end", "remove",
                 "stop_autopay", "hold"):
        others = {k: v for k, v in ACTIONS[name].items() if k != "reason"}
        row, path = _target(w, account, name)
        revision = bt.fresh(row).revision
        for bad in (None, "", "   ", 5, ["x"], "x" * 501):
            got = bt.answer(boss.post(path, {name: bt.action(row, **others, reason=bad)}))
            assert got == (400, "invalid_field"), f"{name} with reason {str(bad)[:9]!r}: {got}"
        assert bt.answer(boss.post(path, {name: bt.action(row, **others)})) == (400, "invalid_field"), \
            f"{name} without a reason must be refused"
        assert bt.fresh(row).revision == revision, f"a refused {name} changed the record"


@th.django_unit_test("payment over REST: checks, one event, retry and hold times")
def test_record_payment(opts):
    from mojo.apps.billing.models import Payment
    w = bt.World(opts, "act-pay")
    account = w.account(w.group())
    person = w.user("record_payments")
    clerk = w.signed_in(person)
    bill = w.issued(account)
    good = bt.payment_body(account, 100, invoices=[{"invoice": bill.pk}], reference="CHK 9",
                           hold_until="2099-01-01T00:00:00Z")
    before = _events(account).count()
    for why, body, expected in (
            ("no request ID", {k: v for k, v in good.items() if k != "idempotency_key"},
             (400, "idempotency_key_required")),
            ("no revision", {k: v for k, v in good.items() if k != "expected_revision"}, (400, "invalid_field")),
            ("an old revision", {**good, "expected_revision": 0}, (409, "record_changed")),
            ("a misspelled field", {**good, "hold_untill": "2099-01-01T00:00:00Z"}, (400, "invalid_field")),
            ("a currency", {**good, "currency": "EUR"}, (400, "invalid_field")),
            ("too much for the invoice", {**good, "invoices": [{"invoice": bill.pk, "amount": 101}]},
             (422, "over_limit")),
            ("a misspelled amount on an invoice", {**good, "invoices": [{"invoice": bill.pk, "amuont": 5}]},
             (400, "invalid_field")),
            ("an unknown method", {**good, "method_kind": "barter"}, (400, "invalid_field")),
            ("a list as the account", {**good, "account": [account.pk]}, (400, "invalid_field")),
            ("a hold that is a number", {**good, "hold_until": 25}, (400, "invalid_field")),
            ("a hold that is true", {**good, "hold_until": True}, (400, "invalid_field")),
            ("a hold without a time", {**good, "hold_until": "2099-01-01"}, (400, "invalid_field"))):
        got = bt.answer(clerk.post("payment", body))
        assert got == expected, f"a payment with {why}: expected {expected}, got {got}"
    assert not Payment.objects.filter(account=account).exists(), "a refused payment was saved"
    done = clerk.post("payment", good)
    assert done.status_code == 200 and done.json["data"]["amount"] == 100, f"the payment must work: {done.json}"
    assert bt.fresh(bill).balance_amount == 0, "the invoice is paid"
    stored = Payment.objects.get(pk=done.json["data"]["id"])
    assert stored.hold_until.isoformat() == "2099-01-01T00:00:00+00:00" and stored.reference == "CHK 9", \
        f"the hold and the reference must be kept: {stored.hold_until} {stored.reference!r}"
    assert [(a["invoice_id"], a["amount"]) for a in done.json["data"]["allocations"]] == [(bill.pk, 100)], \
        f"the reply says what the payment covers: {done.json}"
    again = clerk.post("payment", good)
    assert again.status_code == 200 and again.json["data"]["id"] == done.json["data"]["id"], \
        "a retry with the old revision gets the same payment"
    assert bt.answer(clerk.post("payment", {**good, "amount": 99})) == (409, "idempotency_conflict"), \
        "the same request ID with another amount is refused"
    event = _events(account).first()
    assert (event.kind, event.user_id) == ("payment.cleared", person.pk), "one event names the person"
    assert _events(account).count() == before + 2 and _events(account)[1].kind == "invoice.paid", \
        "and one says that the invoice is paid"
    by_key = w.key(account.group, "record_payments").post(
        "payment", {**bt.payment_body(account, 5), "group": account.group_id})
    event = _events(account).first()
    assert by_key.status_code == 200 and event.user_id is None and event.actor.get("api_key_id"), \
        f"a key can record a payment and is named: {by_key.json} {event.actor}"
    bt.assert_books(account)


@th.django_unit_test("old login: 440 for payments, returns and issuers")
def test_old_login(opts):
    from mojo.apps.billing.models import IssuerProfile
    w = bt.World(opts, "act-old")
    account = w.account()
    payment = w.pay(account, 10)
    old = w.staff(*bt.STAFF, "configure_billing", age=1000)
    slug = f"{w.name}new"
    for why, path, body in (
            ("recording a payment", "payment", bt.payment_body(account, 5)),
            ("returning a payment", f"payment/{payment.pk}", {"return_payment": bt.action(payment, reason="x")}),
            ("creating an issuer", "issuer", {"slug": slug, "legal_name": "New"}),
            ("editing an issuer", f"issuer/{w.issuer.pk}", {"legal_name": "New", "expected_revision": 1})):
        got = old.post(path, body)
        assert got.status_code == 440, f"{why} needs a recent login: {got.status_code} {got.json}"
    assert bt.fresh(payment).state == "cleared" and bt.fresh(w.issuer).legal_name == "Issuer", \
        "a refused request changed something"
    assert not IssuerProfile.objects.filter(slug=slug).exists(), "the issuer was created anyway"
    assert old.post(f"account/{account.pk}", {"name": "Fine", "expected_revision": bt.fresh(account).revision}
                    ).status_code == 200, "a plain account edit needs no new login"


@th.django_unit_test("edits: null clears text, required fields stay, revisions are checked")
def test_edits(opts):
    w = bt.World(opts, "act-edit")
    account = w.account(terms_days=5, po_number="PO", extra_emails=["b@example.com"],
                        billing_address={"line1": "1 Main St"}, internal_notes="n")
    boss, path = w.staff(), f"account/{account.pk}"

    def edit(**fields):
        return boss.post(path, {"expected_revision": bt.fresh(account).revision, **fields})
    got = edit(email=None, terms_days=None, po_number=None, extra_emails=None, billing_address=None,
               internal_notes=None)
    data = got.json.get("data") or {}
    assert got.status_code == 200 and [data[f] for f in (
        "email", "terms_days", "po_number", "extra_emails", "billing_address", "internal_notes")] == \
        ["", None, "", [], {}, ""], f"null must clear optional fields: {got.json}"
    for bad in ({"name": None}, {"name": ""}, {"email": "nope"}, {"terms_days": -1}, {"terms_days": "x"},
                {"extra_emails": ["a@example.com", "A@example.com"]}, {"billing_address": {"zip": "1"}},
                {"billing_address": {"line1": "x" * 256}}, {"billing_address": [1]}):
        assert bt.answer(edit(**bad)) == (400, "invalid_field"), f"{bad} must be refused"
    assert edit(billing_address={"line1": "2"}).status_code == 200, "an address can be set"
    assert edit(billing_address={"city": "X"}).json["data"]["billing_address"] == {"city": "X"}, \
        "an address is replaced, not merged"
    event = _events(account).first()
    assert (event.kind, event.data) == ("account.updated", {"fields": ["billing_address"]}), \
        f"an edit's event names the field, never its value: {event.kind} {event.data}"
    assert bt.answer(boss.post(path, {"name": "x"})) == (400, "invalid_field"), "an edit needs a revision"
    assert bt.answer(boss.post(path, {"name": "x", "expected_revision": 1})) == (409, "record_changed"), \
        "an edit with an old revision is refused"
    before = bt.fresh(account)
    assert edit(credit_amount=500, currency="EUR", mode="test").status_code == 200, \
        "blocked fields are ignored, as everywhere in the framework"
    after = bt.fresh(account)
    assert (after.credit_amount, after.currency, after.mode, after.revision) == \
        (0, "USD", "live", before.revision), "a blocked field was changed"


@th.django_unit_test("creates: accounts and issuers refuse duplicates and bad payers")
def test_creates(opts):
    from mojo.apps.billing.models import BillingEvent, Invoice
    w = bt.World(opts, "act-new")
    boss, group, person = w.staff(*bt.STAFF, "configure_billing"), w.group(), w.user()
    body = {"group": group.pk, "name": "Acme", "issuer": w.issuer.slug}
    made = boss.post("account", {**body, "currency": "EUR", "terms_days": 10})
    assert made.status_code == 200 and made.json["data"]["currency"] == "EUR", f"an account is created: {made.json}"
    assert bt.answer(boss.post("account", {**body, "currency": "EUR"})) == (409, "already_exists"), \
        "a second account for the same payer and currency is refused"
    for why, bad in (("a group and a user", {**body, "user": person.pk}),
                     ("no payer", {"name": "Acme", "issuer": w.issuer.slug}),
                     ("no name", {"group": group.pk, "issuer": w.issuer.slug}),
                     ("a starting credit", {**body, "credit_amount": 5}),
                     ("an unknown issuer", {**body, "issuer": "no-such-issuer"}),
                     ("a lower-case currency", {**body, "currency": "usd"})):
        assert bt.answer(boss.post("account", bad)) == (400, "invalid_field"), f"an account with {why}"
    slug = f"{w.name}made"
    issuer = boss.post("issuer", {"slug": slug, "legal_name": "Made", "timezone": "Asia/Tokyo", "currency": "JPY"})
    assert issuer.status_code == 200 and issuer.json["data"]["revision"] == 1, f"an issuer is created: {issuer.json}"
    assert BillingEvent.objects.filter(issuer=issuer.json["data"]["id"], kind="issuer.created").count() == 1, \
        "with one event"
    assert bt.answer(boss.post("issuer", {"slug": slug, "legal_name": "Again"})) == (409, "already_exists"), \
        "a taken slug is refused on create"
    assert bt.answer(boss.post(f"issuer/{w.issuer.pk}", {"slug": slug, "expected_revision": 1})) == \
        (409, "already_exists"), "a taken slug is refused on edit"
    for bad in ({"legal_name": "x"}, {"slug": f"{w.name}x"}, {"slug": f"{w.name}x", "legal_name": "x", "timezone": "Mars/X"},
                {"slug": f"{w.name}x", "legal_name": "x", "currency": "usd"}):
        assert bt.answer(boss.post("issuer", bad)) == (400, "invalid_field"), f"issuer {bad} must be refused"
    kept = {"due_on": "2099-01-01", "customer_note": "Thanks", "internal_notes": "Call first",
            "po_number": "PO-3", "reference": "JOB-3", "payment_instructions": "Wire"}
    invoice = {"account": str(made.json["data"]["id"]), "idempotency_key": bt.new_key(), **kept,
               "lines": [{"description": "Work", "quantity": 1.15, "unit_amount": 10},
                         {"description": "Extra", "quantity": 1, "unit_amount": 0}]}
    draft = boss.post("invoice", invoice)
    assert draft.status_code == 200 and draft.json["data"]["total_amount"] == 12, f"a draft is created: {draft.json}"
    assert draft.json["data"]["currency"] == "EUR", "in the account's currency"
    assert {name: draft.json["data"][name] for name in kept} == kept, f"every posted field is kept: {draft.json}"
    assert [line["description"] for line in draft.json["data"]["lines"]] == ["Work", "Extra"], \
        "the lines keep their order and text"
    path, row = f"invoice/{draft.json['data']['id']}", Invoice.objects.get(pk=draft.json["data"]["id"])
    issued = boss.post(path, {"issue": bt.action(row, due_on="2099-02-02")})
    assert issued.json["data"]["due_on"] == "2099-02-02", f"a due date sent with issue is used: {issued.json}"
    assert boss.post("invoice", invoice).json["data"]["id"] == draft.json["data"]["id"], "a retry returns it"
    assert bt.answer(boss.post("invoice", {**invoice, "currency": "USD"})) == (400, "invalid_field"), \
        "an invoice cannot name a currency"
