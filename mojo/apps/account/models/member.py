import json
from django.db import models, router, transaction
from mojo.models import MojoModel
from mojo import errors as merrors
from mojo.helpers.settings import settings
from mojo.helpers import dates, logit
from mojo.helpers.perms import implied_perms


def _valid_protection_requirement(value):
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set)):
        return bool(value) and all(
            isinstance(item, str) and item.strip() for item in value)
    return False


def parse_member_perms_protection(value):
    """Return one MEMBER_PERMS_PROTECTION source as a dict, or None if malformed.

    None and a blank (empty or whitespace-only) string are "nothing configured"
    and return {}. Accepted: a dict, or a string holding a JSON object, whose
    keys are non-empty strings and whose values are a non-empty string or a
    non-empty list/tuple/set of non-empty strings. A tuple is returned as a
    list — has_permission reads only a list or set as "any of".
    """
    if value is None:
        return {}
    if isinstance(value, str):
        if not value.strip():
            return {}
        try:
            value = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return None
    if not isinstance(value, dict):
        return None
    parsed = {}
    for perm, requirement in value.items():
        if not isinstance(perm, str) or not perm.strip():
            return None
        if not _valid_protection_requirement(requirement):
            return None
        parsed[perm] = list(requirement) if isinstance(requirement, tuple) else requirement
    return parsed


def resolve_member_perms_protection(file_value, db_value):
    """Merge the settings-file map over the platform-wide Setting row.

    The file is the floor: it wins for every permission it names, so a row can
    add protected permissions but never remove or loosen one. Returns None
    when either source is malformed — the caller refuses rather than reading
    an unreadable map as empty.
    """
    file_map = parse_member_perms_protection(file_value)
    db_map = parse_member_perms_protection(db_value)
    if file_map is None or db_map is None:
        return None
    return {**db_map, **file_map}


def _member_perms_protection():
    # Read the two sources separately — settings.get would return a DB row
    # WHOLESALE in place of the file value. No kind= on the file read, so a
    # wrong type is seen as malformed rather than coerced to {}.
    from mojo.apps.account.models.setting import Setting
    return resolve_member_perms_protection(
        settings.get_static("MEMBER_PERMS_PROTECTION", None),
        Setting.resolve("MEMBER_PERMS_PROTECTION"))


def _log_malformed_member_protection():
    logit.error(
        "MEMBER_PERMS_PROTECTION is malformed; refusing member-level "
        "permission changes until it is fixed")


def _key_meets_map(request, perm):
    """May this group key give `perm`, as far as MEMBER_PERMS_PROTECTION goes?

    It must itself hold what the map asks. A key never meets a `sys.` one.
    """
    protection = _member_perms_protection()
    if protection is None:
        _log_malformed_member_protection()
        return False
    return perm not in protection or request.user.has_permission(protection[perm])


def _user_last_activity_freq():
    return settings.get("USER_LAST_ACTIVITY_FREQ", 300)


def _metrics_timezone():
    return settings.get("METRICS_TIMEZONE", "America/Los_Angeles")


def _metrics_track_user_activity():
    return settings.get("METRICS_TRACK_USER_ACTIVITY", False)


# GroupMember.invite_status while the invited person has not answered.
INVITE_PENDING = "pending"
# They said no. Kept apart from "", an ordinary inactive member, or a manager
# could read their details and switch them on.
INVITE_DECLINED = "declined"
UNACCEPTED_INVITES = (INVITE_PENDING, INVITE_DECLINED)


class GroupMember(models.Model, MojoModel):
    """
    A member of a group
    """
    created = models.DateTimeField(auto_now_add=True, editable=False)
    modified = models.DateTimeField(auto_now=True, db_index=True)
    last_activity = models.DateTimeField(default=None, null=True, db_index=True)

    user = models.ForeignKey(
        "account.User",related_name="members",
        on_delete=models.CASCADE)
    group = models.ForeignKey(
        "account.Group", related_name="members",
        on_delete=models.CASCADE)
    is_active = models.BooleanField(default=True, db_index=True)
    # "pending" while an invite waits for the person to accept it, "declined"
    # once they refuse (#8764): the row is inactive, so it grants nothing. ""
    # for every other row. Never written by a REST save.
    invite_status = models.CharField(max_length=16, blank=True, default="", db_index=True)
    # JSON-based permissions field
    permissions = models.JSONField(default=dict, blank=True)
    # JSON-based metadata field
    metadata = models.JSONField(default=dict, blank=True)

    class RestMeta:
        VIEW_PERMS = ["view_members", "view_groups", "manage_groups", "manage_group", "groups"]
        SAVE_PERMS = ["manage_groups", "manage_group", "groups"]
        SEARCH_FIELDS = ["user__username", "user__email", "user__display_name"]
        # The walks a tenant manager's Members page filters by (#8680): what
        # the member graphs already show. Phone is deliberately not one.
        FILTER_RELATED = ["user__username", "user__email", "user__display_name", "group__name"]
        POST_SAVE_ACTIONS = ['resend_invite']
        NO_SAVE_FIELDS = ["invite_status"]
        CREATED_BY_OWNER_FIELD = 'created_by'  # we do this to protect user
        GRAPHS = {
            "default": {
                "fields": [
                    'id',
                    'created',
                    'modified',
                    'is_active',
                    'permissions',
                    'metadata'
                ],
                "graphs": {
                    "user": "default",
                    "group": "basic"
                }
            },
            # What a manager sees of an invite nobody accepted yet: never the
            # person (#8764).
            "pending": {
                "fields": ['id', 'created', 'is_active', 'invite_status'],
                "graphs": {
                    "group": "basic"
                }
            }
        }

    def __str__(self):
        return f"{self.user.username}@{self.group.name}"

    # The columns a save compares with the stored row (see _merge_stored).
    _TRACKED = ("group_id", "is_active", "invite_status", "permissions")

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._remember_loaded()
        return instance

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        if fields is not None:
            fields = list(fields)
        super().refresh_from_db(using=using, fields=fields, **kwargs)
        self._remember_loaded(fields)

    def _remember_loaded(self, fields=None):
        """Note what this copy knows to be stored, for the named fields or all.
        A deferred column is left out until it is read."""
        loaded = dict(self.__dict__.get("_loaded", {}))
        for name in self._TRACKED:
            if name not in self.__dict__ or not (
                    fields is None or name in fields
                    or (name == "group_id" and "group" in fields)):
                continue
            value = self.__dict__[name]
            loaded[name] = dict(value) if isinstance(value, dict) else value
        self._loaded = loaded

    def _changed_here(self, name):
        """True when this copy, not another one, changed the column."""
        if name not in self.__dict__:
            return False
        loaded = self.__dict__.get("_loaded", {})
        return name not in loaded or loaded[name] != self.__dict__[name]

    def _merge_stored(self, stored, update_fields):
        """Bring this copy up to date with the locked row before it is written,
        so an older copy never undoes an answer to an invite (#8764).

        invite_status always stays as stored: only invite, accept, decline and
        join change it, on the locked row (_save_invite). is_active and
        permissions keep only what this copy itself changed.
        """
        def writes(*names):
            return update_fields is None or bool(set(names).intersection(update_fields))

        loaded = self.__dict__.get("_loaded", {})
        unaccepted = stored["invite_status"] in UNACCEPTED_INVITES
        answered = any(name in loaded and loaded[name] != stored[name]
                       for name in ("is_active", "invite_status"))
        moves = writes("group", "group_id") and "group_id" in self.__dict__ \
            and self.group_id != stored["group_id"]
        if moves:
            # The person was asked about one group only.
            if self.__dict__.get("_rest_defer_save", False) and (
                    unaccepted or loaded.get("invite_status") in UNACCEPTED_INVITES):
                raise merrors.ValueException(
                    "an invite nobody accepted cannot be moved to another group; "
                    "revoke it and invite the person to the other group")
            if answered:
                raise merrors.ValueException(
                    "this membership changed while it was being moved; load it again")
        if writes("is_active"):
            if not self._changed_here("is_active"):
                self.is_active = stored["is_active"]
            elif self.is_active and unaccepted:
                raise merrors.PermissionDeniedException(
                    reason="only the invited person can accept an invite",
                    model_name=type(self).__name__,
                    branch="member_invite_pending",
                )
        if writes("invite_status"):
            self.invite_status = stored["invite_status"]
        # A move was judged on the permissions this copy holds, so it takes
        # exactly those along.
        if writes("permissions") and not moves:
            self._merge_stored_permissions(stored["permissions"], loaded)

    def _merge_stored_permissions(self, stored, loaded):
        before, mine = loaded.get("permissions"), self.__dict__.get("permissions")
        if before == stored or not all(isinstance(v, dict) for v in (before, mine, stored)):
            return
        merged = {k: v for k, v in stored.items() if k not in before or k in mine}
        merged.update({k: v for k, v in mine.items() if k not in before or before[k] != v})
        self.permissions = merged

    def _save_invite(self, fields=None):
        """Write a decision on an invite. Only for a row read under its lock."""
        self._deciding_invite = True
        try:
            self.save(update_fields=fields)
        finally:
            self.__dict__.pop("_deciding_invite", None)

    def save(self, *args, **kwargs):
        """Commit the member and synchronous signal cleanup together.

        An existing row is locked from here to the write, and what is written
        is decided from what is stored now (_merge_stored).
        """
        # Match Django's write routing, including the legacy positional using
        # argument, and pin super().save to that same connection.
        using = kwargs.get("using") or (args[2] if len(args) > 2 else None)
        using = using or router.db_for_write(type(self), instance=self)
        if len(args) > 2:
            args = (*args[:2], using, *args[3:])
        else:
            kwargs["using"] = using
        # Django accepts any iterable for update_fields and saves nothing for an
        # empty one, so keep None apart from empty and read a one-shot iterable
        # once, handing Django the same list in the same keyword/positional slot.
        # Like Django's _parse_save_params, a positional value wins over a
        # keyword left at its default; a non-default keyword with it raises there.
        positional = len(args) > 3 and kwargs.get("update_fields") is None
        update_fields = args[3] if positional else kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = list(update_fields)
            if positional:
                args = (*args[:3], update_fields, *args[4:])
            else:
                kwargs["update_fields"] = update_fields
        audit = update_fields is None or "permissions" in update_fields
        # touch() writes only last_activity, so it takes no lock.
        guarded = update_fields is None or bool(
            {"group", *self._TRACKED}.intersection(update_fields))
        with transaction.atomic(using=using):
            stored = self._stored_row(using) if guarded else None
            if stored is not None and not self.__dict__.get("_deciding_invite", False):
                self._merge_stored(stored, update_fields)
            result = super().save(*args, **kwargs)
            if audit:
                # set_permissions and server code edit self.permissions in
                # place, so "before" is the stored value, not the loaded one.
                before = stored["permissions"] if stored is not None else {}
                self._log_permissions_change(before if isinstance(before, dict) else {})
        self._remember_loaded(update_fields)
        return result

    def _stored_row(self, using):
        """The tracked columns as committed, with the row locked. None for a
        new row."""
        if self.pk is None:
            return None
        stored = (GroupMember.objects.using(using).select_for_update()
                  .filter(pk=self.pk).values(*self._TRACKED).first())
        if stored is None and not self._state.adding:
            # Django would insert it again: a revoked invite must stay revoked.
            raise merrors.ValueException("this membership no longer exists")
        return stored

    def _log_permissions_change(self, before):
        """Write one member:permissions_changed record when a grant changed.

        Only names and true/false are recorded, never the stored values. The
        body is encoded here: Log.logit turns nested booleans into strings.
        """
        after = self.permissions if isinstance(self.permissions, dict) else {}
        before = {k: True for k, v in before.items() if v}
        after = {k: True for k, v in after.items() if v}
        added = sorted(set(after) - set(before))
        removed = sorted(set(before) - set(after))
        if not added and not removed:
            return
        body = {
            "member_id": self.pk,
            "user_id": self.user_id,
            "username": self.user.username,
            "group_id": self.group_id,
            "added": added,
            "removed": removed,
            "before": dict(sorted(before.items())),
            "after": dict(sorted(after.items())),
        }
        if self.active_request is None:
            body["actor"] = "system"
        self.log(json.dumps(body, indent=4), kind="member:permissions_changed")

    @property
    def is_unaccepted_invite(self):
        """True while the person has not agreed to be a member."""
        return self.invite_status in UNACCEPTED_INVITES

    def _hides_person_from(self, request):
        """An open invite shows its person only to that person and to a viewer
        with the platform account view (#8764)."""
        from mojo.apps.account.models import User
        from mojo.helpers.request import is_key_backed_session, is_request_user
        if not self.is_unaccepted_invite or User.rest_viewer_has_account_view(request):
            return False
        # An ApiKey can share a pk with a User, so check the kind first.
        return not (is_request_user(request) and not is_key_backed_session(request)
                    and request.user.pk == self.user_id)

    @classmethod
    def on_rest_list_filter(cls, request, queryset):
        """Leave open invites out for anyone without the account view, before
        the count, aggregates and exports are taken (#8764)."""
        from mojo.apps.account.models import User
        queryset = super().on_rest_list_filter(request, queryset)
        if not User.rest_viewer_has_account_view(request):
            queryset = queryset.exclude(invite_status__in=UNACCEPTED_INVITES)
        return queryset

    def on_rest_get(self, request, graph="default"):
        if self._hides_person_from(request):
            # Whatever `graph` the caller asked for.
            from mojo.serializers import get_serializer_manager
            return get_serializer_manager().get_serializer(
                self, graph="pending").to_response(request)
        return super().on_rest_get(request, graph=graph)

    @classmethod
    def on_rest_handle_delete(cls, request, instance):
        """Deleting an open invite revokes it. Real memberships still cannot be
        deleted over REST (no CAN_DELETE); they are switched off."""
        with transaction.atomic():
            # The person may have answered since `instance` was read.
            row = cls.objects.select_for_update().filter(pk=instance.pk).first()
            if row is not None and row.is_unaccepted_invite:
                cls.rest_check_permission_or_raise(
                    request, ["DELETE_PERMS", "SAVE_PERMS", "VIEW_PERMS"], row)
                return row.on_rest_delete(request)
        return super().on_rest_handle_delete(request, row or instance)

    @classmethod
    def lock_person_rows(cls, user_id, group_id):
        """Every row the person has in the group, oldest first, locked until
        the caller's transaction ends (#8764).

        The person's User row is locked first, so decisions about one person
        run one at a time even when there is no row to lock yet. Account setup
        locks in the same order. The rows are read after that lock, so they
        include what the previous decision left.
        """
        from mojo.apps.account.models import User
        from mojo.apps.account.services import group_hierarchy
        if group_hierarchy.lock_rows(
                User.objects.filter(pk=user_id)).values_list("pk", flat=True).first() is None:
            raise merrors.ValueException("this person's account no longer exists")
        return list(cls.objects.select_for_update()
                    .filter(user_id=user_id, group_id=group_id).order_by("id"))

    @staticmethod
    def deciding_row(rows):
        """The one row that counts when a person has several: an active one,
        else the newest pending, declined, then ordinary inactive one."""
        def rank(row):
            return (row.is_active, row.invite_status == INVITE_PENDING,
                    row.invite_status == INVITE_DECLINED, row.pk)
        return max(rows, key=rank, default=None)

    @classmethod
    def remove_other_invites(cls, rows, keep):
        """Delete the pending and declined rows in `rows` except `keep`. Only
        for locked rows. An ordinary row is never deleted."""
        for row in rows:
            if row.pk == keep.pk or not row.is_unaccepted_invite:
                continue
            row.log(json.dumps({
                "member_id": row.pk, "user_id": row.user_id, "group_id": row.group_id,
                "invite_status": row.invite_status, "kept_member_id": keep.pk,
            }, indent=4), kind="member:invite_removed")
            cls.objects.filter(pk=row.pk).delete()

    def _settle_invite(self, now, kind):
        """Move this invite to status `now`; "" makes the person a member.
        Only for a row read under its lock."""
        fields = ["is_active", "invite_status", "modified"]
        if self.invite_status == INVITE_DECLINED:
            # They refused that offer, and what it granted with it.
            self.permissions = {}
            fields.append("permissions")
        self.is_active = now == ""
        self.invite_status = now
        self._save_invite(fields)
        self.log(json.dumps({
            "member_id": self.pk, "user_id": self.user_id, "group_id": self.group_id,
        }, indent=4), kind=kind)

    @classmethod
    def answer_invite(cls, user_id, group_id, accept):
        """The person answers their newest pending invite to the group; any
        other open invite to it goes. Returns the row that now counts, or None
        when no invite is pending. Someone who is already an active member
        keeps that membership as it is, whatever they answer."""
        with transaction.atomic():
            rows = cls.lock_person_rows(user_id, group_id)
            if not any(row.invite_status == INVITE_PENDING for row in rows):
                return None
            row = cls.deciding_row(rows)
            if not row.is_active:
                if accept:
                    row._settle_invite("", "member:invite_accepted")
                else:
                    row._settle_invite(INVITE_DECLINED, "member:invite_declined")
            cls.remove_other_invites(rows, keep=row)
        return row

    def _answer(self, accept):
        row = GroupMember.answer_invite(self.user_id, self.group_id, accept)
        if row is not None and row.pk == self.pk:
            fields = ["is_active", "invite_status", "modified"]
            for name in fields:
                setattr(self, name, getattr(row, name))
            self._remember_loaded(fields)
        return row is not None

    def accept_invite(self):
        """The person agreed to this group's invite. See answer_invite."""
        return self._answer(True)

    def decline_invite(self):
        """The person refused: they stay hidden from managers. See answer_invite."""
        return self._answer(False)

    @classmethod
    def accept_pending_for_new_account(cls, user):
        """Finishing the emailed account setup accepts the invites that asked
        for it. Only for an account that has never signed in; call it before
        the sign-in is recorded (#8764)."""
        from mojo.apps.account.models import User
        from mojo.apps.account.services import group_hierarchy
        with transaction.atomic():
            # `user` may be an older copy: the person may have signed in, and
            # been invited again, since it was read. Locked until every invite
            # is settled, so neither can happen in between.
            stored = group_hierarchy.lock_rows(
                User.objects.filter(pk=user.pk)).values_list("pk", "last_login").first()
            if stored is None or stored[1] is not None:
                return
            for member in cls.objects.filter(
                    user_id=user.pk, invite_status=INVITE_PENDING).order_by("id"):
                member.accept_invite()

    @classmethod
    def join(cls, user, group):
        """A person joins `group` by their own action. Accepts a pending invite
        to it. After a decline they join without the permissions they refused.
        An inactive row that is no invite stays inactive.

        Returns (member, joined). `joined` is True only when this call made
        them a member.
        """
        with transaction.atomic():
            rows = cls.lock_person_rows(user.pk, group.pk)
            row = cls.deciding_row(rows)
            if row is None:
                return cls.objects.create(user=user, group=group), True
            joined = row.is_unaccepted_invite and not row.is_active
            if joined:
                row._settle_invite("", "member:invite_accepted"
                                   if row.invite_status == INVITE_PENDING
                                   else "member:joined_after_decline")
            cls.remove_other_invites(rows, keep=row)
        return row, joined

    def on_rest_save(self, request, data_dict):
        """Remember the row as the request found it (#12924).

        The person and move rules compare the stored group and person with
        the final ones, not changed_fields: `group` and `group_id` both record
        under "group", so a second alias would overwrite the original value.
        set_permissions hands its grant to on_rest_pre_save while this runs,
        so it is judged after the move check and written by the framework's
        one save: nothing is written before every check has passed.
        """
        self._rest_started_new = self.pk is None
        self._rest_from_group_id = self.group_id
        self._rest_from_user_id = self.user_id
        self._rest_defer_save = True
        try:
            return super().on_rest_save(request, data_dict)
        finally:
            for name in ("_rest_started_new", "_rest_from_group_id",
                         "_rest_from_user_id", "_rest_defer_save",
                         "_rest_pending_permissions"):
                self.__dict__.pop(name, None)

    def on_rest_pre_save(self, changed_fields, created):
        """REST-only membership rules (#12924). Server code is not guarded.

        By the time this runs a group move has already passed the framework's
        SAVE check on the destination (MojoModel._rest_check_group_move).
        The invite rules are in _merge_stored, decided on the locked row.
        """
        if self.__dict__.get("_rest_started_new", created):
            self._reject_create_outside_request_group()
        elif self.user_id != self.__dict__.get("_rest_from_user_id", self.user_id):
            raise merrors.ValueException("a membership's person cannot be changed")
        elif self.group_id != self.__dict__.get("_rest_from_group_id", self.group_id):
            self._check_move_permissions()
        # The body's `permissions`, judged against the final group now that
        # any move has passed its own check.
        if "_rest_pending_permissions" in self.__dict__:
            self._apply_permissions(self.__dict__.pop("_rest_pending_permissions"), save=False)

    def on_rest_saved(self, changed_fields, created):
        # Logged after the write, so a failed save leaves no move record.
        if self.__dict__.get("_rest_started_new", created):
            return
        from_group_id = self.__dict__.get("_rest_from_group_id", self.group_id)
        if self.group_id != from_group_id:
            self._log_group_move(from_group_id)

    def _reject_create_outside_request_group(self):
        """A REST create authorized through a group lands in that group.

        The create permission check runs against request.group, but the body
        can name another group that is attached after only a VIEW check. When
        request.group is None the check already required the platform-wide
        permission, so the row may land anywhere. Same rule as Setting.
        """
        request = self.active_request
        if request is None:
            return
        group = getattr(request, "group", None)
        if group is not None and self.group_id != group.pk:
            raise merrors.PermissionDeniedException(
                reason="a membership is created in the group the request names",
                model_name=type(self).__name__,
                branch="member_create_outside_request_group",
            )

    def _check_move_permissions(self):
        """A moved member takes their permissions along. The framework has
        already checked manage rights in the new group, which is enough for
        ordinary permissions. A protected one must be one the requester may
        give there. Same rule as ApiKey.
        """
        from mojo.helpers.request import is_key_backed_session, is_override_user_session
        request = self.active_request
        if request is None:
            return
        protection = _member_perms_protection()
        stored = self.permissions if isinstance(self.permissions, dict) else {}
        held = [perm for perm, value in stored.items()
                if value and (protection is None or perm in protection)]
        if is_key_backed_session(request) and not is_override_user_session(request):
            # The key's own permissions count, also without manage_groups.
            allowed = all(_key_meets_map(request, perm) for perm in held)
        else:
            allowed = all(self.can_change_permission(perm, True, request) for perm in held)
        if not allowed:
            raise merrors.PermissionDeniedException(
                reason="moving this member needs the right to give their protected "
                       "permissions in the new group",
                model_name=type(self).__name__,
                branch="member_move_permissions",
            )

    def _log_group_move(self, from_group):
        """One member:moved record for an allowed REST move."""
        request = self.active_request
        actor = getattr(request, "user", None) if request is not None else None
        body = {
            "member_id": self.pk,
            "user_id": self.user_id,
            "from_group_id": getattr(from_group, "pk", from_group),
            "to_group_id": self.group_id,
            "actor_id": getattr(actor, "pk", None),
        }
        self.log(json.dumps(body, indent=4), kind="member:moved")

    @property
    def username(self):
        return self.user.username

    @property
    def display_name(self):
        return self.user.display_name

    @property
    def email(self):
        return self.user.email

    def can_change_permission(self, perm, value, request):
        # The global short-circuit is skipped for a session that ASSUMES a
        # member (an override ApiKey, or any GroupScopedToken): request.user is
        # a real User there and this reads their untenanted platform-wide dict,
        # which would let tenant-page JS driving a staff visitor's token assign
        # member permissions inside the gated group. Authority falls through to
        # the requester's own member row. For a reference-mode or unlinked
        # ApiKey request.user IS the key, so this reads the key's own
        # group-bounded dict: enough for an ordinary permission. For one that
        # MEMBER_PERMS_PROTECTION names, the key must hold what the map asks,
        # like a member. No such session meets a `sys.` requirement: has_permission
        # refuses it.
        from mojo.helpers.request import is_key_backed_session, is_override_user_session
        if not is_override_user_session(request) and request.user.has_permission(
                ["manage_groups", "manage_users"]):
            return not is_key_backed_session(request) or _key_meets_map(request, perm)
        req_member = self.group.get_member_for_user(request.user, check_parents=True)
        if req_member is not None:
            member_perms_protection = _member_perms_protection()
            if member_perms_protection is None:
                # Nobody knows which permissions were meant to be protected, so
                # refuse every member-level change. Global managers returned
                # above and can repair the setting.
                _log_malformed_member_protection()
                return False
            if perm in member_perms_protection:
                return req_member.has_permission(member_perms_protection[perm])
            return req_member.has_permission(["manage_group", "manage_members", "manage_users", "manage_groups"])
        return False

    def set_permissions(self, value):
            if not isinstance(value, dict):
                return
            if self.__dict__.get("_rest_defer_save", False):
                # A REST save: the grant is judged and applied in
                # on_rest_pre_save, after the framework's move check, so the
                # move decision and its incident do not depend on whether
                # `group` or `permissions` came first in the body (#12924).
                self._rest_pending_permissions = value
                return
            self._apply_permissions(value, save=True)

    def _apply_permissions(self, value, save):
            """Judge and apply a permissions dict; save once when asked."""
            current = self.permissions if isinstance(self.permissions, dict) else {}
            changed = False
            for perm, perm_value in value.items():
                # A no-op needs no authority — same rule as ApiKey.set_permissions.
                # The admin UI submits the ENTIRE permission switch catalog on
                # every save, so a protected perm the admin never touched rides
                # along as False on writes that have nothing to do with it.
                # Gating that would 403 the whole save the moment
                # MEMBER_PERMS_PROTECTION is populated — turning an attempt to
                # HARDEN member permissions into an outage for every group admin.
                #
                # Read-only: never normalize the column before the gate, or an
                # all-no-op payload could wipe it unauthorized (the bug this
                # pattern already caused once on ApiKey).
                #
                # REVOKING a protected perm still requires the authority to
                # grant it, so this is not a downgrade loophole.
                stored = current.get(perm, False)
                if (stored == perm_value) if bool(perm_value) else not bool(stored):
                    continue
                if not self.can_change_permission(perm, perm_value, self.active_request):
                    raise merrors.PermissionDeniedException()
                if bool(perm_value):
                    self.add_permission(perm, commit=False)
                else:
                    self.remove_permission(perm, commit=False)
                changed = True
            # One save per request: one audit record holding the whole diff,
            # and a refusal above leaves nothing saved (#10293). Inside a REST
            # save the framework's own save writes it, after every check
            # (move, person, create group), so a refused request writes
            # nothing (#12924).
            if changed and save:
                self.save()

    def has_permission(self, perm_key):
        """
        Check if user has a specific permission—supports system-level permissions via 'sys.' prefix.
        If perm_key starts with 'sys.', only the user-level permission is checked,
        and only for a person who signed in: never in a request made with a key or
        group token, whoever it acts as.
        Otherwise, checks group-member-level permission as before.

        Membership tiers: "member" is satisfied by ANY member row (the view
        tier). "full_member" is the write tier — a member row not marked
        guest. The marker is permissions["guest"] (truthy = guest), set and
        cleared via add_permission("guest") / remove_permission("guest")
        under the can_change_permission gate. "full_member" is derived from
        the marker alone — a stored permissions["full_member"] key is
        ignored on member rows. Marking guest does NOT strip or freeze the
        row's other grants: demoting a manager means removing their
        manage-level perms AND setting the marker.
        """
        # Support lists and sets for "OR" logic
        if isinstance(perm_key, (list, set)):
            for pk in perm_key:
                if self.has_permission(pk):
                    return True
            return False

        # System-level: only check user permission
        SYS_PREFIX = "sys."
        if isinstance(perm_key, str) and perm_key.startswith(SYS_PREFIX):
            from mojo.helpers.request import is_key_backed_session
            if is_key_backed_session(self.active_request):
                return False
            bare_perm = perm_key[len(SYS_PREFIX):]
            return self.user.has_permission(bare_perm)

        if perm_key in ["all", "authenticated", "member"]:
            return True
        # Derived from the guest marker only — must precede the stored-dict
        # lookup so a stored "full_member" key can never grant the write tier.
        if perm_key == "full_member":
            return not bool(self.permissions.get("guest", False))
        # Bare domain terms ("groups") satisfy their view_/manage_ forms —
        # one-directional; see mojo.helpers.perms.
        return any(bool(self.permissions.get(pk, False)) for pk in implied_perms(perm_key))

    def add_permission(self, perm_key, value=True, commit=True):
        """Dynamically add a permission."""
        if isinstance(perm_key, (list, set)):
            for pk in perm_key:
                self.add_permission(pk, value, commit=False)
        else:
            self.permissions[perm_key] = value
        if commit:
            self.save()

    def remove_permission(self, perm_key, commit=True):
        """Remove a permission."""
        if perm_key in self.permissions:
            del self.permissions[perm_key]
            if commit:
                self.save()

    def touch(self):
        from mojo.apps import metrics
        # can't subtract offset-naive and offset-aware datetimes
        if self.last_activity is None or dates.has_time_elsapsed(self.last_activity, seconds=_user_last_activity_freq()):
            if self.last_activity and not dates.is_today(self.last_activity, _metrics_timezone()):
                metrics.record(
                    "member_activity_day",
                    min_granularity="days",
                    account=f"group-{self.group.pk}"
                )
            self.last_activity = dates.utcnow()
            self.save(update_fields=['last_activity'])
        if _metrics_track_user_activity():
            metrics.record(f"member_activity:{self.pk}", category="member", min_granularity="minutes")

    def on_action_resend_invite(self, value):
        # Only someone who can still act on the email: a pending invite, or an
        # account that was never set up.
        if self.invite_status != INVITE_PENDING and self.user.last_login is not None:
            raise merrors.ValueException("There is no pending invite to resend")
        self.send_invite()
        return {'status': True }

    def send_invite(self, context=None):
        # User has never logged in — send account-setup invite with token link.
        if self.user.last_login is None:
            self.user.send_invite(group=self.group)
            return {'status': True}
        if context is None:
            context = {}
        context['group'] = self.group.to_dict("basic")
        # Where to sign in and answer. No token: accepting needs a sign-in.
        from mojo.apps.account.utils.webapp_url import get_webapp_base_url
        context['webapp_url'] = get_webapp_base_url(user=self.user, group=self.group)
        email_template = "group_invite"
        template_prefix = self.group.get_metadata_value('email_template')
        self.user.send_template_email(
            email_template, context=context,
            template_prefix=template_prefix)
        return {'status': True}
