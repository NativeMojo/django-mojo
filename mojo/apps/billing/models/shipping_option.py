from django.db import models

from mojo.apps.account.services import group_hierarchy
from mojo.apps.billing.errors import BillingError
from mojo.models import MojoModel
from .revisioned import CURRENCY, MONEY, Revisioned

SPEEDS = [("standard", "Standard"), ("expedited", "Expedited")]
RULES = [("flat", "Flat"), ("quantity", "By quantity"), ("weight", "By weight"),
         ("quoted", "Quoted")]


class ShippingOption(Revisioned, MojoModel):
    """A way to ship, and how it is priced. An invoice keeps its own copy.

    The price is `amount`, plus `unit_amount` for each item or unit of weight
    under those two rules. A `quoted` price is given on the invoice.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    issuer = models.ForeignKey("billing.IssuerProfile", on_delete=models.PROTECT, related_name="+")
    slug = models.SlugField(max_length=64)
    name = models.CharField(max_length=128)
    speed = models.CharField(max_length=12, choices=SPEEDS, default="standard")
    description = models.CharField(max_length=500, blank=True, default="")
    currency = models.CharField(max_length=3, validators=CURRENCY)
    rule = models.CharField(max_length=12, choices=RULES, default="flat")
    amount = models.BigIntegerField(default=0, validators=MONEY)
    unit_amount = models.BigIntegerField(default=0, validators=MONEY)
    free_over_amount = models.BigIntegerField(null=True, blank=True, validators=MONEY)
    min_days = models.PositiveSmallIntegerField(null=True, blank=True)
    max_days = models.PositiveSmallIntegerField(null=True, blank=True)
    regions = models.JSONField(blank=True, default=list)
    tax_category = models.CharField(max_length=64, blank=True, default="")
    accounting_code = models.CharField(max_length=64, blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["issuer", "slug"], name="billing_shipping_slug")]

    class RestMeta:
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["slug", "name"]
        NO_SAVE_FIELDS = ["modified", "revision", "issuer"]
        GRAPHS = {
            "basic": {"fields": [
                "id", "revision", "issuer_id", "slug", "name", "speed", "currency", "rule",
                "amount", "unit_amount", "free_over_amount", "min_days", "max_days", "is_active"]},
            "list": {"fields": [
                "id", "revision", "created", "issuer_id", "slug", "name", "speed", "currency",
                "rule", "amount", "unit_amount", "free_over_amount", "min_days", "max_days",
                "regions", "accounting_code", "is_active"]},
            "default": {
                "fields": [
                    "id", "revision", "created", "modified", "slug", "name", "speed",
                    "description", "currency", "rule", "amount", "unit_amount",
                    "free_over_amount", "min_days", "max_days", "regions", "tax_category",
                    "accounting_code", "is_active"],
                "graphs": {"issuer": "basic"}},
        }

    def lock_stored(self):
        return group_hierarchy.lock_rows(ShippingOption.objects.filter(pk=self.pk)).get()

    @classmethod
    def create_from_request(cls, request, **kwargs):
        from mojo.apps.billing.services import accounts
        issuer = accounts.find_issuer(request.DATA.get("issuer"))
        return super().create_from_request(request, issuer=issuer, currency=issuer.currency)

    def on_rest_pre_save(self, changed_fields, created):
        if None not in (self.min_days, self.max_days) and self.min_days > self.max_days:
            raise BillingError("invalid_field", "min_days is more than max_days")
        same = ShippingOption.objects.exclude(pk=self.pk).filter(issuer=self.issuer_id, slug=self.slug)
        if same.exists():
            raise BillingError("already_exists", "That slug is taken")
