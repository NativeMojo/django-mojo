"""
AWS cost endpoints

    GET /aws/costs                     - last month, this month so far, the
                                         month-end projection and every statement
    GET /aws/costs/statements/<month>  - one finished month, such as 2026-11

They serve saved numbers only. AWS charges for each cost request, so reading or
refreshing them never makes one; the daily job does.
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


@md.GET("costs/statements/<str:month>")
@md.requires_global_perms("manage_aws")
def on_aws_cost_statement(request, month):
    """
    Return one finished month's statement. Global `manage_aws` only.

    `statement` is null for a month that isn't saved, or isn't a month.
    """
    return {"status": True, "data": cost_service.statement(month)}
