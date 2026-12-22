from django.contrib.auth.models import AbstractBaseUser, BaseUserManager
from django.db import models
from mojo.models import MojoModel, MojoSecrets, MojoAuthMixin
from mojo.helpers.settings import settings
from mojo import errors as merrors
from mojo.helpers import dates
from mojo.helpers import content_guard
from mojo.helpers import crypto
from mojo.helpers import logit
from mojo.helpers.perms import STAFF_BILLING_PERMS, implied_perms
from mojo.helpers.request import is_signed_in_user
from mojo.apps.account.utils.jwtoken import JWToken, new_session_id
from mojo.apps import metrics
from .device import UserDevice
from objict import objict
import datetime
import uuid

_USER_ADMIN = ["users", "manage_users"]
SYS_USER_PERMS_PROTECTION = {
    "manage_users": _USER_ADMIN,
    "manage_groups": _USER_ADMIN,
    "view_logs": _USER_ADMIN,
    "view_incidents": _USER_ADMIN,
    "view_admin": _USER_ADMIN,
    "view_taskqueue": _USER_ADMIN,
    "view_global": _USER_ADMIN,
    "manage_notifications": _USER_ADMIN,
    "manage_files": _USER_ADMIN,
    "force_single_session": _USER_ADMIN,
    "file_vault": _USER_ADMIN,
    "manage_aws": _USER_ADMIN,
}

USER_PERMS_PROTECTION = settings.get_static("USER_PERMS_PROTECTION", {})
USER_PERMS_PROTECTION.update(SYS_USER_PERMS_PROTECTION)

USER_LAST_ACTIVITY_FREQ = settings.get_static("USER_LAST_ACTIVITY_FREQ", 300)

# Fields that only a superuser may write via REST, on both create and update paths.
#   is_dob_verified — DOB verification is a compliance signal
#
# Note: auth_key and last_activity are NOT listed here because they are in
# NO_SAVE_FIELDS — the REST framework silently ignores them for everyone,
# which is a stronger guarantee than a permission check.
# is_superuser and is_staff are also superuser-only via their dedicated setters.
SUPERUSER_ONLY_FIELDS = frozenset(("is_dob_verified",))


def _coerce_dob(value):
    """Normalize a REST-posted date of birth to a `datetime.date` (or None).

    The generic DateField branch in on_rest_save_field runs a string through
    dates.parse_datetime, which yields a tz-aware datetime — so a DateField
    would hold a datetime during the pre-save hook and an identical re-post
    would still register as a change. Doing the parse here, in the setter,
    means the change record compares date to date.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    try:
        return datetime.date.fromisoformat(str(value).strip())
    except ValueError:
        raise merrors.ValueException("Invalid date of birth")

# Fields that require any admin tier — `users` (domain category), `manage_users`
# (strict admin), or superuser. `users` and `manage_users` are treated as
# equivalent for User admin operations — deployments simplify away the
# `view_X` / `manage_X` split by holding only `users` for admin work.
#
#   is_email_verified / is_phone_verified  — force-verify on behalf of another user
#   requires_mfa                            — admins manage MFA policy at the
#                                             admin tier; superuser is reserved
#                                             for the single super-admin
#   is_active                               — disable/reactivate (admin lifecycle op)
#   org / org_id                            — org assignment (token TTLs, push routing)
ADMIN_ONLY_FIELDS = frozenset((
    "is_email_verified", "is_phone_verified", "requires_mfa",
    "is_active", "org", "org_id",
))

# Back-compat alias — historical name retained for any downstream code that
# imports MANAGE_USERS_ONLY_FIELDS. The split between "manage_users-only" and
# "any-admin-tier" was collapsed; everything in the old set is now in
# ADMIN_ONLY_FIELDS.
MANAGE_USERS_ONLY_FIELDS = ADMIN_ONLY_FIELDS

# What a cached invite leaves in the account's secrets (utils/tokens.py). All
# three go when the signing key is replaced: the cached token is dead, and
# get_or_generate_invite_token must mint a new one.
INVITE_CACHE_SECRETS = ("invite_token", "invite_jti", "invite_ts")
METRICS_TIMEZONE = settings.get_static("METRICS_TIMEZONE", "America/Los_Angeles")
METRICS_TRACK_USER_ACTIVITY = settings.get_static("METRICS_TRACK_USER_ACTIVITY", False)

class CustomUserManager(BaseUserManager):
    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError("The Email field must be set")
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        return self.create_user(email, password, **extra_fields)

    def get_by_natural_key(self, username):
        """Required for Django authentication"""
        return self.get(**{self.model.USERNAME_FIELD: username})

class User(MojoSecrets, MojoAuthMixin, AbstractBaseUser, MojoModel):
    """
    Full custom user model.
    """
    created = models.DateTimeField(auto_now_add=True, editable=False)
    modified = models.DateTimeField(auto_now_add=True, editable=True)
    last_activity = models.DateTimeField(default=None, null=True, db_index=True)

    uuid = models.UUIDField(default=uuid.uuid4, editable=False, db_index=True)
    username = models.TextField(unique=True)
    # Phone-only deployments register users with no email. PostgreSQL/SQLite
    # treat NULL as distinct under UNIQUE so multiple null-email users coexist;
    # the empty-string fallback would collide on the second insert.
    email = models.EmailField(unique=True, null=True, blank=True, default=None)
    phone_number = models.CharField(max_length=32, blank=True, null=True, default=None, unique=True)
    is_active = models.BooleanField(default=True, db_index=True)
    display_name = models.CharField(max_length=80, blank=True, null=True, default=None)

    # Organization relationship for push config resolution
    org = models.ForeignKey("account.Group", on_delete=models.SET_NULL,
                           null=True, blank=True, related_name="org_users",
                           help_text="Default organization for this user")
    # key used for sessions and general authentication algs
    auth_key = models.TextField(null=True, default=None)
    onetime_code = models.TextField(null=True, default=None)
    # JSON-based permissions field
    permissions = models.JSONField(default=dict, blank=True)
    # JSON-based metadata field
    metadata = models.JSONField(default=dict, blank=True)

    # required default fields
    first_name = models.CharField(max_length=80, default="")
    last_name = models.CharField(max_length=80, default="")
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)  # Required for admin access
    is_superuser = models.BooleanField(default=False)
    date_joined = models.DateTimeField(auto_now_add=True)

    is_email_verified = models.BooleanField(default=False)
    is_phone_verified = models.BooleanField(default=False)
    is_dob_verified = models.BooleanField(default=False)
    requires_mfa = models.BooleanField(default=False)
    requires_password_change = models.BooleanField(default=False, db_index=True)

    dob = models.DateField(null=True, blank=True, default=None)

    avatar = models.ForeignKey('fileman.File', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='+')

    USERNAME_FIELD = 'username'
    objects = CustomUserManager()

    class RestMeta:
        LOG_CHANGES = True
        POST_SAVE_ACTIONS = [
            'send_invite', 'disable', 'reactivate',
            'change_username', 'revoke_sessions',
            'confirm_totp', 'regenerate_totp_codes', 'disable_totp',
        ]
        NO_SHOW_FIELDS = ["password", "auth_key", "onetime_code"]
        SENSITIVE_FIELDS = ["password", "auth_key", "onetime_code"]
        # Account privileges and sign-in settings: kept out of a user nested
        # inside another row (a member list, a device, a page) for a viewer
        # who could not GET /api/user/<pk> for that user (#8648). The
        # serializer drops these output keys, CSV writes them as "", and the
        # filter guard in mojo.models.rest drops these lookups past a relation.
        NESTED_PRIVATE_FIELDS = ["permissions", "is_superuser", "requires_mfa",
                                 "requires_password_change", "has_password",
                                 "has_passkey", "metadata"]
        NESTED_PRIVATE_LOOKUPS = ["is_superuser", "requires_mfa",
                                  "requires_password_change", "passkeys", "totp"]
        # auth_key and last_activity must never be writable via REST by anyone.
        # auth_key is the JWT signing secret — writing it is a session-invalidation
        # attack vector. last_activity is a server-managed audit timestamp.
        # Superusers who need to rotate auth_key or correct last_activity should
        # do so via direct DB access or a dedicated management command.
        #
        # The REST save hands a posted key to any `set_<key>` method, field or
        # not. The second line lists the setters that are Python API only:
        # `secrets` / `mojo_secrets` hold every one-time code, so a writable
        # one lets its owner (or an admin, on another account) plant a code;
        # `permanent_password` sets a password without the current one.
        #
        # The last line is facts only the server sets. `id`, `pk`, `created`
        # and `uuid` are protected by the framework on every model; these four
        # are this model's own. An emptied `last_login` makes the next password
        # reset mark the email verified, and `modified` here is stamped on
        # insert only, so it was as writable as `created`.
        #
        # `totp` is the reverse one-to-one to UserTOTP. The REST save writes a
        # posted dict INTO a to-one related row, so `{"totp": {...}}` reached
        # the authenticator's secret and enabled flag through the account save.
        NO_SAVE_FIELDS = ["auth_key", "last_activity", "is_dob_verified",
                          "requires_password_change",
                          "secrets", "mojo_secrets", "secret",
                          "permanent_password", "protected_metadata",
                          "unusable_password", "totp",
                          "date_joined", "last_login", "onetime_code",
                          "modified"]
        # org is guarded by MANAGE_USERS_ONLY_FIELDS in on_rest_pre_save;
        # skip the Group VIEW_PERMS gate so manage_users admins (who may not
        # have view_groups) can still assign an org to a user.
        NO_FK_VIEW_CHECK_FIELDS = ["org"]
        SEARCH_FIELDS = ["username", "email", "display_name", "phone_number"]
        VIEW_PERMS = ["view_users", "manage_users", "users", "owner"]
        SAVE_PERMS = ["manage_users", "users", "owner"]
        OWNER_FIELD = "self"
        UNIQUE_LOOKUP = ["username", "email"]
        GRAPHS = {
            "basic": {
                "fields": [
                    'id',
                    'uuid',
                    'display_name',
                    'username',
                    'last_login',
                    'last_activity',
                    'is_active',
                    "is_email_verified",
                    "is_phone_verified",
                    "is_dob_verified",
                    "requires_password_change"
                ],
                "graphs": {
                    "avatar": "basic"
                }
            },
            "list": {
                "fields": [
                    'id',
                    'uuid',
                    "first_name",
                    "last_name",
                    'display_name',
                    'username',
                    'email',
                    'phone_number',
                    'last_login',
                    'last_activity',
                    'permissions',
                    'metadata',
                    'is_active',
                    "is_superuser",
                    "is_email_verified",
                    "is_phone_verified",
                    "is_dob_verified",
                    "requires_password_change",
                    "is_online",
                    "dob"
                ],
                "graphs": {
                    "avatar": "basic",
                    "org": "basic"
                }
            },
            "default": {
                "fields": [
                    'id',
                    'uuid',
                    "first_name",
                    "last_name",
                    'display_name',
                    'username',
                    'email',
                    'phone_number',
                    'last_login',
                    'last_activity',
                    'permissions',
                    'metadata',
                    'is_active',
                    "is_superuser",
                    "is_email_verified",
                    "is_phone_verified",
                    "is_dob_verified",
                    "dob",
                    "requires_mfa",
                    "requires_password_change",
                    "has_passkey",
                    "has_password"
                ],
                "graphs": {
                    "avatar": "basic",
                    "org": "basic"
                }
            },
            "full": {
                "extra": [
                    "full_name", "has_passkey", "has_password"
                ],
                "graphs": {
                    "avatar": "basic"
                }
            }
        }

    def __str__(self):
        return self.email

    def get_age(self):
        """
        Calculate current age in whole years from `dob`.
        Returns None if `dob` is not set.
        """
        if not self.dob:
            return None
        from mojo.helpers import dates
        today = dates.utcnow().date()
        born = self.dob
        return today.year - born.year - ((today.month, today.day) < (born.month, born.day))

    def resolve_avatar_file_upload_scope(self, request):
        """User avatars are personal assets even inside an ambient group."""
        return {"group": None}

    def validate_avatar_file(self, file, request):
        """Enforce avatar lifecycle, image classification, scope, and uploader ownership."""
        from mojo.models.rest import _resolve_stamp_actor

        if (not file.is_active or file.upload_status != file.COMPLETED
                or file.category != "image"
                or not file.content_type.startswith("image/")
                or file.group_id is not None or file.user_id is None):
            raise merrors.ValueException(
                "Avatar requires an active, completed, groupless image File with an owner")

        actor = _resolve_stamp_actor(request)
        if actor is None:
            raise merrors.PermissionDeniedException("Avatar uploader unavailable")
        if self.pk == actor.pk:
            if file.user_id != self.pk:
                raise merrors.PermissionDeniedException("Avatar File must be owned by its uploader")
            return
        if not (actor.is_superuser or actor.has_permission(["users", "manage_users"])):
            raise merrors.PermissionDeniedException("Avatar update requires user administration")
        if file.user_id != actor.pk:
            raise merrors.PermissionDeniedException("Avatar File must be owned by its uploader")

    @property
    def has_passkey(self):
        return self.passkeys.filter(is_enabled=True).count() > 0

    @property
    def has_password(self):
        return self.has_usable_password()

    @property
    def is_online(self):
        from mojo.apps import realtime
        return realtime.is_online("user", self.id)

    @property
    def full_name(self):
        """Return full name from first/last, falling back to display_name or generated display name."""
        name = " ".join(filter(None, [self.first_name, self.last_name])).strip()
        if name:
            return name
        if self.display_name:
            return self.display_name
        return self.generate_display_name()

    def init_metadata(self):
        # this will init metadata to an objict
        return self.jsonfield_as_objict("metadata")

    def get_protected_metadata(self, key, default=None):
        meta = self.metadata or {}
        protected = meta.get("protected") or {}
        return protected.get(key, default)

    def set_protected_metadata(self, key, value):
        meta = self.init_metadata()
        if not isinstance(meta.get("protected"), objict):
            meta.protected = objict.fromdict(meta.get("protected") or {})
        meta.protected[key] = value
        self.save(update_fields=["metadata", "modified"])

    def is_request_user(self, request=None):
        if request is None:
            request = self.active_request
        if request is None:
            return False
        if is_signed_in_user(request.user):
            return request.user.id == self.id
        return False

    def touch(self):
        # can't subtract offset-naive and offset-aware datetimes
        if self.last_activity is None or dates.has_time_elsapsed(self.last_activity, seconds=USER_LAST_ACTIVITY_FREQ):
            if self.last_activity and not dates.is_today(self.last_activity, METRICS_TIMEZONE):
                metrics.record("user_activity_day", category="user", min_granularity="days")
            now = dates.utcnow()
            User.objects.filter(pk=self.pk).update(last_activity=now)
            self.last_activity = now
            self._check_location_drift()
        if METRICS_TRACK_USER_ACTIVITY:
            metrics.record(f"user_activity:{self.pk}", category="user", min_granularity="minutes")

    def _check_location_drift(self):
        """Track new IP locations between logins without updating the device record."""
        req = self.active_request
        if not req:
            return
        from mojo.apps.account.models.device import UserDeviceLocation
        device = UserDevice.objects.filter(user=self).order_by('-last_seen').first()
        if device and device.last_ip != req.ip:
            UserDeviceLocation.track(device, req.ip)

    def track(self):
        self.touch()
        req = self.active_request
        if req:
            req.device = UserDevice.track(request=req, user=self)

    def _effectively_active_group_ids(self, direct_group_ids, include_children=True):
        """
        Filter directly-held group ids down to the EFFECTIVELY ACTIVE ones
        (DM-048: a group under a deactivated ancestor is dark), optionally
        expanding to their active-subtree descendants.

        Each root carries its own ancestor burden (one bounded parent walk
        per root); raw descendant ids are gathered via _get_all_child_ids
        (recursive, one query per node — pre-existing cost, users hold few
        memberships), then a single (id, parent_id) query filtered
        is_active=True feeds an in-memory walk from the verified roots — an
        inactive node is never expanded, so its whole subtree darkens without
        any per-group activeness queries (same shape as ApiKey.get_groups).
        Maestro item 56.
        """
        from mojo.apps.account.models import Group

        roots = [
            g for g in Group.objects.filter(id__in=set(direct_group_ids), is_active=True)
            if g.is_effectively_active()
        ]
        root_ids = [g.id for g in roots]
        if not include_children or not root_ids:
            return root_ids

        all_ids = set(root_ids)
        for group in roots:
            all_ids.update(group._get_all_child_ids())
        children_of = {}
        for gid, pid in Group.objects.filter(
                id__in=all_ids, is_active=True).values_list("id", "parent_id"):
            children_of.setdefault(pid, []).append(gid)
        kept = []
        seen = set()
        stack = list(root_ids)
        while stack:
            gid = stack.pop()
            if gid in seen:
                continue
            seen.add(gid)
            kept.append(gid)
            stack.extend(children_of.get(gid, []))
        return kept

    def get_groups(self, is_active=True, include_children=True):
        """
        Returns a QuerySet of all groups the user is a member of.

        Args:
            is_active: Truthy (default) filters by active members AND
                       effectively-active groups (DM-048: a group that is
                       inactive, or under a deactivated ancestor, is
                       excluded). Set to None for the raw derivation —
                       the admin/introspection escape hatch.
            include_children: Include child groups down the parent chain (default True).
                             Set to False to get only direct memberships.

        Returns:
            QuerySet of Group objects
        """
        from mojo.apps.account.models import Group

        # Get direct groups the user is a member of.
        # Both conditions MUST bind to the same GroupMember row — chaining
        # .filter(members__user=...).filter(members__is_active=...) makes Django
        # emit two joins over the multi-valued relation, so a group where MY
        # membership is inactive still matched whenever ANY other member was
        # active (maestro item 418). Keep the `is not None` guard: passing
        # members__is_active=None compiles to IS NULL on a non-null column and
        # would match nothing.
        if is_active is not None:
            queryset = Group.objects.filter(members__user=self, members__is_active=is_active)
        else:
            queryset = Group.objects.filter(members__user=self)

        if is_active:
            kept = self._effectively_active_group_ids(
                queryset.values_list("id", flat=True),
                include_children=include_children,
            )
            return Group.objects.filter(id__in=kept)

        # Raw path (is_active None/falsy) — legacy behavior, no group-level
        # activeness policy. If not including children, return direct
        # memberships only.
        if not include_children:
            return queryset.distinct()

        # Collect all group IDs including children
        direct_groups = queryset
        all_group_ids = set()
        for group in direct_groups:
            all_group_ids.add(group.id)
            # Add all child group IDs
            child_ids = group._get_all_child_ids()
            all_group_ids.update(child_ids)

        # Return queryset with all groups
        queryset = Group.objects.filter(id__in=all_group_ids)
        if is_active is not None:
            queryset = queryset.filter(is_active=is_active)

        return queryset.distinct()

    def get_group_ids(self, is_active=True, include_children=True):
        """
        Returns a list of group IDs the user is a member of.

        Args:
            is_active: Filter by active members (default True). Set to None to get all.
            include_children: Include child groups down the parent chain (default True).
                             Set to False to get only direct memberships.

        Returns:
            List of group IDs
        """
        from mojo.apps.account.models import Group

        # Get direct group memberships
        queryset = self.members.all()
        if is_active is not None:
            queryset = queryset.filter(is_active=is_active)
        direct_group_ids = list(queryset.values_list('group_id', flat=True))

        if is_active:
            # Effectively-active groups only (DM-048 / maestro item 56).
            return self._effectively_active_group_ids(
                direct_group_ids, include_children=include_children)

        # Raw path (is_active None/falsy) — legacy behavior. If not including
        # children, return direct memberships only.
        if not include_children:
            return direct_group_ids

        # Collect all group IDs including children
        all_group_ids = set(direct_group_ids)
        direct_groups = Group.objects.filter(id__in=direct_group_ids)
        for group in direct_groups:
            # Add all child group IDs
            child_ids = group._get_all_child_ids()
            all_group_ids.update(child_ids)

        return list(all_group_ids)

    def get_groups_with_permission(self, perms, is_active=True):
        """
        Returns a list of groups where the user has the specified permission(s).
        Checks both user-level permissions and group member permissions.
        Includes child groups where user has parent membership with permissions.

        Args:
            perms: Permission key (string) or list of permission keys to check (OR logic)
            is_active: Filter by active members (default True). Set to None to get all.

        Returns:
            QuerySet of Group objects where the user has the specified permission(s)
        """
        from mojo.apps.account.models import Group

        # First check if user has system-level permissions
        if self.has_permission(perms):
            # User has system-level permission, return all groups they're a member of
            return self.get_groups(is_active=is_active)

        # Get all groups where user is directly a member with permissions
        members_queryset = self.members.select_related('group')
        if is_active is not None:
            members_queryset = members_queryset.filter(is_active=is_active)

        # Collect groups where user has direct membership with required permissions
        parent_group_ids = []
        for member in members_queryset:
            if member.has_permission(perms):
                parent_group_ids.append(member.group_id)

        if is_active:
            # Effectively-active groups only (DM-048 / maestro item 56): a
            # grant in a deactivated tenant — or one under a deactivated
            # ancestor — authorizes nothing, and inactive children never
            # inherit the parent grant.
            kept = self._effectively_active_group_ids(
                parent_group_ids, include_children=True)
            return Group.objects.filter(id__in=kept)

        # Raw path (is_active None/falsy) — legacy expansion, no group-level
        # activeness policy.
        group_ids = set(parent_group_ids)
        # Bulk fetch all child groups for parents with permissions (optimized)
        if parent_group_ids:
            parent_groups = Group.objects.filter(id__in=parent_group_ids)
            # Collect all child IDs from each parent in one go
            for parent_group in parent_groups:
                child_ids = parent_group._get_all_child_ids()
                group_ids.update(child_ids)

        return Group.objects.filter(id__in=list(group_ids))

    def get_auth_key(self):
        # auth_key stored as a dedicated field for backwards compatibility
        if self.auth_key is None:
            self.auth_key = uuid.uuid4().hex
            self.atomic_save()
        return self.auth_key

    def end_sessions(self, reason, request=None, actor=None, key_rotated=False,
                     drop_sockets=None, revoke_grants=None):
        """Sign this account out everywhere. The one place that does it, for
        every flow that must: revoke_sessions, a password reset and a password
        change (maestro #6226).

          - A new auth_key: every session token, every OAuth-server access
            token and every unopened emailed link signed with the old one
            stops verifying.
          - The OAuth-server grants are revoked. Their refresh tokens are not
            signed with the key and would otherwise keep minting.
          - The cached invite token is cleared. It was signed with the old
            key, and the next invite must mint one that works.
          - Live websockets are dropped, best effort, once the change is
            committed. The key is the guarantee; a failed drop undoes nothing.

        The stored state is read and written under a lock on the account's
        row, and the caller's own copy is refreshed, so a later save on it
        can't write the old key or the old secrets back. The caller issues
        new tokens to the device that asked, if any.

        `reason` is recorded on the revoked grants. `key_rotated` is for a
        caller that already wrote a new auth_key in the same save as the
        change that calls for this. `drop_sockets` and `revoke_grants` are
        test seams.
        """
        from django.db import transaction
        from mojo.apps.account.services import oauth_server
        from mojo.apps.account.services.disable import disconnect_realtime

        with transaction.atomic():
            locked = User.objects.select_for_update().get(pk=self.pk)
            fields = ["mojo_secrets", "modified"]
            if not key_rotated:
                locked.auth_key = uuid.uuid4().hex
                fields.append("auth_key")
            for key in INVITE_CACHE_SECRETS:
                locked.set_secret(key, None)
            locked.save(update_fields=fields)
            (revoke_grants or oauth_server.revoke_all_grants)(actor=actor, user=locked, reason=reason)
        self.refresh_from_db(fields=["auth_key", "mojo_secrets", "modified"])

        drop = drop_sockets or disconnect_realtime

        def _drop():
            try:
                drop(self, request=request)
            except Exception as err:
                logit.error("sessions", f"socket drop failed for user {self.pk}: {err}")

        transaction.on_commit(_drop)

    @classmethod
    def session_token_expiries(cls, user):
        """(access, refresh) lifetimes in seconds for a session token pair:
        the settings, or the account's organisation where it sets its own."""
        access = settings.get("JWT_TOKEN_EXPIRY", 21600, kind="int")
        refresh = settings.get("JWT_REFRESH_TOKEN_EXPIRY", 604800, kind="int")
        if user.org:
            access = user.org.metadata.get("access_token_expiry", access)
            refresh = user.org.metadata.get("refresh_token_expiry", refresh)
        return access, refresh

    def _own_session_tokens(self, request):
        """A token pair for the session that just changed its own password,
        signed with the new key. None for anyone else: an admin changing
        another person's password is never handed that person's tokens, and a
        key-backed caller holds no session to replace.

        A password change is not a new sign-in, so the claims of the token
        that made the request are carried over, auth_time among them: the
        step-up freshness gate must not be renewed by a password change.
        """
        from mojo.helpers import request as request_helpers

        actor = getattr(request, "user", None)
        if actor is None or getattr(actor, "pk", None) != self.pk:
            return None
        if request_helpers.credential_kind(request) != "user":
            return None
        auth_token = getattr(request, "auth_token", None)
        try:
            prior = dict(JWToken().decode(auth_token.token, validate=False))
        except Exception:
            prior = {}
        # Everything the old token carried rides over, a restriction such as
        # allowed_ips included; only what the mint itself stamps is dropped.
        claims = {key: value for key, value in prior.items()
                  if key not in ("exp", "iat", "jti", "token_type")}
        claims["uid"] = self.pk
        # The same session keeps its id; one without gets one (#13119).
        claims.setdefault("sid", new_session_id())
        access, refresh = User.session_token_expiries(self)
        package = JWToken(
            self.get_auth_key(),
            access_token_expiry=access,
            refresh_token_expiry=refresh).create(**claims)
        return dict(access_token=package.access_token, refresh_token=package.refresh_token)

    def on_rest_save_and_respond(self, request):
        """The account save, answering with the account as always. When the
        save changed the caller's own password, every other session was just
        ended, and the answer carries a `tokens` object beside the data so
        this device stays signed in."""
        self._sessions_ended_in_save = False
        resp = self.on_rest_save(request, request.DATA)
        tokens = self._own_session_tokens(request) if self._sessions_ended_in_save else None
        self._sessions_ended_in_save = False
        if resp is None:
            if tokens is None:
                return self.on_rest_get(request)
            from mojo.serializers import get_serializer_manager
            graph = self.rest_resolve_request_graph(request, "default", instance=self)
            serializer = get_serializer_manager().get_serializer(self, graph=graph)
            return serializer.to_response(request, tokens=tokens)
        if tokens is not None:
            resp = dict(resp)
            resp["tokens"] = tokens
        from mojo.helpers.response import JsonResponse
        return JsonResponse(resp)

    def set_password(self, raw_password):
        """Hash a password without changing forced-password state."""
        super().set_password(raw_password)

    def set_permanent_password(self, raw_password):
        """Validate a real password and clear forced-change state in memory."""
        self.check_password_strength(raw_password)
        super().set_password(raw_password)
        self.requires_password_change = False

    def set_username(self, value):
        if not isinstance(value, str):
            raise ValueError("Username must be a string")
        self.username = value

    def set_is_superuser(self, value):
        if not self.active_user.is_superuser:
            raise merrors.PermissionDeniedException("Only a superuser can grant superuser status")
        self.is_superuser = bool(value)

    def set_is_staff(self, value):
        if not self.active_user.is_superuser:
            raise merrors.PermissionDeniedException("Only a superuser can grant staff status")
        self.is_staff = bool(value)

    def set_permissions(self, value):
        if not isinstance(value, dict):
            return
        for key in value:
            if key in STAFF_BILLING_PERMS:
                # Superuser only, whatever USER_PERMS_PROTECTION says. The
                # admin form posts every switch, so an unchanged value is
                # ignored rather than refused.
                if bool(value[key]) == bool(self.permissions.get(key)):
                    continue
                if not getattr(self.active_user, "is_superuser", False):
                    raise merrors.PermissionDeniedException(
                        "Only a superuser can change staff billing permissions")
                changes = self.__dict__.setdefault("_staff_billing_changes", {})
                changes[key] = bool(value[key])
            elif key in USER_PERMS_PROTECTION:
                if not self.active_user.has_permission(USER_PERMS_PROTECTION[key]):
                    raise merrors.PermissionDeniedException()
            elif not self.active_user.has_permission(["users", "manage_users"]):
                raise merrors.PermissionDeniedException()
            if bool(value[key]):
                self.add_permission(key, commit=False)
            else:
                self.remove_permission(key, commit=False)

    def has_module_perms(self, app_label):
        """Check if user has any permissions in a given app."""
        return True  # Or customize based on your `permissions` JSON

    def has_perm(self, perm_key):
        return self.has_permission(perm_key)

    def has_permission(self, perm_key):
        """Check if user has a specific permission in JSON field."""
        if self.is_superuser:
            return True
        if isinstance(perm_key, (list, set)):
            for pk in perm_key:
                if self.has_permission(pk):
                    return True
            return False
        if perm_key in ["all", "authenticated"]:
            return True
        # Bare domain terms ("users") satisfy their view_/manage_ forms —
        # one-directional; see mojo.helpers.perms.
        return any(bool(self.permissions.get(pk, False)) for pk in implied_perms(perm_key))

    def add_perm(self, perm_key, value=True, commit=True):
        self.add_permission(perm_key, value, commit)

    def add_permission(self, perm_key, value=True, commit=True):
        """Dynamically add a permission."""
        changed = False
        if isinstance(perm_key, (list, set)):
            for pk in perm_key:
                if self.permissions.get(pk) != value:
                    self.permissions[pk] = value
                    changed = True
        else:
            if self.permissions.get(perm_key) != value:
                self.permissions[perm_key] = value
                changed = True
        if changed:
            self.log(f"Added permission {perm_key}", "permission:added")
        if commit and changed:
            self.save()

    def remove_perm(self, perm_key, commit=True):
        self.remove_permission(perm_key, commit)

    def remove_permission(self, perm_key, commit=True):
        """Remove a permission."""
        changed = False
        if isinstance(perm_key, (list, set)):
            for pk in perm_key:
                if pk in self.permissions:
                    del self.permissions[pk]
                    changed = True
        else:
            if perm_key in self.permissions:
                del self.permissions[perm_key]
                changed = True
        if changed:
            self.log(f"Removed permission {perm_key}", "permission:removed")
        if commit and changed:
            self.save()

    def remove_all_permissions(self):
        self.permissions = {}
        self.save()

    def save_password(self, value):
        self.set_permanent_password(value)
        self.save()

    def set_phone_number(self, value):
        if not value:
            self.phone_number = None
            return
        normalized = self.normalize_phone(value)
        if not normalized:
            from mojo import errors as merrors
            raise merrors.ValueException(f"Invalid phone number: {value}")
        self.phone_number = normalized

    def set_dob(self, value):
        parsed = _coerce_dob(value)
        if parsed is not None and parsed > dates.utcnow().date():
            raise merrors.ValueException("Invalid date of birth")
        self.dob = parsed

    def validate_email(self):
        import re
        if not self.email:
            raise merrors.ValueException("Email is required")
        if not re.match(r"[^@]+@[^@]+\.[^@]+", str(self.email)):
            raise merrors.ValueException("Invalid email format")
        return True

    def validate_name_fields(self, changed_fields, created):
        """Check display_name, first_name, and last_name for inappropriate content."""
        if self.active_request and self.active_request.user.is_superuser:
            return
        fields = {
            "display_name": self.display_name,
            "first_name": self.first_name,
            "last_name": self.last_name,
        }
        for field, value in fields.items():
            if not value:
                continue
            if not created and field not in changed_fields:
                continue
            result = content_guard.check_text(value, surface="name", policy={"text_block_threshold": 50})
            if result.decision == "block":
                # Advisory, NOT a hard block: content_guard matches profanity as
                # naive substrings, which over-blocks legitimate names (e.g.
                # Matsushita, Harshita, Scunthorpe). Flag for review and allow,
                # rather than reject the registration. The guard's scoring is
                # unchanged; only this caller's response to "block" changed.
                #
                # DELIBERATELY a file log — NOT an incident and NOT logit.Log.
                # DM-007 made display-name moderation advisory precisely because
                # it is false-positive-dominated; routing it into the incident
                # engine (which escalates threat_level and can fire block
                # handlers) would re-introduce the exact harm DM-007 removed. It
                # cannot be a logit.Log either: validate_name_fields runs pre-save
                # with no pk, so model_id=0 would raise IntegrityError. The two
                # interpolated values are bounded so a hostile long name or a
                # large reasons list cannot bloat the log line.
                logit.warning(
                    "account",
                    f"flagged display-name content (allowed): "
                    f"user={(self.username or self.email or '<new>')[:120]} "
                    f"field={field} reasons={result.reasons[:5]}")

    def validate_username(self):
        if not self.username:
            raise merrors.ValueException("Username is required")
        if self.active_request and self.active_request.user.is_superuser:
            return True
        if len(str(self.username)) <= 2:
            raise merrors.ValueException("Username must be more than 2 characters")
        # Check for special characters (only allow alphanumeric, underscore, dot, and @)
        import re
        if not re.match(r'^[a-zA-Z0-9_.@]+$', str(self.username)):
            raise merrors.ValueException("Username can only contain letters, numbers, underscores, dots, and @")
        # If username contains @, it must match the email field
        if '@' in str(self.username) and str(self.username) != str(self.email):
            raise merrors.ValueException("Username containing @ must match the email address")
        # Only run content guard on non-email usernames (email usernames are validated above)
        if '@' not in str(self.username):
            result = content_guard.check_username(self.username, policy={"allow_dot_in_username": True})
            if result.decision == "block":
                raise merrors.ValueException("Username is not allowed")
        return True

    def check_password_strength(self, password):
        """Raise ValueException if password does not meet minimum strength requirements."""
        import re
        strength_score = 0
        if len(password) >= 12:
            strength_score += 2
        elif len(password) >= 10:
            strength_score += 1
        if any(c.isupper() for c in password) and any(c.islower() for c in password):
            strength_score += 1
        if any(c.isdigit() for c in password):
            strength_score += 1
        if re.search(r'[!@#$%^&*(),.?":{}|<>]', password):
            strength_score += 1
        if strength_score < 2:
            raise merrors.ValueException("Password is too weak. Use a longer password or include a mix of uppercase, lowercase, numbers, and special characters")

    def set_new_password(self, new_password, old_password=None):
        if self.active_request:
            old_password = self.active_request.DATA.get("current_password", None)
            if not old_password and not self.active_request.user.has_permission(["users", "manage_users"]):
                raise merrors.ValueException("You must provide your current password")
        if old_password:
            from mojo.decorators import limits
            # Counted per account before the compare: a signed-in session must
            # not be a way to guess the password (maestro #6226).
            limits.check_password_attempt(self.pk, self.active_request)
            if not self.check_password(old_password):
                self.report_incident(f"{self.username} entered an invalid password", "invalid_password")
                raise merrors.ValueException("Incorrect current password")
            limits.clear_password_attempts(self.pk)
        self.set_permanent_password(new_password)
        self._set_field_change("new_password", "*", "*********")

    def can_change_password(self):
        if self.pk == self.active_user.pk:
            return True
        if self.active_user.is_superuser:
            return True
        if self.active_user.has_permission(["users", "manage_users"]):
            return True
        return False

    def generate_username_from_email(self):
        """Generate a username from email, falling back to email if username exists."""
        if not self.email:
            raise merrors.ValueException("Email is required to generate username")

        # Try using the part before @ as username
        potential_username = self.email.split("@")[0].lower()

        # Check if this username already exists
        qset = User.objects.filter(username=potential_username)
        if self.pk is not None:
            qset = qset.exclude(pk=self.pk)

        # If username doesn't exist, use it
        if not qset.exists():
            return potential_username

        # Fall back to using the full email as username
        return self.email.lower()

    def generate_username_from_names(self, first_name=None, last_name=None, fallback=None):
        """Generate a human-readable username from first/last name.

        Used when there is no email to derive a username from (phone-only
        registration is the main case). Tries `first.last` lowercased with
        non-alphanumerics stripped, then appends a 3-digit random suffix
        on collision (a few attempts), then falls back to `fallback`
        (typically the normalized phone number) so we never end up without
        a unique username.

        Args:
            first_name: First name to use; defaults to self.first_name.
            last_name:  Last name to use; defaults to self.last_name.
            fallback:   Username to return if a clean handle cannot be
                        minted. Required unless self.phone_number is set.

        Returns:
            A unique, normalized username string.
        """
        import re
        first = (first_name if first_name is not None else (self.first_name or "")).strip()
        last = (last_name if last_name is not None else (self.last_name or "")).strip()
        fallback = fallback or self.phone_number
        if not fallback:
            raise merrors.ValueException(
                "generate_username_from_names requires a fallback when phone_number is unset")

        def _clean(s):
            # Keep alphanumerics + dash; lowercase; collapse runs of dashes.
            cleaned = re.sub(r"[^a-z0-9-]+", "", s.lower())
            cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
            return cleaned

        first_clean = _clean(first)
        last_clean = _clean(last)

        if first_clean and last_clean:
            base = f"{first_clean}.{last_clean}"
        elif first_clean:
            base = first_clean
        elif last_clean:
            base = last_clean
        else:
            return fallback

        # Exclude self on update so re-saving a user doesn't see itself as a collision.
        def _free(candidate):
            qset = User.objects.filter(username=candidate)
            if self.pk is not None:
                qset = qset.exclude(pk=self.pk)
            return not qset.exists()

        if _free(base):
            return base
        # Try a few short numeric suffixes — keeps the username human-readable
        # without unbounded retries.
        for _ in range(5):
            suffix = crypto.random_string(3, allow_digits=True, allow_chars=False, allow_special=False)
            candidate = f"{base}.{suffix}"
            if _free(candidate):
                return candidate
        return fallback

    # Display-name fallback when the user has no name/email signal. PII like
    # a phone number must NOT leak into display_name (it surfaces in member
    # lists, search, push device names), so we mint a friendly placeholder.
    _DISPLAY_NAME_ADJECTIVES = (
        "Brave", "Calm", "Clever", "Cosmic", "Curious", "Daring", "Eager",
        "Friendly", "Gentle", "Happy", "Jolly", "Keen", "Kind", "Lively",
        "Lucky", "Merry", "Mighty", "Noble", "Polite", "Proud", "Quick",
        "Quiet", "Silent", "Silly", "Smart", "Sunny", "Swift", "Wise",
        "Witty", "Zesty",
    )
    _DISPLAY_NAME_ANIMALS = (
        "Badger", "Bear", "Cheetah", "Dolphin", "Eagle", "Falcon", "Fox",
        "Hawk", "Heron", "Hippo", "Koala", "Lemur", "Lion", "Lynx",
        "Otter", "Owl", "Panda", "Panther", "Penguin", "Pony", "Rabbit",
        "Raccoon", "Robin", "Seal", "Sparrow", "Stag", "Tiger", "Turtle",
        "Walrus", "Wolf",
    )

    def generate_display_name(self):
        """Build a display name from the best signal available on this user.

        Priority: first+last → email local-part → random friendly placeholder.
        The phone number is intentionally NOT used as a fallback (it would
        leak PII into member lists, search results, and push device names).
        Username-derived stays as the final safety net for users built with
        only a username (test fixtures, service accounts) so the field is
        never empty.
        """
        if self.first_name and self.last_name:
            return f"{self.first_name} {self.last_name}".strip()
        if self.email:
            local = self.email.split("@", 1)[0]
            return local.replace("_", " ").replace(".", " ").title()
        if self.phone_number:
            import random
            adj = random.choice(self._DISPLAY_NAME_ADJECTIVES)
            animal = random.choice(self._DISPLAY_NAME_ANIMALS)
            return f"{adj} {animal}"
        if self.username:
            base = self.username.split("@")[0] if "@" in self.username else self.username
            return base.replace("_", " ").replace(".", " ").title()
        return ""

    def infer_names_from_email(self):
        """
        Best-effort attempt to extract first/last name from a business email like john.smith@company.com.
        Only runs if:
          - first_name and last_name are both currently empty
          - the local part contains exactly one dot (two parts)
          - the domain is not a known consumer provider
        """
        CONSUMER_DOMAINS = {
            "gmail.com", "yahoo.com", "hotmail.com", "outlook.com",
            "icloud.com", "me.com", "mac.com", "live.com", "msn.com",
            "aol.com", "protonmail.com", "pm.me"
        }
        if self.first_name or self.last_name:
            return
        if not self.email or "@" not in self.email:
            return
        local, domain = self.email.lower().split("@", 1)
        if domain in CONSUMER_DOMAINS:
            return
        parts = local.split(".")
        if len(parts) != 2:
            return
        first, last = parts
        # Sanity check — skip single-char or obviously non-name parts
        if len(first) < 2 or len(last) < 2:
            return
        self.first_name = first.capitalize()
        self.last_name = last.capitalize()

    def on_rest_created(self):
        self.infer_names_from_email()
        if self.first_name or self.last_name:
            User.objects.filter(pk=self.pk).update(first_name=self.first_name, last_name=self.last_name)
        metrics.set_value("total_users", User.objects.filter(is_active=True).count(), account="global")

    def on_rest_saved(self, changed_fields, created):
        staff_changes = self.__dict__.pop("_staff_billing_changes", None)
        if staff_changes:
            from mojo.apps.account.services import billing_access
            billing_access.report_staff_change(self, self.active_user, staff_changes)
        if "is_active" in changed_fields:
            metrics.set_value("total_users", User.objects.filter(is_active=True).count(), account="global")
        if getattr(self, "_switched_off_in_save", False):
            # Match disable_entity: drop live websockets once committed.
            # Best effort; the new key is the guarantee (maestro #9533).
            self._switched_off_in_save = False
            from django.db import transaction
            from mojo.apps.account.services.disable import disconnect_realtime
            request = self.active_request
            transaction.on_commit(lambda: disconnect_realtime(self, request=request))
        removed_phone = getattr(self, "_removed_verified_phone", None)
        if removed_phone:
            self._removed_verified_phone = None
            self.notify_phone_removed(removed_phone)

    def atomic_save(self):
        """The account save. A changed password and the end of every other
        session are one transaction: the row carries the new password and the
        new key, and the grants are revoked with it, or none of it is stored.
        A password that changed while a connected app's refresh token stayed
        good would be the half that matters missing (maestro #6226). The
        websockets go once it is committed.

        A REST save of an existing account also settles is_active and
        auth_key against the stored row, under its lock, in the same
        transaction (see _settle_active_under_lock, maestro #9533)."""
        password_changed = getattr(self, "_password_changed_in_save", False)
        settle_active = getattr(self, "_reconcile_active_in_save", False)
        if not password_changed and not settle_active:
            return super().atomic_save()
        from django.db import transaction
        self._password_changed_in_save = False
        self._reconcile_active_in_save = False
        with transaction.atomic():
            if settle_active:
                self._settle_active_under_lock(key_written=password_changed)
            self.save()
            if password_changed:
                self.end_sessions(
                    "password_changed", request=self.active_request,
                    actor=self.active_user, key_rotated=True)
        if password_changed:
            self._sessions_ended_in_save = True

    def _settle_active_under_lock(self, key_written=False):
        """Decide is_active and auth_key against the row as stored, not as
        loaded. A REST save is a full save of the copy it loaded; without this,
        a disable that commits between the load and the save is overwritten:
        the account comes back on with the key from before the disable.

          - This save did not ask to switch the account: keep the stored
            is_active and the stored key. A stale copy never writes either back.
          - It asked, and the stored state differs: a real switch. New key and
            cached invite cleared, the same as disable_entity /
            reactivate_entity, so nothing signed before or during a disable
            works afterwards.
          - It asked, and the stored state already matches: no switch here;
            keep the key the writer that switched it stored.

        A key this save writes itself (a password change) is kept. The cached
        invite is cleared whenever the stored key differs from the one loaded:
        it was signed with a key that no longer verifies. Call inside the
        save's transaction (maestro #9533)."""
        stored = User.objects.select_for_update().only(
            "is_active", "auth_key", "permissions", "is_superuser").get(pk=self.pk)
        self._settle_billing_under_lock(stored)
        loaded_key = self.auth_key
        switches = False
        if getattr(self, "_active_change_requested", False):
            switches = bool(stored.is_active) != bool(self.is_active)
        else:
            self.is_active = stored.is_active
        self._active_change_requested = False
        self._switched_off_in_save = switches and not self.is_active
        if switches:
            if not key_written:
                self.auth_key = uuid.uuid4().hex
            for key in INVITE_CACHE_SECRETS:
                self.set_secret(key, None)
        elif not key_written:
            if stored.auth_key != loaded_key:
                for key in INVITE_CACHE_SECRETS:
                    self.set_secret(key, None)
            self.auth_key = stored.auth_key

    def _settle_billing_under_lock(self, stored):
        """Keep the stored staff billing permissions unless a superuser is
        saving, so a stale copy cannot bring back a grant that was removed or
        drop one just given. The sign-in check runs again against the stored
        row for the same reason (maestro #14848)."""
        login_change = self.__dict__.pop("_login_change_requested", False)
        actor = self.active_user
        if actor is None or getattr(actor, "is_superuser", False):
            return
        if login_change:
            from mojo.apps.account.services import billing_access
            billing_access.require_login_change(stored, actor)
        held = stored.permissions if isinstance(stored.permissions, dict) else {}
        for name in STAFF_BILLING_PERMS:
            if name in held:
                self.permissions[name] = held[name]
            else:
                self.permissions.pop(name, None)

    def _require_login_change(self):
        """Sign-in details of billing staff and superusers are changed only by
        a superuser or the person themself."""
        from mojo.apps.account.services import billing_access
        billing_access.require_login_change(self, self.active_user)

    def on_rest_pre_save(self, changed_fields, created):
        from mojo.apps.account.services.billing_access import LOGIN_FIELDS
        if not created and self.pk is not None and any(
                name in changed_fields for name in LOGIN_FIELDS):
            self._require_login_change()
            self._login_change_requested = True
        for _field in SUPERUSER_ONLY_FIELDS:
            if _field in changed_fields and not self.active_user.is_superuser:
                raise merrors.PermissionDeniedException(f"You are not allowed to change {_field}")
        for _field in ADMIN_ONLY_FIELDS:
            if _field in changed_fields and not self.active_user.has_permission(["users", "manage_users"]):
                raise merrors.PermissionDeniedException(f"You are not allowed to change {_field}")
        if "dob" in changed_fields:
            self.is_dob_verified = False
        if "email" in changed_fields and self.email:
            self.validate_email()
            self.email = self.email.lower()
            self.is_email_verified = False
            if not self.username:
                self.username = self.generate_username_from_email()
            elif "@" in self.username and self.username != self.email:
                self.username = self.email
            qset = User.objects.filter(email=self.email)
            if self.pk is not None:
                qset = qset.exclude(pk=self.pk)
            if qset.exists():
                raise merrors.ValueException("Email already exists")
        if "username" in changed_fields:
            self.validate_username()
            self.username = self.username.lower()
            qset = User.objects.filter(username=self.username)
            if self.pk is not None:
                qset = qset.exclude(pk=self.pk)
            if qset.exists():
                raise merrors.ValueException("Username already exists")
        if "phone_number" in changed_fields:
            # Read before the reset below: a verified number that is removed
            # is announced once the save has gone through.
            was_verified = changed_fields.get("is_phone_verified", self.is_phone_verified)
            self._removed_verified_phone = None
            if was_verified and not self.phone_number:
                self._removed_verified_phone = changed_fields.get("phone_number")
            if self.phone_number:
                normalized = self.normalize_phone(self.phone_number)
                if not normalized:
                    raise merrors.ValueException("Invalid phone number format")
                self.phone_number = normalized
                qset = User.objects.filter(phone_number=self.phone_number)
                if self.pk is not None:
                    qset = qset.exclude(pk=self.pk)
                if qset.exists():
                    raise merrors.ValueException("Phone number already in use")
            self.is_phone_verified = False
        if not self.display_name:
            self.display_name = self.generate_display_name()
        self.validate_name_fields(changed_fields, created)
        if self.pk is not None:
            self._handle_existing_user_pre_save(changed_fields)

    def _handle_existing_user_pre_save(self, changed_fields):
        # Credential changes (email / username / phone-replace) require an admin
        # tier — `users` (domain category) or `manage_users` (strict admin), or
        # superuser. Self-acting users (only `owner` perm) must use the change
        # flows that verify ownership of the new channel via OTP/link.
        admin_caller = (
            self.active_user.is_superuser
            or self.active_user.has_permission(["users", "manage_users"])
        )
        creds_changed = "email" in changed_fields or "username" in changed_fields
        if creds_changed and not admin_caller:
            raise merrors.PermissionDeniedException("You are not allowed to change email or username")
        if "phone_number" in changed_fields:
            self.check_phone_number_change(changed_fields.get("phone_number"), admin_caller)
        if "dob" in changed_fields and not admin_caller:
            # Date of birth is an eligibility field on age-gated deployments, not a
            # profile preference. Once a row HAS one, only an admin may correct it —
            # change, clear and re-set are all refused. Setting one for the first
            # time (stored value NULL) stays open for deployments that collect DOB
            # after signup. Mirrors the phone_number block above.
            if changed_fields.get("dob"):
                raise merrors.PermissionDeniedException(
                    "Date of birth cannot be changed after registration",
                    branch="user.dob_immutable",
                    event_type="edit_permission_denied")
        if "password" in changed_fields:
            raise merrors.PermissionDeniedException("You are not allowed to change password")
        if "new_password" in changed_fields:
            if not self.can_change_password():
                raise merrors.PermissionDeniedException("You are not allowed to change password")
            self.debug("CHANGING PASSWORD")
            self.log("****", kind="password:changed")
            # A changed password ends every other session. The new key goes
            # out in the same write as the password, and atomic_save revokes
            # the grants in that write's transaction (maestro #6226).
            self.auth_key = uuid.uuid4().hex
            self._password_changed_in_save = True
        if "email" in changed_fields:
            self.log(kind="email:changed", log=f"{changed_fields['email']} to {self.email}")
        if "username" in changed_fields:
            self.log(kind="username:changed", log=f"{changed_fields['username']} to {self.username}")
        if "phone_number" in changed_fields:
            old_phone = changed_fields.get("phone_number")
            self.log(kind="phone:changed", log=f"{old_phone} to {self.phone_number}")
        if "dob" in changed_fields:
            # After the guard above the only non-create writer that reaches this
            # is an admin, so this line is the compliance record for a correction.
            self.log(kind="dob:changed", log=f"{changed_fields['dob']} to {self.dob}")
        if "is_active" in changed_fields:
            if not self.is_active:
                metrics.record("user_deactivated", category="user", min_granularity="hours")
        # Whether this request asked to switch the account. The switch itself,
        # and the new key it needs, are decided in atomic_save against the row
        # as stored, under its lock (maestro #9533).
        self._active_change_requested = "is_active" in changed_fields
        self._reconcile_active_in_save = True

    def check_phone_number_change(self, old_phone, admin_caller, allow_change=None):
        """The rule for a phone number changed through a save. Raises when the
        change is not allowed; self.phone_number is the new value.

        An admin may do anything, and a first number is always accepted. For
        anyone else a number on file:
          - can't be replaced here — that goes through the phone change flow
            (POST /api/auth/phone/change/request → confirm), which proves
            ownership of the new number before it is committed;
          - can be cleared only while ALLOW_PHONE_CHANGE is on. With it off,
            clearing is refused too: clear-then-set would be a change with no
            check at all (maestro #6226).

        `allow_change` is a test seam for the ALLOW_PHONE_CHANGE setting.
        """
        if admin_caller or not old_phone:
            return
        if allow_change is None:
            allow_change = settings.get("ALLOW_PHONE_CHANGE", True, kind="bool")
        if not allow_change:
            raise merrors.PermissionDeniedException("Phone number change is not allowed")
        if self.phone_number:
            raise merrors.PermissionDeniedException(
                "Use the phone change flow to update an existing phone number")

    def notify_phone_removed(self, old_phone, send=None, report=None):
        """Record that a VERIFIED phone number was removed from this account,
        and tell the account's email address — best effort.

        Clearing a number and setting a new one skips the alert the phone
        change flow sends to the old number, so the removal itself is
        announced. The email names the number by its last four digits only.
        Never raises: the save has already gone through. The event and the
        email are tried separately, so a failure to record the one does not
        stop the other.

        `send` and `report` are test seams for send_template_email and
        report_incident.
        """
        reporter = report if report is not None else self.report_incident
        try:
            reporter(f"{self.username} verified phone number removed", "phone:removed")
        except Exception as err:
            logit.error("phone_removed", f"removal event failed: {err}")
        if not str(self.email or "").strip():
            return
        sender = send if send is not None else self.send_template_email
        try:
            sender("phone_removed_notify", context=dict(phone_last4=str(old_phone)[-4:]))
        except Exception as err:
            logit.error("phone_removed", f"removal notice failed: {err}")

    def check_edit_permission(self, perms, request):
        # User is a groupless (platform-global) model, and this override is
        # consulted for VIEW-by-pk too (User has no check_view_permission), so it
        # is the choke point for /api/user/<pk>. A group-scoped ApiKey must NOT
        # satisfy the global perm grant here — otherwise a key self-claiming
        # manage_users could read/edit any tenant's user by pk. Deny unless the
        # model explicitly opts in (RestMeta.ALLOW_API_KEY_GLOBAL, default False).
        #
        # A GroupScopedToken gets READ-ONLY SELF and nothing else. GET
        # /api/user/me is the documented client bootstrap and must keep
        # working; every write is refused so tenant-page JS can never mutate
        # the platform account (password, email, revoke_sessions, every other
        # POST_SAVE_ACTION, DELETE). Method-sniffing is sound here:
        # on_rest_request dispatches strictly on request.method, User has no
        # CAN_BATCH, and POST_SAVE_ACTIONS only run inside the save path — so
        # an FK-attach VIEW check during a save arrives with the outer write
        # verb and denies, which is the fail-closed direction. Reading another
        # user by pk fails the self check. `request` is passed explicitly
        # rather than relying on the active_request context var.
        if getattr(request, "group_token", None) is not None:
            return (request.method == "GET" and "owner" in perms
                    and self.is_request_user(request))
        api_key = getattr(request, "api_key", None)
        if api_key is not None:
            return (type(self).get_rest_meta_prop("ALLOW_API_KEY_GLOBAL", False)
                    and api_key.has_permission(perms))
        if "owner" in perms and self.is_request_user():
            return True
        return request.user.has_permission(perms)

    def rest_nested_full_view(self, request):
        """True when `request` may see this user's NESTED_PRIVATE_FIELDS when
        the user is nested in another row (#8648).

        The rule is the one GET /api/user/<pk> applies. The self check and
        the account check read only `request`, never ACTIVE_REQUEST: a
        streamed CSV body is written after the request context var is reset,
        or under another request. No request gives False; the
        serializer never asks without one. Side-effect free.
        """
        if request is None:
            return False
        confined = (getattr(request, "group_token", None) is not None
                    or getattr(request, "api_key", None) is not None)
        perms = type(self).RestMeta.VIEW_PERMS
        if confined:
            return bool(self.check_edit_permission(perms, request))
        if self.is_request_user(request):
            return True
        return type(self).rest_viewer_has_account_view(request)

    @classmethod
    def rest_viewer_has_account_view(cls, request):
        """True when `request` may read every user's account fields (#8648).

        The instance-free form of rest_nested_full_view, for the filter guard
        and the serializer's persistent-cache rule: a lookup crosses into User
        for every row at once, so `owner` cannot apply. ApiKeys and group
        tokens follow check_edit_permission's confinement.
        """
        if getattr(request, "group_token", None) is not None:
            return False
        perms = [p for p in cls.RestMeta.VIEW_PERMS if p != "owner"]
        api_key = getattr(request, "api_key", None)
        if api_key is not None:
            return bool(cls.get_rest_meta_prop("ALLOW_API_KEY_GLOBAL", False)
                        and api_key.has_permission(perms))
        user = getattr(request, "user", None)
        if not getattr(user, "is_authenticated", False):
            return False
        return bool(user.has_permission(perms))

    @classmethod
    def rest_viewer_can_list_all(cls, request):
        """User's form of the list-walk check (#8680): the account view."""
        return cls.rest_viewer_has_account_view(request)

    def on_action_send_invite(self, value):
        self.send_invite()

    def on_action_disable(self, value):
        from mojo.apps.account.services import disable as disable_service
        if not isinstance(value, dict):
            value = {}
        if not self.active_user.has_permission(["users", "manage_users"]):
            raise merrors.PermissionDeniedException("admin tier (users / manage_users) required to disable a user")
        reason = value.get("reason")
        if reason not in disable_service.USER_REST_REASONS:
            allowed = ", ".join(sorted(disable_service.USER_REST_REASONS))
            raise merrors.ValueException(f"reason must be one of: {allowed}")
        disable_service.disable_entity(
            self,
            reason=reason,
            note=value.get("note"),
            by_user=self.active_user,
            request=self.active_request,
        )

    def on_action_reactivate(self, value):
        from mojo.apps.account.services import disable as disable_service
        if not isinstance(value, dict):
            value = {}
        if not self.active_user.has_permission(["users", "manage_users"]):
            raise merrors.PermissionDeniedException("admin tier (users / manage_users) required to reactivate a user")
        disable_service.reactivate_entity(
            self,
            note=value.get("note"),
            by_user=self.active_user,
            request=self.active_request,
        )

    # -- Account actions (authorized by model save security: the record owner
    #    acting on self, or an admin with users/manage_users). No password gate
    #    — passwordless (passkey / SMS-OTP) accounts must be able to use these.
    #    Sensitive ones additionally require recent ("step-up") authentication
    #    via _require_fresh_auth (no-op unless FRESH_AUTH_WINDOW is enabled). --

    def _require_fresh_auth(self):
        """Step-up gate: raise 440 reauth_required when the caller's auth is too
        stale. Inert unless FRESH_AUTH_WINDOW is set. See services.fresh_auth.

        Gates on `self.active_request` — the REST save flow sets it for HTTP
        callers. A None active_request (internal/non-HTTP invocation) bypasses by
        design."""
        from mojo.apps.account.services import fresh_auth
        fresh_auth.require_fresh(self.active_request)

    def on_action_change_username(self, value):
        if not isinstance(value, dict):
            raise merrors.ValueException("change_username requires a body with a username")
        self._require_login_change()
        self._require_fresh_auth()
        if not settings.get("ALLOW_USERNAME_CHANGE", True, kind="bool"):
            raise merrors.PermissionDeniedException("Username change is not allowed")

        new_username = (value.get("username") or "").lower().strip()
        if not new_username:
            raise merrors.ValueException("username is required")
        if new_username == self.username:
            raise merrors.ValueException("New username must be different from current username")

        old_username = self.username
        self.username = new_username
        try:
            self.validate_username()
        except Exception:
            self.username = old_username
            raise
        if User.objects.filter(username=new_username).exclude(pk=self.pk).exists():
            self.username = old_username
            raise merrors.ValueException("Username already taken")
        self.save(update_fields=["username", "modified"])
        self.log(f"Username changed from {old_username} to {new_username}", "username:changed")
        return {"status": True, "data": {"username": self.username}}

    def on_action_revoke_sessions(self, value):
        if not isinstance(value, dict):
            value = {}
        self._require_fresh_auth()
        self.end_sessions(
            "sessions_revoked", request=self.active_request, actor=self.active_user)
        self.report_incident(f"{self.username} revoked all sessions by {self.active_user.username}", "sessions:revoked")
        return {
            "status": True,
            "message": "Sessions revoked. Re-authenticate to continue.",
        }

    def on_action_confirm_totp(self, value):
        from mojo.apps.account.models.totp import UserTOTP
        from mojo.apps.account.services import totp as totp_service
        from mojo.decorators import limits
        if not isinstance(value, dict):
            value = {}
        self._require_login_change()
        self._require_fresh_auth()
        totp = UserTOTP.objects.filter(user=self).first()
        if not totp:
            raise merrors.ValueException(
                "TOTP setup not started. Call /api/account/totp/setup first.")
        secret = totp.get_secret("totp_secret")
        if not secret:
            raise merrors.ValueException(
                "TOTP setup not started. Call /api/account/totp/setup first.")
        code = (value.get("code") or "").strip()
        limits.check_code_attempt("totp_manage", self.pk, self.active_request)
        if not totp_service.verify_code(secret, code):
            self.report_incident("Invalid TOTP confirmation code", "totp:confirm_failed")
            raise merrors.ValueException("Invalid code")
        limits.clear_code_attempts("totp_manage", self.pk)
        totp.is_enabled = True
        totp.save()
        codes = totp.generate_recovery_codes()
        self.requires_mfa = True
        self.save(update_fields=["requires_mfa", "modified"])
        return {"status": True, "data": {"is_enabled": True, "recovery_codes": codes}}

    def on_action_regenerate_totp_codes(self, value):
        from mojo.apps.account.models.totp import UserTOTP
        from mojo.apps.account.services import totp as totp_service
        from mojo.decorators import limits
        if not isinstance(value, dict):
            value = {}
        self._require_login_change()
        self._require_fresh_auth()
        totp = UserTOTP.objects.filter(user=self, is_enabled=True).first()
        if not totp:
            raise merrors.ValueException("TOTP is not enabled for this account")
        secret = totp.get_secret("totp_secret")
        code = (value.get("code") or "").strip()
        limits.check_code_attempt("totp_manage", self.pk, self.active_request)
        if not totp_service.verify_code(secret, code):
            raise merrors.PermissionDeniedException("Invalid TOTP code", 403, 403)
        limits.clear_code_attempts("totp_manage", self.pk)
        codes = totp.generate_recovery_codes()
        return {"status": True, "data": {"is_enabled": True, "recovery_codes": codes}}

    def on_action_disable_totp(self, value):
        from mojo.apps.account.models.totp import UserTOTP
        self._require_login_change()
        self._require_fresh_auth()
        UserTOTP.objects.filter(user=self).update(is_enabled=False)
        return {"status": True}

    def pii_anonymize(self):
        """
        Anonymize all personally identifiable information on this user row.

        Satisfies GDPR Article 17 (right to erasure) while preserving the row
        for FK integrity and audit trail. After this call the user is
        permanently deactivated and cannot log in.

        Returns a summary dict of what was deleted/cleared.
        """
        token = uuid.uuid4().hex[:12]
        summary = {"user_id": self.pk, "token": token}

        # ── 1. Anonymize core PII fields ─────────────────────────────────────
        self.username = f"deleted-{token}"
        self.email = f"deleted-{token}@deleted.local"
        self.phone_number = None
        self.display_name = None
        self.first_name = ""
        self.last_name = ""
        self.dob = None
        # Record anonymization in disable namespace; preserves any prior disable
        # cycle in history while wiping all other metadata keys (PII).
        from mojo.apps.account.services import disable as disable_service
        disable_service.record_anonymize(self)
        self.onetime_code = None
        self.avatar = None
        self.org = None
        # ── 2. Revoke access ──────────────────────────────────────────────────
        self.auth_key = uuid.uuid4().hex        # invalidates all active JWTs
        self.is_active = False
        self.is_staff = False
        self.is_superuser = False
        self.permissions = {}
        self.is_email_verified = False
        self.is_phone_verified = False
        self.is_dob_verified = False
        self.save(update_fields=[
            "username", "email", "phone_number", "display_name",
            "first_name", "last_name", "metadata", "onetime_code",
            "avatar", "org", "auth_key", "is_active", "is_staff",
            "is_superuser", "permissions", "is_email_verified",
            "is_phone_verified", "is_dob_verified", "dob", "modified",
        ])

        # ── 3. Wipe secrets (MojoSecrets encrypted JSON field) ────────────────
        try:
            self.clear_secrets()
            self.save(update_fields=["mojo_secrets"])
        except Exception:
            pass

        from mojo.apps.account.models.pkey import Passkey
        from mojo.apps.account.models.push.device import RegisteredDevice
        from mojo.apps.account.models.totp import UserTOTP
        from mojo.apps.account.models.api_key import ApiKey
        from mojo.apps.account.models.oauth import OAuthConnection
        from mojo.apps.account.models.oauth_code import OAuthCode
        from mojo.apps.account.models.oauth_grant import OAuthGrant
        from mojo.apps.account.models.user_api_key import UserAPIKey

        # ── 4. Delete passkeys ────────────────────────────────────────────────
        try:
            n, _ = Passkey.objects.filter(user=self).delete()
            summary["deleted_passkeys"] = n
        except Exception:
            summary["deleted_passkeys"] = 0

        # ── 5. Delete push/notification devices ───────────────────────────────
        try:
            n, _ = RegisteredDevice.objects.filter(user=self).delete()
            summary["deleted_devices"] = n
        except Exception:
            summary["deleted_devices"] = 0

        # ── 6. Delete TOTP devices ────────────────────────────────────────────
        try:
            n, _ = UserTOTP.objects.filter(user=self).delete()
            summary["deleted_totp"] = n
        except Exception:
            summary["deleted_totp"] = 0

        # ── 7. Delete OAuth connections ──────────────────────────────────────
        try:
            n, _ = OAuthConnection.objects.filter(user=self).delete()
            summary["deleted_oauth_connections"] = n
        except Exception:
            summary["deleted_oauth_connections"] = 0

        # ── 8. Delete per-user API keys ──────────────────────────────────────
        try:
            n, _ = UserAPIKey.objects.filter(user=self).delete()
            summary["deleted_user_api_keys"] = n
        except Exception:
            summary["deleted_user_api_keys"] = 0

        # ── 9. Delete OAuth grants and codes ─────────────────────────────────
        try:
            n, _ = OAuthGrant.objects.filter(user=self).delete()
            summary["deleted_oauth_grants"] = n
        except Exception:
            summary["deleted_oauth_grants"] = 0
        try:
            n, _ = OAuthCode.objects.filter(user=self).delete()
            summary["deleted_oauth_codes"] = n
        except Exception:
            summary["deleted_oauth_codes"] = 0

        # ── 10. Detach linked group API keys ─────────────────────────────────
        try:
            summary["deactivated_api_keys"] = ApiKey.objects.filter(
                user=self, override_user=True).update(is_active=False, user=None)
        except Exception:
            summary["deactivated_api_keys"] = 0
        try:
            summary["detached_api_keys"] = ApiKey.objects.filter(
                user=self, override_user=False).update(user=None)
        except Exception:
            summary["detached_api_keys"] = 0

        # ── 11. Delete inbox notifications (may contain PII in title/body) ────
        try:
            from mojo.apps.account.models.notification import Notification
            n, _ = Notification.objects.filter(user=self).delete()
            summary["deleted_notifications"] = n
        except Exception:
            summary["deleted_notifications"] = 0

        # ── 12. Remove group memberships ──────────────────────────────────────
        try:
            from mojo.apps.account.models.member import GroupMember
            n, _ = GroupMember.objects.filter(user=self).delete()
            summary["deleted_memberships"] = n
        except Exception:
            summary["deleted_memberships"] = 0

        return summary

    def notify(self, title, body="", kind="general", data=None,
               action_url=None, expires_in=3600, push=True, ws=True):
        """
        Create an inbox notification and deliver via WebSocket + device push.
        Use this as the standard way to notify a user.
        """
        from mojo.apps.account.models.notification import Notification
        return Notification.send(
            title, body, user=self, kind=kind, data=data,
            action_url=action_url, expires_in=expires_in, push=push, ws=ws,
        )

    def push_notification(self, title=None, body=None, data=None,
                          category="general", action_url=None, kind=None, collapse_id=None):
        """
        Send push notification to all user's active devices.
        Simple - just loops through devices and calls device.send().

        Args:
            title: Notification title (optional for silent notifications)
            body: Notification body (optional for silent notifications)
            data: Custom data payload dict
            category: Notification category
            action_url: URL to open when notification is tapped
            kind: Optional notification kind for preference check.
                  When provided, the user's notification preferences are
                  checked before sending. Omit for system/transactional pushes.
            collapse_id: Optional id; a later push with the same id replaces the
                earlier one on each device. Removing a shown notification
                (e.g. when a call ends) is up to the app: send a silent push
                and have the app dismiss the notification with that id.

        Returns:
            List of NotificationDelivery objects
        """
        if kind:
            from mojo.apps.account.services.notification_prefs import is_notification_allowed
            if not is_notification_allowed(self, kind, "push"):
                return []

        devices = self.registered_devices.filter(is_active=True, push_enabled=True)

        deliveries = []
        for device in devices:
            delivery = device.send(
                title=title,
                body=body,
                data=data,
                category=category,
                action_url=action_url,
                collapse_id=collapse_id
            )
            if delivery:
                deliveries.append(delivery)

        return deliveries

    def send_invite(self, group=None, request=None, **kwargs):
        from mojo.apps.account.utils import tokens
        from mojo.apps.account.utils.webapp_url import build_token_url
        from mojo.apps.shortlink import maybe_shorten_url

        # An invite carries a sign-in link.
        self._require_login_change()
        token = tokens.get_or_generate_invite_token(self)
        token_url = build_token_url("invite", token, request=request, user=self, group=group)
        token_url = maybe_shorten_url(token_url, source="invite", user=self, expire_days=7)

        context = {
            "user": self.to_dict("basic"),
            "token": token,
            "token_url": token_url,
        }
        for key, value in kwargs.items():
            if hasattr(value, 'to_dict'):
                context[key] = value.to_dict('basic')
            elif isinstance(value, (str, int, float)):
                context[key] = value

        self.send_template_email(
            template_name="invite",
            group=group,
            context=context
            )

    def send_email(
        self,
        subject=None,
        body_text=None,
        body_html=None,
        cc=None,
        bcc=None,
        reply_to=None,
        fail_silently=True,
        **kwargs
    ):
        """Send email to this user using mailbox determined by user's org domain or system default

        Args:
            subject: Email subject
            body_text: Optional plain text body
            body_html: Optional HTML body
            cc, bcc, reply_to: Optional addressing
            fail_silently: If True (default), log failures via incident reporting instead of raising
            **kwargs: Additional arguments passed to mailbox.send_email()

        Returns:
            SentMessage instance or None if fail_silently and no mailbox
        """
        from mojo.apps.aws.models import Mailbox

        mailbox = None

        # Try to get mailbox from org domain
        if self.org and hasattr(self.org, 'metadata'):
            domain = self.org.metadata.get("domain")
            if domain:
                # Try domain default first
                mailbox = Mailbox.get_domain_default(domain)
                if not mailbox:
                    # Try any mailbox from that domain
                    mailbox = Mailbox.objects.filter(
                        domain__name__iexact=domain,
                        allow_outbound=True
                    ).first()

        # Fall back to system default
        if not mailbox:
            mailbox = Mailbox.get_system_default()

        if not mailbox:
            msg = "No mailbox available for sending email. Please configure a system default mailbox."
            if fail_silently:
                self.report_incident(msg, "email:no_mailbox", level=6)
                return None
            raise ValueError(msg)

        try:
            return mailbox.send_email(
                to=self.email,
                subject=subject,
                body_text=body_text,
                body_html=body_html,
                cc=cc,
                bcc=bcc,
                reply_to=reply_to,
                **kwargs
            )
        except Exception as e:
            if fail_silently:
                self.report_incident(f"email send failed: {e}", "email:send_failed", level=6)
                return None
            raise

    def send_template_email(
        self,
        template_name,
        context=None,
        cc=None,
        bcc=None,
        reply_to=None,
        template_prefix=None,
        fail_silently=True,
        group=None,
        kind=None,
        **kwargs
    ):
        """Send template email to this user using mailbox determined by user's org domain or system default

        Args:
            template_name: Name of the EmailTemplate in database
            context: Template context variables (user will be added automatically)
            cc, bcc, reply_to: Optional addressing
            fail_silently: If True (default), log failures via incident reporting instead of raising
            kind: Optional notification kind string (e.g. "marketing"). When provided,
                  the user's notification preferences are checked before sending.
                  System/transactional emails should NOT pass kind so they are never suppressed.
            **kwargs: Additional arguments passed to mailbox.send_template_email()

        Returns:
            SentMessage instance or None if fail_silently and send fails
        """
        # Check notification preferences if a kind is provided.
        # System/transactional emails (password reset, verification, etc.) do NOT
        # pass kind and are therefore never suppressed.
        if kind:
            from mojo.apps.account.services.notification_prefs import is_notification_allowed
            if not is_notification_allowed(self, kind, "email"):
                return None

        from mojo.apps.aws.models import Mailbox, EmailTemplate

        mailbox = None

        # Try to get mailbox from org domain
        if self.org and hasattr(self.org, 'metadata'):
            domain = self.org.metadata.get("domain")
            if domain:
                # Try domain default first
                mailbox = Mailbox.get_domain_default(domain)
                if not mailbox:
                    # Try any mailbox from that domain
                    mailbox = Mailbox.objects.filter(
                        domain__name__iexact=domain,
                        allow_outbound=True
                    ).first()

        # Fall back to system default
        if not mailbox:
            mailbox = Mailbox.get_system_default()

        if not mailbox:
            msg = "No mailbox available for sending email. Please configure a system default mailbox."
            if fail_silently:
                self.report_incident(msg, "email:no_mailbox", level=6)
                return None
            raise ValueError(msg)

        if group is not None:
            template_prefix = group.get_metadata_value("email_template")
        if template_prefix is None and self.org:
            template_prefix = self.org.get_metadata_value("email_template")
        if template_prefix:
            new_template_name = f"{template_prefix}_{template_name}"
            if EmailTemplate.get_or_load_from_seed(new_template_name):
                template_name = new_template_name

        # Add user to context if not already present
        if context is None:
            context = {}
        if 'user' not in context:
            context['user'] = self.to_dict("basic")
        if group is not None:
            context["group"] = group.to_dict('basic')

        try:
            return mailbox.send_template_email(
                to=self.email,
                template_name=template_name,
                context=context,
                cc=cc,
                bcc=bcc,
                reply_to=reply_to,
                allow_unverified=True,
                **kwargs
            )
        except Exception as e:
            if fail_silently:
                self.report_incident(f"template email send failed ({template_name}): {e}", "email:send_failed", level=6)
                return None
            raise

    # No on_realtime_connected / on_realtime_disconnected here (#6562): a socket
    # connect or disconnect must not touch this row. Presence is the Redis set
    # behind `is_online`, and products that need the edge listen for
    # `mojo.apps.realtime.signals.realtime_connection_changed`.

    def on_realtime_message(self, data):
        # Every authenticated socket reaches this, so nothing here may write
        # the account. `echo` returns its payload, for tests and health checks.
        mtype = None
        if isinstance(data, dict):
            mtype = data.get("message_type") or data.get("type")

        if mtype == "echo":
            payload = data.get("payload") if isinstance(data, dict) else None
            return {"response": {
                "type": "echo",
                "user_id": self.id,
                "payload": payload
            }}

        # Chat message routing
        if mtype and mtype.startswith("chat_"):
            from mojo.apps.chat.handler import handle_chat_message
            result = handle_chat_message(self, data)
            if result:
                return {"response": result}
            return None

        # Assistant message routing
        if mtype and mtype.startswith("assistant_"):
            from mojo.apps.assistant.handler import handle_assistant_message
            result = handle_assistant_message(self, data)
            if result:
                return {"response": result}
            return None

        # Default ack for unrecognized messages
        return {"response": {"type": "ack"}}

    def on_realtime_can_subscribe(self, topic):
        # The project's REALTIME_SUBSCRIBE_HANDLER may narrow the built-in
        # verdict, never widen it (maestro #8874).
        from mojo.apps.realtime import policy
        return policy.allows(self, topic, self._builtin_can_subscribe(topic))

    def _builtin_can_subscribe(self, topic):
        if topic.startswith("chat:"):
            from mojo.apps.chat.models import ChatRoom, ChatMembership
            try:
                room_id = int(topic.split(":")[1])
            except (IndexError, ValueError):
                return False
            room = ChatRoom.objects.filter(pk=room_id).first()
            if not room:
                return False
            # Banned users cannot subscribe
            membership = ChatMembership.objects.filter(room=room, user=self).first()
            if membership and membership.status == "banned":
                return False
            # Group-linked room: check group permission
            if room.group:
                return room.group.user_has_permission(self, ["chat", "manage_chat"])
            # Non-group room: check membership exists and is active/muted
            return membership is not None and membership.status in ("active", "muted")
        if topic.startswith("group:"):
            from mojo.apps.realtime.permissions import (
                can_access_group_topic, get_group_topic_permissions,
            )
            permissions = get_group_topic_permissions(topic)
            if permissions is not None:
                return can_access_group_topic(self, topic, permissions)
            from .group import Group
            if self.has_permission(["view_groups", "manage_groups"]):
                return True
            group = Group.objects.filter(pk=int(topic.split(":")[1])).last()
            if group is None:
                return False
            return group.get_member_for_user(self, check_parents=True) is not None
        if topic == f"user:{self.id}":
            return True
        if topic == "general_announcements":
            return True
        return False

    @classmethod
    def normalize_phone(cls, phone_number):
        from mojo.apps.phonehub.services.phonenumbers import normalize
        return normalize(phone_number)

    @classmethod
    def lookup_from_request(cls, request, phone_as_username=False):
        username = request.DATA.get("username", "")
        email = request.DATA.get("email", "")
        if not isinstance(username, str) or not isinstance(email, str):
            raise merrors.ValueException("invalid_request")
        username = username.lower().strip()
        email = email.lower().strip()
        if not email and username and "@" in username:
            email = username
        phone_number = request.DATA.get("phone_number")
        if not phone_number and phone_as_username:
            phone_number = username
        return cls.lookup(username=username, email=email, phone_number=phone_number)

    @classmethod
    def lookup_from_request_with_source(cls, request, phone_as_username=False):
        username = request.DATA.get("username", "")
        email = request.DATA.get("email", "")
        if not isinstance(username, str) or not isinstance(email, str):
            raise merrors.ValueException("invalid_request")
        username = username.lower().strip()
        email = email.lower().strip()
        phone_number = request.DATA.get("phone_number")

        if not email and username and "@" in username:
            email = username

        if phone_number:
            user = cls.lookup(phone_number=phone_number)
            if user:
                return user, "phone_number"
        if not phone_number and phone_as_username and username and "@" not in username:
            normalized = cls.normalize_phone(username)
            if normalized:
                user = cls.lookup(phone_number=normalized)
                if user:
                    return user, "phone_number"
        if email:
            user = cls.lookup(email=email)
            if user:
                return user, "email"
        if username:
            user = cls.lookup(username=username)
            if user:
                return user, "username"
        return None, None

    @classmethod
    def lookup(cls, username=None, email=None, phone_number=None):
        from django.db.models import Q
        if not username and not email and not phone_number:
            return None
        q = None
        if username:
            q = Q(username=username)
        if email:
            if q is None:
                q = Q(email=email)
            else:
                q |= Q(email=email)
        if phone_number:
            phone_number = cls.normalize_phone(phone_number)
        if phone_number:
            if q is None:
                q = Q(phone_number=phone_number)
            else:
                q |= Q(phone_number=phone_number)
        return User.objects.filter(q).first()

    @classmethod
    def validate_jwt(cls, token, request=None):
        from mojo.helpers import dates
        token_manager = JWToken()
        try:
            jwt_data = token_manager.decode(token, validate=False)
        except Exception:
            return None, "Invalid token"
        if jwt_data.uid is None:
            return None, "Invalid token data"

        if jwt_data.get("token_type") == "user_api_key":
            from mojo.apps.account.models.user_api_key import UserAPIKey
            jti = jwt_data.get("jti")
            if not jti:
                return None, "Invalid token: missing jti"
            key_record = UserAPIKey.objects.filter(jti=jti, is_active=True).select_related("user").first()
            if key_record is None or not key_record.user.is_active:
                return None, "Invalid token: api key not found or revoked"
            if dates.utcnow() > key_record.expires:
                return None, "Token expired"
            token_manager.key = key_record.get_auth_key()
            if not token_manager.is_token_valid(token):
                return None, "Token has invalid signature"
            if key_record.allowed_ips and request and request.ip not in key_record.allowed_ips:
                return None, "Not allowed from this location"
            # Positive provenance is stamped only after the record, expiry,
            # signature and location checks all pass. Downstream global
            # authorities may distinguish this per-user machine credential
            # from group ApiKeys and unknown custom bearer identities without
            # trusting the client-visible JWT claims.
            if request is not None:
                request.user_api_key = key_record
            key_record.touch_last_used()
            return key_record.user, None

        if jwt_data.get("token_type") == "mcp":
            # An OAuth 2.1 access token. Confined to the ONE registered
            # resource path named by its `aud` — see
            # services/oauth_server/tokens.validate_access for the full rule.
            # It is checked here, in the single function every Bearer request
            # passes through, so no endpoint can forget it.
            from mojo.apps.account.services.oauth_server import tokens as oauth_tokens
            return oauth_tokens.validate_access(token, jwt_data, request)

        user = User.objects.filter(id=jwt_data.uid).last()
        if user is None:
            return None, "Invalid token user"
        if not user.is_active:
            # Disabled account: dead on the very next request, same generic
            # error as a missing user — no account-state oracle for holders
            # of stale tokens. (DM-042 kill switch)
            return None, "Invalid token user"
        token_manager.key = user.auth_key
        if not token_manager.is_token_valid(token):
            if token_manager.is_expired:
                return user, "Token expired"
            return user, "Token has invalid signature"
        # verify ip address is allowed
        if isinstance(jwt_data.get("allowed_ips"), list):
            if request and request.ip not in jwt_data.allowed_ips:
                return user, "Not allowed from location"
        # A session signed out on its own (#13119): both of its tokens are
        # refused, the account's other sessions are not. Never "Token
        # expired": a client would refresh on that.
        sid = jwt_data.get("sid")
        if sid:
            from mojo.apps.account.models.revoked_session import RevokedSession
            if RevokedSession.is_revoked(sid):
                return None, "Invalid token"
        user.touch()
        return user, None
