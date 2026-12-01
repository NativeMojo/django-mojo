"""Server-registered, read-only customer boundaries for the existing Assistant.

No registration grants access. Every use rebuilds authority from live rows and
runs the host's admission and context resolver again. Context keys are opaque.
"""
from objict import objict
import hashlib
import json
import re
from types import MappingProxyType

MARKER = "customer_assistant"
VERSION = 1
MAX_LIMITS = {"message_chars": 8000, "history_messages": 40,
              "max_turns": 8, "output_tokens": 2048}
_PROFILES = {}


class CustomerRefused(Exception):
    def __init__(self, code="permission_denied", status=403, retry_after=None):
        super().__init__(code)
        self.code, self.status, self.retry_after = code, status, retry_after


def marked(conversation):
    metadata = getattr(conversation, "metadata", None)
    return isinstance(metadata, dict) and MARKER in metadata


def exclude_customer(queryset):
    """Presence, including JSON null or malformed values, is reserved."""
    return queryset.exclude(metadata__has_key=MARKER)


def canonical_reference(value):
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) != {"type", "kiosk"}
            or value.get("type") != "kiosk"):
        raise CustomerRefused("invalid_context", 400)
    kiosk = value["kiosk"]
    if isinstance(kiosk, bool) or not isinstance(kiosk, int) or kiosk <= 0:
        raise CustomerRefused("invalid_context", 400)
    return {"type": "kiosk", "kiosk": kiosk}


def _json(value, max_bytes=16384):
    """Positive JSON values only: never auto-serialize ORM or arbitrary objects."""
    def check(item, depth=0):
        if depth > 12:
            raise ValueError("JSON is too deep")
        if item is None or type(item) in (bool, int, float, str):
            return
        if type(item) is list:
            for child in item:
                check(child, depth + 1)
        elif isinstance(item, dict) and all(type(k) is str for k in item):
            for child in item.values():
                check(child, depth + 1)
        else:
            raise ValueError("Only explicit JSON values are supported")
    check(value)
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode()) > max_bytes:
        raise ValueError("JSON is too large")
    return json.loads(encoded)


class AccessContext:
    """Explicit server context; it is never carried on mutable request.user."""
    def __init__(self, profile, user, group, member, authority, reference,
                 context=None, prompt_context=None, authorization_revision=None,
                 context_key=""):
        self.profile, self.user, self.group = profile, user, group
        self.member, self.authority, self.reference = member, authority, reference
        self.context, self.prompt_context = context, prompt_context
        self.authorization_revision, self.context_key = authorization_revision, context_key

    @property
    def binding(self):
        return {"profile": self.profile.name, "group": self.group.pk,
                "user": self.user.pk, "context_key": self.context_key}

    @property
    def marker(self):
        return {"version": VERSION, "profile": self.profile.name,
                "reference": self.reference, "context_key": self.context_key,
                "authorization_revision": self.authorization_revision}

    def refresh(self):
        fresh = resolve_access(self.profile, self.user.pk, self.group.pk, self.reference)
        if fresh.marker != self.marker:
            raise CustomerRefused("conversation_not_found", 404)
        return fresh

    def validate_conversation(self, conversation):
        fresh = self.refresh()
        if (conversation.user_id != fresh.user.pk or conversation.group_id != fresh.group.pk
                or not marked(conversation) or conversation.metadata[MARKER] != fresh.marker):
            raise CustomerRefused("conversation_not_found", 404)
        return fresh


def register_customer_profile(name, title, tools, authorize, resolve_context,
                              system_prompt, llm_feature, check_ready=None,
                              admit=None, limits=None, *, registry=None,
                              tool_registry=None):
    from mojo.apps.assistant import get_registry
    registry = _PROFILES if registry is None else registry
    tool_registry = get_registry() if tool_registry is None else tool_registry
    if (not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name)
            or name in registry or not isinstance(title, str) or not title.strip()
            or not isinstance(system_prompt, str) or not system_prompt.strip()
            or len(system_prompt) > 32000 or not isinstance(llm_feature, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", llm_feature)):
        raise ValueError("Invalid or duplicate customer profile")
    # Features must be explicitly declared by the host's guarded static policy;
    # accepting a slug at import does not activate it or create a fallback.
    from mojo.helpers.llm import FEATURES, RESERVED_FEATURE_NAMES
    if llm_feature in FEATURES or llm_feature in RESERVED_FEATURE_NAMES:
        raise ValueError("Customer profiles require a separate host LLM feature")
    for callback in (authorize, resolve_context):
        if not callable(callback):
            raise ValueError("Customer profile requires authorization and context callbacks")
    for callback in (check_ready, admit):
        if callback is not None and not callable(callback):
            raise ValueError("Invalid customer profile callback")
    if (not isinstance(tools, (list, tuple)) or len(tools) > 32
            or any(not isinstance(t, str) for t in tools) or len(set(tools)) != len(tools)):
        raise ValueError("Invalid customer tool allowlist")
    for name_ in tools:
        entry = tool_registry.get(name_)
        if not safe_tool(entry):
            raise ValueError(f"Tool {name_!r} has not opted in to read-only customer use")
    chosen = dict(MAX_LIMITS)
    if limits is not None:
        if not isinstance(limits, dict) or set(limits) - set(chosen):
            raise ValueError("Invalid customer limits")
        for key, value in limits.items():
            if type(value) is not int or not 1 <= value <= chosen[key]:
                raise ValueError("Customer limits may only lower framework ceilings")
            chosen[key] = value
    profile = objict(name=name, title=title, tools=tuple(tools), authorize=authorize,
                     resolve_context=resolve_context, system_prompt=system_prompt,
                     llm_feature=llm_feature, check_ready=check_ready, admit=admit,
                     limits=MappingProxyType(chosen), tool_registry=tool_registry)
    registry[name] = profile
    return profile


def get_customer_profile(name, *, registry=None):
    registry = _PROFILES if registry is None else registry
    if not isinstance(name, str) or name not in registry:
        raise CustomerRefused("invalid_profile", 400)
    return registry[name]


def resolve_access(profile, user_id, group_id, reference):
    from mojo.apps.account.models import User, Group
    reference = canonical_reference(reference)
    try:
        user = User.objects.get(pk=user_id, is_active=True)
        group = Group.objects.get(pk=group_id, is_active=True)
        if not group.is_effectively_active():
            raise ValueError("Inactive group")
        member = group.get_member_for_user(user, check_parents=True)
        decision = profile.authorize(user=user, group=group, member=member)
        if (not isinstance(decision, dict) or decision.get("allowed") is not True
                or decision.get("authority") not in ("member", "global")
                or (decision["authority"] == "member" and member is None)):
            raise ValueError("Admission refused")
        access = AccessContext(profile, user, group, member, decision["authority"], reference)
        resolved = profile.resolve_context(access, _json(reference))
        if not isinstance(resolved, dict) or not {"reference", "context", "prompt_context"} <= set(resolved):
            raise ValueError("Invalid resolved context")
        if canonical_reference(resolved["reference"]) != reference:
            raise ValueError("Resolver changed canonical reference")
        context = _json(resolved["context"], 4096)
        prompt = _json(resolved["prompt_context"], 16384)
        revision = resolved.get("authorization_revision")
        if revision is not None and (type(revision) is not str or len(revision) > 512):
            raise ValueError("Invalid authorization revision")
        key = hashlib.sha256(json.dumps([reference, revision], sort_keys=True,
                                       separators=(",", ":")).encode()).hexdigest()
        return AccessContext(profile, user, group, member, decision["authority"], reference,
                             context=context, prompt_context=prompt,
                             authorization_revision=revision, context_key=key)
    except CustomerRefused:
        raise
    except Exception as exc:
        raise CustomerRefused() from exc


def request_access(request):
    from mojo.helpers.request import credential_kind
    if credential_kind(request) != "user" or getattr(request, "bearer", None) != "bearer":
        raise CustomerRefused()
    data = request.DATA
    group = data.get("group")
    # JSON bodies have integers; URL query selectors have decimal strings.
    if isinstance(group, str) and group.isascii() and group.isdigit():
        group = int(group)
    if type(group) is not int or group <= 0:
        raise CustomerRefused("invalid_group", 400)
    reference = data.get("context")
    if isinstance(reference, str):
        try:
            reference = json.loads(reference)
        except (ValueError, TypeError) as exc:
            raise CustomerRefused("invalid_context", 400) from exc
    return resolve_access(get_customer_profile(data.get("profile")), request.user.pk,
                          group, reference)


def _availability(callback, access):
    try:
        result = callback(access)
        if not isinstance(result, dict) or type(result.get("available")) is not bool:
            raise ValueError("Invalid availability")
        if result["available"]:
            return {"available": True, "reason": None, "retry_after": None}
        reason = result.get("reason")
        if reason not in ("disabled", "llm_unavailable", "quota_exhausted", "rate_limited"):
            raise ValueError("Invalid reason")
        retry = result.get("retry_after")
        if retry is not None and (type(retry) is not int or retry <= 0):
            raise ValueError("Invalid retry_after")
        return {"available": False, "reason": reason, "retry_after": retry}
    except Exception:
        return {"available": False, "reason": "disabled", "retry_after": None}


def readiness(access, *, route_state=None, admission=False):
    from mojo.apps.account.services import llm_safety
    route_state = llm_safety.route_state if route_state is None else route_state
    if access.profile.check_ready:
        state = _availability(access.profile.check_ready, access)
        if not state["available"]:
            return state
    try:
        route = route_state(access.profile.llm_feature)
        available = route.get("can_invoke") is True
    except Exception:
        available = False
    if not available:
        return {"available": False, "reason": "llm_unavailable", "retry_after": None}
    if admission and access.profile.admit:
        return _availability(access.profile.admit, access)
    return {"available": True, "reason": None, "retry_after": None}


def require_ready(access, **kwargs):
    state = readiness(access, **kwargs)
    if not state["available"]:
        raise CustomerRefused(state["reason"], 429 if state["reason"] in
                              ("quota_exhausted", "rate_limited") else 503,
                              state["retry_after"])


def safe_tool(entry):
    return bool(entry and entry.get("mutates") is False
                and callable(entry.get("customer_authorize")))


def tool_allowed(access, name, params=None):
    entry = access.profile.tool_registry.get(name)
    if name not in access.profile.tools or not safe_tool(entry):
        return False
    try:
        return entry["customer_authorize"](access, params=params) is True
    except Exception:
        return False


def tools_for_access(access):
    access = access.refresh()
    return [access.profile.tool_registry[name]["definition"] for name in access.profile.tools
            if tool_allowed(access, name)]


_PASSIVE_FIELDS = {
    "table": {"title", "columns", "rows"},
    "chart": {"title", "chart_type", "labels", "series", "colors", "stacked", "cutout", "crosshair_tracking"},
    "stat": {"label", "value", "unit", "trend", "description", "color", "icon"},
    "list": {"title", "items", "ordered"},
    "alert": {"title", "message", "text", "level", "variant"},
}


def passive_blocks(blocks):
    """One positive projection shared by persistence, replies and history."""
    projected = []
    for block in blocks if isinstance(blocks, list) else []:
        if not isinstance(block, dict) or block.get("type") not in _PASSIVE_FIELDS:
            continue
        kind = block["type"]
        clean = {k: v for k, v in block.items() if k == "type" or k in _PASSIVE_FIELDS[kind]}
        try:
            projected.append(_json(clean, 32768))
        except (ValueError, TypeError):
            continue
        if len(projected) >= 12:
            break
    return projected
