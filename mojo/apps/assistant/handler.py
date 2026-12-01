"""
WebSocket message handler for the admin assistant.

Handles assistant-related message types routed from the User model's
on_realtime_message hook. LLM processing runs as a background job
so the WebSocket handler returns immediately.

Message types (client → server):
  - assistant_message:  Send a new message to the assistant
  - assistant_action:   Quick-reply button — replays its `value` as a message.
                        Carries NO authority; its `action_id` is ignored.
  - assistant_approval: Resolve a pending approval (approve / cancel). This is
                        the ONLY client message that can cause a mutation, and
                        only for actions with no fresh-auth requirement.

Response types (server → client, via realtime publish):
  - assistant_thinking:   Processing has started
  - assistant_approval_required: A mutating tool produced an approval card
  - assistant_approval_ack:      An approval decision was accepted for processing
  - assistant_approval_result:   The resolved approval block (terminal for that action)
  - assistant_text:       Intermediate assistant prose from a turn that also
                          calls tools (fires before assistant_tool_call events
                          for that turn). Payload: {conversation_id, text, blocks}
  - assistant_tool_call:  A tool was called (sent per tool)
  - assistant_plan:       Task plan created by the assistant
  - assistant_plan_update: A plan step status changed
  - assistant_response:   Final LLM response (terminal event)
  - assistant_error:      Something went wrong (terminal event)

Reliability guarantees:
  - The user ALWAYS receives either assistant_response or assistant_error.
  - Every exception path publishes assistant_error back to the user.
  - A valid client request_id is echoed on every event for that turn.
  - All stages are logged to assistant.log for debugging.
"""
from uuid import UUID

from mojo.helpers import logit

logger = logit.get_logger("assistant", "assistant.log")

ASSISTANT_MESSAGE_TYPES = {
    "assistant_message",
    "assistant_action",
    "assistant_approval",
}


def _request_id_from(data):
    """Return a canonical UUID request_id, or None when it was omitted."""
    request_id = data.get("request_id")
    if request_id is None:
        return None
    if not isinstance(request_id, str):
        raise ValueError("request_id must be a canonical UUID string")
    try:
        canonical = str(UUID(request_id))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError("request_id must be a canonical UUID string") from exc
    if request_id != canonical:
        raise ValueError("request_id must be a canonical UUID string")
    return request_id


def _response_with_request_id(response, request_id):
    """Attach the validated request ID to a direct handler response."""
    if request_id is not None:
        response["request_id"] = request_id
    return response


def _send_ws_event(user_id, event_type, conversation_id, data=None, request_id=None):
    """
    Publish a WS event to the user. Never raises — logs failures instead.
    This is the single point through which all WS messages to the client flow.

    Uses send_event_to_user so the client receives the event directly
    (e.g., {"type": "assistant_response", ...}) without the
    {"type": "message", "data": ...} wrapper that send_to_user adds.
    This ensures background-thread events arrive in the same format
    as the immediate handler return (assistant_thinking).
    """
    from mojo.apps.realtime.manager import send_event_to_user
    event = dict(data or {})
    event.update({
        "type": f"assistant_{event_type}",
        "conversation_id": conversation_id,
    })
    if request_id is not None:
        event["request_id"] = request_id
    try:
        send_event_to_user("user", user_id, event)
    except Exception:
        logger.exception("Failed to send WS event '%s' to user %s (conv %s)",
                         event_type, user_id, conversation_id)


def handle_assistant_message(user, data):
    """
    Main entry point called from User.on_realtime_message.

    Validates the request, stores the user message, starts a background
    thread, and returns an immediate ack.
    """
    try:
        request_id = _request_id_from(data)
    except ValueError as exc:
        return {"type": "assistant_error", "error": str(exc)}

    message_type = data.get("type") or data.get("action")

    if message_type == "assistant_approval":
        try:
            return _handle_approval(user, data, request_id=request_id)
        except Exception:
            logger.exception("assistant approval handler crashed for user %s", user.pk)
            return _response_with_request_id({
                "type": "assistant_error",
                "code": "action_unavailable",
                "error": "This action is no longer available.",
            }, request_id)

    if message_type == "assistant_action":
        # Quick-reply button — convert to a regular message with the chosen
        # value. `action_id` is present in the payload (it is a documented field
        # of this message) and is deliberately DISCARDED: this path has never
        # carried authority and gains none. Mutations resolve only through
        # `assistant_approval` below.
        action_value = (data.get("value") or "").strip()
        if not action_value:
            return _response_with_request_id(
                {"type": "assistant_error", "error": "Action value is required"},
                request_id,
            )
        if len(action_value) > 200:
            return _response_with_request_id(
                {"type": "assistant_error", "error": "Action value too long"},
                request_id,
            )
        data["message"] = action_value
        message_type = "assistant_message"

    if message_type == "assistant_message":
        try:
            return _handle_message(user, data, request_id=request_id)
        except Exception:
            logger.exception("assistant handler crashed for user %s", user.pk)
            try:
                from mojo.apps.incident import report_event
                report_event(
                    f"Assistant WS handler crashed for user {user.email} (id={user.pk})",
                    title="Assistant handler crash",
                    category="assistant:error",
                    level=7,
                    uid=user.pk,
                    model_name="account.User",
                    model_id=user.pk,
                )
            except Exception:
                pass
            return _response_with_request_id(
                {"type": "assistant_error", "error": "Failed to process message. Please try again."},
                request_id,
            )

    return _response_with_request_id(
        {"type": "assistant_error", "error": f"Unknown assistant message type: {message_type}"},
        request_id,
    )


def _handle_message(user, data, request_id=None, _reporter=None):
    """Handle a new assistant message — validate, enqueue, ack."""
    from mojo.helpers.settings import settings
    from mojo.apps.assistant.models import Conversation, Message
    from mojo.apps.assistant.services.agent import build_ws_request_meta

    # Check feature flag
    if not settings.get("LLM_ADMIN_ENABLED", False, kind="bool"):
        logger.info("assistant: feature disabled, user %s", user.pk)
        return _response_with_request_id(
            {"type": "assistant_error", "error": "Assistant is not enabled. Set LLM_ADMIN_ENABLED=True in settings."},
            request_id,
        )

    # Check permission
    if not user.has_permission("view_admin"):
        logger.info("assistant: permission denied for user %s", user.pk)
        try:
            if _reporter is None:
                from mojo.apps.incident import report_event as _reporter
            _reporter(
                f"WS assistant access denied for user {user.email} (id={user.pk})",
                title="WS assistant permission denied",
                category="assistant:permission_denied",
                level=5,
                uid=user.pk,
                model_name="account.User",
                model_id=user.pk,
            )
        except Exception:
            pass
        return _response_with_request_id(
            {"type": "assistant_error", "error": "Permission denied. You need 'view_admin' permission."},
            request_id,
        )

    message = (data.get("message") or "").strip()
    if not message:
        return _response_with_request_id(
            {"type": "assistant_error", "error": "Message is required"},
            request_id,
        )

    conversation_id = data.get("conversation_id")

    # Load or create conversation
    conversation = None
    if conversation_id:
        conversation = Conversation.objects.filter(
            pk=conversation_id, user=user
        ).first()
        from mojo.apps.assistant.services.profiles import marked
        if not conversation or marked(conversation):
            return _response_with_request_id(
                {"type": "assistant_error", "error": "Conversation not found"},
                request_id,
            )

    if not conversation:
        title = message[:100]
        # Resolve group from data if provided
        group = None
        group_id = data.get("group_id")
        if group_id:
            try:
                from mojo.apps.account.models import Group
                group = Group.objects.get(pk=group_id)
                # Verify user is a member of this group (superusers bypass)
                if not user.is_superuser:
                    member = group.get_member_for_user(user, check_parents=True)
                    if not member:
                        group = None
            except Exception:
                pass
        conversation = Conversation.objects.create(user=user, title=title, group=group)

    # Store user message
    Message.objects.create(
        conversation=conversation,
        role="user",
        content=message,
    )

    # Pre-flight proves invocation admission, allowing cold automatic routes
    # to reach the guard that alone may discover and resolve their model.
    from mojo.apps.account.services import llm_safety
    route = llm_safety.route_state("assistant")
    if not route.get("can_invoke", route["ready"]):
        code = route.get("error") or "credential_missing"
        logger.error("assistant: guarded route unavailable code=%s", code)
        return _response_with_request_id({
            "type": "assistant_error",
            "conversation_id": conversation.pk,
            "error": code,
        }, request_id)

    # Run the agent in a background thread — no job engine dependency.
    # The handler returns assistant_thinking immediately, and the thread
    # publishes assistant_response or assistant_error when done.
    # The socket's own request_meta, built from the `_bearer` the realtime
    # consumer stamps on every delivered message. It is what lets a tool tell
    # an interactive operator session from an api key on this transport; the
    # REST path gets the same two fields off the Django request.
    request_meta = build_ws_request_meta(data.get("_bearer"))

    import threading
    thread = threading.Thread(
        target=_run_agent_thread,
        args=(user.pk, conversation.pk, message, request_id, request_meta),
        daemon=True,
    )
    thread.start()
    logger.info("assistant: thread started for user %s, conv %s",
                user.pk, conversation.pk)

    return _response_with_request_id({
        "type": "assistant_thinking",
        "conversation_id": conversation.pk,
    }, request_id)


# ---------------------------------------------------------------------------
# Approval resolution over the socket
# ---------------------------------------------------------------------------

def _approval_unavailable(request_id, conversation_id=None):
    """The one non-oracular failure, in its WebSocket shape."""
    from mojo.apps.assistant.services import approvals

    response = {
        "type": "assistant_error",
        "code": approvals.CODE_UNAVAILABLE,
        "error": approvals.GENERIC_UNAVAILABLE,
    }
    if conversation_id is not None:
        response["conversation_id"] = conversation_id
    return _response_with_request_id(response, request_id)


def _handle_approval(user, data, request_id=None):
    """Resolve one pending action over the socket.

    Refused for anything but an ordinary interactive bearer session. The realtime
    consumer stamps `_bearer` on every delivered message, always overwriting what
    the client sent (mojo/apps/realtime/handler.py), so this is a server fact.
    An identity-type check would NOT do: an ApiKey with override_user hands back
    a literal User.

    Actions whose tool declares `fresh_auth_seconds` cannot resolve here at all
    — the socket authenticates once at connect and holds no per-message token,
    and putting one in a message body is exactly what must not happen. The
    service refuses those with `reauth_required` and the client re-submits over
    REST after its normal step-up.
    """
    from mojo.helpers.settings import settings

    conversation_id = data.get("conversation_id")

    if not settings.get("LLM_ADMIN_ENABLED", False, kind="bool"):
        return _response_with_request_id({
            "type": "assistant_error",
            "error": "Assistant is not enabled. Set LLM_ADMIN_ENABLED=True in settings.",
        }, request_id)

    if data.get("_bearer") != "bearer":
        logger.error("assistant approval refused: non-bearer socket, user %s", user.pk)
        return _approval_unavailable(request_id, conversation_id)

    if not user.has_permission("view_admin"):
        logger.info("assistant approval: permission denied for user %s", user.pk)
        return _approval_unavailable(request_id, conversation_id)

    action_id = data.get("action_id")
    decision = data.get("decision")
    if not action_id or decision not in ("approve", "cancel"):
        return _approval_unavailable(request_id, conversation_id)

    import threading
    thread = threading.Thread(
        target=_run_approval_thread,
        args=(user.pk, conversation_id, str(action_id), decision, request_id),
        daemon=True,
    )
    thread.start()
    logger.info("assistant approval thread started for user %s, action %s",
                user.pk, action_id)

    return _response_with_request_id({
        "type": "assistant_approval_ack",
        "conversation_id": conversation_id,
        "action_id": str(action_id),
    }, request_id)


def _run_approval_thread(user_id, conversation_id, action_id, decision, request_id=None):
    """Resolve the action off the socket thread and publish the outcome.

    RELIABILITY CONTRACT: always publishes either assistant_approval_result or
    assistant_error.
    """
    import django
    try:
        django.setup()
    except Exception:
        pass

    from mojo.apps.account.models import User
    from mojo.apps.assistant.services import approvals

    user = User.objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        _send_ws_event(user_id, "error", conversation_id, {
            "code": approvals.CODE_UNAVAILABLE,
            "error": approvals.GENERIC_UNAVAILABLE,
        }, request_id)
        return

    try:
        result = approvals.resolve(
            user, action_id, decision,
            request=None, conversation_id=conversation_id)
    except approvals.ApprovalRefused as refusal:
        payload = {"code": refusal.code, "error": refusal.message}
        if refusal.code == approvals.CODE_REAUTH:
            payload["action_id"] = action_id
            payload["error"] = (
                "Re-authenticate, then approve this action over "
                "POST /api/assistant/action.")
        _send_ws_event(user_id, "error", conversation_id, payload, request_id)
        return
    except Exception:
        logger.exception("assistant approval thread failed for user %s action %s",
                         user_id, action_id)
        _send_ws_event(user_id, "error", conversation_id, {
            "code": approvals.CODE_UNAVAILABLE,
            "error": approvals.GENERIC_UNAVAILABLE,
        }, request_id)
        return

    block = result["block"]
    _send_ws_event(
        user_id, "approval_result",
        conversation_id if conversation_id is not None else block.get("conversation_id"),
        {
            "action_id": block["action_id"],
            "block": block,
            "message_id": result.get("message_id"),
        },
        request_id,
    )


# ---------------------------------------------------------------------------
# Background thread — runs the LLM agent and publishes WS events
# ---------------------------------------------------------------------------

def _run_agent_thread(user_id, conversation_id, message, request_id=None,
                      request_meta=None):
    """
    Run the assistant agent in a background thread.

    RELIABILITY CONTRACT: This function ALWAYS publishes either
    assistant_response or assistant_error back to the user's WS.
    Every code path ends with a WS event — no silent failures.
    """
    import django
    # Ensure Django is ready (thread may not have it set up)
    try:
        django.setup()
    except Exception:
        pass

    from mojo.apps.account.models import User
    from mojo.apps.assistant.services.agent import run_assistant_ws

    logger.info("assistant thread started: user=%s conv=%s", user_id, conversation_id)

    # --- Load user ---
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        logger.error("assistant thread: user %s not found", user_id)
        _send_ws_event(user_id, "error", conversation_id,
                       {"error": "Your user account was not found."}, request_id)
        return
    except Exception:
        logger.exception("assistant thread: failed to load user %s", user_id)
        _send_ws_event(user_id, "error", conversation_id,
                       {"error": "Failed to load user account."}, request_id)
        return

    def on_event(event_type, data=None):
        """Publish WS events back to the user during processing."""
        _send_ws_event(user_id, event_type, conversation_id, data, request_id)

    # --- Run agent ---
    try:
        result = run_assistant_ws(user, message, conversation_id,
                                  on_event=on_event, request_meta=request_meta)
    except Exception:
        logger.exception("assistant thread: agent crashed for user %s conv %s",
                         user_id, conversation_id)
        try:
            from mojo.apps.incident import report_event
            report_event(
                f"Assistant thread crashed for user id={user_id}, conv={conversation_id}",
                title="Assistant thread crash",
                category="assistant:error",
                level=7,
                uid=user_id,
            )
        except Exception:
            pass
        on_event("error", {"error": "The assistant encountered an unexpected error. Please try again."})
        return

    # --- Deliver result ---
    try:
        if "error" in result:
            logger.warning("assistant thread: agent returned error for user %s: %s",
                           user_id, result["error"])
            event = {"error": result["error"]}
            if result.get("retry_after"):
                event["retry_after"] = result["retry_after"]
            on_event("error", event)
        else:
            response_data = {
                "message_id": result.get("message_id"),
                "created": result.get("created"),
                "response": result.get("response", ""),
                "blocks": result.get("blocks") or None,
                "tool_calls_made": result.get("tool_calls_made", []),
                "duration_ms": result.get("duration_ms"),
                "stop_reason": result.get("stop_reason"),
            }
            if result.get("response_repeats_step"):
                response_data["response_repeats_step"] = True
                response_data["step_message_id"] = result.get("step_message_id")
            on_event("response", response_data)
            logger.info("assistant thread completed: user=%s conv=%s tools=%d stop_reason=%s",
                        user_id, conversation_id, len(response_data["tool_calls_made"]),
                        response_data["stop_reason"])
    except Exception:
        logger.exception("assistant thread: failed to deliver result to user %s", user_id)
        on_event("error", {"error": "Failed to deliver response. Please check conversation history."})
