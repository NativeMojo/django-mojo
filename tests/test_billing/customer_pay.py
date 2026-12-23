"""What a customer may pay and save, over REST."""
from testit import helpers as th
from tests.test_billing import _helpers as bt

SEE, PAY = "view_account_billing", "pay_account_billing"


def _body(**values):
    return {"return_url": bt.PAGE, "idempotency_key": bt.new_key(), **values}


@th.django_unit_test("customer pays: who may start a payment, and who may see it")
def test_who(opts):
    w = bt.World(opts, "pay-who")
    w.provider()
    top = w.group()
    group = w.group(top)
    account, person = w.account(group, mode="test"), w.user()
    personal = w.account(user=person, mode="test")
    member = w.member(group, SEE, PAY)
    w.member(group, SEE, PAY, user=person)
    own, both, look = {"group"}, {"group", "person"}, "look"
    callers = {
        "a member who may pay": (w.signed_in(member), own),
        "a group's key": (w.key(group, SEE, PAY), own),
        "a key acting as the member": (w.key(group, user=member, override_user=True), own),
        "a person with their own account": (w.signed_in(person), both),
        "a group's key linked to that person": (w.key(group, SEE, PAY, user=person), own),
        "a member who may only look": (w.signed_in(w.member(group, SEE)), look),
        "a key that may only look": (w.key(group, SEE), look),
        "a member with staff permissions only": (w.signed_in(w.member(group, *bt.STAFF)), set()),
        "a parent's member": (w.signed_in(w.member(top, SEE, PAY)), set()),
        "a parent's key": (w.key(top, SEE, PAY), set()),
        "another group's member": (w.signed_in(w.member(w.group(), SEE, PAY)), set()),
        "global staff": (w.staff(), set()),
    }
    for who, (caller, reach) in callers.items():
        for name, payer in (("group", account), ("person", personal)):
            bill = w.issued(payer)
            started = w.start(w.issued(payer))
            pays, sees = name in reach, name in reach or (reach == look and name == "group")
            got = caller.post(f"my/pay/{bill.uuid}", _body())
            assert got.status_code == (200 if pays else 404), f"{who} paying for the {name}: {got.status_code} {got.json}"
            assert pays or bt.answer(got) == (404, "not_found"), f"{who} must not learn that it exists: {got.json}"
            got = caller.get(f"my/payment/{started.uuid}")
            assert got.status_code == (200 if sees else 404), f"{who} reading a payment of the {name}: {got.json}"
            got = caller.get("my/methods", account=payer.uuid)
            assert got.status_code == (200 if sees else 404), f"{who} listing methods of the {name}: {got.json}"
            got = caller.post("my/save_method", {"account": payer.uuid, "return_url": bt.PAGE})
            assert got.status_code == (200 if pays else 404), f"{who} saving a method for the {name}: {got.json}"
    nobody = bt.Caller(opts.client, "nope")
    assert nobody.post(f"my/pay/{w.issued(account).uuid}", _body()).status_code in (401, 403), "signed in only"


@th.django_unit_test("customer pays: the answer, the wait, and the receipt")
def test_whole_way(opts):
    from mojo.apps.billing.models import PaymentAttempt
    w = bt.World(opts, "pay-way")
    sandbox, group = w.provider(), w.group()
    account = w.account(group, mode="test")
    bill, caller = w.issued(account), w.signed_in(w.member(group, SEE, PAY))
    assert caller.get(f"my/invoice/{bill.uuid}").json["data"]["can_pay_online"] is True, "there is a pay button"
    body = _body(expected_revision=bt.fresh(bill).revision)
    got = caller.post(f"my/pay/{bill.uuid}", body).json["data"]
    assert set(got) == {"payment", "redirect_url", "form"} and set(got["payment"]) == {
        "uuid", "status", "amount", "currency", "transfer", "paid_with", "brand", "last4"}, f"nothing more: {got}"
    assert got["form"] is None, f"a form only when it is asked for: {got}"
    assert (got["payment"]["status"], got["payment"]["amount"]) == ("waiting", 100), f"{got}"
    again = caller.post(f"my/pay/{bill.uuid}", body).json["data"]
    assert again == got, f"a double click gets the same page: {again}"
    attempt = PaymentAttempt.objects.get(uuid=got["payment"]["uuid"])
    assert got["redirect_url"].endswith(attempt.provider_ref), "the provider's page"
    path = f"my/payment/{attempt.uuid}"

    def status():
        PaymentAttempt.objects.filter(pk=attempt.pk).update(checked_at=None)
        answer = caller.get(path)
        assert set(answer.json["data"]) == set(got["payment"]), f"{answer.json}"
        return answer.json["data"]["status"]

    def paid_with(row):
        return row["paid_with"], row["brand"], row["last4"]
    assert status() == "waiting" and paid_with(got["payment"]) == ("", "", ""), "coming back proves nothing"
    sandbox.complete(attempt.provider_ref, "submitted", method_kind="bank")
    assert status() == "pending", "a bank debit is on its way"
    shown = caller.get(path).json["data"]
    assert paid_with(shown) == ("bank_debit", "Test Bank", "6789"), f"from this bank account: {shown}"
    shown = caller.get(f"my/invoice/{bill.uuid}").json["data"]
    assert (shown["status"], shown["can_pay_online"]) == ("processing", False), f"no second payment: {shown['status']}"
    sandbox.complete(attempt.provider_ref, "succeeded")
    reads = sandbox.calls().count("get_payment")
    PaymentAttempt.objects.filter(pk=attempt.pk).update(checked_at=None)
    sandbox.fail_next("get_payment", "timeout_before")
    assert caller.get(path).json["data"]["status"] == "pending", "when the provider is down, what is stored"
    assert caller.get(path).json["data"]["status"] == "pending", "asked again at once"
    assert sandbox.calls().count("get_payment") == reads + 1, "it reads the provider every few seconds, not each time"
    assert status() == "cleared", "then it is there"
    shown = caller.get(f"my/invoice/{bill.uuid}").json["data"]
    assert (shown["status"], shown["can_pay_online"], shown["payments"][0]["method_kind"]) == ("paid", False, "bank"), \
        f"and on the receipt: {shown}"
    assert paid_with(shown["payments"][0]) == ("bank_debit", "Test Bank", "6789"), f"with the same account: {shown}"
    sandbox.complete(attempt.provider_ref, "returned")
    from mojo.apps.billing.services import attempts
    attempts.sync(attempt)
    assert caller.get(path).json["data"]["status"] == "returned", "and when the bank takes it back"
    bt.assert_books(account)


@th.django_unit_test("customer pays: by bank transfer, with nobody sent to another page")
def test_transfer(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import attempts
    w = bt.World(opts, "pay-transfer", bank_transfer_min_amount=5000)
    sandbox, group = w.provider(), w.group()
    account = w.account(group, mode="test")
    small, bill, theirs = w.issued(account, 4999), w.issued(account, 5000), w.issued(w.account(mode="test"), 5000)
    caller, body = w.signed_in(w.member(group, SEE, PAY)), {"transfer": True, "idempotency_key": bt.new_key()}

    def shown(invoice):
        data = caller.get(f"my/invoice/{invoice.uuid}").json["data"]
        return data["status"], data["pay_with"], data["transfer"]
    assert shown(small)[1] == ["card", "bank_debit"], f"below the amount it is not offered: {shown(small)}"
    assert shown(bill)[1] == ["card", "bank_debit", "bank_transfer"], f"from there it is: {shown(bill)}"
    for who, sender, invoice in (("another customer's bill", caller, theirs),
                                 ("who may only look", w.signed_in(w.member(group, SEE)), bill)):
        assert bt.answer(sender.post(f"my/pay/{invoice.uuid}", body)) == (404, "not_found"), who
    assert bt.answer(caller.post(f"my/pay/{small.uuid}", body)) == (422, "over_limit"), "and refused when asked for"
    path = f"my/pay/{bill.uuid}"
    got = caller.post(path, body).json["data"]
    attempt = PaymentAttempt.objects.get(invoice=bill)
    assert (got["redirect_url"], got["form"], got["payment"]["status"]) == (None, None, "awaiting_transfer"), f"{got}"
    assert got["payment"]["transfer"] == attempt.waiting_transfer(), f"where to send it: {got}"
    assert caller.post(path, body).json["data"] == got, "a double click gets the same"
    assert PaymentAttempt.objects.filter(account=account).count() == 1, "one payment"
    sandbox.fund(attempt.customer.provider_ref, 2000)
    attempts.sync(attempt)
    status, ways, transfer = shown(bill)
    assert (status, len(ways), transfer["missing_amount"]) == ("open", 3, 3000), f"a part of it is not paid: {transfer}"
    card = caller.post(path, _body()).json["data"]
    assert card["redirect_url"] and bt.fresh(attempt).status == "canceled", "they may pay by card instead"
    sandbox.complete(PaymentAttempt.objects.get(uuid=card["payment"]["uuid"]).provider_ref, "succeeded")
    assert caller.post(path, _body()).status_code == 409 and shown(bill) == ("paid", [], None), f"{shown(bill)}"
    bt.assert_books(account)


@th.django_unit_test("customer pays: in the provider's form on the project's own page")
def test_form(opts):
    from django.db.models import Q
    from mojo.apps.billing.models import BillingProvider, PaymentAttempt
    from mojo.apps.logit.models import Log
    w = bt.World(opts, "pay-form")
    sandbox, group = w.provider(), w.group()
    account = w.account(group, mode="test")
    bill, theirs = w.issued(account), w.issued(w.account(mode="test"))
    caller, path, body = w.signed_in(w.member(group, SEE, PAY)), f"my/pay/{bill.uuid}", _body(embedded=True)
    for who, sender, invoice in (("another customer's bill", caller, theirs),
                                 ("who may only look", w.signed_in(w.member(group, SEE)), bill)):
        assert bt.answer(sender.post(f"my/pay/{invoice.uuid}", body)) == (404, "not_found"), who
    assert bt.answer(caller.post(path, {**body, "embedded": "yes"})) == (400, "invalid_field"), "true or false"
    assert not PaymentAttempt.objects.filter(account=account).exists(), "a refused one leaves nothing"
    got = caller.post(path, body).json["data"]
    attempt = PaymentAttempt.objects.get(uuid=got["payment"]["uuid"])
    secret = sandbox.payment(attempt.provider_ref).form_secret
    assert (got["redirect_url"], got["payment"]["status"]) == (None, "waiting") and got["form"] == {
        "provider": "fake", "client_secret": secret, "public_key": sandbox.row.public_key}, f"{got}"
    assert caller.post(path, body).json["data"] == got, "closed and opened again, it is the same form"
    for where in (f"my/payment/{attempt.uuid}", f"my/invoice/{bill.uuid}"):
        assert secret not in str(caller.get(where).response), f"{where} shows the form's secret"
    assert secret not in str(w.staff().get(f"attempt/{attempt.pk}").response), "nor do staff see it"
    found = Log.objects.filter(Q(log__contains=secret) | Q(payload__contains=secret))
    assert not found.exists(), f"it is in the log: {list(found.values_list('path', 'kind'))[:3]}"
    assert Log.objects.filter(path__contains=path).exists(), "the call itself is in the log, or this proves nothing"
    sandbox.complete(attempt.provider_ref, "succeeded")
    PaymentAttempt.objects.filter(pk=attempt.pk).update(checked_at=None)
    assert caller.get(f"my/payment/{attempt.uuid}").json["data"]["status"] == "cleared", "only this says it is paid"
    path, body = f"my/pay/{w.issued(account).uuid}", _body(embedded=True, pay_with="bank_debit")
    got = caller.post(path, body).json["data"]
    held = sandbox.payment(PaymentAttempt.objects.get(uuid=got["payment"]["uuid"]).provider_ref)
    assert got["form"] and held.methods == ["bank_debit"], f"a form for a bank debit only: {held.methods}"
    assert bt.answer(caller.post(path, {**body, "pay_with": "cash"})) == (400, "invalid_field"), "one billing knows"
    BillingProvider.objects.filter(pk=sandbox.row.pk).update(public_key="")
    path, body = f"my/pay/{w.issued(account).uuid}", _body(embedded=True)
    assert bt.answer(caller.post(path, body)) == (400, "not_supported"), "no form here"
    got = caller.post(path, {**body, "embedded": False}).json["data"]
    assert got["redirect_url"] and got["form"] is None, f"so the page asks for the provider's: {got}"
    bt.assert_books(account)


@th.django_unit_test("customer pays: where they are sent back to is on the issuer's list")
def test_return_url(opts):
    from mojo.apps.billing.models import PaymentAttempt
    w = bt.World(opts, "pay-url")
    sandbox, group = w.provider(), w.group()
    account = w.account(group, mode="test")
    bill, caller = w.issued(account), w.signed_in(w.member(group, SEE, PAY))
    for bad in (None, "", 5, "https://evil.example.com/x", "https://shop.example.com.evil.net/x",
                "http://shop.example.com/x", "//shop.example.com/x", "javascript:alert(1)",
                "https://shop.example.com@evil.net/", "https://shop.example.com:444/x"):
        for path, body in ((f"my/pay/{bill.uuid}", _body(return_url=bad)),
                           ("my/save_method", {"account": account.uuid, "return_url": bad})):
            assert bt.answer(caller.post(path, body)) == (400, "invalid_field"), f"{path} with {bad!r}"
    assert not PaymentAttempt.objects.filter(account=account).exists(), "a refused one leaves nothing"
    assert not {"start_payment", "start_save_method"} & set(sandbox.calls()), "and calls nobody"
    boss, path = w.staff("configure_billing"), f"issuer/{w.issuer.pk}"
    for bad in ("https://shop.example.com", ["shop.example.com"], ["*"], ["javascript:alert(1)"], [5], {"a": 1}):
        got = boss.post(path, {"return_origins": bad, "expected_revision": bt.fresh(w.issuer).revision})
        assert bt.answer(got) == (400, "invalid_field"), f"the list {bad!r}: {got.status_code} {got.json}"
    new = ["https://portal.example.com"]
    got = boss.post(path, {"return_origins": new, "expected_revision": bt.fresh(w.issuer).revision})
    assert got.status_code == 200 and bt.fresh(w.issuer).return_origins == new, f"a good list is stored: {got.json}"


@th.django_unit_test("customer pays: a live bill has its pay button once the business has live keys")
def test_live_button(opts):
    from mojo.apps.billing.models import BillingProvider, IssuerProfile
    w = bt.World(opts, "pay-live")
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(return_origins=["https://shop.example.com"])
    group = w.group()
    bill, caller = w.issued(w.account(group)), w.signed_in(w.member(group, SEE, PAY))

    def button():
        return caller.get(f"my/invoice/{bill.uuid}").json["data"]["can_pay_online"]
    row = BillingProvider.objects.create(issuer=w.issuer, kind="stripe", mode="live")
    try:
        assert button() is False, "no keys yet"
        row.set_secret("api_key", "sk_live_stand_in")       # showing the button asks the provider nothing
        row.save()
        assert button() is True, "with keys, and no other setting"
    finally:
        row.delete()


@th.django_unit_test("customer pays: refusals have a code the page can use")
def test_refusals(opts):
    w = bt.World(opts, "pay-refuse")
    sandbox, group = w.provider(), w.group()
    account = w.account(group, mode="test")
    bill, live = w.issued(account), w.issued(w.account(group))
    caller = w.signed_in(w.member(group, SEE, PAY))
    path = f"my/pay/{bill.uuid}"
    assert caller.get(f"my/invoice/{live.uuid}").json["data"]["can_pay_online"] is False, "nobody takes live money"
    for why, sent, expected in (
            ("no request ID", (path, {"return_url": bt.PAGE}), (400, "idempotency_key_required")),
            ("a field nobody knows", (path, _body(ammount=5)), (400, "invalid_field")),
            ("more than is owed", (path, _body(amount=101)), (422, "over_limit")),
            ("text for an amount", (path, _body(amount="5")), (400, "invalid_field")),
            ("an old copy", (path, _body(expected_revision=0)), (409, "record_changed")),
            ("no provider", (f"my/pay/{live.uuid}", _body()), (400, "not_supported")),
            ("a draft", (f"my/pay/{w.draft(account).uuid}", _body()), (404, "not_found")),
            ("a method nobody has", (path, _body(method="0" * 32)), (404, "not_found")),
            ("a list for a method", (path, _body(method=["x"])), (404, "not_found"))):
        got = caller.post(*sent)
        assert bt.answer(got) == expected, f"{why}: {got.status_code} {got.json}"
    sandbox.fail_next("start_payment", "insufficient_funds")
    got = caller.post(path, _body())
    assert bt.answer(got) == (422, "payment_refused") and "money" in got.json["error"], f"our own words: {got.json}"
    sandbox.fail_next("start_payment", "timeout_before")
    assert bt.answer(caller.post(path, _body())) == (503, "provider_unavailable"), "try again"


@th.django_unit_test("customer pays: saved methods are listed, chosen and removed by who may pay")
def test_methods(opts):
    from mojo.apps.billing.models import BillingEvent
    w = bt.World(opts, "pay-methods")
    sandbox, group = w.provider(), w.group()
    account, other = w.account(group, mode="test"), w.account(mode="test")
    person = w.member(group, SEE, PAY)
    caller, looker = w.signed_in(person), w.signed_in(w.member(group, SEE))
    empty = caller.get("my/methods", account=account.uuid).json
    assert empty["data"] == [] and empty["can_save"] is True, f"none yet: {empty}"
    page = caller.post("my/save_method", {"account": account.uuid, "return_url": bt.PAGE,
                                          "idempotency_key": bt.new_key()}).json["data"]
    assert set(page) == {"redirect_url"} and page["redirect_url"].startswith("https://"), f"{page}"
    from mojo.apps.billing.services import methods
    customer = methods.find_customer(account.pk, sandbox.row.pk)
    card = sandbox.add_method(customer.provider_ref)
    assert caller.get("my/methods", account=account.uuid).json["data"] == [], "not read by itself"
    rows = caller.get("my/methods", account=account.uuid, refresh=1).json["data"]
    reads = sandbox.calls().count("list_methods")
    assert caller.get("my/methods", account=account.uuid, refresh=1).json["data"] == rows, "again at once"
    assert sandbox.calls().count("list_methods") == reads, "is answered from what is stored"
    assert [set(row) for row in rows] == [{
        "uuid", "kind", "brand", "last4", "exp_month", "exp_year", "is_default", "needs_action"}], f"{rows}"
    assert rows[0]["is_default"] is True and card not in str(rows), "the first is the default, by our own id"
    bank, theirs = w.save_method(sandbox, account, "bank"), w.save_method(sandbox, other)
    old = w.signed_in(person, age=1000)
    for name in ("default_method", "remove_method"):
        path = f"my/{name}/{bank.uuid}"
        assert old.post(path, {}).status_code == 440, f"{name} needs a recent login"
        assert bt.answer(looker.post(path, {})) == (404, "not_found"), f"{name} is not for who may only look"
        assert bt.answer(caller.post(f"my/{name}/{theirs.uuid}", {})) == (404, "not_found"), f"{name}: theirs"
        assert bt.answer(caller.post(path, {"x": 1})) == (400, "invalid_field"), f"{name} takes no fields"
    assert old.post("my/save_method", {"account": account.uuid, "return_url": bt.PAGE}).status_code == 440, \
        "and so does saving one"
    got = caller.post(f"my/default_method/{bank.uuid}", {"idempotency_key": bt.new_key()})
    assert got.json["data"]["is_default"] is True and bt.fresh(account).default_payment_method_id == bank.pk, \
        f"the bank account is the default now: {got.json}"
    sandbox.fail_next("remove_method", "timeout_before")
    assert bt.answer(caller.post(f"my/remove_method/{bank.uuid}", {})) == (503, "provider_unavailable"), "no answer"
    assert bt.fresh(bank).status == "active", "so it is still there"
    assert w.key(group, PAY).post(f"my/remove_method/{bank.uuid}", {}).status_code == 200, "a key may do it"
    assert bt.fresh(account).default_payment_method_id is None, "no default is left"
    assert not sandbox.find("methods", ref=bank.provider_ref), "and the provider let go of it"
    left = caller.get("my/methods", account=account.uuid).json["data"]
    assert [row["kind"] for row in left] == ["card"], f"a removed one is not listed: {left}"
    assert bt.answer(caller.post(f"my/default_method/{bank.uuid}", {})) == (404, "not_found"), "it is gone"
    kinds = list(BillingEvent.objects.filter(account=account, kind__startswith="method.")
                 .order_by("pk").values_list("kind", flat=True))
    assert kinds == ["method.saved", "method.saved", "method.default_changed", "method.removed"], f"{kinds}"
    live = w.account(group)
    none = caller.get("my/methods", account=live.uuid).json
    assert none["data"] == [] and none["can_save"] is False, f"an account nobody can pay online: {none}"
    assert bt.fresh(theirs).status == "active", "another customer's method was never touched"
    methods.set_default(theirs)
    shown = w.staff().get(f"account/{other.pk}").json["data"]["default_payment_method"]
    assert (shown["id"], shown["last4"]) == (theirs.pk, "4242"), f"staff see it on the account: {shown}"


@th.django_unit_test("customer pays: a provider that is switched off takes nothing new")
def test_switched_off(opts):
    from mojo.apps.billing.services import attempts
    w = bt.World(opts, "pay-off")
    sandbox, group = w.provider(), w.group()
    account = w.account(group, mode="test")
    bill, caller = w.issued(account), w.signed_in(w.member(group, SEE, PAY))
    attempt = w.start(bill)
    type(sandbox.row).objects.filter(pk=sandbox.row.pk).update(is_active=False)
    assert bt.answer(caller.post(f"my/pay/{w.issued(account).uuid}", _body())) == (400, "not_supported"), "nothing new"
    assert caller.get(f"my/invoice/{bill.uuid}").json["data"]["can_pay_online"] is False, "and no button"
    sandbox.complete(attempt.provider_ref, "succeeded")
    assert attempts.sync(attempt).status == "succeeded", "but money that was on its way is not lost"
    bt.assert_books(account)


@th.django_unit_test("customer pays: which saved method becomes the default by itself")
def test_first_method(opts):
    from mojo.apps.billing.models import BillingEvent, BillingProvider, PaymentMethod
    from mojo.apps.billing.services import methods
    w = bt.World(opts, "pay-first")
    sandbox, account = w.provider(), w.account(mode="test")
    customer = methods.customer(account, sandbox.row)

    def default():
        method = bt.fresh(account).default_payment_method
        return method and method.provider_ref
    bank = sandbox.add_method(customer.provider_ref, "bank", needs_action=True)
    methods.sync(customer)
    assert PaymentMethod.objects.get(provider_ref=bank).status == "needs_action" and default() is None, \
        "one that cannot be used yet is no default"
    sandbox.put("methods", bank, dict(sandbox.find("methods", ref=bank), needs_action=False))
    for _ in range(2):
        methods.sync(customer)
    assert default() == bank, "once it can be used it is the default"
    assert BillingEvent.objects.filter(account=account, kind="method.default_changed").count() == 1, "told once"
    sandbox.add_method(customer.provider_ref)
    methods.sync(customer)
    assert default() == bank, "a second one changes nothing"
    BillingProvider.objects.filter(pk=sandbox.row.pk).update(is_active=False)
    newer = w.provider()
    there = methods.customer(account, newer.row)
    card = newer.add_method(there.provider_ref)
    methods.sync(there)
    assert default() == card, "at a new provider the old default is of no use"
    methods.sync(customer)
    assert default() == card, "and reading the old provider does not bring it back"


@th.django_unit_test("customer pays: no pay button when paying cannot work")
def test_button(opts):
    from mojo.apps.billing.models import IssuerProfile
    from mojo.apps.billing.services import attempts
    w = bt.World(opts, "pay-button")
    sandbox, group = w.provider(), w.group()
    account = w.account(group, mode="test")
    bill, caller = w.issued(account), w.signed_in(w.member(group, SEE, PAY))

    def shown():
        data = caller.get(f"my/invoice/{bill.uuid}").json["data"]
        assert bool(data["pay_with"]) is data["can_pay_online"], f"a button for each way, or none: {data['pay_with']}"
        return (data["can_pay_online"],
                caller.get("my/methods", account=account.uuid).json["can_save"])
    assert shown() == (True, True), "both work"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(return_origins=[])
    assert shown() == (False, False), "no page to come back to"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(return_origins=["https://shop.example.com"])
    attempt = w.start(bill)
    assert shown() == (True, True), "an open page can be opened again"
    sandbox.change(attempt.provider_ref, amount=99)
    assert attempts.sync(attempt).status == "held", "one that needs a person"
    assert shown() == (False, True), "would refuse every new try"
