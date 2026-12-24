from django.db import models

from mojo.apps.account.services import group_hierarchy
from mojo.apps.billing.errors import BillingError
from mojo.models import MojoModel
from .revisioned import Revisioned

INTERVALS = [("month", "Month"), ("year", "Year")]


class Plan(Revisioned, MojoModel):
    """What a customer can subscribe to, billed in advance each month or year.

    A `calendar_month` plan is billed on the 1st, any other on the day it started.
    One that is switched off takes no new subscriptions. Those it has go on.
    With `customer_can_choose` customers may change to it themselves.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    issuer = models.ForeignKey("billing.IssuerProfile", on_delete=models.PROTECT, related_name="+")
    slug = models.SlugField(max_length=64)
    name = models.CharField(max_length=128)
    description = models.CharField(max_length=500, blank=True, default="")
    interval = models.CharField(max_length=8, choices=INTERVALS)
    calendar_month = models.BooleanField(default=False)
    tax_category = models.CharField(max_length=64, blank=True, default="")
    accounting_code = models.CharField(max_length=64, blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)
    customer_can_choose = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["issuer", "slug"], name="billing_plan_slug")]

    class RestMeta:
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = ["add_price"]
        SEARCH_FIELDS = ["slug", "name"]
        NO_SAVE_FIELDS = ["modified", "revision", "issuer", "interval", "calendar_month", "prices"]
        GRAPHS = {
            "basic": {"fields": [
                "id", "revision", "issuer_id", "slug", "name", "interval", "calendar_month",
                "is_active", "customer_can_choose"]},
            "list": {
                "fields": [
                    "id", "revision", "created", "issuer_id", "slug", "name", "interval",
                    "calendar_month", "accounting_code", "is_active", "customer_can_choose"],
                "extra": [("prices_today", "current_prices")]},
            "default": {
                "fields": [
                    "id", "revision", "created", "modified", "issuer_id", "slug", "name",
                    "description", "interval", "calendar_month", "tax_category", "accounting_code",
                    "is_active", "customer_can_choose"],
                "extra": [("prices_today", "current_prices")],
                "graphs": {"issuer": "basic", "prices": "default"}},
            "customer": {"fields": ["slug", "name", "description", "interval"]},
        }

    def prices_today(self):
        from mojo.apps.billing.services import plans
        prices = plans.prices_on(self, self.issuer.local_day())
        return [{"currency": currency, "unit_amount": amount}
                for currency, amount in sorted(prices.items())]

    def lock_stored(self):
        return group_hierarchy.lock_rows(Plan.objects.filter(pk=self.pk)).get()

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        queryset = cls.objects.all() if queryset is None else queryset
        return super().on_rest_list(
            request, queryset.select_related("issuer").prefetch_related("prices"))

    @classmethod
    def create_from_request(cls, request, **kwargs):
        from mojo.apps.billing.services import accounts, inputs
        data = inputs.only(request.DATA, "issuer", "slug", "name", "description", "interval",
                           "calendar_month", "tax_category", "accounting_code", "is_active",
                           "customer_can_choose")
        return super().create_from_request(
            request, issuer=accounts.find_issuer(data.get("issuer")), interval=data.get("interval"),
            calendar_month=inputs.flag(data.get("calendar_month", False), "calendar_month"))

    def on_rest_pre_save(self, changed_fields, created):
        if self.calendar_month and self.interval != "month":
            raise BillingError("invalid_field", "calendar_month is for a monthly plan")
        if Plan.objects.exclude(pk=self.pk).filter(issuer=self.issuer_id, slug=self.slug).exists():
            raise BillingError("already_exists", "That slug is taken")

    def on_action_add_price(self, value):
        from mojo.apps.billing.services import inputs, plans
        values = inputs.action(value, "currency", "unit_amount", "starts_on")
        values.pop("key")       # sending it twice is refused by the revision
        plans.add_price(self, values.pop("currency", None), values.pop("unit_amount", None),
                        values.pop("starts_on", None), request=self.active_request, **values)
        self.refresh_from_db()
