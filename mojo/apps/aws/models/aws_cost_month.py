from django.db import models

from mojo.models import MojoModel


class AWSCostMonth(models.Model, MojoModel):
    """What one finished month cost one AWS account. Kept for good.

    AWS only answers for about the last year, so this row is the statement once
    AWS has stopped offering the month. A month AWS had no number for has no
    row: ``cost`` is always known. ``mojo.apps.aws.services.costs`` owns every
    field.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    account_id = models.CharField(max_length=12)
    # "2026-11". A calendar month in UTC, and it sorts as text.
    month = models.CharField(max_length=7)

    currency = models.CharField(max_length=3, blank=True, default="")
    cost = models.DecimalField(max_digits=18, decimal_places=6)
    credits = models.DecimalField(max_digits=18, decimal_places=6)
    through = models.DateField()
    estimated = models.BooleanField(default=False)
    # [{service, cost}] before credits, largest first, with amounts as text.
    services = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["account_id", "month"], name="aws_cost_month_once"),
        ]

    class RestMeta:
        # The costs endpoints are the only way in, as for AWSCostRead.
        NO_REST = True
        VIEW_PERMS = ["manage_aws"]
