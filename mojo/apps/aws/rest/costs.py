"""
AWS cost endpoint

    GET /aws/costs  - last month, this month so far and the month-end projection

Serves saved numbers only. AWS charges for each cost request, so reading or
refreshing this endpoint never makes one; the daily job does.
"""

from mojo import decorators as md
from mojo.apps.aws.services import costs as cost_service


@md.GET("costs")
@md.requires_global_perms("manage_aws")
def on_aws_costs(request):
    """
    Return the saved AWS costs. Global `manage_aws` only: a group's own grant
    never opens the installation's bill.

    `available` and `reason` live inside `data`. A missing number is null with
    a reason beside it, never zero.
    """
    return {"status": True, "data": cost_service.summary()}
