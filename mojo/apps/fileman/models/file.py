from django.db import models, transaction
from mojo.models import MojoModel
from objict import objict
import io
import json
import uuid
import hashlib
import base64
import magic
import mimetypes
from datetime import datetime
import os
from mojo.apps.fileman import utils
from mojo.apps.fileman.models import FileManager
from mojo import errors as me
from mojo.helpers import logit

from .media_project import MediaProject

logger = logit.get_logger("fileman", "fileman.log")

# Marks a one-argument File.set_metadata call (the REST save hook).
_NO_VALUE = object()

# The file list's tag filters (maestro #12676): every tag, any tag.
TAG_FILTER_KEYS = ("tags", "tags__in")
# `tag_list` is the payload property, not a column: a filter on it is dropped
# rather than reaching filter(tag_list=...).
TAG_IGNORED_KEY = "tag_list"


def _every_value(params, key):
    """Every non-empty value sent for `key`, as a list.

    The list path hands build_rest_filters a QueryDict, whose get() keeps
    only the last of a repeated `?tags=1&tags=2`; a `_stats` bundle hands
    it a dict whose value may be a scalar or a list.
    """
    if key not in params:
        return []
    if hasattr(params, "getlist"):
        found = params.getlist(key)
    else:
        found = params.get(key)
        if not isinstance(found, (list, tuple)):
            found = [found]
    return [value for value in found if value not in (None, "")]


# --- shortlink integration helpers -------------------------------------------
# Shortlink is an optional dependency: fileman works fine without it. These
# helpers no-op (or return the direct URL) when the shortlink app is not
# installed, or when the global/per-manager toggle is off.

FILEMAN_SHORTLINK_SOURCE = "fileman"
FILEMAN_SHARE_SOURCE = "fileman-share"


def _shortlink_installed():
    from django.apps import apps
    return apps.is_installed("mojo.apps.shortlink")


def _shortlinks_enabled(file_manager):
    """Effective on/off state for file URL shortening.

    Order of precedence:
      1. If the shortlink app is not installed → False.
      2. Per-FileManager setting `use_shortlinks` (True/False), if set.
      3. Global setting `FILEMAN_USE_SHORTLINKS` (default True).
    """
    if not _shortlink_installed():
        return False
    per_fm = file_manager.get_setting("use_shortlinks", None) if file_manager else None
    if per_fm is not None:
        return bool(per_fm)
    from mojo.helpers.settings import settings
    return bool(settings.get("FILEMAN_USE_SHORTLINKS", True))


def _shortlink_base_url():
    from mojo.helpers.settings import settings
    base = (
        settings.get("SHORTLINK_BASE_URL")
        or settings.get("WEBAPP_BASE_URL")
        or settings.get("BASE_URL", "")
    )
    return (base or "").rstrip("/")


def _compose_short_url(code):
    return f"{_shortlink_base_url()}/s/{code}"


def _extract_code_from_short_url(url):
    # URLs look like "<base>/s/<code>"; take the last path segment.
    if not url:
        return None
    return url.rstrip("/").rsplit("/", 1)[-1] or None


def _get_or_create_shortlink_url(file=None, rendition=None):
    """Return the composed tier-1 short URL for a File or FileRendition.

    If a shortlink_code is already cached on the row and points to an active
    ShortLink, compose and return `<base>/s/<code>`. Otherwise call
    `shortlink.shorten(...)` to mint a new row, write the code back to the
    owning row using a race-safe idempotent UPDATE, and return the URL.

    A stale shortlink_code (row deleted or deactivated) triggers a regenerate.
    """
    from mojo.apps.shortlink import shorten
    from mojo.apps.shortlink.models import ShortLink

    owner = rendition or file
    if owner is None or not getattr(owner, "id", None):
        return None

    # Happy path: cached code + active shortlink row → compose and return.
    code = getattr(owner, "shortlink_code", None)
    if code:
        link = ShortLink.objects.filter(code=code, is_active=True).first()
        if link is not None:
            return _compose_short_url(code)
        # Stale code — null it and mint a fresh link.
        type(owner).objects.filter(pk=owner.pk).update(shortlink_code=None)
        owner.shortlink_code = None

    # Resolve per-FileManager shortlink options.
    file_manager = rendition.file_manager if rendition else file.file_manager
    expire_days = int(file_manager.get_setting("shortlink_expire_days", 0) or 0)
    track_clicks = bool(file_manager.get_setting("shortlink_track_clicks", False))
    owner_user = getattr(owner, "user", None)
    owner_group = getattr(owner, "group", None)
    # FileRendition has no direct user/group — inherit from parent File.
    if rendition is not None:
        owner_user = rendition.original_file.user
        owner_group = rendition.original_file.group

    # Mint a new ShortLink. resolve_file=True → each click regenerates the
    # backend URL via get_direct_download_url().
    kwargs = dict(
        source=FILEMAN_SHORTLINK_SOURCE,
        expire_days=expire_days,
        expire_hours=0,
        track_clicks=track_clicks,
        resolve_file=True,
        bot_passthrough=False,
        user=owner_user,
        group=owner_group,
    )
    if rendition is not None:
        short_url = shorten(rendition=rendition, **kwargs)
    else:
        short_url = shorten(file=file, **kwargs)

    new_code = _extract_code_from_short_url(short_url)
    if not new_code:
        return short_url

    # Race-safe idempotent write: only set if still NULL. If another concurrent
    # call already wrote a code, keep that one (and our minted row becomes a
    # harmless orphan — acceptable waste; cleanup cron can sweep by source+age).
    updated = type(owner).objects.filter(pk=owner.pk, shortlink_code__isnull=True).update(
        shortlink_code=new_code
    )
    if updated == 0:
        # Re-read to pick up the winner's code.
        owner.refresh_from_db(fields=["shortlink_code"])
    else:
        owner.shortlink_code = new_code

    return _compose_short_url(owner.shortlink_code or new_code)


def _mint_share_link(owner, value):
    """Mint a tier-2 share shortlink for a File or FileRendition.

    `value` is `True` or a dict of {expire_days, expire_hours, track_clicks, note}.
    Returns {url, code, expires_at, track_clicks} on success, or
    {status: False, error: ...} when shortlink is unavailable.
    """
    if not _shortlink_installed():
        return {"status": False, "error": "shortlink app is not installed"}

    opts = value if isinstance(value, dict) else {}
    # Sanitize / clamp.
    max_days = getattr(owner, "MAX_SHARE_EXPIRE_DAYS", 3650)
    max_note = getattr(owner, "MAX_SHARE_NOTE_LEN", 512)
    try:
        expire_days = int(opts.get("expire_days", 0) or 0)
    except (TypeError, ValueError):
        expire_days = 0
    expire_days = max(0, min(expire_days, max_days))
    try:
        expire_hours = int(opts.get("expire_hours", 0) or 0)
    except (TypeError, ValueError):
        expire_hours = 0
    expire_hours = max(0, min(expire_hours, 24 * max_days))
    track_clicks = bool(opts.get("track_clicks", False))
    note = opts.get("note")
    if note is not None:
        note = str(note)[:max_note]
    metadata = {"note": note} if note else None

    # Resolve who the sharer is (prefer active request user, fall back to owner's user).
    req = getattr(owner, "active_request", None)
    sharer = getattr(req, "user", None) if req is not None else None
    from mojo.apps.fileman.models.rendition import FileRendition
    if sharer is None:
        if isinstance(owner, FileRendition):
            sharer = owner.original_file.user
        else:
            sharer = getattr(owner, "user", None)

    if isinstance(owner, FileRendition):
        group = owner.original_file.group
    else:
        group = getattr(owner, "group", None)

    from mojo.apps.shortlink import shorten
    kwargs = dict(
        source=FILEMAN_SHARE_SOURCE,
        expire_days=expire_days,
        expire_hours=expire_hours,
        track_clicks=track_clicks,
        resolve_file=True,
        bot_passthrough=False,
        metadata=metadata,
        user=sharer,
        group=group,
    )
    if isinstance(owner, FileRendition):
        short_url = shorten(rendition=owner, **kwargs)
    else:
        short_url = shorten(file=owner, **kwargs)

    code = _extract_code_from_short_url(short_url)
    # Look up the row we just created to capture expires_at.
    from mojo.apps.shortlink.models import ShortLink
    link = ShortLink.objects.filter(code=code).first() if code else None
    expires_at = link.expires_at.isoformat() if (link and link.expires_at) else None
    # NB: key is named `shortlink_code` (not just `code`) to avoid colliding with
    # `mojo.helpers.response.JsonResponse` which injects `code = <http_status>`.
    return {
        "url": short_url,
        "shortlink_code": code,
        "expires_at": expires_at,
        "track_clicks": track_clicks,
    }


def _delete_fileman_shortlinks(file=None, rendition=None):
    """Delete auto-generated shortlink rows for a File or FileRendition on delete.

    Scoped to our `source` values so human-created shortlinks pointing at the
    same file/rendition are preserved.
    """
    if not _shortlink_installed():
        return
    try:
        from mojo.apps.shortlink.models import ShortLink
        q = ShortLink.objects.filter(
            source__in=[FILEMAN_SHORTLINK_SOURCE, FILEMAN_SHARE_SOURCE]
        )
        if rendition is not None:
            q = q.filter(rendition=rendition)
        elif file is not None:
            q = q.filter(file=file)
        else:
            return
        q.delete()
    except Exception as e:
        logger.warning("_delete_fileman_shortlinks: cleanup failed: %s", str(e))


def rendition_folder(file):
    """The folder that holds a file's renditions, or None without a stored name.

    `<folder of the original>/<storage name stem>_renditions`, unique to the
    file (maestro #12694). A file made before storage names were recorded
    (migration 0004) uses its original's stored name, which was unique then too.
    """
    name = file.storage_filename or os.path.basename(file.storage_file_path or "")
    if not name:
        return None
    stem, _ = os.path.splitext(name)
    return os.path.join(os.path.dirname(file.storage_file_path or ""), f"{stem}_renditions")


def in_rendition_folder(file, path):
    """True when `path` lies inside the file's own rendition_folder once any
    `..` is resolved: such a path is unique to the file."""
    folder = rendition_folder(file)
    if not folder or not path:
        return False
    return os.path.normpath(path).startswith(os.path.normpath(folder) + "/")


def rendition_copies_to_keep(file, newest_rows):
    """The older shared copies `file` must leave in place.

    `newest_rows` maps each storage path to this file's newest rendition row
    id for it. Before maestro #12694 document, audio and video renditions were
    stored under the display name, so same-named files share one object, and
    it holds whichever file wrote it last. Every write of a rendition object
    is followed by a new row, so the newest row pointing at the path (in any
    status) is that last writer. Another file's row is newer: the object is
    that file's content and stays. This file's row is the newest: the object
    is this file's content and goes, even while other rows point at it; they
    were showing this file's pages, and a missing preview is better than a
    deleted file's. A path inside this file's own rendition_folder (once any
    `..` is resolved) is unique to it and runs no query. Other paths match on
    the path string alone, in any file manager: a clone shares its original's
    objects, and a narrower match could miss the newer row of a file that
    shares the object and delete that file's content. Two unrelated storages
    with one path string count as one; the cost is a copy kept that could
    have gone.
    """
    older = {path: row_id for path, row_id in newest_rows.items()
             if path and not in_rendition_folder(file, path)}
    if not older:
        return set()
    from django.db.models import Max
    from mojo.apps.fileman.models.rendition import FileRendition
    others = (FileRendition.objects.filter(storage_path__in=list(older))
              .exclude(original_file_id=file.pk)
              .values("storage_path").annotate(newest=Max("id")))
    return {row["storage_path"] for row in others
            if row["newest"] > older[row["storage_path"]]}


class File(models.Model, MojoModel):
    """
    File model representing uploaded files with metadata and storage information
    """

    class RestMeta:
        SENSITIVE_FIELDS = ['upload_token']
        # The storage, the owner and everything that names a stored object are
        # the server's: a body value could point a record at another group's
        # object. The manager is chosen on create by
        # FileManager.resolve_for_file_create.
        NO_SAVE_FIELDS = [
            "file_manager", "user", "storage_filename", "storage_file_path",
            "download_url", "upload_token", "upload_status", "shortlink_code",
            "file_size", "checksum", "category",
            # The summary row is written only by services.describe, through
            # the `description` key; never as a nested related save.
            "file_description",
            # The saved reading is written only by the reading job.
            "file_reading"]
        CAN_CREATE = True
        CAN_DELETE = True
        DEFAULT_SORT = "-created"
        VIEW_PERMS = ["view_fileman", "manage_files", "files", "owner"]
        SAVE_PERMS = ["manage_files", "files", "owner"]
        DELETE_PERMS = ["manage_files", "files", "owner"]
        SEARCH_FIELDS = ["filename", "content_type"]
        POST_SAVE_ACTIONS = [
            "action", "regenerate_renditions", "share", "edit_tags", "description"]
        SEARCH_TERMS = [
            "filename",  "content_type",
            ("group", "group__name"),
            ("file_manager", "file_manager__name")]

        GRAPHS = {
            "upload": {
                "fields": ["id", "filename", "content_type", "file_size", "upload_url"],
            },
            "reference": {
                "fields": ["id", "filename", "content_type", "category"],
            },
            "lifecycle": {
                "fields": [
                    "id", "filename", "content_type", "file_size", "category",
                    "upload_status", "created", "modified", "is_active",
                ],
                "extra": ["user_id", "group_id", "file_manager_id"],
            },
            # The payload key is `tags`, read through the alias `tag_list`: a
            # class attribute named `tags` would make the generic list filter
            # build filter(tags=...) for ?tags= and fail. `description` is
            # the summary row (FileDescription), or null.
            "detailed": {
                "extra": [
                    "url", "renditions", ("tag_list", "tags"),
                    ("description_payload", "description")],
                "graphs": {
                    "group": "basic",
                    "file_manager": "basic",
                    "user": "basic"
                }
            },
            "basic": {
                "fields": ["id", "filename", "content_type", "category"],
                "extra": ["url", "thumbnail"],
            },
            "default": {
                "extra": [
                    "url", "renditions", ("tag_list", "tags"),
                    ("description_payload", "description")],
            },
            "list": {
                "extra": [
                    "url", "renditions", ("tag_list", "tags"),
                    ("description_payload", "description")],
                "graphs": {
                    "group": "basic",
                    "file_manager": "basic",
                    "user": "basic"
                }
            }
        }

    # Upload status choices
    PENDING = 'pending'
    UPLOADING = 'uploading'
    COMPLETED = 'completed'
    FAILED = 'failed'
    EXPIRED = 'expired'

    STATUS_CHOICES = [
        (PENDING, 'Pending Upload'),
        (UPLOADING, 'Uploading'),
        (COMPLETED, 'Upload Completed'),
        (FAILED, 'Upload Failed'),
        (EXPIRED, 'Upload Expired'),
    ]

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True)

    group = models.ForeignKey(
        "account.Group",
        related_name="files",
        null=True,
        blank=True,
        default=None,
        on_delete=models.CASCADE,
        help_text="Group that owns this file"
    )

    user = models.ForeignKey(
        "account.User",
        related_name="files",
        null=True,
        blank=True,
        default=None,
        on_delete=models.SET_NULL,
        help_text="User who uploaded this file"
    )

    file_manager = models.ForeignKey(
        "fileman.FileManager",
        related_name="files",
        on_delete=models.CASCADE,
        help_text="File manager configuration used for this file"
    )

    filename = models.CharField(
        max_length=255,
        db_index=True,
        help_text="User-provided filename"
    )

    storage_filename = models.CharField(
        max_length=255,
        help_text="Storage filename",
        default=None,
        blank=True,
        null=True,
    )

    storage_file_path = models.TextField(
        help_text="Full path to file in storage backend"
    )

    download_url = models.TextField(
        blank=True,
        null=True,
        default=None,
        help_text="Persistent URL for downloading the file, (if allowed)"
    )

    file_size = models.BigIntegerField(
        null=True,
        blank=True,
        help_text="File size in bytes"
    )

    content_type = models.CharField(
        max_length=255,
        db_index=True,
        help_text="MIME type of the file"
    )

    category = models.CharField(
        max_length=255,
        db_index=True,
        default=None,
        blank=True,
        null=True,
        help_text="A category for the file, like 'image', 'document', 'video', etc."
    )

    checksum = models.CharField(
        max_length=128,
        blank=True,
        default="",
        help_text="File checksum (MD5, SHA256, etc.)"
    )

    upload_token = models.CharField(
        max_length=64,
        db_index=True,
        help_text="Unique token for tracking direct uploads"
    )

    upload_status = models.CharField(
        max_length=32,
        choices=STATUS_CHOICES,
        default=PENDING,
        db_index=True,
        help_text="Current status of the file upload"
    )

    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text="Additional file metadata and custom properties"
    )

    is_active = models.BooleanField(
        default=True,
        help_text="Whether this file is active and accessible"
    )

    is_public = models.BooleanField(
        default=False,
        help_text="Whether this file can be accessed without authentication"
    )

    shortlink_code = models.CharField(
        max_length=10,
        null=True,
        blank=True,
        default=None,
        db_index=True,
        help_text="Code of the shortlink that wraps this file's download URL (tier 1, internal)"
    )

    upload_url = None

    # Upper bound on how many rendition roles a single regenerate request
    # may target. Prevents a caller with manage_files from kicking off an
    # unbounded ffmpeg loop on the renditions worker.
    MAX_REGENERATE_ROLES = 20
    # Maximum days a share shortlink may live. Shares above this are clamped.
    MAX_SHARE_EXPIRE_DAYS = 3650
    # Max length of the free-form `note` stored in a share shortlink's metadata.
    MAX_SHARE_NOTE_LEN = 512

    class Meta:
        indexes = [
            models.Index(fields=['upload_status', 'created']),
            models.Index(fields=['file_manager', 'upload_status']),
            models.Index(fields=['group', 'is_active']),
            models.Index(fields=['content_type', 'is_active']),
        ]

    def __str__(self):
        return f"{self.filename} ({self.get_upload_status_display()})"

    def on_rest_pre_save(self, changed_fields, created):
        if created:
            if not hasattr(self, "file_manager") or self.file_manager is None:
                self.file_manager = FileManager.resolve_for_file_create(self.active_request)
                self.group = self.file_manager.group
            if not self.content_type:
                self.content_type = mimetypes.guess_type(self.filename)[0] or 'application/octet-stream'
            self.category = utils.get_file_category(self.content_type)
            if not self.storage_filename:
                self.generate_storage_filename()

    @property
    def is_media_project(self):
        return self.category == MediaProject.FILE_CATEGORY

    @classmethod
    def on_rest_handle_get(cls, request, instance):
        if instance.is_media_project:
            request._sensitive_body_label = "media_project"
            from ..services.media_projects import require_file_scope
            require_file_scope(request, instance)
            return instance.on_rest_get(request)
        return super().on_rest_handle_get(request, instance)

    @classmethod
    def on_rest_list_filter(cls, request, queryset):
        # Projects have an explicit audience-aware list and discovery contract.
        queryset = queryset.exclude(category=MediaProject.FILE_CATEGORY)
        return super().on_rest_list_filter(request, queryset)

    @classmethod
    def on_rest_handle_delete(cls, request, instance):
        instance._require_ordinary_file()
        return super().on_rest_handle_delete(request, instance)

    def _require_ordinary_file(self):
        if self.is_media_project:
            raise me.PermissionDeniedException("Use the Media Project endpoint")

    def on_rest_pre_delete(self):
        self._require_ordinary_file()
        # Remove every rendition's storage object (each row knows its own
        # storage_path — rows made before maestro #12694 use an older layout,
        # so walking rows is the only layout-agnostic way to clean up). An
        # older shared copy another file wrote last is left in place.
        # Also drop the rendition's shortlink rows here — the parent
        # `_delete_fileman_shortlinks(file=self)` below only covers rows
        # whose `file` FK points at this File, and rendition shortlinks
        # have `file=NULL` + `rendition=<id>`. Without this loop, the
        # rendition's SET_NULL cascade would leave orphan inert rows.
        backend = self.file_manager.backend
        removed = []
        renditions = list(self.file_renditions.all())
        newest_rows = {}
        for rendition in renditions:
            if rendition.storage_path:
                newest_rows[rendition.storage_path] = max(
                    rendition.id, newest_rows.get(rendition.storage_path, 0))
        keep = rendition_copies_to_keep(self, newest_rows)
        for rendition in renditions:
            if rendition.storage_path and rendition.storage_path not in keep:
                try:
                    backend.delete(rendition.storage_path)
                    removed.append(rendition.storage_path)
                except Exception as e:
                    logger.warning("on_rest_pre_delete: failed to delete rendition %s (%s): %s",
                                   rendition.id, rendition.storage_path, str(e))
            _delete_fileman_shortlinks(rendition=rendition)
        # Then the original.
        if self.storage_file_path:
            try:
                backend.delete(self.storage_file_path)
                removed.append(self.storage_file_path)
            except Exception as e:
                logger.warning("on_rest_pre_delete: failed to delete original %s: %s",
                               self.storage_file_path, str(e))
        # A CDN keeps serving a deleted object until its TTL; drop its copies.
        if removed:
            backend.invalidate(removed)
        # Drop auto-generated shortlink rows (tier-1 display + tier-2 share)
        # attached to the File itself. Human-created shortlinks (different
        # `source`) stay intact (their FK goes NULL via SET_NULL).
        _delete_fileman_shortlinks(file=self)

    def generate_upload_token(self, commit=False):
        """Generate a unique upload token"""
        self.upload_token = hashlib.sha256(f"{uuid.uuid4()}{datetime.now()}".encode()).hexdigest()[:32]
        if commit:
            self.save()

    def generate_storage_filename(self):
        """Generate a unique filename for storage"""
        self.filename = FileManager.normalize_upload_filename(self.filename)
        name, ext = os.path.splitext(self.filename)
        # timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        unique_id = str(uuid.uuid4())[:8]
        self.storage_filename = f"{name}_{unique_id}{ext}"
        self.storage_file_path = os.path.join(self.file_manager.root_path, self.storage_filename)

    def upload_content_disposition(self, content_disposition=None):
        """The Content-Disposition to store with this file's object, or None.

        An explicit value wins. Otherwise a manager with the
        `force_download_unless_inline_safe` setting (maestro #12345) gets
        `attachment; filename=...` for every type that is not inline-safe, so
        an uploaded HTML or SVG downloads from every link instead of rendering.
        """
        if content_disposition:
            return content_disposition
        manager = self.file_manager
        if manager is None or not manager.get_setting("force_download_unless_inline_safe", False):
            return None
        from mojo.apps.fileman.utils import disposition
        if disposition.is_inline_safe(self.content_type):
            return None
        return disposition.content_disposition(self.filename)

    def request_upload_target(self, content_disposition=None):
        """Return a normalized upload target, rotating local bearer tokens.

        `content_disposition` (maestro #12345) is signed into a direct upload
        and returned in `headers`; the client sends it as given. Without it,
        the manager's `force_download_unless_inline_safe` policy decides.
        """
        if self.upload_status not in (self.PENDING, self.UPLOADING) or self.get_metadata("fileman_import"):
            return None
        content_disposition = self.upload_content_disposition(content_disposition)
        # Filesystem uploads always converge on File.upload_token. The backend's
        # former metadata-token flow was disconnected from the live endpoint.
        if self.file_manager.is_file_system or not self.file_manager.backend.supports_direct_upload():
            self.generate_upload_token(True)
            self.upload_url = f"/api/fileman/upload/{self.upload_token}"
            return {
                "upload_url": self.upload_url,
                "method": "POST",
                "fields": {},
                "headers": {"Content-Type": self.content_type},
            }
        # Passed only when set, so a custom backend with the old signature
        # keeps working for every manager that does not use it.
        extra = {"content_disposition": content_disposition} if content_disposition else {}
        data = self.file_manager.backend.generate_upload_url(
            self.storage_file_path, self.content_type, self.file_size, **extra)
        if isinstance(data, str):
            target = {"upload_url": data, "method": "PUT", "fields": {},
                      "headers": {"Content-Type": self.content_type}}
        else:
            target = {
                "upload_url": data.get("upload_url") or data.get("url"),
                "method": data.get("method", "PUT"),
                "fields": data.get("fields") or {},
                "headers": data.get("headers") or {"Content-Type": self.content_type},
            }
        if content_disposition and target["method"] == "PUT":
            target["headers"].setdefault("Content-Disposition", content_disposition)
        self.upload_url = target["upload_url"]
        return target

    def request_upload_url(self):
        """Backward-compatible URL-only upload target accessor."""
        target = self.request_upload_target()
        return target.get("upload_url") if target else None

    def lifecycle_dict(self):
        """Capability-free authoritative upload state."""
        return {
            "id": self.id,
            "filename": self.filename,
            "content_type": self.content_type,
            "file_size": self.file_size,
            "category": self.category,
            "upload_status": self.upload_status,
            "is_active": self.is_active,
            "user_id": self.user_id,
            "group_id": self.group_id,
            "file_manager_id": self.file_manager_id,
        }

    def get_metadata(self, key, default=None):
        """Get a specific metadata value"""
        return self.metadata.get(key, default)

    def set_metadata(self, key, value=_NO_VALUE):
        """Set a specific metadata value.

        Two uses share this name:
        - Python: `set_metadata(key, value)` sets one key in place.
        - REST: the save path calls `set_<field>(value)` with one argument for
          a `metadata` key in the body, so a one-argument call is an API save.
          It is validated and then saved by the framework's own JSON-field
          save (#7391).
        """
        if value is _NO_VALUE:
            self._save_metadata_from_api(key)
            return
        self.metadata[key] = value

    def _rest_body_moves_group(self, data_dict, request):
        """True when a save body will change the file's group.

        Each value is resolved the way the framework's
        on_rest_save_related_field resolves it, under either name the
        framework takes for the foreign key (`group`, or the column
        `group_id`), in body order, so the last one wins:

        - None, a blank string, 0 or "0" clear the group;
        - an int, or a string int() accepts ("05", " 5 "), names a group. It
          is taken only when it exists and the caller may view it: an
          unknown id raises before anything is saved, and a group the
          caller may not view is skipped. A bool is an int there too;
        - a dict saves the group's own row, and a float, a list or any other
          type is ignored; a string int() refuses raises before the save.

        None of the last kind re-parents the file. A name in NO_SAVE_FIELDS
        writes nothing, as in the framework.
        """
        field = self.get_model_field("group")
        no_save = self.get_no_save_fields()
        if field.name in no_save or field.attname in no_save:
            return False
        group_id = self.group_id
        # A snapshot, as the framework's loop takes: the view check can add
        # and remove request.DATA["graph"] while this walks the body.
        for key, value in list(data_dict.items()):
            if getattr(self.get_model_field(key), "name", None) != field.name:
                continue
            if value is None or (isinstance(value, str) and not value.strip()):
                group_id = None
                continue
            if not isinstance(value, (int, str)):
                continue
            try:
                target = int(value)
            except ValueError:
                continue
            if not target:
                group_id = None
            elif target != group_id and self._rest_may_attach_group(field, target, request):
                group_id = target
        return group_id != self.group_id

    def _rest_may_attach_group(self, field, group_id, request):
        """Whether the framework's save would attach group `group_id`.

        As in on_rest_save_related_field: the group must exist, and the
        caller must pass its VIEW_PERMS unless `group` is in
        NO_FK_VIEW_CHECK_FIELDS. That check re-binds request.group and can
        slim request.DATA["graph"], so both are put back, as the framework
        does after each field.
        """
        from mojo.models.rest import _GRAPH_UNSET, _restore_request_graph

        target = field.related_model.objects.filter(pk=group_id).first()
        if target is None:
            return False
        if field.name in self.get_rest_meta_prop("NO_FK_VIEW_CHECK_FIELDS", []):
            return True
        caller_group = getattr(request, "group", None)
        data = getattr(request, "DATA", None)
        caller_graph = data.get("graph", _GRAPH_UNSET) if hasattr(data, "get") else _GRAPH_UNSET
        try:
            return bool(field.related_model.rest_check_permission(request, "VIEW_PERMS", target))
        finally:
            request.group = caller_group
            _restore_request_graph(request, caller_graph)

    def on_rest_save(self, request, data_dict):
        self._require_ordinary_file()
        # A worker owns the transfer and verifies the final size. The normal
        # client upload actions must not race it or change its destination.
        if self.pk and self.upload_status in (self.PENDING, self.UPLOADING) and self.get_metadata("fileman_import"):
            raise me.ValueException("Wait for the file import to finish")
        if data_dict.get("content_type") == MediaProject.FILE_MIME:
            raise me.ValueException("Use the Media Project endpoint")
        # Refuse a bad `metadata` before the field loop starts. The loop saves
        # a related object in the body (a `user` dict, say) as it reaches that
        # key, so the check in set_metadata alone comes too late for any key
        # ahead of `metadata` (#7391).
        if "metadata" in data_dict:
            self._validate_api_metadata(data_dict["metadata"])
        # `edit_tags` runs after the save. A new file is refused outright: the
        # file would be written before the tag edit could fail, and a retry
        # would make a second file. On an existing file the body's shape, the
        # tag permission and "no group" are checked here, before anything is
        # written. An unknown tag id, a new name without save permission and
        # the 32-tag limit are only known to the action, after the file's
        # other fields are saved. The action checks everything again against
        # the group the file has after the save.
        if "edit_tags" in data_dict:
            if self.pk is None:
                raise me.ValueException(
                    "Tag a file in a later save: edit_tags needs a file that already exists")
            # A body that also moves the file is checked only by the action,
            # against the group the file is in after the save: checking the
            # old group here would refuse a person whose tag rights are in the
            # new one. The action's lock refuses any later move.
            if not self._rest_body_moves_group(data_dict, request):
                from mojo.apps.fileman.services import tags
                tags.check_rest_edit(self, data_dict["edit_tags"], request)
        return super().on_rest_save(request, data_dict)

    def on_rest_saved(self, changed_fields, created):
        super().on_rest_saved(changed_fields, created)
        # A file moved to another group loses its tags: they were the old
        # group's. Reads also skip any link whose tag is in another group.
        if not created and "group" in changed_fields:
            from mojo.apps.fileman.services import tags
            tags.drop_for_group_change(self)
            self.__dict__.pop("_live_tag_links", None)

    def _save_metadata_from_api(self, value):
        """Validate a `metadata` value from the API, then merge it. The merge,
        `__replace` and the guard on the `protected` key are the framework's.
        """
        value = self._validate_api_metadata(value)
        self.on_rest_update_jsonfield("metadata", value, self.active_request)

    def _validate_api_metadata(self, value):
        """Return a `metadata` value from the API as a dict, or raise.

        Metadata must be an object, and a non-null `expires_at` must be an
        ISO 8601 time with a timezone that the expired-file clean-up's own
        reader accepts.
        """
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (json.JSONDecodeError, ValueError):
                pass
        if not isinstance(value, dict):
            raise me.ValueException("metadata must be an object")
        expires_at = value.get("expires_at")
        if expires_at is not None:
            parsed = utils.parse_expires_at(expires_at)
            if parsed is None or parsed.utcoffset() is None:
                raise me.ValueException(
                    "metadata.expires_at must be an ISO 8601 time with a timezone, "
                    "for example 2026-10-01T00:00:00+00:00")
        return value

    @property
    def tag_list(self):
        """The payload's `tags`: `[{id, name, state}]`, suggested and kept only.

        Read from the list's prefetch (one query per page) when it ran, else
        one query for this file.
        """
        from mojo.apps.fileman.services import tags
        links = getattr(self, "_live_tag_links", None)
        if links is None:
            links = tags.live_links(self)
        return tags.payload(self, links)

    def on_action_edit_tags(self, value):
        """`{"edit_tags": {"add": [names], "add_ids": [ids], "keep": [ids],
        "remove": [ids]}}`: change this file's tags as a person.

        Returns None so the normal file response, with its new `tags`, is sent.
        """
        from mojo.apps.fileman.services import tags
        tags.edit_from_rest(self, value, self.active_request)
        self.__dict__.pop("_live_tag_links", None)
        return None

    @property
    def description_payload(self):
        """The payload's `description`: `{summary, state, reason, source, at}`,
        or None when the file has never been described. Read from the list's
        join when it ran, else one query for this file."""
        from mojo.apps.fileman.models import FileDescription
        from mojo.apps.fileman.services import describe
        if self.pk is None:
            return None
        try:
            return describe.as_payload(self.file_description)
        except FileDescription.DoesNotExist:
            return None

    def on_action_description(self, value):
        """`{"description": {"summary": "..."}}`: write this file's summary as a
        person. Every other key is the server's and is ignored.

        Returns None so the normal file response, with its new `description`,
        is sent.
        """
        from mojo.apps.fileman.services import describe
        describe.set_from_rest(self, value, self.active_request)
        self._forget_description()
        return None

    def _forget_description(self):
        # Drop the cached one-to-one (a row or its absence) so the response
        # reads the row just written.
        self._state.fields_cache.pop("file_description", None)

    @classmethod
    def build_rest_filters(cls, request, params):
        """`?tags=3,5` (files with every tag) and `?tags__in=3,5` (any tag).

        Turned into a pk subquery here rather than in on_rest_list_filter, so
        `_mode=count` and `_stats` bundles, which call this directly, give the
        same answer as the list. An empty value means no tag filter.
        """
        from mojo.apps.fileman.services import tags
        values = {key: _every_value(params, key) for key in TAG_FILTER_KEYS}
        sent = [key for key in TAG_FILTER_KEYS if values[key]]
        rest = {
            name: value for name, value in params.items()
            if name not in TAG_FILTER_KEYS
            and name.split("__")[0].split(".")[0] != TAG_IGNORED_KEY}
        if not sent:
            return super().build_rest_filters(request, rest)
        if len(sent) > 1:
            raise me.ValueException(
                "Use tags (files with every tag) or tags__in (files with any), not both")
        key = sent[0]
        ids = tags.parse_filter_ids(values[key], key)
        filters, excludes = super().build_rest_filters(request, rest)
        target = next((name for name in ("pk__in", "id__in") if name not in filters), None)
        if target is None:
            raise me.ValueException("Too many id filters on one request")
        filters[target] = tags.files_with_tags(ids, match_all=(key == "tags"))
        return filters, excludes

    @classmethod
    def on_rest_list_response(cls, request, queryset):
        # GET file/search (maestro #12683): the search ranks exactly the
        # queryset this list would page for the caller. Only that route sets
        # the attribute, on the server.
        if getattr(request, "fileman_search", False):
            from mojo.apps.fileman.services import search
            return search.respond(request, queryset)
        # One query per page for the payload's `tags`, never one per file.
        if (request.DATA.get("download_format", "json") == "json"
                and cls._graph_shows_tags(request.DATA.get("graph") or "list")):
            from mojo.apps.fileman.services import tags
            queryset = tags.with_live_prefetch(queryset)
        if (request.DATA.get("download_format", "json") == "json"
                and cls._graph_shows(request.DATA.get("graph") or "list", "description_payload")):
            # One LEFT JOIN for the payload's `description`, no extra query.
            queryset = queryset.select_related("file_description")
        return super().on_rest_list_response(request, queryset)

    @classmethod
    def queryset_to_dict(cls, qset, graph="default"):
        # The assistant's query and export tools serialize here, not through
        # on_rest_list_response: the same one query per batch for `tags`.
        from django.db.models import QuerySet
        if isinstance(qset, QuerySet) and cls._graph_shows_tags(graph):
            from mojo.apps.fileman.services import tags
            qset = tags.with_live_prefetch(qset)
        if isinstance(qset, QuerySet) and cls._graph_shows(graph, "description_payload"):
            qset = qset.select_related("file_description")
        return super().queryset_to_dict(qset, graph=graph)

    @classmethod
    def _graph_shows_tags(cls, graph):
        return cls._graph_shows(graph, "tag_list")

    @classmethod
    def _graph_shows(cls, graph, name):
        graphs = cls.RestMeta.GRAPHS
        config = graphs.get(graph) or graphs.get("default") or {}
        return any(
            spec == name or (isinstance(spec, (tuple, list)) and spec[0] == name)
            for spec in config.get("extra", []))

    @classmethod
    def on_rest_search_term(cls, request, term):
        """A search word also finds files carrying a tag whose name contains
        it, or whose summary contains it."""
        from django.db.models import Exists, OuterRef, Q
        from mojo.apps.fileman.models import FileDescription, FileTagLink
        from mojo.apps.fileman.services import tags
        return Q(Exists(FileTagLink.objects.filter(
            file_id=OuterRef("pk"),
            state__in=tags.LIVE,
            tag__group_id=OuterRef("group_id"),
            tag__key__icontains=tags.search_key(term)))) | Q(Exists(
                FileDescription.objects.filter(
                    file_id=OuterRef("pk"), summary__icontains=term)))

    _renditions = None
    @property
    def renditions(self):
        if self._renditions is None:
            self._renditions = objict.from_dict({r.role: r.to_dict() for r in self.file_renditions.all()})
        return self._renditions

    @property
    def is_pending(self):
        return self.upload_status == self.PENDING

    @property
    def is_uploading(self):
        return self.upload_status == self.UPLOADING

    @property
    def is_completed(self):
        return self.upload_status == self.COMPLETED

    @property
    def is_failed(self):
        return self.upload_status == self.FAILED

    @property
    def is_expired(self):
        return self.upload_status == self.EXPIRED

    @property
    def url(self):
        return self.generate_download_url()

    @property
    def thumbnail(self):
        r = self.get_rendition_by_role('thumbnail')
        if r:
            return r.url
        return None

    def get_rendition_by_role(self, role):
        prefetched = getattr(self, "_prefetched_objects_cache", {}).get("file_renditions")
        if prefetched is not None:
            # Filtering a related manager discards its prefetch cache. Match
            # first()'s ordering here: queryset ordering, or lowest pk when
            # no ordering was supplied.
            role = self.file_renditions.model._meta.get_field("role").get_prep_value(role)
            matches = (rendition for rendition in prefetched if rendition.role == role)
            if prefetched.ordered:
                return next(matches, None)
            return min(matches, key=lambda rendition: rendition.pk, default=None)
        return self.file_renditions.filter(role=role).first()

    def get_direct_download_url(self, response_content_disposition=None, response_content_type=None):
        """Return the raw backend URL (presigned for private, public for public),
        bypassing any shortlink wrapping. Used by the shortlink resolver and
        as the fallback when shortlinks are disabled.

        `response_content_disposition` / `response_content_type` (maestro
        #12345) override the served headers on a private, non-CDN presigned
        link only. Public and CDN links ignore them — the header stored on the
        object at upload is what covers those.
        """
        if self.is_media_project:
            return None
        manager = self.file_manager
        if manager.uses_cdn:
            # CDN mode never reads or writes the download_url cache: a raw S3
            # URL persisted before the CDN was switched on must not be served,
            # and a CDN link is string formatting plus at most one signature.
            from mojo.apps.fileman.services import cdn
            if manager.is_public:
                return manager.backend.get_url(self.storage_file_path)
            return manager.backend.get_url(
                self.storage_file_path, cdn.link_lifetime(manager))
        effective_public = manager.ensure_public_access_audited(
            file_path=self.storage_file_path,
        )
        if effective_public:
            if not self.download_url:
                self.download_url = manager.backend.get_url(self.storage_file_path)
            return self.download_url
        # Private — regenerate a fresh presigned URL every call.
        overrides = {}
        if response_content_disposition:
            overrides["response_content_disposition"] = response_content_disposition
        if response_content_type:
            overrides["response_content_type"] = response_content_type
        return manager.backend.get_url(
            self.storage_file_path,
            manager.get_setting("urls_expire_in", 3600),
            **overrides,
        )

    def generate_download_url(self):
        """Return the URL clients should use.

        When shortlinks are enabled (global + per-manager toggle, and the
        shortlink app is installed), returns a `/s/<code>` short URL backed
        by a tier-1 ShortLink row tied to this file. Otherwise returns the
        raw backend URL (identical to pre-shortlink behavior).
        """
        if self.is_media_project:
            return None
        if not _shortlinks_enabled(self.file_manager):
            return self.get_direct_download_url()
        return _get_or_create_shortlink_url(self, rendition=None)

    def on_action_action(self, action):
        # Legacy dispatch for the single-verb {"action": "..."} shape.
        # Kept for existing UI compatibility on lifecycle transitions.
        if action == "mark_as_completed":
            self.mark_as_completed(commit=True)
        elif action == "mark_as_failed":
            self.mark_as_failed(commit=True)
        elif action == "mark_as_uploading":
            self.mark_as_uploading(commit=True)
        return self.lifecycle_dict()

    def on_action_regenerate_renditions(self, value):
        """Enqueue a rendition regenerate job.

        Triggered by {"regenerate_renditions": true | ["role1", "role2"]}.
        - value=True → regenerate all default roles
        - value=list → regenerate only the named roles
        """
        roles = value if isinstance(value, list) else None
        self.publish_regenerate_renditions(roles=roles)
        return {"queued": True, "roles": roles}

    def on_action_share(self, value):
        """Mint a new tier-2 share shortlink for this file.

        Triggered by {"share": true | {"expire_days": 30, "track_clicks": true, "note": "..."}}.
        Returns {url, code, expires_at, track_clicks}. If shortlink is not
        installed, returns {status: False, error: "..."}.
        """
        return _mint_share_link(self, value)

    def set_filename(self, filename):
        self.filename = filename
        if not self.content_type:
            self.content_type = mimetypes.guess_type(filename)[0]
            self.category = utils.get_file_category(self.content_type)


    def publish_renditions(self):
        """Enqueue an async job to build all automatic renditions for this file.

        Uses transaction.on_commit so the worker never reads pre-commit state,
        and an idempotency key so repeat publishes for the same file collapse.
        """
        from mojo.apps import jobs

        file_id = self.id
        if not file_id:
            return None

        def _publish():
            try:
                jobs.publish(
                    "mojo.apps.fileman.asyncjobs.process_file_renditions",
                    {"file_id": file_id},
                    channel="renditions",
                    idempotency_key=f"renditions:{file_id}",
                    max_exec_seconds=1800,
                )
            except Exception as e:
                logger.exception("publish_renditions: file %s failed: %s", file_id, str(e))

        # on_commit fires immediately when there is no active transaction,
        # so this works in both request-wrapped and standalone code paths.
        transaction.on_commit(_publish)

    def announce_completed(self):
        """Send `signals.file_completed` once the upload's transaction commits."""
        if not self.id:
            return
        from mojo.apps.fileman import signals
        signals.announce(
            signals.file_completed, File, file_id=self.id, group_id=self.group_id)

    def publish_regenerate_renditions(self, roles=None):
        """Enqueue an async job to regenerate renditions (all or specified roles).

        `roles` is sanitized: non-iterables become None (regenerate all);
        each entry is coerced to a stripped string, blanks dropped, duplicates
        collapsed, and the list is capped at MAX_REGENERATE_ROLES to prevent
        unbounded worker loops from a compromised/overeager caller.
        """
        from mojo.apps import jobs

        file_id = self.id
        if not file_id:
            return None

        sanitized = None
        if roles:
            if isinstance(roles, str) or not hasattr(roles, "__iter__"):
                # Not a list — ignore silently; caller gets a full regenerate.
                sanitized = None
            else:
                sanitized = []
                seen = set()
                for r in roles:
                    if not isinstance(r, str):
                        continue
                    r = r.strip()
                    # Dedupe (order-preserving): the cap alone does not stop
                    # ["thumbnail"] * 20 from rendering the same role 20 times,
                    # which multiplies the per-role cost by 20 for every
                    # renderer — the very thing MAX_REGENERATE_ROLES guards.
                    if r and r not in seen:
                        seen.add(r)
                        sanitized.append(r)
                sanitized = sanitized[: self.MAX_REGENERATE_ROLES] or None

        payload = {"file_id": file_id}
        if sanitized:
            payload["roles"] = sanitized

        def _publish():
            try:
                jobs.publish(
                    "mojo.apps.fileman.asyncjobs.regenerate_renditions",
                    payload,
                    channel="renditions",
                    max_exec_seconds=1800,
                )
            except Exception as e:
                logger.exception("publish_regenerate_renditions: file %s failed: %s", file_id, str(e))

        transaction.on_commit(_publish)

    def mark_as_uploading(self, commit=False):
        """Mark file as currently being uploaded"""
        self.upload_status = self.UPLOADING
        if commit:
            self.atomic_save()

    def mark_as_completed(self, file_size=None, checksum=None, commit=False):
        """Transition once to completed and publish renditions only for the winner."""
        if not commit or self.pk is None:
            if self.upload_status == self.COMPLETED:
                return False
            if self.upload_status in (self.FAILED, self.EXPIRED):
                return False
            if file_size is not None:
                self.file_size = file_size
            if checksum:
                self.checksum = checksum
            if not self.file_manager.backend.exists(self.storage_file_path):
                self.upload_status = self.FAILED
                return False
            self.upload_status = self.COMPLETED
            self.upload_token = ""
            self.publish_renditions()
            self.announce_completed()
            return True

        with transaction.atomic():
            current = type(self).objects.select_for_update().select_related("file_manager").get(pk=self.pk)
            if current.upload_status == self.COMPLETED:
                self.upload_status = current.upload_status
                self.upload_token = current.upload_token
                return False
            if current.upload_status in (self.FAILED, self.EXPIRED):
                self.upload_status = current.upload_status
                return False
            backend = current.file_manager.backend
            if file_size is not None:
                current.file_size = file_size
            if checksum:
                current.checksum = checksum
            if not backend.exists(current.storage_file_path):
                current.upload_status = self.FAILED
                current.save(update_fields=["upload_status", "modified"])
                self.upload_status = current.upload_status
                return False
            actual_size = backend.get_file_size(current.storage_file_path)
            if current.file_size is not None and actual_size is not None and actual_size != current.file_size:
                backend.delete(current.storage_file_path)
                current.upload_status = self.FAILED
                current.upload_token = ""
                current.save(update_fields=["upload_status", "upload_token", "modified"])
                self.upload_status = current.upload_status
                self.upload_token = current.upload_token
                return False
            actual_type = backend.get_content_type(current.storage_file_path)
            if actual_type and current.file_size != 0:
                actual_type = FileManager.normalize_upload_mime_type(actual_type)
                # The declared type and the backend-observed type are each
                # policy-gated independently.  They are not required to be
                # identical: browser File.type follows the filename and the
                # rendition pipeline deliberately sniffs mislabeled images.
                if not current.file_manager.can_upload_mime_type(actual_type):
                    backend.delete(current.storage_file_path)
                    current.upload_status = self.FAILED
                    current.upload_token = ""
                    current.save(update_fields=["upload_status", "upload_token", "modified"])
                    self.upload_status = current.upload_status
                    self.upload_token = current.upload_token
                    return False
            current.upload_status = self.COMPLETED
            current.upload_token = ""
            current.save(update_fields=["upload_status", "upload_token", "file_size", "checksum", "modified"])
            current.publish_renditions()
            current.announce_completed()
            self.upload_status = current.upload_status
            self.upload_token = current.upload_token
            self.file_size = current.file_size
            self.checksum = current.checksum
            return True

    def mark_as_failed(self, error_message=None, commit=False):
        """Mark file upload as failed"""
        self.upload_status = self.FAILED
        if error_message:
            self.set_metadata('error_message', error_message)
        if commit:
            self.atomic_save()

    def mark_as_expired(self):
        """Mark file upload as expired"""
        self.upload_status = self.EXPIRED
        self.save(update_fields=['upload_status', 'modified'])

    def get_file_extension(self):
        """Get the file extension"""
        import os
        return os.path.splitext(self.filename)[1].lower()

    def get_human_readable_size(self):
        """Get human readable file size"""
        if not self.file_size:
            return "Unknown"

        size = float(self.file_size)
        for unit in ['B', 'KB', 'MB', 'GB', 'TB', 'PB']:
            if size < 1024.0 or unit == 'PB':
                return f"{size:.1f} {unit}"
            size /= 1024.0

    def can_be_accessed_by(self, user=None, group=None):
        """Check if file can be accessed by user/group"""
        if not self.is_active or self.is_media_project:
            return False

        if self.is_public:
            return True

        if user and self.user == user:
            return True

        if group and self.group == group:
            return True

        return False

    def on_rest_save_file(self, name, file):
        self._require_ordinary_file()
        req = self.active_request
        if (req and self.pk and getattr(self, "file_manager", None)
                and not getattr(self, "_created_from_file", False)):
            # Replacing a stored File's bytes needs the upload rule for its
            # storage, checked before anything changes.
            self.file_manager.require_write_right(req)
        self.content_type = file.content_type
        self.category = utils.get_file_category(self.content_type)
        self.set_filename(file.name)
        self.file_size = getattr(file, "size", None)
        if not getattr(self, "file_manager", None):
            if req:
                self.file_manager = FileManager.get_from_request(req)
                if self.file_manager is not None:
                    self.file_manager.require_write_right(req)
            else:
                self.file_manager = FileManager.get_for_user_group(self.user, self.group)
        self.generate_storage_filename()
        self.mark_as_uploading(True)
        disposition = self.upload_content_disposition()
        extra = {"content_disposition": disposition} if disposition else {}
        self.file_manager.backend.save(file, self.storage_file_path, self.content_type, **extra)
        self.mark_as_completed(commit=True)

    @classmethod
    def create_from_file(cls, file, name, request=None, user=None, group=None, file_manager=None):
        """Create a new file instance from a file"""
        if file_manager is None:
            if request:
                file_manager = FileManager.get_from_request(request)
                if file_manager is not None:
                    file_manager.require_write_right(request)
            else:
                file_manager = FileManager.get_for_user_group(user, group)
        instance = cls()
        instance.filename = file.name
        instance.file_size = file.size
        instance.file_manager = file_manager
        instance.user = user
        instance.group = group
        instance.set_filename(file.name)
        instance.category = utils.get_file_category(instance.content_type)
        instance.on_rest_pre_save({}, True)
        instance.save()

        # now we need to upload the file; its storage was checked above, so
        # this is not a replacement of an existing File's bytes
        instance._created_from_file = True
        instance.on_rest_save_file(name, file)

        return instance

    @classmethod
    def _inline_rest_file(cls, related_instance, related_field_name, field_value, request):
        """Create one inline File with an explicit real actor and parent scope."""
        from mojo.models.rest import _resolve_stamp_actor

        value = field_value.strip()
        if not value or value.lstrip("+-").isdigit():
            raise me.ValueException("File relation requires a positive integer id, null, or inline base64 data")

        mime_type = None
        b64_data = value
        if value.startswith("data:"):
            if "," not in value:
                raise me.ValueException("Invalid inline file data")
            header, b64_data = value.split(",", 1)
            header_parts = header[5:].split(";")
            if len(header_parts) < 2 or header_parts[-1].lower() != "base64":
                raise me.ValueException("Invalid inline file data")
            mime_type = FileManager.normalize_upload_mime_type(header_parts[0])

        missing_padding = len(b64_data) % 4
        if missing_padding:
            b64_data += "=" * (4 - missing_padding)
        try:
            file_bytes = base64.b64decode(b64_data, validate=True)
        except (TypeError, ValueError, base64.binascii.Error):
            raise me.ValueException("Invalid inline file data")
        if not file_bytes:
            raise me.ValueException("Invalid inline file data")
        if mime_type is None:
            mime_type = FileManager.normalize_upload_mime_type(
                magic.from_buffer(file_bytes, mime=True))

        actor = _resolve_stamp_actor(request)
        group = getattr(request, "group", None)
        scope_resolver = getattr(
            related_instance, f"resolve_{related_field_name}_file_upload_scope", None)
        if callable(scope_resolver):
            scope = scope_resolver(request)
            if not isinstance(scope, dict) or set(scope) - {"group"}:
                raise me.ValueException("Invalid inline File upload scope")
            group = scope.get("group")
        if group is not None:
            if (getattr(getattr(group, "_meta", None), "label_lower", None) != "account.group"
                    or not group.is_effectively_active()):
                raise me.PermissionDeniedException("File upload scope unavailable")
        if actor is None and group is None:
            raise me.PermissionDeniedException("File upload scope unavailable")

        if group is not None and FileManager._existing_for_group(group) is None:
            # Refuse before get_for_user_group creates the group's storage.
            if not FileManager._may_create_for(request, group, inline=True):
                raise me.PermissionDeniedException("File upload scope unavailable")
        file_manager = FileManager.get_for_user_group(user=actor, group=group)
        if file_manager is None:
            raise me.ValueException("File storage unavailable")
        if group is not None:
            # The caller's own user storage (group None) is unchanged.
            file_manager.require_write_right(request, inline=True)
        ext = mimetypes.guess_extension(mime_type) or ""
        file_obj = io.BytesIO(file_bytes)
        file_obj.name = f"{related_field_name}{ext}"
        file_obj.content_type = mime_type
        file_obj.size = len(file_bytes)
        return cls.create_from_file(
            file_obj, file_obj.name, user=actor, group=group,
            file_manager=file_manager)

    @classmethod
    def resolve_rest_related_candidate(
            cls, related_instance, related_field_name, field_value,
            current_instance, request):
        """Resolve one strict File relation candidate without assigning it."""
        if type(field_value) is int and field_value > 0:
            try:
                candidate = cls.objects.get(pk=field_value)
            except cls.DoesNotExist:
                raise me.PermissionDeniedException(
                    "File unavailable", branch="file_relation_missing",
                    model_name="File", event_type="fk_attach_denied")

            candidate._require_ordinary_file()
            original_group = getattr(request, "group", None)
            try:
                allowed = cls.rest_check_permission(
                    request, "VIEW_PERMS", candidate)
            finally:
                request.group = original_group
            if not allowed:
                raise me.PermissionDeniedException(
                    "File unavailable", branch="file_relation_not_viewable",
                    model_name="File", event_type="fk_attach_denied")
        elif isinstance(field_value, str):
            candidate = cls._inline_rest_file(
                related_instance, related_field_name, field_value, request)
        else:
            raise me.ValueException(
                "File relation requires a positive integer id, null, or inline base64 data")

        validator = getattr(
            related_instance, f"validate_{related_field_name}_file", None)
        if callable(validator):
            validator(candidate, request)
        return candidate

    @classmethod
    def on_rest_related_save(cls, related_instance, related_field_name, field_value, current_instance=None):
        # this allows us to handle json posts with inline base64 file data
        if isinstance(field_value, str):
            mime_type = None
            b64_data = field_value

            # Check for and parse Data URL scheme (e.g., "data:image/png;base64,iVBOR...")
            if field_value.startswith('data:') and ',' in field_value:
                header, b64_data = field_value.split(',', 1)
                mime_type = header.split(';')[0].split(':')[1]

            # Fix incorrect padding, which can occur with base64 strings from web clients
            missing_padding = len(b64_data) % 4
            if missing_padding:
                b64_data += '=' * (4 - missing_padding)

            try:
                file_bytes = base64.b64decode(b64_data)
            except (TypeError, base64.binascii.Error):
                # If decoding fails, it's not a valid base64 string.
                # In a real app, you might want to raise a validation error here.
                return

            # If mime_type wasn't in the data URL, detect it with python-magic
            if not mime_type:
                mime_type = magic.from_buffer(file_bytes, mime=True)

            # Safely guess the extension, defaulting to an empty string if unknown
            ext = mimetypes.guess_extension(mime_type) or ''

            file_obj = io.BytesIO(file_bytes)
            file_obj.name = f"{related_field_name}{ext}"
            file_obj.content_type = mime_type
            file_obj.size = len(file_bytes)

            # now we need to upload the file
            instance = cls.create_from_file(file_obj, file_obj.name)
            setattr(related_instance, related_field_name, instance)

        elif isinstance(field_value, int):
            # assume file id
            instance = File.objects.get(id=field_value)
            setattr(related_instance, related_field_name, instance)
