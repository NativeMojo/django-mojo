from django.db import models

from mojo.models import MojoModel
from .revisioned import CURRENCY, MONEY


class PlanPrice(models.Model, MojoModel):
    """What a plan costs from a day on. Read through the plan, it has no route.

    Never edited. A new price is a new row, and of two for one day the newer counts.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    plan = models.ForeignKey("billing.Plan", on_delete=models.PROTECT, related_name="prices")
    currency = models.CharField(max_length=3, validators=CURRENCY)
    unit_amount = models.BigIntegerField(validators=MONEY)
    starts_on = models.DateField()

    class Meta:
        ordering = ["-starts_on", "-pk"]

    class RestMeta:
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["currency"]
        NO_SAVE_FIELDS = ["modified", "plan", "currency", "unit_amount", "starts_on"]
        GRAPHS = {
            "default": {"fields": ["id", "created", "currency", "unit_amount", "starts_on"]},
        }

    def __str__(self):
        return f"PlanPrice({self.pk})"
