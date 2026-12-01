"""Customer protocol v1. Conversation CRUD remains the native model resource."""
import json
from functools import wraps

from django.http import QueryDict
from mojo import decorators as md
from mojo.helpers.response import JsonResponse
from mojo.apps.assistant.models import Conversation
from mojo.apps.assistant.services import profiles


def _refusal(exc, access=None, *, committed=False, conversation=None):
    from mojo.apps.assistant.services.agent import _customer_failure
    result = _customer_failure(exc, access, conversation, committed=committed)
    return _result_response(result)


def _result_response(result):
    if "error" in result:
        details = {key: result[key] for key in (
            "error_code", "binding", "conversation_id", "retry_after", "request_committed")
            if key in result}
        return JsonResponse({"status": False, "error": result["error"],
                             "error_code": result.get("error_code"), "data": details},
                            status=result.get("status_code", 503))
    result.pop("usage", None)
    result.pop("pending_actions", None)
    return JsonResponse({"status": True, "data": result})


def _rate_refusal(func):
    """Keep native rate accounting, project its proven pre-dispatch refusal."""
    @wraps(func)
    def wrapper(request, *args, **kwargs):
        response = func(request, *args, **kwargs)
        if response.status_code == 429:
            payload = json.loads(response.content)
            if "data" not in payload:
                retry = response.get("Retry-After")
                data = {"error_code": "rate_limited", "request_committed": False}
                if retry and retry.isdigit():
                    data["retry_after"] = int(retry)
                response = JsonResponse({"status": False, "error": "Rate limit exceeded",
                                         "error_code": "rate_limited", "data": data}, status=429)
                if retry:
                    response["Retry-After"] = retry
        return response
    return wrapper


@md.GET('customer/capabilities')
@md.requires_auth()
@_rate_refusal
@md.rate_limit("assistant_customer_capabilities", ip_limit=120, duid_limit=60)
def on_customer_capabilities(request):
    access = None
    try:
        access = profiles.request_access(request)
        state = profiles.readiness(access)
        access = access.refresh()
        return JsonResponse({"status": True, "data": {
            "protocol_version": 1, "binding": access.binding, "context": access.context,
            **state, "read_only": True, "transport": "rest", "context_types": ["kiosk"],
            "features": {"history": True, "attachments": False, "approvals": False},
            "limits": {key: access.profile.limits[key] for key in
                       ("message_chars", "history_messages", "max_turns")},
        }})
    except profiles.CustomerRefused as exc:
        return _refusal(exc, access)


@md.POST('customer')
@md.requires_auth()
@_rate_refusal
@md.rate_limit("assistant_customer", ip_limit=60, duid_limit=30)
def on_customer_message(request):
    from mojo.apps.assistant.services.agent import run_assistant
    access = None
    dispatched = False
    try:
        access = profiles.request_access(request)
        # Only documented fields cross this protocol. In particular there is
        # no model/key/feature, attachments, context injection or approval input.
        if set(request.DATA) - {"profile", "group", "context", "message", "conversation_id"}:
            raise profiles.CustomerRefused("invalid_request", 400)
        conversation_id = request.DATA.get("conversation_id")
        if conversation_id is not None and (type(conversation_id) is not int or conversation_id <= 0):
            raise profiles.CustomerRefused("invalid_conversation", 400)
        dispatched = True
        result = run_assistant(access.user, request.DATA.get("message"),
                               conversation_id=conversation_id, request=request,
                               access_context=access)
        return _result_response(result)
    except profiles.CustomerRefused as exc:
        return _refusal(exc, access, committed=dispatched)
    except Exception:
        return _refusal(profiles.CustomerRefused("llm_unavailable", 503), access,
                        committed=dispatched)


def _native_history_request(request, access, pk):
    # Native list controls only; graph selection and tenant/owner filters are
    # server-owned. Keep the native count/start/size envelope and model hooks.
    original = request.DATA
    clean = QueryDict("", mutable=True)
    for key in ("size", "limit", "start", "offset"):
        if key in original:
            raw = original[key]
            if isinstance(raw, str) and raw.isascii() and raw.isdigit():
                raw = int(raw)
            if type(raw) is not int or raw < 0 or (key in ("size", "limit") and not 1 <= raw <= 100):
                raise profiles.CustomerRefused("invalid_pagination", 400)
            clean[key] = str(raw)
    sort = original.get("sort", "-modified")
    if sort not in ("modified", "-modified", "created", "-created", "id", "-id"):
        raise profiles.CustomerRefused("invalid_sort", 400)
    clean["sort"] = sort
    mode = original.get("_mode")
    if mode is not None:
        if mode != "count":
            raise profiles.CustomerRefused("invalid_mode", 400)
        clean["_mode"] = mode
    clean["graph"] = "customer_detail" if pk is not None else "customer"
    from objict import objict
    request.DATA = objict.fromdict(clean.dict())
    request.GET = clean
    request.group = access.group
    request._customer_access = access


@md.URL('customer/conversation')
@md.URL('customer/conversation/<int:pk>')
@md.uses_model_security(Conversation)
def on_customer_conversation(request, pk=None):
    access = None
    conversation = None
    dispatched = False
    try:
        access = profiles.request_access(request)
        if request.method not in ("GET", "DELETE") or (request.method == "DELETE" and pk is None):
            raise profiles.CustomerRefused("invalid_method", 400)
        if pk is not None:
            conversation = Conversation.objects.filter(pk=pk, user=access.user).first()
            if conversation is None:
                raise profiles.CustomerRefused("conversation_not_found", 404)
            access = access.validate_conversation(conversation)
        _native_history_request(request, access, pk)
        dispatched = request.method == "DELETE"
        response = Conversation.on_rest_request(request, pk)
        # Do not disclose rows or successful deletion metadata after revocation.
        access = access.refresh()
        payload = json.loads(response.content)
        payload["binding"] = access.binding
        return JsonResponse(payload, status=response.status_code)
    except profiles.CustomerRefused as exc:
        return _refusal(exc, access, committed=dispatched)
