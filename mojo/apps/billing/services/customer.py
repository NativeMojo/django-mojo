"""What a signed-in customer may see and pay. Nothing in the request widens it."""
from django.db.models import Q

from mojo.helpers.request import is_key_backed_session, is_request_user, restricted_identity
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import BillingAccount, Invoice

VIEW = "view_account_billing"
PAY = "pay_account_billing"


def group_ids(request, perm):
    """Groups where this caller has `perm`: direct membership, or a key's own group."""
    identity = restricted_identity(request)
    if identity is not None and not identity.override_user:     # a group key as itself
        if not identity.has_permission(perm):
            return []
        return list(identity.get_groups(include_children=False).values_list("pk", flat=True))
    if not is_request_user(request):
        return []
    members = request.user.members.filter(
        is_active=True, group__in=request.user.get_groups(include_children=False))
    if identity is not None:                                    # a key acting as a member
        members = members.filter(group_id=identity.group_id)
    # The newest row wins, as in Group.get_member_for_user.
    latest = {member.group_id: member for member in members.order_by("id")}
    return [pk for pk, member in latest.items() if member.has_permission(perm)]


def accounts(request, perm):
    """A person may do everything on an account of their own."""
    found = Q(group_id__in=group_ids(request, perm))
    if is_request_user(request) and not is_key_backed_session(request):
        found |= Q(user_id=request.user.pk)
    return BillingAccount.objects.filter(found)


def find(rows, uuid):
    """The row, or the same not_found for an unknown, malformed or foreign uuid."""
    if isinstance(uuid, str) and len(uuid) == 32 and uuid.isascii() and uuid.isalnum():
        row = rows.filter(uuid=uuid).first()
        if row is not None:
            return row
    raise BillingError("not_found", "Not found")


def invoices(request, perm, account=None):
    """Numbered invoices only, which hides drafts and voided drafts."""
    mine = accounts(request, perm)
    if account is not None:
        mine = [find(mine, account)]
    return Invoice.objects.filter(account__in=mine, number__isnull=False)
