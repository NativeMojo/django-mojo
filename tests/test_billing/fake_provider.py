"""The fake provider passes the checks every provider must pass, and its limits hold."""
from objict import objict

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing import _provider_suite as suite


class Driver:
    shown = {"card": ("visa", "4242"), "bank": ("Test Bank", "6789")}

    def __init__(self):
        from mojo.apps.billing.services.providers import fake
        made = fake.new_account()
        self.sandbox, self.secret = fake.Sandbox(made.account_ref), made.webhook_secret
        self.provider = fake.FakeProvider(mode="test", api_key=made.api_key, webhook_secret=self.secret)

        for name in ("settle_refund", "dispute", "settle_dispute", "fund", "take_back", "keep", "pay_out"):
            setattr(self, name, getattr(self.sandbox, name))

    def complete(self, ref, outcome, amount=None):
        kind = "bank" if outcome == "submitted" else None
        try:
            self.sandbox.complete(ref, outcome, amount, method_kind=kind)
        except ValueError:
            return False

    def add_method(self, customer, kind, confirm=False):
        return self.sandbox.add_method(customer, kind, confirm=confirm)

    def guest_page(self, ref):
        return self.sandbox.payment(ref).guest

    def webhook(self, object_ref, age=0, object_kind="payment"):
        return self.sandbox.webhook(self.secret, object_kind, object_ref, age=age)


@th.django_unit_test("fake provider: every shared provider check")
def test_suite(opts):
    for check in suite.CHECKS:
        check(Driver())


@th.django_unit_test("fake provider: every call of the interface is written")
def test_interface(opts):
    from mojo.apps.billing.services import providers
    from mojo.apps.billing.services.providers.base import NEEDS, STARTS, BillingProviderBase
    own = {"check", "call", "_send"}
    calls = {name for name, value in vars(BillingProviderBase).items()
             if callable(value) and not name.startswith("__")} - own
    assert set(NEEDS) | STARTS <= calls, f"a rule names a call that is not there: {set(NEEDS) | STARTS - calls}"
    for kind in providers.PROVIDERS:
        cls = providers.find_class(kind)
        missing = [name for name in calls if getattr(cls, name) is getattr(BillingProviderBase, name)
                   and NEEDS.get(name) in (None, *cls.capabilities)]
        assert not missing, f"{kind} does not write {missing}"
        assert cls.capabilities <= set(NEEDS.values()), f"{kind} has an unknown capability"


@th.django_unit_test("providers: what a provider cannot do, live switch, no call in a transaction")
def test_limits(opts):
    from django.db import transaction
    from mojo.apps.billing.services.providers.base import BillingProviderBase, ProviderRefused, payment_state

    def refuse(*args):
        raise ProviderRefused("declined")

    class Small(BillingProviderBase):
        capabilities = frozenset(("hosted_payment", "bank_transfer"))
    small = Small(mode="test", api_key="x")
    assert bt.refusal(small.call, "refund") == "not_supported", "a call it cannot do"
    assert bt.refusal(small.check, "check_public_key") == "not_supported", "and so is a form it does not have"
    off, on = (Small(mode="live", api_key="x", live_enabled=value) for value in (False, True))
    for name in ("create_customer", "start_payment", "start_transfer", "charge_funds"):
        assert bt.refusal(off.check, name) == "not_supported", f"live off must stop {name}"
        assert bt.refusal(on.check, name) is None, f"live on must allow {name}"
    for name in ("get_payment", "find_payment", "get_funds", "cancel_payment", "verify_webhook", "check_connection"):
        assert bt.refusal(off.check, name) is None, f"live off must not stop {name}: money may be open there"
    small.get_payment = small.cancel_payment = refuse
    assert bt.refusal(small.call, "get_payment", "x") == "provider_unavailable", \
        "a refused read says nothing about the payment"
    assert bt.refusal(small.call, "cancel_payment", "x") == "payment_refused", "a refused change does"
    raised = False
    with transaction.atomic():
        try:
            Driver().provider.call("check_connection")
        except RuntimeError:
            raised = True
    assert raised, "a provider must never be called inside a transaction"
    for sent, expected in ((("card", ""), ("card", "")), (("bank", "declined"), ("bank", "declined")),
                           (("wallet", "do_not_honor"), ("other", "other")), ((None, ""), ("other", ""))):
        found = payment_state(ref="x", reference="", account_ref="x", mode="test", customer_ref="x", amount=1,
                              currency="USD", status="failed", method_kind=sent[0], failure_code=sent[1])
        assert (found.method_kind, found.failure_code) == expected, f"{sent} became {found.method_kind}"


@th.django_unit_test("providers: no more of a card or bank account than its name and last four digits")
def test_paid_with(opts):
    from mojo.apps.billing.services.providers.base import payment_state
    for sent, expected in (
            (("card", "visa", "4242"), ("card", "visa", "4242")),
            (("bank_debit", "Test Bank", "6789"), ("bank_debit", "Test Bank", "6789")),
            (("card", None, None), ("card", "", "")), ((None, None, None), ("", "", "")),
            (("card", "x" * 65, "4242424242424242"), ("card", "x" * 64, "")), (("card", "visa", "42 4"), ("card", "visa", "")),
            (("bank_transfer", "Test Bank", "6789"), ("bank_transfer", "", "")),
            (("wallet", "visa", "4242"), ("", "", ""))):
        state = payment_state(ref="x", reference="", account_ref="x", mode="test", customer_ref="x", amount=1,
                              currency="USD", status="succeeded", paid_with=sent[0], brand=sent[1], last4=sent[2])
        assert (state.paid_with, state.brand, state.last4) == expected, f"{sent} became {state}"


@th.django_unit_test("providers: the fake one needs test money and its own switch")
def test_connect(opts):
    from mojo.apps.billing.models import BillingProvider
    from mojo.apps.billing.services import providers
    w = bt.World(opts, "fake-connect")
    empty = BillingProvider.objects.create(issuer=w.new_issuer(), kind="fake", mode="test")
    assert bt.refusal(providers.connect, empty) == "not_supported", "no keys yet"
    row = w.provider().row
    assert providers.connect(row).call("check_connection").mode == "test", "with keys it answers"
    assert bt.refusal(providers.connect, row, fake_allowed=False) == "not_supported", "its switch is off"
    row.mode = "live"
    assert bt.refusal(providers.connect, row, live_enabled=True) == "not_supported", "never live money"
    row.mode, row.kind = "test", "nobody"
    assert bt.refusal(providers.connect, row) == "invalid_field", "an unknown provider"


@th.django_unit_test("providers: live keys are all it takes, and the switch stops what starts something")
def test_connect_live(opts):
    from mojo.apps.billing.models import BillingProvider
    from mojo.apps.billing.services import providers
    w = bt.World(opts, "live-connect")
    row = BillingProvider(issuer=w.issuer, kind="stripe", mode="live")
    row.set_secret("api_key", "sk_live_stand_in")
    assert bt.refusal(providers.connect(row).check, "start_payment") is None, "nothing else to turn on"
    off = providers.connect(row, live_enabled=False)
    assert bt.refusal(off.check, "start_payment") == "not_supported", "switched off"
    assert bt.refusal(off.check, "get_payment") is None, "what is open can still be read"


@th.django_unit_test("providers: no provider's name in a field, choice, graph or error code")
def test_no_provider_name(opts):
    from django.apps import apps
    from mojo.apps.billing import errors
    from mojo.apps.billing.services import events, providers
    words = [*errors.STATUS, *events.KINDS]
    for model in apps.get_app_config("billing").get_models():
        for field in model._meta.get_fields():
            words += [field.name, *(str(value) for value, _ in getattr(field, "choices", None) or ())]
        words.append(str(objict(getattr(getattr(model, "RestMeta", None), "GRAPHS", {}))))
    for name in providers.PROVIDERS:
        assert not [word for word in words if name in word], f"{name} belongs in its own module only"
