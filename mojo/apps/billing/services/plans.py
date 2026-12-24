"""What a plan costs, from which day."""
from django.db import transaction

from mojo.apps.billing.models import Plan, PlanPrice
from mojo.apps.billing.services import inputs, ledger


def prices_on(plan, day, known=None):
    """The price in each currency for a period that starts on `day`. See `unit_price`."""
    found = {}
    for row in plan.prices.all():       # the latest first, and it may be prefetched
        if row.starts_on <= day and (known is None or row.created <= known):
            found.setdefault(row.currency, row.unit_amount)
    return found


def price_on(plan, currency, day):
    """That price in one currency, or None."""
    return prices_on(plan, day).get(currency)


def unit_price(terms, currency, day, known=None):
    """The full price of one, or None. `terms` have a `plan` and maybe an agreed price. `known`
    is a moment: then a price that was made after it does not count."""
    if terms.custom_unit_amount is not None:
        return terms.custom_unit_amount
    return prices_on(terms.plan, day, known).get(currency)


def options(account, **match):
    """The plans an account can start today, each with its price in the account's currency."""
    today, found = account.issuer.local_day(), []
    for plan in Plan.objects.filter(
            issuer=account.issuer_id, is_active=True, **match).prefetch_related(
            "prices").order_by("name", "pk"):
        amount = price_on(plan, account.currency, today)
        if amount is not None:
            found.append({"slug": plan.slug, "name": plan.name, "interval": plan.interval,
                          "calendar_month": plan.calendar_month, "unit_amount": amount})
    return found


@transaction.atomic
def add_price(plan, currency, unit_amount, starts_on, request=None, expected_revision=None):
    """A new price for every period that starts on `starts_on` or later. For a day
    that has a price it replaces that one. Returns the plan."""
    row = plan.lock_stored()
    ledger.check(row, expected_revision)
    price = PlanPrice(plan=row, currency=inputs.text(currency, "currency"),
                      unit_amount=inputs.amount(unit_amount, "unit_amount"),
                      starts_on=inputs.day(starts_on, "starts_on"))
    inputs.clean(price)
    price.save()
    ledger.save(row)
    ledger.record(request, issuer_id=row.issuer_id, kind="plan.price_added", data={"plan": row.pk})
    return row
