from mojo import decorators as md
from mojo import errors as merrors
from mojo.apps.account.models import Group, GroupMember
from mojo.apps.account.models.member import INVITE_PENDING
from mojo.helpers.request import (
    identity_allows_group, is_key_backed_session, is_override_user_session, is_request_user)


@md.URL('group')
@md.URL('group/<int:pk>')
@md.uses_model_security(Group)
def on_group(request, pk=None):
    return Group.on_rest_request(request, pk)


@md.GET('group/uuid/<str:uuid>')
@md.uses_model_security(Group)
def on_group_by_uuid(request, uuid=None):
    """Look up a Group by its uuid and delegate to the standard REST detail
    pipeline. Permission gating is identical to `GET /api/group/<int:pk>` —
    the same RestMeta VIEW_PERMS check runs inside on_rest_request.

    Returns 404 when no group matches the uuid (matches the framework's
    standard not-found behavior for detail lookups).
    """
    group = Group.objects.filter(uuid=(uuid or "").strip()).first()
    if group is None:
        raise merrors.PermissionDeniedException("Group not found", 404, 404)
    return Group.on_rest_request(request, group.pk)


@md.URL('group/member')
@md.URL('group/member/<int:pk>')
@md.uses_model_security(GroupMember)
def on_group_member(request, pk=None):
    return GroupMember.on_rest_request(request, pk)


@md.POST('group/member/invite')
@md.requires_auth()
@md.requires_params('email', 'group')
@md.custom_security("securted by group security")
def on_group_invite_member(request):
    # An unauthenticated caller is rejected by @md.requires_auth() above (clean
    # 403) before reaching here. Guard a missing/unresolved group too: the
    # dispatcher resolves a client-supplied `group` via Group.get_active(), so an
    # inactive or nonexistent id leaves request.group None — fail closed with a
    # generic 403 (no inactive-vs-nonexistent oracle) rather than AttributeError.
    if request.group is None:
        raise merrors.PermissionDeniedException(
            reason="permission denied: Group",
            model_name="Group",
            branch="group_invite_unknown_group",
            event_type="user_permission_denied",
        )
    perms = ["manage_users", "manage_members", "manage_group", "manage_groups"]
    # check_user is the untenanted GLOBAL permission dict —
    # Group.user_has_permission starts with `if check_user and
    # user.has_permission(perms)`. For a confined credential that assumes a
    # member (an override ApiKey, or any group token) that read has no tenant
    # bound: a staff visitor's group token would otherwise be able to invite
    # members into the gated group straight from tenant-page JS. Authority has
    # to come from the member row IN THIS GROUP.
    _check_user = not is_override_user_session(request)
    if not request.group.user_has_permission(request.user, perms, _check_user):
        raise merrors.PermissionDeniedException()
    ms = request.group.invite(request.DATA.email)
    if "permissions" in request.DATA:
        # Route through set_permissions so can_change_permission /
        # MEMBER_PERMS_PROTECTION is enforced on the invite path too — a direct
        # on_rest_update_jsonfield write bypassed it (active_request resolves to
        # this request via the ACTIVE_REQUEST context var; set_permissions saves).
        ms.set_permissions(request.DATA.permissions)
    # The same reply for every email that is not already a member here: nothing
    # about the person, or whether they had an account (#8764).
    return {"status": True, "data": {
        "id": ms.pk, "status": "member" if ms.is_active else INVITE_PENDING}}


def _reject_invite_answer():
    # One answer for no invite, someone else's invite, an unknown group and a
    # caller that is not a person: it never says whether an invite exists.
    raise merrors.PermissionDeniedException(
        reason="permission denied: GroupMember",
        model_name="GroupMember",
        branch="group_invite_none",
        event_type="user_permission_denied",
    )


def _is_person(request):
    return is_request_user(request) and not is_key_backed_session(request)


def _own_pending_invite(request):
    """The signed-in person's pending invite to request.group, or a 403."""
    if not _is_person(request) or request.group is None:
        _reject_invite_answer()
    ms = GroupMember.objects.filter(
        user=request.user, group=request.group, invite_status=INVITE_PENDING).last()
    if ms is None:
        _reject_invite_answer()
    return ms


@md.GET('group/member/invites')
@md.requires_auth()
def on_group_member_invites(request):
    """The signed-in person's own pending invites."""
    if not _is_person(request):
        _reject_invite_answer()
    rows = GroupMember.objects.filter(
        user=request.user, invite_status=INVITE_PENDING).select_related("group").order_by("id")
    # An invite to a disabled group cannot be answered, so it is not offered.
    return {"status": True, "data": [
        {"id": ms.pk, "group": ms.group.to_dict("basic")}
        for ms in rows if ms.group.is_effectively_active()]}


@md.POST('group/member/invite/accept')
@md.requires_auth()
def on_group_invite_accept(request):
    ms = _own_pending_invite(request)
    if not ms.accept_invite():
        _reject_invite_answer()
    return {"status": True, "data": {"id": ms.pk, "status": "member"}}


@md.POST('group/member/invite/decline')
@md.requires_auth()
def on_group_invite_decline(request):
    ms = _own_pending_invite(request)
    if not ms.decline_invite():
        _reject_invite_answer()
    return {"status": True, "data": {"id": ms.pk, "status": "declined"}}


@md.POST('group/webhook_secret')
@md.requires_perms("manage_group", "manage_groups", "groups")
def on_group_webhook_secret(request):
    """Read or rotate the calling Group's webhook signing secret.

    Body shapes:
        {}              -> return the current secret; auto-mint on first call
        {"rotate": true} -> generate a new secret, return it (prior invalidated)

    The Group is taken from request.group (set by the dispatcher when the
    request includes a `group` parameter, or by ApiKey auth). Permission
    `manage_group` (or higher) on the calling user/api-key for that Group is
    required — same threshold as ApiKey CRUD.
    """
    group = getattr(request, "group", None)
    if group is None:
        raise merrors.PermissionDeniedException(
            reason="group required for webhook_secret",
            model_name="Group",
            branch="webhook_secret_missing_group",
            event_type="user_permission_denied",
        )
    if request.DATA.get("rotate") is True:
        info = group.rotate_webhook_secret()
    else:
        info = group.get_webhook_secret_info(auto_create=True)
    return {
        "status": True,
        "data": {
            "secret": info.value,
            "created_at": info.created_at,
            "last_rotated_at": info.last_rotated_at,
        },
    }


@md.GET('group/<int:pk>/member')
@md.requires_auth()
def on_group_me_member(request, pk=None):
    # SECURITY: active-only resolution (inactive == nonexistent, the DM-025
    # contract) and ONE raise site for every non-member outcome — nonexistent,
    # inactive, and not-a-member must be wire-indistinguishable (no existence
    # oracle). No touch until membership is confirmed, so probes cause no writes.
    #
    # A confined credential (ApiKey / GroupScopedToken) is additionally bound
    # to its own group: this endpoint authorizes against a caller-named group
    # with no model-security instance re-bind, so without the bound a token for
    # tenant A could read the visitor's member row — and its permissions — in
    # tenant B. Folded into the SAME raise site to keep the no-oracle contract.
    request.group = Group.get_active(pk)
    member = None
    if request.group is not None and identity_allows_group(request, request.group):
        member = request.group.get_member_for_user(request.user, check_parents=True)
    if member is None:
        raise merrors.PermissionDeniedException(
            reason="GET permission denied: GroupMember",
            model_name="GroupMember",
            branch="group_member_endpoint_denied",
            event_type="user_permission_denied",
        )
    request.group.touch()
    member.touch()
    return member.on_rest_get(request)
