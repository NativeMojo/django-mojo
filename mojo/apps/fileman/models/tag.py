from django.db import IntegrityError, models, transaction
from mojo.models import MojoModel
from mojo import errors as me


class FileTag(models.Model, MojoModel):
    """
    A group's tag. Files carry tags through FileTagLink rows, so a rename is
    one write here and every file follows. All writes to `key` and to links go
    through mojo.apps.fileman.services.tags.
    """

    class RestMeta:
        VIEW_PERMS = ["view_fileman", "manage_files", "files"]
        SAVE_PERMS = ["manage_files", "files"]
        DELETE_PERMS = ["manage_files", "files"]
        GROUP_FIELD = "group"
        NO_SAVE_FIELDS = ["group", "key", "created_by"]
        CREATED_BY_OWNER_FIELD = "created_by"
        SEARCH_FIELDS = ["name"]
        DEFAULT_SORT = "name"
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
        "account.Group", related_name="file_tags", on_delete=models.CASCADE,
        help_text="Group that owns this tag")
    name = models.CharField(max_length=64, help_text="The tag as first typed, cleaned")
    # casefold() turns one character into at most three ("ﬃ" -> "ffi"), so the
    # key column is three times the 64-character name.
    key = models.CharField(max_length=192, help_text="name.casefold(); unique per group")
    created_by = models.ForeignKey(
        "account.User", related_name="+", null=True, blank=True, default=None,
        on_delete=models.SET_NULL)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["group", "key"], name="fileman_filetag_group_key"),
        ]

    def __str__(self):
        return self.name

    def set_name(self, value):
        from mojo.apps.fileman.services import tags
        self.name, self.key = tags.clean_name(value)

    def on_rest_pre_save(self, changed_fields, created):
        from mojo.apps.fileman.services import tags
        if created:
            if self.group_id is None:
                raise me.ValueException("A tag needs a group")
            tags.check_group_room(self.group_id)
        if created or "name" in changed_fields:
            if not self.key:
                raise me.ValueException("A tag needs a name")
            tags.refuse_duplicate(self)

    def atomic_save(self):
        try:
            with transaction.atomic():
                self.save()
        except IntegrityError:
            # The unique constraint is the backstop for two concurrent writes.
            from mojo.apps.fileman.services import tags
            tags.refuse_duplicate(self)
            raise

    @classmethod
    def on_rest_list_filter(cls, request, queryset):
        return cls.with_file_counts(super().on_rest_list_filter(request, queryset))

    @classmethod
    def with_file_counts(cls, queryset):
        """Annotate how many files carry each tag, in the same query."""
        from mojo.apps.fileman.services import tags
        return queryset.annotate(
            n_files=models.Count("links", filter=models.Q(links__state__in=tags.LIVE)))

    def get_file_count(self):
        n_files = getattr(self, "n_files", None)
        if n_files is not None:
            return n_files
        from mojo.apps.fileman.services import tags
        return self.links.filter(state__in=tags.LIVE).count()
