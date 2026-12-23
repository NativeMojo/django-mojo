"""Webhooks: only a signed one counts, and it only says what to read again."""
import itertools
import json

from testit import helpers as th
from tests.test_billing import _helpers as bt


def _world(opts, name):
    w = bt.World(opts, name)
    return w, w.provider(), w.account(mode="test")


def _receive(sandbox, *args, **values):
    """A signed webhook, checked and stored. Returns its row."""
    from mojo.apps.billing.models import ProviderEvent
    from mojo.apps.billing.services import webhooks
    body, headers = sandbox.webhook(sandbox.secret, *args, **values)
    webhooks.receive(sandbox.row.uuid, body, headers)
    return ProviderEvent.objects.get(provider=sandbox.row, event_ref=json.loads(body)["id"])


def _handle(event):
    th.run_pending_jobs(func=bt.JOBS + "handle_event", payload={"event": event.pk})
    event.refresh_from_db()
    return event.status, event.error


@th.django_unit_test("webhook over REST: signed is stored and queued, anything else is refused")
def test_signature(opts):
    from mojo.apps.incident.models import Event
    from mojo.apps.billing.models import ProviderEvent
    w, sandbox, account = _world(opts, "hook-sign")
    attempt = w.start(w.issued(account))
    sandbox.complete(attempt.provider_ref, "succeeded")
    path = f"/api/billing/webhook/{sandbox.row.uuid}"

    def post(body, headers, path=path, kind="application/json"):
        return opts.client.post(path, data=body, headers={**headers, "Content-Type": kind})
    # `group` is the provider's own word, and must not be taken for one of ours.
    good = sandbox.webhook(sandbox.secret, "payment", attempt.provider_ref, group="gold")
    other = sandbox.webhook("another secret", "payment", attempt.provider_ref)
    old = sandbox.webhook(sandbox.secret, "payment", attempt.provider_ref, age=600)
    big = sandbox.webhook(sandbox.secret, "payment", attempt.provider_ref, padding="x" * 300000)
    for why, sent, expected in (
            ("no signature", (good[0], {}), (400, "invalid_field")),
            ("a changed body", (good[0].replace(b"payment", b"methods"), good[1]), (400, "invalid_field")),
            ("another secret", other, (400, "invalid_field")), ("an old one", old, (400, "invalid_field")),
            ("too large", big, (400, "invalid_field")),
            ("a time that is no time", (good[0], {"X-Fake-Signature": f"t={'9' * 400},v1=00"}), (400, "invalid_field")),
            ("not JSON", (*good, path, "text/plain"), (400, "invalid_field")),
            ("an unknown address", (*good, f"/api/billing/webhook/{'0' * 32}"), (404, "not_found"))):
        got = post(*sent)
        assert bt.answer(got) == expected, f"{why}: {got.status_code} {got.json}"
        assert "secret" not in str(got.json), f"{why}: the answer says too much: {got.json}"
    assert not ProviderEvent.objects.filter(provider=sandbox.row).exists(), "a refused one is not stored"
    refused = Event.objects.filter(category="billing:webhook_refused", metadata__provider=sandbox.row.pk)
    assert refused.count() == 1, f"one incident for all of them, got {refused.count()}"
    assert attempt.provider_ref not in str(refused.values()), "and it carries nothing that was sent"
    for _ in range(2):
        got = post(*good)
        assert got.status_code == 200, f"a signed one is accepted, twice too: {got.json}"
    event = ProviderEvent.objects.get(provider=sandbox.row)
    assert (event.status, bt.fresh(attempt).status) == ("received", "action_required"), "the job does the work"
    assert _handle(event) == ("done", ""), f"handled: {event.status} {event.error}"
    assert bt.fresh(attempt).status == "succeeded", "and the payment is recorded"
    bt.assert_books(account)


@th.django_unit_test("webhook: any order, and repeats, give the same books")
def test_any_order(opts):
    from mojo.apps.billing.models import Payment
    w, sandbox, account = _world(opts, "hook-order")
    for order in itertools.permutations(range(3)):
        bill = w.issued(account)
        attempt = w.start(bill)
        sent = []
        for outcome in ("submitted", "succeeded", "returned"):
            sandbox.complete(attempt.provider_ref, outcome)
            sent.append(outcome)
            if order[0] == len(sent) - 1:       # the first to arrive is read at that moment
                assert _handle(_receive(sandbox, "payment", attempt.provider_ref)) == ("done", ""), f"{order}"
                bt.assert_books(account)
        for _ in order[1:] * 2:
            assert _handle(_receive(sandbox, "payment", attempt.provider_ref)) == ("done", ""), f"{order}"
        assert Payment.objects.get(attempt=attempt).state == "returned", f"{order}: it was returned"
        assert bt.fresh(bill).balance_amount == 100, f"{order}: and the invoice is owed"
        bt.assert_books(account)


@th.django_unit_test("webhook: one for another account or for live money is held, not used")
def test_not_ours(opts):
    from mojo.apps.jobs.models import Job
    w, sandbox, account = _world(opts, "hook-other")
    attempt = w.start(w.issued(account))
    sandbox.complete(attempt.provider_ref, "succeeded")
    for values in ({"account": "facct_other"}, {"mode": "live"}):
        event = _receive(sandbox, "payment", attempt.provider_ref, **values)
        assert (event.status, event.error) == ("held", "wrong_account"), f"{values}: {event.status}"
        assert not Job.objects.filter(func=bt.JOBS + "handle_event", payload__event=event.pk).exists(), \
            f"{values}: nothing is queued"
    assert bt.fresh(attempt).status == "action_required", "and nothing is read"
    from mojo.apps.incident.models import Event
    found = Event.objects.filter(category="billing:webhook_wrong_account", metadata__provider=sandbox.row.pk)
    assert found.count() == 1, f"one incident for both, got {found.count()}"


@th.django_unit_test("webhook: a secret that was replaced opens nothing")
def test_old_secret(opts):
    from mojo.apps.billing.services import keys, webhooks
    w, sandbox, account = _world(opts, "hook-secret")
    for secret, expected in ((sandbox.secret, None), ("fwh_new", "invalid_field")):
        assert bt.refusal(webhooks.receive, sandbox.row.uuid, *sandbox.webhook(secret, "payment", "x")) == expected, \
            f"before the change: {expected}"
    keys.set_keys(bt.fresh(sandbox.row), webhook_secret="fwh_new")
    for secret, expected in ((sandbox.secret, "invalid_field"), ("fwh_new", None)):
        assert bt.refusal(webhooks.receive, sandbox.row.uuid, *sandbox.webhook(secret, "payment", "x")) == expected, \
            f"after the change: {expected}"


@th.django_unit_test("webhook: each payment that needs a person has its own incident")
def test_held_incidents(opts):
    from mojo.apps.incident.models import Event
    w, sandbox, account = _world(opts, "hook-held")
    for _ in range(2):
        attempt = w.start(w.issued(account))
        sandbox.complete(attempt.provider_ref, "succeeded")
        assert _handle(_receive(sandbox, "payment", attempt.provider_ref)) == ("done", ""), "paid"
        sandbox.change(attempt.provider_ref, status="failed")
        for _ in range(2):
            assert _handle(_receive(sandbox, "payment", attempt.provider_ref)) == ("held", "went_back"), \
                "it was paid, and now it never was"
        found = Event.objects.filter(category="billing:webhook_held", metadata__attempt=attempt.pk)
        assert found.count() == 1, f"one for this payment, got {found.count()}"
        assert found.get().group_id is None, "and not for the customer's group"


@th.django_unit_test("webhook: what it names decides, not what it says")
def test_what_it_names(opts):
    w, sandbox, account = _world(opts, "hook-names")
    attempt = w.start(w.issued(account))
    said = _receive(sandbox, "payment", attempt.provider_ref, status="succeeded", amount=999999)
    assert _handle(said) == ("done", ""), "it is read"
    assert bt.fresh(attempt).status == "action_required", "a webhook cannot say that it was paid"
    theirs = sandbox.add_payment("succeeded", reference="", customer_ref="fcus_x", amount=5, currency="USD",
                                 method_kind="card", account_ref=sandbox.account_ref, mode="test")
    unknown = sandbox.add_payment("succeeded", reference="1" * 32, customer_ref="fcus_x", amount=5,
                                  currency="USD", method_kind="card", account_ref=sandbox.account_ref, mode="test")
    for why, kind, ref, expected in (
            ("a payment made at the provider", "payment", theirs.ref, ("ignored", "")),
            ("a payment with a reference we never gave", "payment", unknown.ref, ("held", "not_found")),
            ("a payment nobody has", "payment", "fcs_gone", ("held", "not_found")),
            ("something billing does not read yet", "dispute", "fdp_1", ("ignored", "")),
            ("a customer billing does not know", "methods", "fcus_x", ("ignored", "")),
            ("money of a customer billing does not know", "funds", "fcus_x", ("ignored", ""))):
        assert _handle(_receive(sandbox, kind, ref)) == expected, why
    sandbox.complete(attempt.provider_ref, "succeeded")
    paid = _receive(sandbox, "payment", sandbox.payment(attempt.provider_ref).payment_ref)
    assert _handle(paid) == ("done", ""), "the other name of the same payment works too"
    assert bt.fresh(attempt).status == "succeeded", "and it is recorded"
    sandbox.complete(attempt.provider_ref, "returned", 40)
    assert _handle(_receive(sandbox, "payment", attempt.provider_ref)) == ("done", ""), "a part that went back too"
    assert bt.fresh(attempt.invoice).balance_amount == 40, "is owed again"
    bt.assert_books(account)


@th.django_unit_test("webhook: it can arrive before our own call returns")
def test_before_our_answer(opts):
    from mojo.apps.billing.models import PaymentAttempt
    w, sandbox, account = _world(opts, "hook-early")
    bill = w.issued(account)
    sandbox.fail_next("start_payment", "timeout_after")
    assert bt.refusal(w.start, bill) == "provider_unavailable", "we do not know its name yet"
    attempt = PaymentAttempt.objects.get(invoice=bill)
    ref = sandbox.find("payments", reference=attempt.uuid).ref
    assert attempt.provider_ref == "", "so it is found by our own reference"
    sandbox.complete(ref, "succeeded")
    assert _handle(_receive(sandbox, "payment", ref)) == ("done", ""), "handled"
    attempt = bt.fresh(attempt)
    assert (attempt.status, attempt.provider_ref) == ("succeeded", ref), "and now we know"
    bt.assert_books(account)


@th.django_unit_test("webhook: a provider that is down leaves it for the hourly retry, then one incident")
def test_retry(opts):
    import datetime
    from mojo.apps.incident.models import Event
    from mojo.apps.billing import asyncjobs
    from mojo.apps.billing.models import ProviderEvent
    from mojo.helpers import dates
    w, sandbox, account = _world(opts, "hook-retry")
    attempt = w.start(w.issued(account))
    sandbox.complete(attempt.provider_ref, "succeeded")
    event = _receive(sandbox, "payment", attempt.provider_ref)
    sandbox.fail_next("get_payment", "timeout_before")
    assert _handle(event) == ("received", ""), "it stays to be handled"
    mine = ProviderEvent.objects.filter(pk=event.pk)

    def again(**age):
        mine.update(created=dates.utcnow() - datetime.timedelta(**age))
        with th.capture_publishes(lambda c: c["func"] == bt.JOBS + "handle_event"
                                  and c["payload"]["event"] == event.pk) as calls:
            asyncjobs.again(mine.filter(status="received"), "handle_event", "billing:webhook_stuck", "stuck")
        return calls
    assert not again(minutes=1), "not at once: its own job may be running"
    calls = again(minutes=10)
    assert len(calls) == 1 and len(calls[0]["idempotency_key"]) <= 64, f"then once an hour: {calls}"
    assert not again(days=3, minutes=5) and not again(days=3, minutes=5), "after 3 days it stops"
    assert Event.objects.filter(category="billing:webhook_stuck", metadata__event=event.pk).count() == 1, \
        "with one incident"
    asyncjobs.handle_event(th.objict(payload={"event": event.pk}))
    event.refresh_from_db()
    assert event.status == "done" and bt.fresh(attempt).status == "succeeded", "a late one still works"


@th.django_unit_test("webhook: saved methods are read again")
def test_methods(opts):
    from mojo.apps.billing.models import PaymentMethod
    from mojo.apps.billing.services import methods
    w, sandbox, account = _world(opts, "hook-methods")
    customer = methods.customer(account, sandbox.row).provider_ref
    ref = sandbox.add_method(customer)
    assert _handle(_receive(sandbox, "methods", customer)) == ("done", ""), "handled"
    method = PaymentMethod.objects.get(account=account)
    assert (method.provider_ref, method.last4, method.status) == (ref, "4242", "active"), "the new card is here"
    assert bt.fresh(account).default_payment_method_id == method.pk, "the first one is the default"
    sandbox.redis.hdel(f"{sandbox.key}:methods", ref)
    _handle(_receive(sandbox, "methods", customer))
    assert bt.fresh(method).status == "removed" and bt.fresh(account).default_payment_method_id is None, \
        "one that is gone at the provider is gone here"
