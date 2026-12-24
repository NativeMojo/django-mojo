from django import template

from mojo.apps.billing.services import money

register = template.Library()


@register.filter(name="money")
def as_money(amount, currency):
    """`{{ total_amount|money:currency }}` is `USD 1,234.50`."""
    return money.text(amount, currency)


@register.filter
def short_money(amount, currency):
    """`{{ total_amount|short_money:currency }}` is `$1,234.50`, or `CAD 1,234.50`."""
    return money.short(amount, currency)
