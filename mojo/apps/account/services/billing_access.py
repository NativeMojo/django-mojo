"""Who may grant billing permissions, and who may touch a billing login.

The rules are in docs/django_developer/billing/access.md. They live in code,
not settings, so a project or a database row cannot loosen them. Every place
that writes permissions or sign-in details calls in here.
"""
from mojo import errors as merrors
from mojo.helpers import logit
from mojo.helpers.perms import (
    APIKEY_BLOCKED_PERMS, CUSTOMER_BILLING_PERMS, STAFF_BILLING_PERMS)

# The account fields that decide who can sign in as a user.
LOGIN_FIELDS = frozenset((
    "email", "username", "phone_number", "password", "new_password",
    "is_email_verified", "is_phone_verified", "requires_mfa"))

MEMBER_MANAGER_PERMS = ["manage_group", "manage_members", "manage_users", "manage_groups"]


def is_superuser(actor):
    return bool(getattr(actor, "is_superuser", False))


def can_change_login(target, actor):
    """Whether `actor` may change how `target` signs in.

    Someone else's sign-in details are superuser-only when that person holds
    a staff billing permission. A superuser holds all of them. `actor` None
    is server code, which is trusted.
    """
    from mojo.helpers.request import is_signed_in_user
    if actor is None or is_superuser(actor):
        return True
    if is_signed_in_user(actor) and actor.pk == target.pk:
        return True
    return not target.has_permission(list(STAFF_BILLING_PERMS))


def require_login_change(target, actor):
    if can_change_login(target, actor):
        return
    raise merrors.PermissionDeniedException(
        "Only a superuser can change the sign-in details of this user",
        branch="user.billing_login_protected",
        event_type="edit_permission_denied")


def report_staff_change(target, actor, changes):
    """Log and report staff billing permissions that were granted or removed.

    `changes` maps each permission to its new true/false state. Never raises:
    the permission is already saved.
    """
    if not changes:
        return
    granted = sorted(name for name, held in changes.items() if held)
    removed = sorted(name for name, held in changes.items() if not held)
    text = (f"Staff billing permissions changed for user {target.pk} by user "
            f"{getattr(actor, 'pk', None)}: granted {granted}, removed {removed}")
    try:
        target.log(text, "permission:billing_changed")
        target.report_incident(text, "permission:billing_changed", level=8)
    except Exception:
        logit.exception("failed to report a staff billing permission change")


def can_grant_customer_permission(group, perm, request):
    """Whether this request may give a member of `group` a customer billing
    permission: a signed-in person who is global billing staff, or whose own
    direct membership manages members and already holds the same permission.
    A parent group's manager and a global user or group admin do not qualify.
    """
    from mojo.apps.account.services import person_session
    if perm not in CUSTOMER_BILLING_PERMS or group is None:
        return False
    if not person_session.is_person(request):
        return False
    if request.user.has_permission("manage_billing"):
        return True
    member = group.get_member_for_user(request.user, check_parents=False)
    return bool(member is not None
                and member.has_permission(MEMBER_MANAGER_PERMS)
                and member.has_permission(perm))


def held_customer_permissions(member):
    perms = member.permissions if isinstance(member.permissions, dict) else {}
    return [name for name in sorted(CUSTOMER_BILLING_PERMS) if perms.get(name)]


def refused_key_permissions(names):
    return sorted(set(names) & APIKEY_BLOCKED_PERMS)
