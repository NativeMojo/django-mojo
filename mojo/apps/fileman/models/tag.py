from django.db import IntegrityError, models, transaction
from django.db.models import Count, F, Q

from mojo import errors as me
from mojo.models import MojoModel


class FileTag(models.Model, MojoModel):
    """A group's tag. Files carry tags through FileTagLink rows.

    `name` is the tag as a person first typed it, cleaned; `key` is its
    casefolded form and is what makes two names the same tag. Only
    `mojo.apps.fileman.services.tags` writes `key` (through `set_name`) and
    the link rows.
    """

    class RestMeta:
        VIEW_PERMS = ["view_fileman", "manage_files", "files"]
        SAVE_PERMS = ["manage_files", "files"]
        DELETE_PERMS = ["manage_files", "files"]
        GROUP_FIELD = "group"
        NO_SAVE_FIELDS = ["group", "key", "created_by"]
        CREATED_BY_OWNER_FIELD = "created_by"
        SEARCH_FIELDS = ["name"]
        CAN_CREATE = True
        CAN_DELETE = True
        GRAPHS = {
            "basic": {
                "fields": ["id", "name"],
            },
            "default": {
                "fields": ["id", "name", "created", "modified"],
                "extra": [("get_file_count", "file_count")],
            },
            "list": {
                "fields": ["id", "name", "created", "modified"],
                "extra": [("get_file_count", "file_count")],
            },
        }

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    group = models.ForeignKey(
        "account.Group",
        related_name="file_tags",
        on_delete=models.CASCADE,
        help_text="Group that owns this tag")

    name = models.CharField(max_length=64, help_text="The tag as first typed, cleaned")

    # 192 = 3 x 64: casefolding turns one character into at most three
    # ("\ufb03" -> "ffi"). services.tags.MAX_KEY is the same bound.
    key = models.CharField(max_length=192, help_text="casefold(name); unique in the group")

    created_by = models.ForeignKey(
        "account.User",
        related_name="+",
        null=True,
        blank=True,
        default=None,
        on_delete=models.SET_NULL,
        help_text="Who made the tag")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["group", "key"], name="fileman_filetag_group_key"),
        ]

    def __str__(self):
        return self.name

    def set_name(self, value):
        """REST and Python setter: clean the name and derive its key.

        No duplicate check here: on create the group is stamped after the
        field loop, so `on_rest_pre_save` does it.
        """
        from mojo.apps.fileman.services import tags
        self.name, self.key = tags.clean_name(value)

    def on_rest_pre_save(self, changed_fields, created):
        from mojo.apps.fileman.services import tags
        if created:
            if self.group_id is None:
                raise me.ValueException("A tag needs a group")
            if FileTag.objects.filter(group_id=self.group_id).count() >= tags.MAX_PER_GROUP:
                raise me.ValueException(
                    f"This group already has {tags.MAX_PER_GROUP} tags, the most it can have")
        if not self.key:
            raise me.ValueException("A tag needs a name")
        if created or "name" in changed_fields:
            tags.refuse_duplicate(self)

    def atomic_save(self):
        # The unique constraint is the backstop for two writers racing past
        # the check in on_rest_pre_save: the loser gets the same 400. Not
        # wrapped in atomic(): save_now commits, which an atomic block forbids.
        try:
            return super().atomic_save()
        except IntegrityError:
            if transaction.get_connection().in_atomic_block:
                # A caller's transaction is now aborted; no lookup can run.
                raise
            from mojo.apps.fileman.services import tags
            tags.refuse_duplicate(self)
            raise

    @classmethod
    def on_rest_list_sort(cls, request, queryset):
        # With no ?sort=, a group's tags come back by name, case ignored.
        if not request.DATA.get("sort"):
            request.DATA.pop("sort", None)
            return queryset.order_by("key", "id")
        return super().on_rest_list_sort(request, queryset)

    @classmethod
    def on_rest_list_response(cls, request, queryset):
        # Every row's file_count comes from the page query itself, never one
        # query per tag. Annotated here, not in on_rest_list_filter, so the
        # aggregation modes (_mode=count/top/...) never see the GROUP BY.
        from mojo.apps.fileman.services import tags
        queryset = queryset.annotate(n_files=Count("links", filter=Q(
            links__state__in=tags.LIVE, links__file__group_id=F("group_id"))))
        return super().on_rest_list_response(request, queryset)

    def get_file_count(self):
        """How many files of this tag's group carry it (suggested or kept).

        A file moved to another group without its links being dropped (host
        code saving `group` directly) is not counted.
        """
        count = getattr(self, "n_files", None)
        if count is not None:
            return count
        from mojo.apps.fileman.services import tags
        return self.links.filter(state__in=tags.LIVE, file__group_id=self.group_id).count()


class FileTagLink(models.Model, MojoModel):
    """One tag on one file, with where it came from and its state.

    `removed` stays as a row: it is what stops the reader or host code
    putting back a tag a person took off. Written only by
    `mojo.apps.fileman.services.tags`. No REST route.
    """

    SUGGESTED = "suggested"
    KEPT = "kept"
    REMOVED = "removed"
    STATES = (SUGGESTED, KEPT, REMOVED)

    class RestMeta:
        # No VIEW_PERMS on purpose: a list filter that walks into this table
        # (`?tag_links__...`) fails closed for everyone but a superuser.
        DENY_AI = True

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    file = models.ForeignKey(
        "fileman.File",
        related_name="tag_links",
        on_delete=models.CASCADE)

    tag = models.ForeignKey(
        FileTag,
        related_name="links",
        on_delete=models.CASCADE)

    # suggested | kept | removed. Checked in the service; no `choices`.
    state = models.CharField(max_length=12)

    # user | ai | a short host word (^[a-z0-9_]{1,16}$). No `choices`: a
    # closed list would need a migration for every host word.
    source = models.CharField(max_length=16)

    added_by = models.ForeignKey(
        "account.User",
        related_name="+",
        null=True,
        blank=True,
        default=None,
        on_delete=models.SET_NULL)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["file", "tag"], name="fileman_filetaglink_file_tag"),
        ]
        indexes = [
            models.Index(fields=["tag", "state"]),
        ]

    def __str__(self):
        return f"{self.file_id}:{self.tag_id} {self.state}"
