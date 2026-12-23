from django.db import models

from mojo.models import MojoModel


class AWSCostRead(models.Model, MojoModel):
    """One attempt to read this installation's AWS costs, failed ones included.

    AWS charges for each request, so these rows are also the record of what was
    spent asking. A failed read is only another row, so it can't disturb the
    numbers already saved. ``mojo.apps.aws.services.costs`` owns every field.
    """

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    # "daily" or "history". A history read fills older AWSCostMonth rows, so its
    # own `months` stays empty and it never stands in for a daily read.
    kind = models.CharField(max_length=8, default="daily", db_index=True)
    account_id = models.CharField(max_length=12, blank=True, default="")
    ok = models.BooleanField(default=False)
    reason = models.CharField(max_length=32, blank=True, default="")
    requests = models.PositiveSmallIntegerField(default=0)

    currency = models.CharField(max_length=3, blank=True, default="")
    # {"2026-12": {cost, credits, through, estimated, services: [{service, cost}]}}
    # with every amount as text, or None when it isn't known.
    months = models.JSONField(default=dict, blank=True)
    projected = models.DecimalField(
        max_digits=18, decimal_places=6, null=True, blank=True, default=None)
    projection_reason = models.CharField(max_length=32, blank=True, default="")

    class RestMeta:
        # GET /api/aws/costs is the only way in. The generic model tools,
        # the assistant's included, must not reach the account's costs.
        NO_REST = True
        VIEW_PERMS = ["manage_aws"]
