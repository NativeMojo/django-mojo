from copy import copy

from django.db import models
from mojo import errors as me
from mojo.helpers.request import is_request_user, is_key_backed_session
from mojo.models import MojoModel


class Conversation(models.Model, MojoModel):
    """A multi-turn assistant conversation owned by a single user."""

    user = models.ForeignKey("account.User", on_delete=models.CASCADE,
                             related_name="assistant_conversations")
    group = models.ForeignKey("account.Group", on_delete=models.SET_NULL,
                              null=True, blank=True, related_name="assistant_conversations")
    title = models.CharField(max_length=255, blank=True, default="")
    metadata = models.JSONField(default=dict, blank=True)

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ["-modified"]

    class RestMeta:
        NO_REST_SAVE = True
        CAN_CREATE = False
        CAN_UPDATE = False
        VIEW_PERMS = ["view_admin", "owner"]
        OWNER_FIELD = "user"
        CAN_DELETE = True
        GRAPHS = {
            "customer": {
                "fields": ["id", "title", "created", "modified"],
                "extra": [("get_customer_binding", "binding")],
            },
            "customer_detail": {
                "fields": ["id", "title", "created", "modified"],
                "extra": [("get_customer_binding", "binding"),
                          ("get_customer_messages", "messages")],
            },
            "default": {
                "fields": ["id", "title", "created", "modified"],
                "graphs": {"user": "basic"},
            },
            "detail": {
                "fields": ["id", "title", "created", "modified", "messages"],
                "graphs": {"messages": "default", "user": "basic"},
                "extra": [("get_pending_actions", "pending_actions")],
            },
        }

    @classmethod
    def rest_viewer_can_list_all(cls, request):
        # Even a platform operator cannot list every private customer partition.
        # Native/generic filters and aggregations consult this public relation
        # policy before joining through User/Group.assistant_conversations.
        return False

    @classmethod
    def _can_read_history(cls, request):
        return (request.user.is_authenticated and is_request_user(request)
                and not is_key_backed_session(request))

    def check_view_permission(self, perms, request):
        from mojo.apps.assistant.services import profiles
        access = getattr(request, "_customer_access", None)
        if profiles.marked(self) or access is not None:
            if access is None:
                return False
            try:
                access.validate_conversation(self)
                return True
            except profiles.CustomerRefused:
                return False
        return self._can_read_history(request) and (
            self.user_id == request.user.pk or request.user.has_permission("view_admin"))

    def check_edit_permission(self, perms, request):
        # DELETE selects the edit hook; customer scope is identical for both.
        return self.check_view_permission(perms, request)

    def on_rest_save(self, request, data_dict):
        # NO_REST_SAVE is not a framework gate. Conversations are created only
        # by the supported chat/context paths, never generic model writes.
        raise me.PermissionDeniedException("Conversation saves are not supported")

    def save(self, *args, **kwargs):
        from mojo.apps.assistant.services import profiles
        prior = type(self).objects.filter(pk=self.pk).values(
            "user_id", "group_id", "metadata").first() if self.pk else None
        old_marked = prior is not None and isinstance(prior["metadata"], dict) and profiles.MARKER in prior["metadata"]
        new_marked = profiles.marked(self)
        if old_marked or new_marked:
            if prior is None:
                if not getattr(self, "_customer_create", False):
                    raise me.PermissionDeniedException("Customer binding is server-owned")
            elif (old_marked != new_marked or prior["user_id"] != self.user_id
                  or prior["group_id"] != self.group_id
                  or prior["metadata"].get(profiles.MARKER) != self.metadata.get(profiles.MARKER)):
                raise me.PermissionDeniedException("Customer binding is immutable")
        return super().save(*args, **kwargs)

    @classmethod
    def create_customer(cls, access, title):
        access = access.refresh()
        instance = cls(user=access.user, group=access.group, title=title,
                       metadata={"customer_assistant": access.marker})
        instance._customer_create = True
        instance.save()
        del instance._customer_create
        return instance

    @classmethod
    def rest_resolve_request_graph(cls, request, default_graph="default", instance=None):
        if str(request.DATA.get("graph", default_graph)).startswith("customer") and not getattr(request, "_customer_access", None):
            raise me.PermissionDeniedException("Customer graph requires customer scope")
        return super().rest_resolve_request_graph(request, default_graph, instance=instance)

    def get_customer_binding(self):
        from mojo.apps.assistant.services.profiles import MARKER
        return {"profile": self.metadata[MARKER]["profile"], "group": self.group_id,
                "user": self.user_id, "context_key": self.metadata[MARKER]["context_key"]}

    def get_customer_messages(self):
        from mojo.apps.assistant.services.profiles import passive_blocks
        limit = getattr(self, "_customer_history_limit", 40)
        rows = self.messages.filter(role__in=["user", "assistant"]).order_by("-created", "-pk")[:limit]
        return [{"id": row.pk, "role": row.role, "content": row.content,
                 "blocks": passive_blocks(row.blocks), "duration_ms": row.duration_ms,
                 "created": row.created.isoformat()} for row in reversed(list(rows))]

    @classmethod
    def _audit_history_read(cls, request, operation, instance=None):
        # Oversight is global: never stamp an audit with a caller-selected tenant.
        audit_request = copy(request)
        audit_request.group = None
        details = {"operation": operation}
        if instance is not None:
            details.update(conversation_id=instance.pk, owner_id=instance.user_id)
        cls.class_logit(audit_request, details, kind="assistant:conversation_read",
                        model_id=instance.pk if instance is not None else 0)

    @classmethod
    def on_rest_list_filter(cls, request, queryset):
        if not cls._can_read_history(request):
            raise me.PermissionDeniedException("Conversation history requires a user session")
        from mojo.apps.assistant.services import profiles
        access = getattr(request, "_customer_access", None)
        if access is not None:
            access = access.refresh()
            return super().on_rest_list_filter(request, queryset.filter(
                user=access.user, group=access.group,
                metadata__customer_assistant=access.marker))
        queryset = profiles.exclude_customer(queryset)
        oversight = request.user.has_permission("view_admin")
        if not oversight:
            queryset = queryset.filter(user=request.user)
        queryset = super().on_rest_list_filter(request, queryset)
        # This boundary also covers REST exports and aggregate queries, whose
        # response paths do not invoke an instance's on_rest_get hook.
        if oversight and queryset.exclude(user=request.user).exists():
            cls._audit_history_read(request, "list")
        return queryset

    def on_rest_get(self, request, graph="default"):
        from mojo.apps.assistant.services import profiles
        access = getattr(request, "_customer_access", None)
        if profiles.marked(self) or access is not None:
            if access is None:
                raise me.PermissionDeniedException("Conversation not found")
            access.validate_conversation(self)
            self._customer_history_limit = access.profile.limits["history_messages"]
            request.DATA["graph"] = "customer_detail"
            return super().on_rest_get(request, graph="customer_detail")
        response = super().on_rest_get(request, graph=graph)
        if self.user_id != request.user.pk:
            self._audit_history_read(request, "detail", instance=self)
        return response

    def get_pending_actions(self):
        """Current state of this conversation's approval cards, in one query.

        Message blocks carry the card AS PROPOSED. Re-loading a history without
        this would offer Approve on an action that expired an hour ago; with it,
        resolved and expired cards render inert.
        """
        from mojo.apps.assistant.services import approvals

        return approvals.states_for_conversation(self)

    def __str__(self):
        return f"Conversation {self.pk} ({self.user})"


class Message(models.Model, MojoModel):
    """A single message in an assistant conversation (user, assistant, or tool)."""

    ROLE_CHOICES = [
        ("user", "User"),
        ("assistant", "Assistant"),
        ("tool_use", "Tool Use"),
        ("tool_result", "Tool Result"),
    ]

    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE,
                                     related_name="messages")
    role = models.CharField(max_length=16, choices=ROLE_CHOICES, db_index=True)
    content = models.TextField(blank=True, default="")
    tool_calls = models.JSONField(default=None, null=True, blank=True)
    blocks = models.JSONField(default=None, null=True, blank=True)
    duration_ms = models.IntegerField(null=True, blank=True, default=None)
    usage = models.JSONField(default=None, null=True, blank=True)

    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)

    class Meta:
        ordering = ["created"]

    class RestMeta:
        NO_REST = True
        VIEW_PERMS = ["view_admin"]
        GRAPHS = {
            "default": {
                "fields": ["id", "role", "content", "tool_calls", "duration_ms", "usage", "created"],
                "extra": [("get_rest_blocks", "blocks")],
            },
        }

    def get_rest_blocks(self):
        from mojo.apps.assistant.services.attachments import rest_message_blocks
        from mojo.apps.assistant.services.profiles import marked, passive_blocks
        if marked(self.conversation):
            return passive_blocks(self.blocks)
        return rest_message_blocks(self.role, self.blocks)

    def __str__(self):
        return f"Message {self.pk} ({self.role})"
