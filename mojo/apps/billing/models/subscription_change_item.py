from django.db import models
from django.db.models import F, Q

from mojo.models import MojoModel
from .revisioned import MONEY

STATES = [("unpaid", "Waits for payment"), ("waiting", "Waits for its day"),
          ("started", "Started"), ("canceled", "Canceled")]
KEPT = ("waiting", "started")


class SubscriptionChangeItem(models.Model, MojoModel):
    """What a change does to one subscription: the terms it had, and those it gets.

    `starts_on` is the day the service changes, and `bills_from` the first day billed as an
    ordinary period on the new terms. Without a `bills_from` it changes no terms: it `ends`
    the subscription, whose end was `old_ends_on` before, or it only took the place of
    another change.

    What a dearer plan costs until `bills_from` is worked out once, and kept here: the
    charge for `charge_start` up to `charge_end`, a part of the `charge_days` of the whole
    month or year, from the price of one before and after.
    `bills_on` is the day it goes on an invoice, and empty once it did, or when it never
    does. `credits` is what a lower plan gave back: from which `line`, or from which
    earlier `item` whose charge was not billed yet.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    change = models.ForeignKey("billing.SubscriptionChange", on_delete=models.PROTECT,
                               related_name="items")
    subscription = models.ForeignKey("billing.Subscription", on_delete=models.PROTECT,
                                     related_name="changes")
    state = models.CharField(max_length=8, choices=STATES, default="waiting", db_index=True)
    old_plan = models.ForeignKey("billing.Plan", on_delete=models.PROTECT, related_name="+")
    old_quantity = models.PositiveIntegerField()
    old_custom_unit_amount = models.BigIntegerField(null=True, blank=True, validators=MONEY)
    old_unit_amount = models.BigIntegerField(null=True, blank=True, validators=MONEY)
    plan = models.ForeignKey("billing.Plan", on_delete=models.PROTECT, related_name="+")
    quantity = models.PositiveIntegerField()
    custom_unit_amount = models.BigIntegerField(null=True, blank=True, validators=MONEY)
    unit_amount = models.BigIntegerField(null=True, blank=True, validators=MONEY)
    ends = models.BooleanField(default=False)
    old_ends_on = models.DateField(null=True, blank=True)
    starts_on = models.DateField(null=True, blank=True, db_index=True)
    bills_from = models.DateField(null=True, blank=True)
    charge_start = models.DateField(null=True, blank=True)
    charge_end = models.DateField(null=True, blank=True)
    charge_days = models.PositiveSmallIntegerField(null=True, blank=True)
    list_amount = models.BigIntegerField(default=0, validators=MONEY)
    discount_amount = models.BigIntegerField(default=0, validators=MONEY)
    net_amount = models.BigIntegerField(default=0, validators=MONEY)
    discounts = models.JSONField(blank=True, default=list)
    bills_on = models.DateField(null=True, blank=True, db_index=True)
    credits = models.JSONField(blank=True, default=list)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["subscription"], condition=Q(state="waiting"),
                                    name="billing_change_one_waiting"),
            models.UniqueConstraint(fields=["subscription"], condition=Q(state="unpaid"),
                                    name="billing_change_one_unpaid"),
            models.CheckConstraint(
                condition=Q(list_amount__gte=0, discount_amount__gte=0, net_amount__gte=0,
                            net_amount=F("list_amount") - F("discount_amount")),
                name="billing_change_net"),
        ]

    class RestMeta:
        GROUP_FIELD = "change__account__group"
        VIEW_PERMS = ["view_billing", "manage_billing"]
        CREATE_PERMS = ["manage_billing"]
        SAVE_PERMS = ["manage_billing"]
        CAN_CREATE = False
        CAN_UPDATE = False
        CAN_DELETE = False
        DENY_AI = True
        POST_SAVE_ACTIONS = []
        SEARCH_FIELDS = ["subscription__reference"]
        NO_SAVE_FIELDS = ["modified", "change", "subscription", "state", "old_plan", "old_quantity",
                          "old_custom_unit_amount", "old_unit_amount", "plan", "quantity",
                          "custom_unit_amount", "unit_amount", "ends", "old_ends_on", "starts_on", "bills_from",
                          "charge_start", "charge_end", "charge_days", "list_amount", "discount_amount",
                          "net_amount", "discounts", "bills_on", "credits", "lines"]
        GRAPHS = {"default": {"fields": [
            "id", "change_id", "subscription_id", "state", "old_plan_id", "old_quantity",
            "old_custom_unit_amount", "plan_id", "quantity", "custom_unit_amount", "ends",
            "starts_on", "bills_from", "net_amount", "bills_on"]}}

    def is_switch(self):
        """From monthly to yearly, or back."""
        return self.old_plan.interval != self.plan.interval

    def counts_anew(self):
        """Its periods run from `bills_from`, and not from the day the subscription began."""
        return self.is_switch() or (self.old_plan.calendar_month and not self.plan.calendar_month)

    def is_new(self):
        """It gives other terms than there were."""
        return (self.old_plan_id, self.old_quantity, self.old_custom_unit_amount) != (
            self.plan_id, self.quantity, self.custom_unit_amount)

    def __str__(self):
        return f"SubscriptionChangeItem({self.pk})"
