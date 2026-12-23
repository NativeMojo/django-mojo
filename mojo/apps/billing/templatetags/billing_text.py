from django import template

from mojo.apps.billing.services import money

register = template.Library()


@register.filter(name="money")
def as_money(amount, currency):
    """`{{ total_amount|money:currency }}` is `USD 1,234.50`."""
    return money.text(amount, currency)
