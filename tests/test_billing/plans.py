"""Plans and the prices they get over time."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt


@th.django_unit_test("plan: a period costs what is in force on its first day")
def test_prices(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import plans
    w = bt.World(opts, "plan-price")
    plan = w.plan((9900, "2027-01-10"), (10900, "2027-03-01"))
    plans.add_price(plan, "EUR", 8000, "2027-02-01")
    day = datetime.date.fromisoformat
    for text, currency, expected in (("2027-01-09", "USD", None), ("2027-01-10", "USD", 9900),
                                     ("2027-02-28", "USD", 9900), ("2027-03-01", "USD", 10900),
                                     ("2027-01-31", "EUR", None), ("2030-01-01", "EUR", 8000)):
        got = plans.price_on(plan, currency, day(text))
        assert got == expected, f"{currency} on {text}: expected {expected}, got {got}"
    plans.add_price(plan, "USD", 9500, "2027-03-01")
    plans.add_price(plan, "USD", 9000, "2027-02-01")
    assert plans.price_on(plan, "USD", day("2027-03-01")) == 9500, "the newer of two for one day corrects it"
    assert plans.price_on(plan, "USD", day("2027-02-28")) == 9000, "a price in between counts until the next"
    before = bt.fresh(plan).revision
    for bad in (("usd", 5, "2027-01-01"), ("USD", -1, "2027-01-01"), ("USD", "5", "2027-01-01"), ("USD", 5, "soon")):
        assert bt.refusal(plans.add_price, plan, *bad) == "invalid_field", f"{bad} must be refused"
    got = bt.at_once(2, lambda n: plans.add_price(plan, "USD", n, "2028-01-01", expected_revision=before).revision)
    assert sorted(map(str, got)) == sorted([str(before + 1), "record_changed"]), f"two at once: one is saved: {got}"
    kinds = BillingEvent.objects.filter(issuer=w.issuer, kind="plan.price_added")
    assert {event.data["plan"] for event in kinds} == {plan.pk}, "each price is an event of the plan"


@th.django_unit_test("plan over REST: create, edit, prices, and what never changes")
def test_rest(opts):
    from mojo.apps.billing.models import BillingEvent, PlanPrice
    w = bt.World(opts, "plan-rest")
    boss = w.staff("manage_billing")
    body = {"issuer": w.issuer.slug, "slug": "kiosk", "name": "Kiosk plan", "interval": "month",
            "calendar_month": True, "description": "One kiosk", "tax_category": "saas"}
    made = boss.post("plan", body)
    data = made.json["data"]
    assert made.status_code == 200 and {k: data[k] for k in body if k != "issuer"} == \
        {k: v for k, v in body.items() if k != "issuer"}, f"a plan is created as posted: {made.json}"
    assert (data["prices"], data["current_prices"], data["is_active"]) == ([], [], True), "without a price yet"
    path = f"plan/{data['id']}"
    for why, bad, expected in (
            ("the same slug", {}, (409, "already_exists")),
            ("a year by calendar month", {"slug": "y", "interval": "year"}, (400, "invalid_field")),
            ("no interval", {"slug": "y", "interval": None}, (400, "invalid_field")),
            ("an unknown interval", {"slug": "y", "interval": "week"}, (400, "invalid_field")),
            ("a misspelled field", {"slug": "y", "calender_month": True}, (400, "invalid_field"))):
        got = bt.answer(boss.post("plan", {**body, **bad}))
        assert got == expected, f"a plan with {why}: expected {expected}, got {got}"

    def post(revision, **values):
        return boss.post(path, {"add_price": {
            "idempotency_key": bt.new_key(), "expected_revision": revision, "currency": "USD", **values}})
    done = post(1, unit_amount=9900, starts_on="2020-01-01")
    assert done.status_code == 200 and done.json["data"]["revision"] == 2, f"a price is added: {done.json}"
    assert post(2, unit_amount=10900, starts_on="2099-01-01").status_code == 200, "and one for a later day"
    assert bt.answer(post(2, unit_amount=10900, starts_on="2099-01-01")) == (409, "record_changed"), \
        "the same request again is refused by the revision"
    data = boss.get(path).json["data"]
    assert [(p["unit_amount"], p["starts_on"]) for p in data["prices"]] == \
        [(10900, "2099-01-01"), (9900, "2020-01-01")], f"every price is shown: {data}"
    assert data["current_prices"] == [{"currency": "USD", "unit_amount": 9900}], "and the one in force today"
    edited = boss.post(path, {"name": "Kiosk", "is_active": False, "interval": "year", "calendar_month": False,
                              "expected_revision": 3}).json["data"]
    assert (edited["name"], edited["is_active"], edited["interval"], edited["calendar_month"]) == \
        ("Kiosk", False, "month", True), f"the interval never changes: {edited}"
    assert PlanPrice.objects.filter(plan=data["id"]).count() == 2, "refused prices left nothing"
    kinds = list(BillingEvent.objects.filter(issuer=w.issuer).order_by("pk").values_list("kind", "data"))
    assert [kind for kind, _ in kinds] == ["plan.created", "plan.price_added", "plan.price_added", "plan.updated"], \
        f"one event each: {kinds}"
    assert all(found["plan"] == data["id"] for _, found in kinds), "that names the plan"
    listed = w.staff("view_billing").get("plan", search="kiosk", issuer=w.issuer.pk).json["data"]
    assert [row["current_prices"][0]["unit_amount"] for row in listed] == [9900], f"found by its slug: {listed}"


@th.django_unit_test("options: the plans and shipping one business can have")
def test_options(opts):
    from mojo.apps.billing.models import Plan
    w = bt.World(opts, "plan-options")
    group, other = w.group(), w.new_issuer()
    account = w.account(group, billing_address={"country": "US", "region": "CO"})
    kiosk = w.plan((9900, "2020-01-01"), (10900, "2099-01-01"), slug="kiosk", name="Kiosk", calendar_month=True)
    w.plan(120000, slug="yearly", name="Yearly", interval="year", description="PRIVATE")
    for fields in ({"issuer": other}, {"slug": "off", "is_active": False}):
        w.plan(**fields)
    w.plan((5, "2099-01-01"), slug="later")
    Plan.objects.create(issuer=w.issuer, slug="unpriced", name="Unpriced", interval="month")
    w.option("ground", regions=["US"], description="PRIVATE")
    w.option("weight", name="By weight", rule="weight", unit_amount=30, regions=["US-CO"])
    w.option("abroad", regions=["CA"])
    w.option("euro", currency="EUR")
    w.option("gone", is_active=False)
    got = w.signed_in(w.member(group, "manage_billing")).get("options", account=account.pk)
    assert got.status_code == 200 and got.json["data"] == {
        "plans": [
            {"slug": kiosk.slug, "name": "Kiosk", "interval": "month", "calendar_month": True, "unit_amount": 9900},
            {"slug": "yearly", "name": "Yearly", "interval": "year", "calendar_month": False, "unit_amount": 120000}],
        "shipping_options": [
            {"slug": "weight", "name": "By weight", "rule": "weight", "amount": 750, "unit_amount": 30},
            {"slug": "ground", "name": "Ground", "rule": "flat", "amount": 750, "unit_amount": 0}]}, \
        f"active, priced today, in the account's currency, for its address: {got.json}"
    for who, caller in (("who may only look", w.signed_in(w.member(group, "view_billing"))),
                        ("another business", w.signed_in(w.member(w.group(), "manage_billing")))):
        refused = caller.get("options", account=account.pk)
        assert refused.status_code in (403, 404), f"{who}: {refused.status_code} {refused.json}"
