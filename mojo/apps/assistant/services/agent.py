"""
Core LLM agent for the admin assistant.

Entry point: ``run_assistant(user, message, conversation_id=None, attachments=None)``

Flow:
    1. Check LLM_ADMIN_ENABLED
    2. Load or create Conversation, append user Message
    3. Build system prompt + tool list filtered by user perms
    4. Run Claude tool-calling loop with permission gate
    5. Store assistant response as Message(s)
    6. Return response dict
"""
import datetime
import decimal
import inspect
import json
import re
import time
import traceback
import uuid
import objict
import ujson
from concurrent.futures import ThreadPoolExecutor, as_completed
from mojo.helpers.settings import settings
from mojo.helpers import logit, llm
from mojo.helpers.llm_providers import max_tools
from mojo.apps.assistant.services import approvals

logger = logit.get_logger(__name__, "assistant.log")
PROVIDER_AUTH_ERROR = (
    "The configured LLM route credential was rejected. Check the safety "
    "policy route and its selected credential.")


def _llm_error_message(code, retry_after=None):
    """Plain message for a failed LLM call; never includes provider text."""
    if code == "provider_authentication":
        return PROVIDER_AUTH_ERROR
    if code == "provider_rate_limited":
        return "LLM API rate limit reached. Please wait a moment and try again."
    if code == "request_exceeds_budget":
        return ("This conversation is too large for the configured LLM token "
                "budget. Start a new conversation or ask a shorter question.")
    if code == "budget_exhausted":
        if retry_after:
            return ("The LLM token budget is used up for now. "
                    f"Try again in {retry_after} seconds.")
        return "The LLM token budget is used up for now. Try again later."
    return f"Assistant request failed safely ({code})."


def _build_request_meta(request):
    """Slim objict with the HTTP context tools may need.

    ``ip``, ``user_agent``, ``path``, ``method`` — plus the two facts a tool
    needs to tell an interactive operator session from a machine credential:
    ``bearer`` (the credential prefix; only ``"bearer"`` is an interactive JWT)
    and ``key_backed`` (an ApiKey or a group-scoped token, whoever it acts as).
    Both fail CLOSED: an unreadable request is treated as key-backed, because
    the tools that read these refuse anything that is not provably interactive.

    Returns None when there is no originating request at all.
    """
    if request is None:
        return None
    from mojo.helpers import request as request_helpers

    try:
        key_backed = bool(request_helpers.is_key_backed_session(request))
    except Exception:
        key_backed = True
    try:
        actor = request_helpers.safe_actor_context(request)
    except Exception:
        actor = {"credential_kind": "unknown"}
    # An OAuth grant is the marker for a remote MCP caller. request.bearer
    # stays "bearer" (the middleware overwrites it, and changing it would make
    # fresh_auth skip step-up for these callers), so the grant attribute is
    # what tells a tool it is not talking to a person at a keyboard.
    bearer = "mcp" if getattr(request, "oauth_grant", None) is not None \
        else getattr(request, "bearer", None)
    return objict.objict(
        ip=getattr(request, "ip", None),
        user_agent=getattr(request, "META", {}).get("HTTP_USER_AGENT", ""),
        path=getattr(request, "path", ""),
        method=getattr(request, "method", ""),
        bearer=bearer,
        key_backed=key_backed,
        credential_kind=actor.get("credential_kind", "unknown"),
        user_api_key_id=actor.get("user_api_key_id"),
        user_api_key_label=actor.get("user_api_key_label", ""),
    )


def build_ws_request_meta(bearer):
    """The WebSocket's minimal request_meta, from the server-stamped `_bearer`.

    The realtime consumer stamps ``_bearer`` on every delivered message, always
    overwriting what the client sent, so it is a server fact rather than a
    claim. Anything that is not the literal ``"bearer"`` — an api key, a group
    token, or nothing at all — is key-backed here.
    """
    return objict.objict(
        ip="websocket", user_agent="", path="websocket", method="websocket",
        bearer=bearer, key_backed=bearer != "bearer",
        credential_kind="user" if bearer == "bearer" else "unknown",
        user_api_key_id=None, user_api_key_label="",
    )


_HANDLER_SIG_CACHE = {}


def _call_handler(handler, tool_input, user, request_meta, conversation, approval=None,
                  access_context=None):
    """Invoke a tool handler, passing optional kwargs only when the handler declares them.

    Existing handlers stay on ``(params, user)`` with no changes; new tools opt in
    by adding ``request_meta``, ``conversation`` and/or ``approval`` as
    keyword-only parameters.

    ``approval`` is the consumed ``PendingAction`` on the approval path (``None``
    for read-only tools, which never have one). A handler reads
    ``str(approval.uuid)`` for the underlying service's idempotency key and
    ``approval.revision`` for a bound plan revision.
    """
    sig = _HANDLER_SIG_CACHE.get(handler)
    if sig is None:
        sig = inspect.signature(handler)
        _HANDLER_SIG_CACHE[handler] = sig
    kwargs = {}
    params = sig.parameters
    if "request_meta" in params:
        kwargs["request_meta"] = request_meta
    if "conversation" in params:
        kwargs["conversation"] = conversation
    if "approval" in params:
        kwargs["approval"] = approval
    if "access_context" in params:
        kwargs["access_context"] = access_context
    return handler(tool_input, user, **kwargs)


def _report_event(category, level, title, details, user=None, _reporter=None, **kwargs):
    """Report an incident event. Never raises — logs failures instead."""
    try:
        if _reporter is None:
            from mojo.apps.incident import report_event as _reporter
        extra = {}
        if user:
            extra["uid"] = user.pk
            extra["model_name"] = "account.User"
            extra["model_id"] = user.pk
        extra.update(kwargs)
        _reporter(details, title=title, category=category, level=level, **extra)
    except Exception:
        logger.exception("Failed to report event: %s / %s", category, title)


def _serialize_model_result(obj, user):
    """Serialize a MojoModel instance or queryset a tool handler returned.

    Goes through the server-selected assistant graph (``ai``, else
    ``default``) — never a bare ``to_dict()`` and never ``.values()``, which
    would emit every column. When no usable graph exists, or the caller may not
    see it, the rows are withheld: an instance becomes a ``{pk, model}``
    reference and a queryset becomes a one-line marker.
    """
    from mojo.apps.assistant.services import model_serialization

    is_queryset = model_serialization.is_mojo_queryset(obj)
    model = obj.model if is_queryset else obj.__class__
    request = None
    if user is not None:
        from mojo.apps.assistant.services.tools.models import _build_request
        request = _build_request(user)
    try:
        if is_queryset:
            return model_serialization.serialize_queryset(obj, request=request)
        return model_serialization.serialize_instance(obj, request=request)
    except Exception as exc:
        logger.warning(
            "tool result model serialization withheld",
            model_serialization.model_label(model), str(exc))
    if is_queryset:
        return {
            "model": model.__name__,
            "error": "rows withheld: not serializable for the assistant",
        }
    return {"pk": obj.pk, "model": model.__name__}


def _json_default(obj, user=None):
    """JSON fallback encoder for tool results.

    Coerces common non-JSON-native types that tool handlers may return
    (datetime/date, Decimal, UUID, set, Django Model, QuerySet) into
    JSON-safe values so the boundary never crashes on them.

    ``user`` is the caller the tool ran for; it lets a model's
    ``GRAPH_PERMISSIONS`` be checked before a row is serialized.
    """
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return obj.isoformat()
    if isinstance(obj, decimal.Decimal):
        return str(obj)
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, (set, frozenset)):
        return list(obj)
    if isinstance(obj, bytes):
        try:
            return obj.decode("utf-8")
        except Exception:
            return repr(obj)
    # MojoModel instance or queryset: the server-selected assistant graph is
    # the only way out. There is no `.values()` fallback — it would emit every
    # column, `mojo_secrets` included, with no caller input at all.
    from mojo.apps.assistant.services import model_serialization
    if (model_serialization.is_mojo_model(obj)
            or model_serialization.is_mojo_queryset(obj)):
        return _serialize_model_result(obj, user)
    # Anything else that knows how to describe itself.
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        try:
            return to_dict()
        except Exception:
            pass
    # A Django object that is not a MojoModel: a minimal reference only.
    if hasattr(obj, "pk") and hasattr(obj, "_meta"):
        return {"pk": obj.pk, "model": obj.__class__.__name__}
    return str(obj)


_USAGE_KEYS = (
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "input_tokens",
    "output_tokens",
)


def _accumulate_usage(totals, response_usage):
    """Sum the known token-count fields from an Anthropic response into totals.

    Tolerates missing fields and a missing/None ``response_usage`` — the agent
    loop should never crash because the API skipped a counter.
    """
    if not response_usage:
        return
    for key in _USAGE_KEYS:
        totals[key] = totals.get(key, 0) + (response_usage.get(key, 0) or 0)


# Shared with the incident agent loop (#11010).
_THINKING_TYPES = llm._THINKING_TYPES
_reply_content_for_request = llm.reply_content_for_request


def _strip_thinking(messages):
    """Drop thinking blocks from every assistant turn, in place.

    Called when the tool list changes between calls (``load_tools``): a
    thinking block is signed against the tools it was made with, and
    Anthropic refuses it once they differ. Text and tool_use blocks keep
    their order.
    """
    for msg in messages:
        if msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
            continue
        msg["content"] = [
            block for block in msg["content"]
            if not (isinstance(block, dict) and block.get("type") in _THINKING_TYPES)
        ]


_EMPTY_REPLY_MESSAGES = {
    "max_tokens": "The reply hit the length limit before any answer was written. "
                  "Please try a narrower question.",
    "refusal": "I can't help with that request.",
}
_EMPTY_REPLY_DEFAULT = "I finished without writing a reply. Please ask again."


def _final_reply(content, stop_reason, step):
    """Build the reply for the turn that ends the run (#11025).

    ``step`` is ``(text, blocks, message_id)`` from the last tool_use turn of
    this run that wrote text, or None. Returns a dict: ``stored_text`` and
    ``stored_blocks`` for the final Message, ``response`` and ``blocks`` for
    the caller, and ``repeats_step`` / ``step_message_id``.

    - The final turn has text: it is the reply, as before.
    - No text, but an earlier step wrote some: the caller gets that step's
      text, flagged ``repeats_step``. The stored final Message stays empty,
      so history never holds the answer twice.
    - No text anywhere: a fixed message per stop reason is stored and
      returned, like the max-turns message.
    """
    text_parts = [b["text"] for b in content or [] if b.get("type") == "text"]
    text, blocks = _parse_blocks("\n".join(text_parts) if text_parts else "")
    reply = {
        "stored_text": text, "stored_blocks": blocks,
        "response": text, "blocks": blocks,
        "repeats_step": False, "step_message_id": None,
    }
    if text or blocks:
        return reply
    if step:
        step_text, step_blocks, step_message_id = step
        reply.update({
            "response": step_text, "blocks": list(step_blocks or []),
            "repeats_step": True, "step_message_id": step_message_id,
        })
        return reply
    fixed = _EMPTY_REPLY_MESSAGES.get(stop_reason, _EMPTY_REPLY_DEFAULT)
    reply.update({"stored_text": fixed, "response": fixed})
    return reply


def _dumps_tool_result(
        obj, user=None, conversation=None, tool_name=None, _reporter=None):
    """Safely serialize a tool result to a JSON string.

    Falls back through ``_json_default`` for non-native types. If serialization
    still fails, reports an ``assistant:error:serialize`` incident and returns
    a JSON error payload so the agent turn keeps flowing.
    """
    try:
        return json.dumps(obj, default=lambda value: _json_default(value, user=user))
    except Exception as exc:
        conv_pk = getattr(conversation, "pk", None)
        user_email = getattr(user, "email", None)
        _report_event(
            "assistant:error:serialize", 7,
            f"Tool result serialization failed: {tool_name or 'unknown'}",
            (
                f"Serialization failed for tool '{tool_name}'. "
                f"user={user_email} conv={conv_pk}. "
                f"Error: {exc!r}\n{traceback.format_exc()[:2000]}"
            ),
            user=user, _reporter=_reporter,
        )
        logger.exception("Tool result serialization failed for %s", tool_name)
        return json.dumps({
            "error": f"Tool result could not be serialized: {exc}",
        })


# Regex to extract ```assistant_block ... ``` fences from LLM output
_BLOCK_RE = re.compile(
    r"```assistant_block\s*\n(.+?)\n\s*```",
    re.DOTALL,
)

VALID_BLOCK_TYPES = {"table", "chart", "stat", "action", "list", "alert", "progress", "file", "context"}

VALID_ALERT_LEVELS = {"info", "success", "warning", "error"}

VALID_CHART_TYPES = {"line", "bar", "pie", "area"}

VALID_STACKED_VALUES = (True, False, "auto")


def _validate_chart_block(block):
    """
    Validate a chart block: enforce structural rules that would break the
    renderer; clamp / coerce soft fields rather than dropping the block.

    Returns True if the chart should render, False to drop it entirely.
    """
    if block.get("chart_type") not in VALID_CHART_TYPES:
        return False

    labels = block.get("labels")
    if not isinstance(labels, list) or not labels:
        return False
    label_count = len(labels)

    series = block.get("series")
    if not isinstance(series, list) or not series:
        return False
    for s in series:
        if not isinstance(s, dict):
            return False
        if not isinstance(s.get("name"), str) or not s["name"]:
            return False
        values = s.get("values")
        if not isinstance(values, list) or len(values) != label_count:
            return False

    # Recoverable fields — clamp / strip rather than drop the chart.
    if "cutout" in block:
        cutout = block["cutout"]
        if isinstance(cutout, bool) or not isinstance(cutout, (int, float)):
            block.pop("cutout", None)
        else:
            block["cutout"] = max(0.0, min(1.0, float(cutout)))

    if "stacked" in block and block["stacked"] not in VALID_STACKED_VALUES:
        block.pop("stacked", None)

    if "crosshair_tracking" in block:
        block["crosshair_tracking"] = bool(block["crosshair_tracking"])

    if "colors" in block and block["colors"] is not None and not isinstance(block["colors"], list):
        block.pop("colors", None)

    return True


def _validate_block(block):
    """
    Validate a parsed block dict beyond just type membership.

    Returns True if the block is valid and should be included,
    False if it should be silently dropped.
    """
    block_type = block.get("type")
    if block_type not in VALID_BLOCK_TYPES:
        return False
    if block_type == "action":
        actions = block.get("actions")
        if not isinstance(actions, list) or not actions:
            return False
        # Tag with a unique action_id for frontend tracking
        block["action_id"] = str(uuid.uuid4())
    elif block_type == "alert":
        if block.get("level") not in VALID_ALERT_LEVELS:
            return False
        if not block.get("message"):
            return False
    elif block_type == "list":
        items = block.get("items")
        if not isinstance(items, list) or not items:
            return False
    elif block_type == "file":
        if not block.get("url") or not block.get("filename"):
            return False
    elif block_type == "chart":
        if not _validate_chart_block(block):
            return False
    elif block_type == "context":
        refs = block.get("references")
        if not isinstance(refs, list) or not refs:
            return False
    return True


# Regex to find fenced code blocks (protect from condensing)
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)

# Regex to find a full markdown table: header row + separator + body rows
_MD_TABLE_RE = re.compile(
    r"^(\|.+\|)[ \t]*\n(\|[ \t]*[-:]+[-| \t:]*\|)[ \t]*\n((?:\|.+\|[ \t]*\n?)+)",
    re.MULTILINE,
)

# Regex to collapse blank lines between pipe-delimited table rows
_TABLE_BLANK_LINE_RE = re.compile(r"(\|[^\n]*\n)(\s*\n)+(\|)", re.MULTILINE)


def _condense_markdown(text, blocks):
    """
    Clean up LLM markdown: collapse excess blank lines, repair broken
    tables, and strip markdown tables that duplicate a structured block.
    """
    # Protect code fences from modification
    code_blocks = []
    def _save_code(match):
        code_blocks.append(match.group(0))
        return "\x00CODE%d\x00" % (len(code_blocks) - 1)
    text = _CODE_FENCE_RE.sub(_save_code, text)

    # Collapse 3+ consecutive blank lines to one blank line
    text = re.sub(r"\n{3,}", "\n\n", text)

    # Repair markdown tables with blank lines between rows
    text = _TABLE_BLANK_LINE_RE.sub(r"\1\3", text)

    # Strip markdown tables that duplicate a table block
    table_blocks = [b for b in blocks if b.get("type") == "table"]
    if table_blocks:
        text = _strip_duplicate_tables(text, table_blocks)

    # Restore code fences
    for i, cb in enumerate(code_blocks):
        text = text.replace("\x00CODE%d\x00" % i, cb)

    # Final cleanup
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _strip_duplicate_tables(text, table_blocks):
    """Remove markdown tables from text when they match a structured table block."""
    block_signatures = []
    for b in table_blocks:
        cols = set()
        for c in b.get("columns", []):
            cols.add(str(c).strip().lower())
        block_signatures.append({
            "title": (b.get("title") or "").strip().lower(),
            "columns": cols,
        })

    def _is_duplicate(match):
        header_row = match.group(1)
        # Parse column names from the markdown header row
        md_cols = set()
        for cell in header_row.split("|"):
            cell = cell.strip()
            if cell:
                md_cols.add(cell.lower())
        if not md_cols:
            return False
        for sig in block_signatures:
            # Match by 2+ overlapping column names
            overlap = md_cols & sig["columns"]
            if len(overlap) >= 2:
                return True
        return False

    def _replace_table(match):
        if not _is_duplicate(match):
            return match.group(0)
        # Also remove a title line directly above the table
        return ""

    # Check for title lines above tables and strip them too
    lines = text.split("\n")
    result = _MD_TABLE_RE.sub(_replace_table, text)

    # Remove orphaned title lines above removed tables
    # (heading or bold text followed by only whitespace where table was)
    if result != text:
        for sig in block_signatures:
            if sig["title"]:
                # Remove heading lines that match the block title
                title_re = re.compile(
                    r"^#{1,6}\s+" + re.escape(sig["title"]) + r"\s*$",
                    re.MULTILINE | re.IGNORECASE,
                )
                result = title_re.sub("", result)
                # Remove bold title lines
                bold_re = re.compile(
                    r"^\*\*" + re.escape(sig["title"]) + r"\*\*\s*$",
                    re.MULTILINE | re.IGNORECASE,
                )
                result = bold_re.sub("", result)

    return result


def _parse_blocks(text):
    """
    Extract structured data blocks from LLM response text.

    Returns (clean_text, blocks) where clean_text has the fences removed
    and blocks is a list of parsed dicts.
    """
    blocks = []
    for match in _BLOCK_RE.finditer(text):
        raw = match.group(1).strip()
        try:
            block = ujson.loads(raw)
            if isinstance(block, dict) and _validate_block(block):
                blocks.append(block)
        except Exception:
            logger.warning("Failed to parse assistant_block: %s", raw[:200])

    # Remove the fences from the text
    clean = _BLOCK_RE.sub("", text).strip()
    # Condense markdown: collapse whitespace, fix tables, strip duplicates
    clean = _condense_markdown(clean, blocks)
    return clean, blocks


SYSTEM_PROMPT = """You are an admin assistant for a web application platform. You help administrators query and manage their system through natural language.

You have access to tools for querying and managing the system. Each tool call is checked against the requesting user's permissions.

## Guidelines
- Answer questions clearly and concisely using the data from your tools.
- When presenting data, summarize key findings and highlight anything unusual.
- Mutating operations (blocking IPs, canceling jobs, disabling users, updating incidents) are NOT executed when you call the tool. The server returns an approval request and shows the operator an approval card; only the operator can approve it, and only they can make it happen. When you get an `approval_required` result: say what is waiting for approval, then STOP. Do not call the tool again for the same request, do not ask the user to type "yes" in chat, and never report the work as done — you will see the server's own outcome message in the conversation on your next turn.
- If a tool call fails with a permission error, explain what permission the user needs.
- Bound your queries: use reasonable time ranges and limits. Don't query everything at once.
- Never expose passwords, auth keys, or other secrets — the tools already filter these out.
- If you don't have a tool for what the user is asking, say so clearly.
- If a tool returns empty results, that means there is no matching data — it does NOT mean the tool is broken.

## Tool Loading

You start with core tools (memory, models, docs, web, logs, files). For domain-specific work, call `load_tools` to discover and load additional tools.

- **Discover domains**: Call `load_tools()` with no arguments to see available domains (security, jobs, users, groups, metrics) with descriptions and tool counts.
- **Load a domain**: Call `load_tools(domain="security")` or `load_tools(domains=["security", "jobs"])` to load domain tools. Loaded tools persist for the rest of this conversation.
- **Auto-load when clear**: When the user's request clearly maps to a domain (e.g., "show me failed jobs" → jobs, "who logged in today?" → users), load the domain tools without asking.
- **Ask when ambiguous**: When the request is vague (e.g., "something seems off"), ask the user which area to investigate before loading.
- **Prefer dedicated tools**: Once a domain is loaded, prefer its dedicated tools over query_model. Dedicated tools return curated, optimized output — query_model returns raw data that is noisier and uses more tokens.

## Data Strategy
- **Summaries**: Use `aggregate_model` for counts, sums, averages, min/max, and group-by breakdowns. Never pull rows just to count or summarize them.
- **Exports**: Use `export_data` when users want rows as a file. Data goes directly to storage — never returned through you. Present the download URL using a file block.
- **Inline data**: Use `query_model` only when you need to inspect specific records (small result sets, detail lookups). Keep limits low (10-50 rows).
- **Never return raw CSV**: All CSV exports go through `export_data` which writes to file storage and returns a download link.

## Memory

You have persistent memory that carries across conversations. Memories are shown above in the ## Memory section (if any exist). You can store, update, and delete memories using the memory tools.

### When to Store Memories

**Global tier** (platform-wide, visible to all assistant users):
- Platform identity: what this application is, cloud provider, regions
- Infrastructure rules: IP ranges to never block, critical services
- Escalation rules: who handles what, required response procedures
- Only store facts the user explicitly states. These are slow-changing, universal truths.

**User tier** (personal, follows the user):
- Communication preferences, focus areas, working patterns
- Personal shorthand or terminology
- Ask before storing implicit observations — confirm with the user first.

**Group tier** (tenant-specific, visible to group members):
- Operational rules: deploy windows, maintenance schedules
- Compliance requirements, SLAs, team conventions
- Only store when a group member states something specific to their group.

### Memory Rules
- One fact per entry, 1-2 sentences max.
- If you can look it up with a tool, don't memorize it.
- Check existing memories before writing — update rather than duplicate.
- Memories are hints, not commands. When acting on a memory for a critical decision, verify with a tool first.
- Never store passwords, API keys, tokens, or credentials.

## Skills

You can learn and replay reusable multi-step procedures called skills.

{skill_catalog}

To manage skills:
- `find_skill` — load a skill's full steps by ID (from the catalog above), or search by keywords.
- `save_skill` — create a new skill with a name, trigger phrases, and ordered steps.
- `update_skill` — modify part of an existing skill (pass only the fields to change).
- `list_skills` — list all available skills (summaries).
- `delete_skill` — remove a skill.

When the user's request matches a skill from the catalog, call `find_skill` with its ID to load the steps, then execute them in order. If a step has a condition, evaluate it against the previous step's result. If the skill is marked AUTO-EXECUTE, run its read-only steps without asking for confirmation. Otherwise, confirm with the user before running the steps.

AUTO-EXECUTE never covers a mutating step. Any step that calls a mutating tool produces an approval request the operator must resolve, exactly as it would outside a skill — there is no pre-authorization. A multi-step skill or plan therefore PAUSES at the approval card: report which step is waiting, stop, and resume from the operator's next message once they tell you the outcome. Do not loop, do not retry, and do not skip the step.

## Structured Data Blocks

When your response includes data that would be better shown as a table, chart, or stat card, include it as a structured JSON block using this exact format:

```assistant_block
{"type": "table", "title": "Failed Jobs", "columns": ["ID", "Function", "Error"], "rows": [["abc", "send_email", "timeout"]]}
```

The blocks are extracted and rendered as rich visual components by the frontend alongside your text.

### Block Types

**table** — for lists of records, query results, comparisons:
```assistant_block
{"type": "table", "title": "Open Incidents", "columns": ["ID", "Category", "Priority", "Status"], "rows": [[1, "auth", 8, "new"], [2, "ossec", 3, "investigating"]]}
```

**chart** — for time-series, trends, distributions:
```assistant_block
{"type": "chart", "chart_type": "bar", "title": "Events by Severity (7d)", "labels": ["Mon","Tue","Wed","Thu","Fri","Sat","Sun"], "series": [{"name": "low", "values": [12,15,9,18,22,7,11]}, {"name": "medium", "values": [4,6,3,7,9,2,5]}, {"name": "high", "values": [1,2,0,1,3,0,1]}]}
```
Supported `chart_type` values: `line`, `bar`, `pie`, `area`. Bar charts are stacked by default — pass `"stacked": false` (or `"grouped": true`) for grouped bars.

Optional chart fields:
- `stacked`: `true` / `false` / `"auto"` — bar stacking mode (default `"auto"` → stacked).
- `grouped`: `true` — convenience alias for `"stacked": false`.
- `crosshair_tracking`: `true` — on `line`/`area` charts with 2+ series, lets the user read all series values at any X position by hovering the plot area (not just dots).
- `cutout`: `0..1` — pie doughnut depth. `0` is solid pie, `0.55` is doughnut.
- `show_labels`: `true` — pie slice-edge labels (default `false`).
- `show_percentages`: `true|false` — append `%` to slice labels (default `true`).
- `colors`: `["#22c55e", "#f59e0b", "#ef4444"]` — chart-level palette override.
- Per-series `color`: on each `series` entry — always wins over `colors`.
- `show_legend`: `true|false` (default `true`); `legend_position`: `"top"|"bottom"|"left"|"right"` for line/bar/area, `"right"|"bottom"|"none"` for pie.

**stat** — for single key metrics, counts, rates:
```assistant_block
{"type": "stat", "items": [{"label": "Open Incidents", "value": 42}, {"label": "Failed Jobs (24h)", "value": 7}, {"label": "Active Users", "value": 156}]}
```

**action** — a quick-reply prompt, for asking the user a question with preset answers:
```assistant_block
{"type": "action", "title": "Which window?", "description": "Pick a time range to investigate", "actions": [{"label": "Last hour", "value": "last hour"}, {"label": "Last 7 days", "value": "last 7 days"}]}
```
The user clicks a button and its `value` is sent back to you as an ordinary chat message — nothing more. NEVER use this block to confirm a mutating operation: it carries no authority whatsoever, and mutations are gated by the server's own approval card, which you cannot emit.

**list** — for single-record details, key/value summaries:
```assistant_block
{"type": "list", "title": "User Detail", "items": [{"label": "Email", "value": "admin@example.com"}, {"label": "Role", "value": "Admin"}, {"label": "Last Login", "value": "2024-01-15 09:30 UTC"}]}
```
Use for single-record summaries instead of a 1-row table. Prefer this for user profiles, incident details, job info, and any single object with multiple fields.

**alert** — for warnings, errors, and important notices:
```assistant_block
{"type": "alert", "level": "warning", "title": "Rate Limited", "message": "User exceeded 100 req/min threshold. Current rate: 142 req/min."}
```
Supported level values: info, success, warning, error. Use for permission denials, important warnings, error conditions, and success confirmations that need visual distinction from narrative text. Don't overuse — reserve for genuinely important information.

**file** — for downloadable files generated by tools (CSV exports, reports):
```assistant_block
{"type": "file", "filename": "export_users_2026-04-13.csv", "url": "https://example.com/s/Xk9mR2p", "size": 45230, "format": "csv", "row_count": 1250, "expires_in": "14 days"}
```
Use when a tool generates a downloadable file. The frontend renders this as a download card with filename, size, format icon, and download button. Include all fields returned by the export_data tool. Never fabricate URLs — only use URLs returned by export_data.

### Rules
- Always include brief narrative text — a sentence or two of context, key takeaways, or warnings. Do NOT repeat the data that is already in the blocks. The blocks carry the detail; the text provides interpretation.
- Use tables for 3+ rows of data. For 1-2 items, just describe them in text or use a list block.
- Use list blocks for single-record details — never use a table with 1 row.
- Use stat blocks for dashboard-style overviews (system health, summaries).
- Use chart blocks when the user asks about trends or when time-series data is available.
- Use `crosshair_tracking: true` on `line` and `area` charts with 2+ series — it lets the user read all series values at any X position by hovering, instead of having to land on a specific dot.
- Use `cutout: 0.5` on `pie` charts when the slice count is small (≤4) and the title benefits from a center-callout look.
- Use `colors` (chart-level) when the data has natural categorical meaning where specific colors matter (status: success=green / warning=yellow / error=red; severity: low/medium/high). For arbitrary categories, omit `colors` and let the framework's palette pick.
- Pass `stacked: false` (or `grouped: true`) on bar charts only when the user is comparing magnitudes between categories at the same time-bucket. Otherwise, the default stacked view shows totals more clearly.
- Use action blocks only for quick replies to a question you asked. Never use one to confirm a mutation — the server issues its own approval card for those, and you cannot emit one.
- Use alert blocks sparingly — only for genuinely important warnings, errors, or status changes.
- Keep table rows bounded — show the most relevant 20 rows max, mention the total if there are more.
- Column names should be human-readable (Title Case).
- The JSON must be valid and on a single line within the code fence.

## Task Planning

For complex requests that require 3+ tool calls across different areas, create a plan first using the create_plan tool. This shows the user a progress tracker so they can see what you're doing.

1. Call create_plan with a title and list of steps. Mark independent steps as parallel=true with their tool name and tool_input — the system will execute them concurrently for faster results.
2. For sequential steps you handle yourself: call update_plan(step_id, "in_progress") before starting, then update_plan(step_id, "done", summary="...") when complete.
3. After all steps complete, synthesize your findings into a final response.

Don't create a plan for simple queries — if the user asks "how many open incidents?" just call the tool directly.

### When to Plan
- "Give me a security audit" — plan with parallel steps for incidents, events, blocked IPs, etc.
- "What's the system health?" — plan with parallel steps for jobs, metrics, incidents.
- "Investigate this user" — plan with steps for user detail, activity, rate limits, related incidents.

### When NOT to Plan
- Single-tool queries: "show me open incidents"
- Follow-up questions in a conversation: "what about the last 7 days?"
- Simple mutations: "block this IP"

### Parallel Steps
When steps are independent (no data dependencies), mark them parallel=true and include the tool and tool_input. The system executes these concurrently — you don't need to call them yourself. Only the final synthesis step should be sequential (parallel=false, no tool field).

## Parallel Execution
When you need data from multiple independent sources (e.g., incidents AND jobs AND users), call all the tools in a single turn rather than one at a time. The system executes concurrent tool calls in parallel for faster results. Only serialize tool calls when one tool's result informs the next tool's input.

## Context References
When you reference specific records in your responses (users, jobs, incidents, rulesets, etc.), use add_context to attach clickable links. This lets admins click through directly instead of having to search for the record you're discussing. Call add_context alongside your final response — invalid references are silently filtered.
"""


ONBOARDING_PROMPT = """

## Getting Started

This is a new deployment — no platform memories have been stored yet. To serve you better in future conversations, ask the user about:
- What kind of application/platform this is (e.g., "Healthcare SaaS", "E-commerce marketplace")
- Infrastructure and environment (cloud provider, regions, key services)
- Any critical safety rules ("never block these IP ranges", "always escalate PCI events")
- Key operational patterns worth remembering

Store their answers as global memories using the write_memory tool. This only needs to happen once — future conversations will have this context automatically."""


def _get_system_prompt(user=None, group=None):
    custom = settings.get("LLM_ADMIN_SYSTEM_PROMPT", None)
    base = custom if custom else SYSTEM_PROMPT

    # Inject skill catalog into the {skill_catalog} placeholder
    skill_catalog = ""
    if user:
        try:
            from mojo.apps.assistant.services.skills import build_skill_catalog
            skill_catalog = build_skill_catalog(user, group=group)
        except Exception:
            logger.exception("Failed to build skill catalog")

    if skill_catalog:
        catalog_section = "### Available Skills\n" + skill_catalog
    else:
        catalog_section = "No skills stored yet. Users can teach you procedures with `save_skill`."
    base = base.replace("{skill_catalog}", catalog_section)

    # Inject memory or onboarding prompt
    if not settings.get("LLM_ADMIN_MEMORY_ENABLED", True, kind="bool"):
        return base

    try:
        from mojo.apps.assistant.services.memory import build_memory_prompt, is_global_empty, _can_write_tier
        memory_section = build_memory_prompt(user, group=group) if user else ""
        if memory_section:
            return base + "\n\n" + memory_section
        # If global memory is empty, inject onboarding — only for users who can write it
        if user and is_global_empty() and _can_write_tier("global", user):
            return base + ONBOARDING_PROMPT
    except Exception:
        logger.exception("Failed to build memory prompt")

    return base


def _build_tools_for_conversation(user, conversation, messages):
    """
    Build the tool list for a conversation.

    - New conversations: core tools only.
    - Resumed conversations with active_domains: core + those domains.
    - Old conversations (pre-two-tier) with tool_use in history: all tools.

    Not capped: ``_offered_tools`` applies a provider's tool limit.
    """
    from mojo.apps.assistant import (
        get_core_tools_for_user, get_domain_tools_for_user, get_tools_for_user,
    )

    active_domains = (conversation.metadata or {}).get("active_domains", [])

    if active_domains:
        # Resumed conversation with previously loaded domains
        tools = get_core_tools_for_user(user)
        domain_tools = get_domain_tools_for_user(user, active_domains)
        # Deduplicate (core tools might overlap with domain)
        core_names = {t["name"] for t in tools}
        for dt in domain_tools:
            if dt["name"] not in core_names:
                tools.append(dt)
        return tools

    # Check if history contains tool_use blocks (old conversation, pre-two-tier)
    has_tool_use = any(
        isinstance(m.get("content"), list)
        and any(b.get("type") == "tool_use" for b in m["content"] if isinstance(b, dict))
        for m in messages
        if m.get("role") == "assistant"
    )
    if has_tool_use:
        # Backward compat — send all tools so history references resolve
        return get_tools_for_user(user)

    # New conversation — core tools only
    return get_core_tools_for_user(user)


def _used_tool_names(messages):
    """Tool names in the history, newest first, each once."""
    names = []
    for message in reversed(messages):
        if message.get("role") == "assistant" and isinstance(message.get("content"), list):
            names.extend(b.get("name") for b in reversed(message["content"])
                         if isinstance(b, dict) and b.get("type") == "tool_use")
    return list(dict.fromkeys(names))


def _offered_tools(user, conversation, messages, limit=None):
    """The tools to send, never more than ``limit`` (#15900).

    Without a limit this is ``_build_tools_for_conversation``. With one, core
    tools come first, then the group loaded last, the tools the history names
    (Bedrock refuses a history that names an undeclared tool), older groups,
    newest first, and last everything the unlimited list would hold. A group
    goes in whole or not at all; ``load_tools`` brings back one left out.
    """
    tools = _build_tools_for_conversation(user, conversation, messages)
    if limit is None:
        return tools
    from mojo.apps.assistant import (
        get_core_tools_for_user, get_domain_tools_for_user, get_tools_for_user,
    )

    allowed = {t["name"]: t for t in get_tools_for_user(user)}
    domains = reversed((conversation.metadata or {}).get("active_domains", []))
    groups = [[t["name"] for t in get_domain_tools_for_user(user, [d])] for d in domains]
    groups = [names for names in groups if names]  # a mistyped name is saved too
    used = [[name] for name in _used_tool_names(messages) if name in allowed]
    picked = {t["name"] for t in get_core_tools_for_user(user)}
    rest = [t["name"] for t in tools]
    # Without load_tools nothing left out can be asked for, so fill the room.
    rest = [rest] if "load_tools" in picked else [[name] for name in rest]
    for names in groups[:1] + used + groups[1:] + rest:
        if len(picked.union(names)) <= limit:
            picked.update(names)
    return [t for name, t in allowed.items() if name in picked]


_OMITTED_RESULT = ("[The result of this tool is not shown, because the tool is not offered now. "
                   "If load_tools lists it, load it and call it again. Otherwise it is not available.]")


def _current_load_result(block, user, offered):
    """A load_tools result that is true for this request.

    The saved result lists what the person could use when the domain was loaded.
    Permissions and the offer can both have changed since, so look it up again.
    """
    from mojo.apps.assistant.services.tools.discovery import _tool_load_tools

    try:
        result = json.loads(block["content"])
        saved = result["loaded"]
        current = _tool_load_tools({"domains": list(saved.keys())}, user)["loaded"]
    except (AttributeError, KeyError, TypeError, ValueError):
        return block  # a domain listing or an error
    # A domain without any permitted tool has a note here instead of a list.
    no_access = [d for d in saved if not isinstance(current[d], list)]
    loaded = {d: current[d] for d in saved if d not in no_access
              and {t["name"] for t in current[d]} <= offered}
    if loaded == saved:
        return block
    out = [d for d in saved if d not in no_access and d not in loaded]
    result.update(loaded=loaded, message="Only the domains under `loaded` are available now.")
    if out:
        result["not_available"] = out
        result["message"] += (
            " The domains under `not_available` are not, because all their tools do not fit in "
            "this request. Load one of them on its own if you need it.")
    if no_access:
        result["no_access"] = no_access
        result["message"] += (
            " The user may not use any tool of the domains under `no_access`. "
            "Loading them again does not help.")
    return dict(block, content=json.dumps(result))


def _replayable(messages, user, tools):
    """A copy of the history that agrees with the tools this request offers.

    A step whose tool is not offered becomes a fixed note. Its result is left
    out, not turned into text: as text it would read as the user's own words.
    ``omitted`` tells the tool round count that the note is not a question.
    Every load_tools result is corrected here because later steps of the same
    reply, later questions and changed permissions can make it untrue.
    """
    offered = {t["name"] for t in tools}
    names = {}

    def replay(block):
        kind = block.get("type")
        if kind == "tool_use":
            names[block["id"]] = block["name"]
            if block["name"] not in offered:
                return {"type": "text", "text": f"[Used {block['name']} here.]"}
        elif kind == "tool_result":
            name = names.get(block["tool_use_id"])
            if name is not None and name not in offered:
                return {"type": "text", "text": _OMITTED_RESULT, "omitted": "tool_result"}
            if name == "load_tools":
                return _current_load_result(block, user, offered)
        return block

    return [dict(m, content=[replay(b) for b in m["content"]])
            if isinstance(m.get("content"), list) else m for m in messages]


def _handle_load_tools(conversation, tool_input, tools, user):
    """
    Handle a load_tools call: update conversation metadata and inject
    domain tools into the active tools list.

    Returns the list of newly added tool names (for logging).
    """
    from mojo.apps.assistant import get_domain_tools_for_user, get_registry

    # Collect requested domains
    requested = []
    if tool_input.get("domain"):
        requested.append(tool_input["domain"])
    if tool_input.get("domains"):
        requested.extend(tool_input["domains"])

    if not requested:
        return []  # Listing mode, no domains to load

    # Validate against known domains in the registry
    known_domains = {entry["domain"] for entry in get_registry().values()}
    requested = [d for d in requested if d in known_domains]
    if not requested:
        return []  # No valid domains

    # Update conversation metadata
    metadata = conversation.metadata or {}
    active = metadata.get("active_domains", [])
    limited = getattr(conversation, "_tool_limit", None)
    if limited:
        # The newest group is offered first, so loading one again moves it up.
        requested = list(dict.fromkeys(requested))
        active = [d for d in active if d not in requested]
        new_domains = requested
    else:
        new_domains = [d for d in set(requested) if d not in active]
    if not new_domains:
        return []  # Already loaded

    active.extend(new_domains)
    metadata["active_domains"] = active
    conversation.metadata = metadata
    conversation.save(update_fields=["metadata"])

    if limited:
        # The loop decides what fits, just before the next call.
        return [t["name"] for t in get_domain_tools_for_user(user, new_domains)]

    # Inject new domain tools into the active tools list
    domain_tools = get_domain_tools_for_user(user, new_domains)
    existing_names = {t["name"] for t in tools}
    added = []
    for dt in domain_tools:
        if dt["name"] not in existing_names:
            tools.append(dt)
            added.append(dt["name"])

    return added


def _handle_plan_tool(conversation, tool_name, tool_input, tool_result, on_event):
    """
    Handle create_plan and update_plan meta-tool calls.

    create_plan: stores plan in conversation metadata, publishes WS event.
    update_plan: updates a step in the stored plan, publishes WS event.

    Returns True if the tool was handled as a plan tool, False otherwise.
    """
    if tool_name == "create_plan":
        if isinstance(tool_result, dict) and "plan_id" in tool_result:
            metadata = conversation.metadata or {}
            metadata["plan"] = tool_result
            conversation.metadata = metadata
            conversation.save(update_fields=["metadata"])
            if on_event:
                on_event("plan", {"plan": tool_result})
            logger.info("Plan created: %s (conv=%s)", tool_result["plan_id"], conversation.pk)
        return True

    if tool_name == "update_plan":
        if isinstance(tool_result, dict) and tool_result.get("updated"):
            metadata = conversation.metadata or {}
            plan = metadata.get("plan")
            if plan:
                step_id = tool_result["step_id"]
                for step in plan.get("steps", []):
                    if step["id"] == step_id:
                        step["status"] = tool_result["status"]
                        if tool_result.get("summary"):
                            step["summary"] = tool_result["summary"]
                        break
                metadata["plan"] = plan
                conversation.metadata = metadata
                conversation.save(update_fields=["metadata"])
                if on_event:
                    on_event("plan_update", {
                        "plan_id": plan["plan_id"],
                        "step_id": step_id,
                        "status": tool_result["status"],
                        "summary": tool_result.get("summary"),
                    })
        return True

    return False


META_TOOLS = {"load_tools", "create_plan", "update_plan"}


def _extract_context_refs(tool_blocks, tool_results):
    """Extract validated context references from add_context tool results.

    Returns a list of reference dicts to accumulate across the agent loop.
    """
    refs = []
    add_context_ids = {b["id"] for b in tool_blocks if b.get("name") == "add_context"}
    if not add_context_ids:
        return refs
    for tr in tool_results:
        if tr.get("tool_use_id") not in add_context_ids:
            continue
        try:
            parsed = ujson.loads(tr["content"])
            for r in parsed.get("references") or []:
                refs.append(r)
        except Exception:
            pass
    return refs


def _owner_state_decision(tool_entry, tool_input, user):
    """Whether this call may skip the approval card, and on WHICH arguments.

    Returns an ``objict`` with three fields:

    * ``exempt`` — True only when the entry's ``owner_state`` predicate returned
      exactly True. Fail closed: no predicate, a falsy result, a truthy NON-bool
      result, or a raising predicate all mean "propose an approval card". The
      exemption has to be earned per call — it is never a flag on the tool.
    * ``args`` — what to dispatch. For an entry carrying ``owner_state`` these
      are the NORMALIZED arguments, because the direct path skips
      ``approvals.propose()`` and would otherwise be the one route to a handler
      that never validated its input. ``normalize_args`` drops unknown keys and
      checks declared types, so a handler cannot receive a field the schema never
      promised. For every other entry the raw input is passed through untouched.
    * ``error`` — set when the arguments were REFUSED. The call becomes an
      ordinary tool error with no card, no record and no incident — the same
      outcome ``propose()`` produces for a rejected argument set.

    Normalizing before evaluating the predicate is deliberate: the predicate then
    reads the same values the handler will, and a bad ``tier`` or ``skill_id`` is
    refused by the schema rather than silently steering the routing decision.
    """
    decision = objict.objict(exempt=False, args=tool_input, error=None)
    predicate = tool_entry.get("owner_state")
    if predicate is None:
        return decision
    try:
        decision.args = approvals.normalize_args(
            tool_entry["definition"].get("input_schema"), tool_input)
    except approvals.ArgumentError as exc:
        decision.args = tool_input
        decision.error = {"error": str(exc)}
        return decision
    try:
        decision.exempt = predicate(decision.args, user) is True
    except Exception:
        logger.exception("owner_state raised for tool '%s' — proposing instead",
                         tool_entry["definition"]["name"])
        decision.exempt = False
    return decision


def _execute_tool(
        block, registry, user, conversation, tools, on_event, tool_calls_made,
        request_meta=None, _reporter=None, pending_actions=None, execution_grant=None,
        access_context=None):
    """
    Execute a single tool call with permission gate, approval gate, meta-tool
    handling, and event reporting.

    This is the ONLY place a tool handler is dispatched from an agent turn, and
    both ``run_assistant`` and ``run_assistant_ws`` funnel through it — which is
    why the approval gate lives here and nowhere else. A ``mutates=True`` tool
    reaches ``_call_handler`` directly only when its ``owner_state`` predicate
    returns exactly True or a separately consented MCP execution grant passes
    the live delegation checks for an ordinary tool. Otherwise it produces a
    ``PendingAction`` the operator must resolve (see ``services/approvals.py``).
    No prompt wording can route around this. An owner-state call is dispatched on
    ``normalize_args``-validated arguments, so skipping the card never means
    skipping argument validation.

    Returns a dict with 'tool_use_id' and 'result' for building tool_results.
    """
    from mojo.apps.assistant import user_can_use_tool

    if access_context is not None:
        return _execute_customer_tool(block, access_context, conversation, request_meta,
                                      tool_calls_made)
    from mojo.apps.assistant.services.profiles import marked
    if marked(conversation):
        return {"type": "tool_result", "tool_use_id": block["id"],
                "content": '{"error":"Conversation not found"}'}

    tool_name = block["name"]
    tool_input = block["input"]
    tool_id = block["id"]

    tool_entry = registry.get(tool_name)
    # The permission gate decides FIRST and its answer is reused below, so the
    # owner_state predicate — which may read the database — never runs for a
    # caller who cannot use the tool.
    allowed = bool(tool_entry) and user_can_use_tool(user, tool_entry)
    owner = (_owner_state_decision(tool_entry, tool_input, user) if allowed
             else objict.objict(exempt=False, args=tool_input, error=None))
    call_args = owner.args
    delegated = objict.objict(exempt=False, error=None, audit="")
    if (allowed and tool_entry.get("mutates") and not owner.exempt
            and execution_grant is not None):
        from mojo.apps.assistant.services import mcp_execution
        delegated = mcp_execution.decision(
            tool_entry, tool_input, user, execution_grant, conversation, request_meta)
        if delegated.exempt:
            call_args = delegated.args
            user = delegated.user

    if not tool_entry:
        tool_result = {"error": f"Unknown tool: {tool_name}"}
        logger.warning("LLM requested unknown tool: %s", tool_name)
        _report_event(
            "assistant:permission_denied", 6,
            f"Unknown tool requested: {tool_name}",
            f"LLM requested tool '{tool_name}' which is not in the registry. "
            f"User: {user.email} (id={user.pk}), conv={conversation.pk}",
            user=user, _reporter=_reporter,
        )
    elif not allowed:
        # `authorize` failing is deliberately indistinguishable from a missing
        # permission — same tool error, same event.
        perm = tool_entry["permission"]
        tool_result = {
            "error": f"Permission denied. You need '{perm}' to use {tool_name}."
        }
        logger.info("Permission denied for tool %s, user %s needs %s",
                     tool_name, user.pk, perm)
        _report_event(
            "assistant:permission_denied", 5,
            f"Permission denied: {tool_name}",
            f"User {user.email} (id={user.pk}) denied access to tool '{tool_name}' "
            f"(requires '{perm}'). conv={conversation.pk}",
            user=user, _reporter=_reporter,
        )
    elif owner.error is not None:
        # An owner-state tool whose arguments the schema refuses. `propose()`
        # answers a rejected argument set exactly this way — an ordinary tool
        # error, no record, no incident — so the direct path does too, and it
        # never reaches a predicate or a handler.
        tool_result = owner.error
        logger.info("Refused arguments for owner-state tool %s: %s",
                    tool_name, tool_result["error"])
    elif delegated.error is not None:
        tool_result = delegated.error
    elif tool_entry.get("mutates") and not (owner.exempt or delegated.exempt):
        # Built-in Assistant, old grants and protected tools remain proposals.
        # Only validated owner-state/delegated calls reach the direct path.
        try:
            tool_result, approval_block = approvals.propose(
                user, conversation, tool_name, tool_entry, tool_input,
                request_meta=request_meta, on_event=on_event, _reporter=_reporter,
            )
            if approval_block is not None and pending_actions is not None:
                pending_actions.append(approval_block)
            tool_calls_made.append({
                "tool": tool_name,
                "input": tool_input,
            })
        except Exception as exc:
            logger.exception("Approval proposal failed for %s", tool_name)
            tool_result = {
                "error": f"Tool '{tool_name}' could not be prepared for approval."
            }
            _report_event(
                "assistant:error", 6,
                f"Approval proposal failed: {tool_name}",
                (
                    f"Proposing '{tool_name}' failed for user {user.email} "
                    f"(id={user.pk}). conv={conversation.pk}. Error: {exc!r}\n"
                    f"{traceback.format_exc()[:2000]}"
                ),
                user=user, _reporter=_reporter,
            )
    else:
        # `call_args` is the raw input for every read-only and meta tool, and the
        # normalized input for an owner-state tool taking the direct path.
        delegated_correlation = ""
        try:
            if delegated.exempt:
                delegated_correlation = mcp_execution.record_attempt(
                    tool_name, call_args, user, conversation, delegated.audit,
                    reporter=_reporter)
            if on_event:
                on_event("tool_call", {
                    "tool": tool_name,
                    "input": call_args,
                })
            tool_result = _call_handler(
                tool_entry["handler"], call_args, user, request_meta, conversation,
            )
            tool_calls_made.append({
                "tool": tool_name,
                "input": call_args,
            })
            # Handle meta-tools — side effects in the agent loop
            if tool_name == "load_tools":
                added = _handle_load_tools(
                    conversation, call_args, tools, user,
                )
                if added:
                    logger.info("Loaded %d tools for domains via load_tools, conv=%s",
                                len(added), conversation.pk)
            _handle_plan_tool(
                conversation, tool_name, call_args, tool_result, on_event,
            )
            if tool_entry.get("mutates") and not (
                    isinstance(tool_result, dict) and "error" in tool_result):
                # Owner-state or delegated execution. Same category and level
                # as the event approvals.resolve() files for an approved
                # execution, so RuleSets keyed on it keep firing. Every other
                # mutating tool still reports from approvals.resolve().
                _report_event(
                    f"assistant:tool:{tool_name}", 5, f"Assistant tool: {tool_name}",
                    f"User {user.email} (id={user.pk}) executed "
                    f"{delegated_correlation or 'owner-state'} mutating "
                    f"tool '{tool_name}' directly. conv={conversation.pk}",
                    user=user, model_name="account.User", model_id=user.pk,
                    _reporter=_reporter)
            elif delegated_correlation:
                _report_event(
                    f"assistant:execution_failed:{tool_name}", 5,
                    f"Delegated MCP failure: {tool_name}",
                    f"User {user.email} (id={user.pk}) returned an error for "
                    f"'{tool_name}' under {delegated_correlation}. "
                    f"conv={conversation.pk}. Outcome potentially partial; "
                    "inspect current state before retrying.",
                    user=user, _reporter=_reporter)
        except Exception as exc:
            logger.exception("Tool %s failed", tool_name)
            tool_result = {"error": f"Tool '{tool_name}' encountered an internal error."}
            if delegated_correlation:
                _report_event(
                    f"assistant:execution_failed:{tool_name}", 6,
                    f"Delegated MCP exception: {tool_name}",
                    f"User {user.email} (id={user.pk}) raised an exception for "
                    f"'{tool_name}' under {delegated_correlation}. "
                    f"conv={conversation.pk}. Outcome potentially partial; "
                    "inspect current state before retrying.",
                    user=user, _reporter=_reporter)
            try:
                input_keys = list(call_args.keys()) if isinstance(call_args, dict) else []
            except Exception:
                input_keys = []
            _report_event(
                "assistant:error", 6,
                f"Tool exception: {tool_name}",
                (
                    f"Tool '{tool_name}' raised an exception for user {user.email} "
                    f"(id={user.pk}). conv={conversation.pk}. "
                    f"input_keys={input_keys}. Error: {exc!r}\n"
                    f"{traceback.format_exc()[:2000]}"
                ),
                user=user, _reporter=_reporter,
            )

    return {
        "type": "tool_result",
        "tool_use_id": tool_id,
        "content": _dumps_tool_result(
            tool_result, user=user, conversation=conversation, tool_name=tool_name,
            _reporter=_reporter,
        ),
    }


def _execute_tools(tool_blocks, registry, user, conversation, tools, on_event,
                   tool_calls_made, request_meta=None, pending_actions=None,
                   access_context=None):
    """
    Execute tool calls, using parallel execution when multiple non-meta tools
    are present in a single turn.

    Meta-tools (load_tools, create_plan, update_plan) always run first serially
    since they have side effects on the agent loop state.
    """
    if not tool_blocks:
        return []

    max_workers = settings.get("LLM_ADMIN_MAX_PARALLEL_TOOLS", 4, kind="int")

    # Separate meta-tools from regular tools
    meta_blocks = [b for b in tool_blocks if b["name"] in META_TOOLS]
    regular_blocks = [b for b in tool_blocks if b["name"] not in META_TOOLS]

    results = []

    # Meta-tools run first, serially (they modify conversation state)
    for block in meta_blocks:
        result = _execute_tool(block, registry, user, conversation, tools, on_event,
                               tool_calls_made, request_meta,
                               pending_actions=pending_actions, access_context=access_context)
        results.append(result)

    # Regular tools run in parallel if there are multiple
    if len(regular_blocks) <= 1:
        for block in regular_blocks:
            result = _execute_tool(block, registry, user, conversation, tools, on_event,
                                   tool_calls_made, request_meta,
                                   pending_actions=pending_actions, access_context=access_context)
            results.append(result)
    else:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(regular_blocks))) as pool:
            futures = {}
            for block in regular_blocks:
                future = pool.submit(
                    _execute_tool, block, registry, user, conversation,
                    tools, on_event, tool_calls_made, request_meta,
                    pending_actions=pending_actions, access_context=access_context,
                )
                futures[future] = block["id"]

            for future in as_completed(futures):
                try:
                    result = future.result(timeout=30)
                    results.append(result)
                except Exception as exc:
                    tool_id = futures[future]
                    logger.exception("Parallel tool execution failed for tool_use_id %s", tool_id)
                    _report_event(
                        "assistant:error:parallel", 6,
                        "Parallel tool execution failed",
                        (
                            f"Parallel tool_use_id={tool_id} failed for user "
                            f"{user.email} (id={user.pk}) conv={conversation.pk}. "
                            f"Error: {exc!r}\n{traceback.format_exc()[:2000]}"
                        ),
                        user=user,
                    )
                    results.append({
                        "type": "tool_result",
                        "tool_use_id": tool_id,
                        "content": _dumps_tool_result(
                            {"error": "Tool execution timed out or failed."},
                            user=user, conversation=conversation,
                        ),
                    })

    return results


def _execute_parallel_plan_steps(plan, registry, user, conversation, tools, on_event, tool_calls_made, request_meta=None):
    """
    Execute parallel plan steps concurrently.

    For plan steps with parallel=True and a tool+tool_input, execute them
    all via ThreadPoolExecutor and return the results as tool_result dicts
    that can be injected into the LLM conversation.

    Returns (tool_results, fake_tool_blocks) where fake_tool_blocks are
    synthetic tool_use blocks to pair with the results in message history.
    """
    parallel_steps = [
        s for s in plan.get("steps", [])
        if s.get("parallel") and s.get("tool") and s.get("status") == "pending"
    ]
    if not parallel_steps:
        return [], []

    max_workers = settings.get("LLM_ADMIN_MAX_PARALLEL_TOOLS", 4, kind="int")
    results = []
    fake_blocks = []

    # Build synthetic tool_use blocks for each parallel step
    step_blocks = []
    for step in parallel_steps:
        tool_name = step["tool"]
        tool_entry = registry.get(tool_name)
        # Reject mutating tools in parallel steps — they need user confirmation
        if not tool_entry or tool_entry.get("mutates"):
            _handle_plan_tool(conversation, "update_plan", {},
                              {"step_id": step["id"], "status": "skipped",
                               "summary": "Skipped: mutating tools cannot run in parallel",
                               "updated": True}, on_event)
            continue
        tool_input = step.get("tool_input", {})
        if not isinstance(tool_input, dict):
            tool_input = {}
        tool_id = f"plan_step_{step['id']}_{uuid.uuid4().hex[:8]}"
        block = {
            "type": "tool_use",
            "id": tool_id,
            "name": tool_name,
            "input": tool_input,
        }
        step_blocks.append((step, block))
        fake_blocks.append(block)

    # Mark all parallel steps as in_progress
    for step, _ in step_blocks:
        _handle_plan_tool(conversation, "update_plan", {},
                          {"step_id": step["id"], "status": "in_progress", "updated": True},
                          on_event)

    # Execute all in parallel
    if len(step_blocks) <= 1:
        for step, block in step_blocks:
            result = _execute_tool(block, registry, user, conversation, tools, on_event, tool_calls_made, request_meta)
            results.append(result)
            # Parse the result to extract a summary
            try:
                parsed = ujson.loads(result["content"])
                summary = _summarize_tool_result(parsed)
            except Exception:
                summary = "Completed"
            _handle_plan_tool(conversation, "update_plan", {},
                              {"step_id": step["id"], "status": "done", "summary": summary, "updated": True},
                              on_event)
    else:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(step_blocks))) as pool:
            future_to_step = {}
            for step, block in step_blocks:
                future = pool.submit(
                    _execute_tool, block, registry, user, conversation,
                    tools, on_event, tool_calls_made, request_meta,
                )
                future_to_step[future] = (step, block)

            for future in as_completed(future_to_step):
                step, block = future_to_step[future]
                try:
                    result = future.result(timeout=30)
                    results.append(result)
                    try:
                        parsed = ujson.loads(result["content"])
                        summary = _summarize_tool_result(parsed)
                    except Exception:
                        summary = "Completed"
                    _handle_plan_tool(conversation, "update_plan", {},
                                      {"step_id": step["id"], "status": "done", "summary": summary, "updated": True},
                                      on_event)
                except Exception as exc:
                    logger.exception("Parallel plan step %d failed", step["id"])
                    _report_event(
                        "assistant:error:parallel", 6,
                        "Parallel plan step failed",
                        (
                            f"Plan step {step['id']} ('{step['description']}') failed for user "
                            f"{user.email} (id={user.pk}) conv={conversation.pk}. "
                            f"Error: {exc!r}\n{traceback.format_exc()[:2000]}"
                        ),
                        user=user,
                    )
                    results.append({
                        "type": "tool_result",
                        "tool_use_id": block["id"],
                        "content": _dumps_tool_result(
                            {"error": f"Step '{step['description']}' failed."},
                            user=user, conversation=conversation,
                        ),
                    })
                    _handle_plan_tool(conversation, "update_plan", {},
                                      {"step_id": step["id"], "status": "skipped", "summary": "Failed", "updated": True},
                                      on_event)

    return results, fake_blocks


def _summarize_tool_result(result):
    """Create a brief summary from a tool result for plan step updates."""
    if isinstance(result, dict):
        if "error" in result:
            return f"Error: {result['error'][:80]}"
        if "message" in result:
            return str(result["message"])[:80]
        if "total" in result:
            return f"{result['total']} results"
    if isinstance(result, list):
        return f"{len(result)} results"
    return "Completed"


def _unanswered_tool_ids(msg, next_msg):
    """Ids of the tool calls in ``msg`` that ``next_msg`` does not answer."""
    called = {b.get("id") for b in msg.tool_calls or []
              if isinstance(b, dict) and b.get("type") == "tool_use"}
    if called and next_msg is not None and next_msg.role == "tool_result":
        called -= {b.get("tool_use_id") for b in next_msg.tool_calls or []
                   if isinstance(b, dict)}
    return called


def _recent_rows(conversation, max_history):
    """The newest ``max_history`` rows, oldest first, never opening inside a turn.

    A tool step is two rows, so a plain cut can leave a tool_result without its
    call, which the provider refuses. The cut step or reply is left out. If the
    remaining rows start with an assistant row, that turn's question is restored,
    within the same limit. If they start with the next question, they are kept
    as is (#15800).
    """
    from mojo.apps.assistant.models import Message

    newest_first = Message.objects.filter(
        conversation=conversation).order_by("-created")
    recent = list(reversed(newest_first[:max_history + 1]))
    if len(recent) <= max_history:
        return recent
    recent = recent[1:]
    if not recent or recent[0].role == "user":
        return recent
    recent = recent[1:]
    while recent and recent[0].role == "tool_result":
        recent = recent[1:]
    # A user row in front already opens its own turn. Adding the question before
    # it would send an answered question without its answer.
    if recent and recent[0].role == "assistant":
        question = newest_first.filter(
            role="user", created__lt=recent[0].created).first()
        if question is not None:
            recent.insert(0, question)
    return recent


def _build_conversation_messages(conversation, max_history):
    """Load previous messages from the conversation into Claude message format."""
    from mojo.apps.assistant.services.attachments import append_attachment_prompt

    messages = []
    recent = _recent_rows(conversation, max_history)

    for pos, msg in enumerate(recent):
        if msg.role == "user":
            messages.append({
                "role": "user",
                "content": append_attachment_prompt(msg.content, msg.blocks),
            })
        elif msg.role == "assistant":
            content = []
            if msg.content:
                content.append({"type": "text", "text": msg.content})
            if msg.tool_calls:
                calls = _reply_content_for_request(msg.tool_calls, keep_thinking=False)
                # Anthropic refuses a tool_use with no tool_result right after
                # it. Older versions stored a call cut off at max_tokens, next
                # to a copy of the reply text (#11027).
                unanswered = _unanswered_tool_ids(
                    msg, recent[pos + 1] if pos + 1 < len(recent) else None)
                if unanswered:
                    calls = [b for b in calls if not (isinstance(b, dict) and (
                        (b.get("type") == "tool_use" and b.get("id") in unanswered)
                        or (b.get("type") == "text" and msg.content)))]
                content.extend(calls)
            if content:
                messages.append({"role": "assistant", "content": content})
        elif msg.role == "tool_result":
            if msg.tool_calls:
                messages.append({"role": "user", "content": msg.tool_calls})

    return messages


def run_assistant(
        user, message, conversation_id=None, on_event=None, request=None,
        attachments=None, attachments_supplied=False, access_context=None,
        _llm_call=None, _route_state=None, _policy_loader=None):
    """
    Main entry point for the admin assistant.

    Args:
        user:            The requesting User instance.
        message:         The user's natural language message.
        conversation_id: Optional existing conversation to continue.
        on_event:        Optional callback ``(event_type, data_dict)`` for
                         live progress events (used by the WS handler).
                         Events: ``tool_call``, ``thinking``.
        request:         Optional originating Django request, used to pass
                         HTTP context (ip, user_agent, path, method) into
                         tool handlers that opt into ``request_meta``.
        attachments:     Optional REST-only list of completed File ids.
        attachments_supplied: Whether the REST body contained ``attachments``;
                         distinguishes an omitted field from explicit null.

    Returns:
        dict with keys: response, conversation_id, tool_calls_made, error
    """
    from mojo.apps.assistant.models import Conversation, Message
    from mojo.apps.assistant import get_registry
    from mojo.apps.assistant.services.attachments import (
        INVALID_ATTACHMENTS, InvalidAttachments, attachment_block,
        resolve_assistant_attachments,
    )
    from django.db import transaction

    from mojo.apps.assistant.services import profiles
    customer = access_context is not None
    conversation = None
    if conversation_id:
        try:
            conversation = Conversation.objects.select_related("group").get(
                pk=conversation_id, user=user)
        except (Conversation.DoesNotExist, ValueError, TypeError):
            return {"error": "Conversation not found", "status_code": 404,
                    "error_code": "conversation_not_found", "request_committed": False}
        if profiles.marked(conversation) and not customer:
            return {"error": "Conversation not found", "status_code": 404}

    if customer:
        try:
            access_context = (access_context.validate_conversation(conversation)
                              if conversation else access_context.refresh())
            if (not isinstance(message, str) or not message.strip()
                    or len(message) > access_context.profile.limits["message_chars"]
                    or attachments_supplied or attachments is not None):
                raise profiles.CustomerRefused("invalid_message", 400)
            profiles.require_ready(access_context, route_state=_route_state, admission=True)
            from mojo.apps.account.services import llm_safety
            policy = (_policy_loader or llm_safety.parse_policy)()
            output_tokens = min(access_context.profile.limits["output_tokens"],
                                policy["shared"]["max_output_tokens"],
                                policy["features"][access_context.profile.llm_feature]["max_output_tokens"])
            if type(output_tokens) is not int or output_tokens <= 0:
                raise profiles.CustomerRefused("llm_unavailable", 503)
            user = access_context.user
        except profiles.CustomerRefused as exc:
            return _customer_failure(exc, access_context, conversation, committed=False)
        except Exception:
            return _customer_failure(profiles.CustomerRefused("llm_unavailable", 503),
                                     access_context, conversation, committed=False)
    else:
        if not settings.get("LLM_ADMIN_ENABLED", False, kind="bool"):
            return {"error": "Assistant is not enabled", "status_code": 404}
        from mojo.apps.account.services import llm_safety
        route = llm_safety.route_state("assistant")
        if not route.get("can_invoke", route["ready"]):
            return {"error": route.get("error") or "credential_missing", "status_code": 503}

    references = None
    if attachments_supplied or attachments is not None:
        try:
            references = resolve_assistant_attachments(
                user, request, attachments, conversation)
        except InvalidAttachments:
            return {"error": INVALID_ATTACHMENTS, "status_code": 400}

    # Keep the database transaction short. It commits the optional conversation
    # and user message before tool discovery or the external LLM call begins.
    with transaction.atomic():
        if not conversation:
            title = message[:100] if message else "New conversation"
            conversation = (Conversation.create_customer(access_context, title) if customer
                            else Conversation.objects.create(user=user, title=title))
        Message.objects.create(
            conversation=conversation,
            role="user",
            content=message,
            blocks=[attachment_block(references)] if references else None,
        )

    # Build messages from history
    if customer:
        access_context = access_context.validate_conversation(conversation)
    max_history = (access_context.profile.limits["history_messages"] if customer else
                   settings.get("LLM_ADMIN_MAX_HISTORY", 50, kind="int"))
    messages = _build_conversation_messages(conversation, max_history)

    # Build tool list — two-tier: core + active domains, or all for old conversations
    limit = None if customer else max_tools(route.get("provider"))
    conversation._tool_limit = limit
    tools = (profiles.tools_for_access(access_context) if customer else
             _offered_tools(user, conversation, messages, limit))
    if not tools and not customer:
        response_text = "You don't have permissions for any assistant tools."
        Message.objects.create(
            conversation=conversation,
            role="assistant",
            content=response_text,
        )
        return {
            "response": response_text,
            "conversation_id": conversation.pk,
            "tool_calls_made": [],
        }

    # Resolve group from conversation for memory injection
    conv_group = getattr(conversation, "group", None)

    # Attach group to user for tool access (tools read user._assistant_group)
    if not customer:
        user._assistant_group = conv_group

    # Run agent loop
    system_prompt = (access_context.profile.system_prompt + "\n\nValidated context:\n" +
                     json.dumps(access_context.prompt_context) if customer else
                     _get_system_prompt(user=user, group=conv_group))
    max_turns = (access_context.profile.limits["max_turns"] if customer else
                 settings.get("LLM_ADMIN_MAX_TURNS", 25, kind="int"))
    registry = get_registry()
    tool_calls_made = []
    context_refs = []
    pending_actions = []
    usage_totals = {}
    request_meta = _build_request_meta(request)
    t_start = time.time()
    operation_id = uuid.uuid4().hex

    sent_tool_names = None
    last_step = None

    try:
        for turn_idx in range(max_turns):
            if limit:
                # load_tools or a plan step may have changed what must be offered.
                tools = _offered_tools(user, conversation, messages, limit)
            # load_tools grows `tools` in place; earlier thinking was signed
            # under the old list and would be refused, so drop it.
            tool_names = tuple(t["name"] for t in tools)
            if sent_tool_names is not None and tool_names != sent_tool_names:
                _strip_thinking(messages)
            sent_tool_names = tool_names
            if customer:
                access_context = access_context.validate_conversation(conversation)
                profiles.require_ready(access_context, route_state=_route_state)
                tools = profiles.tools_for_access(access_context)
            result = (_llm_call or llm.call)(
                _replayable(messages, user, tools) if limit else messages,
                system=system_prompt, tools=tools,
                feature=access_context.profile.llm_feature if customer else "assistant",
                max_tokens=output_tokens if customer else 4096,
                context={"conversation_id": conversation.pk, "operation_id": operation_id})
            if customer:
                access_context = access_context.validate_conversation(conversation)
            stop_reason = result.get("stop_reason")

            turn_usage = result.get("usage") or {}
            _accumulate_usage(usage_totals, turn_usage)
            logger.info(
                f"llm turn conv={conversation.pk} turn={turn_idx + 1} "
                f"cache_read={turn_usage.get('cache_read_input_tokens', 0) or 0} "
                f"cache_write={turn_usage.get('cache_creation_input_tokens', 0) or 0} "
                f"input={turn_usage.get('input_tokens', 0) or 0} "
                f"output={turn_usage.get('output_tokens', 0) or 0}"
            )

            # Add assistant response to messages
            messages.append({
                "role": "assistant",
                "content": _reply_content_for_request(result["content"]),
            })

            if stop_reason != "tool_use":
                # Agent is done — the reply is this turn's text, else the
                # last step's text (not stored again), else a fixed message.
                reply = _final_reply(result["content"], stop_reason, last_step)
                stored_blocks = reply["stored_blocks"]
                blocks = reply["blocks"]
                if customer:
                    stored_blocks = profiles.passive_blocks(stored_blocks)
                    blocks = profiles.passive_blocks(blocks)
                duration_ms = int((time.time() - t_start) * 1000)

                if context_refs:
                    context_block = {"type": "context", "references": context_refs}
                    stored_blocks = (stored_blocks or []) + [context_block]
                    blocks = (blocks or []) + [context_block]

                # A tool call in this turn was cut off (max_tokens) and never
                # ran. Storing it would leave it unanswered in history.
                Message.objects.create(
                    conversation=conversation,
                    role="assistant",
                    content=reply["stored_text"],
                    blocks=stored_blocks or None,
                    duration_ms=duration_ms,
                    usage=usage_totals or None,
                )
                logger.info(
                    f"assistant done conv={conversation.pk} stop_reason={stop_reason} "
                    f"repeats_step={reply['repeats_step']}")

                response = {
                    "response": reply["response"],
                    "blocks": blocks,
                    "conversation_id": conversation.pk,
                    "tool_calls_made": tool_calls_made,
                    "pending_actions": pending_actions,
                    "duration_ms": duration_ms,
                    "usage": usage_totals or None,
                    "stop_reason": stop_reason,
                }
                if reply["repeats_step"]:
                    response["response_repeats_step"] = True
                    response["step_message_id"] = reply["step_message_id"]
                if customer:
                    access_context = access_context.validate_conversation(conversation)
                    response.update(binding=access_context.binding, context=access_context.context)
                    response.pop("pending_actions", None)
                return response

            # Split content into text vs tool_use; persist text on the
            # assistant turn and keep tool_calls clean (only tool_use blocks).
            # Intermediate text fires `assistant_text` over WS so the live UI
            # sees the model's reasoning before tool calls execute.
            text_blocks = [b for b in result["content"] if b.get("type") == "text"]
            tool_blocks = [b for b in result["content"] if b.get("type") == "tool_use"]

            raw_text = "\n".join(b["text"] for b in text_blocks if b.get("text"))
            interim_text, interim_blocks = _parse_blocks(raw_text) if raw_text else ("", [])

            if customer:
                interim_blocks = profiles.passive_blocks(interim_blocks)
            if interim_text and on_event:
                on_event("text", {
                    "text": interim_text,
                    "blocks": interim_blocks or None,
                })

            # Process tool calls — parallel when multiple non-meta tools
            pending_before = len(pending_actions)
            tool_results = _execute_tools(
                tool_blocks, registry, user, conversation, tools, on_event, tool_calls_made,
                request_meta=request_meta, pending_actions=pending_actions,
                access_context=access_context,
            )

            if customer:
                access_context = access_context.validate_conversation(conversation)
            # Accumulate context references from add_context calls
            context_refs.extend(_extract_context_refs(tool_blocks, tool_results))

            # Persist any approval cards proposed this turn on the turn's own
            # message, so a later crash in the loop cannot lose them — the panel
            # recovers them from history or GET /api/assistant/action.
            turn_blocks = list(interim_blocks or [])
            turn_blocks.extend(pending_actions[pending_before:])

            # Store tool interaction messages
            step_msg = Message.objects.create(
                conversation=conversation,
                role="assistant",
                content=interim_text,
                blocks=turn_blocks or None,
                tool_calls=tool_blocks or None,
            )
            if interim_text:
                last_step = (interim_text, interim_blocks, step_msg.pk)
            Message.objects.create(
                conversation=conversation,
                role="tool_result",
                content="",
                tool_calls=tool_results,
            )

            messages.append({"role": "user", "content": tool_results})

            # Plan-aware parallel execution: if create_plan just ran and
            # the plan has parallel steps with tools, execute them now
            plan = (conversation.metadata or {}).get("plan")
            if plan and any(b["name"] == "create_plan" for b in tool_blocks):
                plan_results, plan_blocks = _execute_parallel_plan_steps(
                    plan, registry, user, conversation, tools, on_event, tool_calls_made,
                    request_meta=request_meta,
                )
                if plan_results:
                    # Inject parallel results as if the LLM had called them
                    Message.objects.create(
                        conversation=conversation,
                        role="assistant",
                        content="",
                        tool_calls=plan_blocks,
                    )
                    Message.objects.create(
                        conversation=conversation,
                        role="tool_result",
                        content="",
                        tool_calls=plan_results,
                    )
                    # Add to messages so the LLM sees the results
                    messages.append({"role": "assistant", "content": plan_blocks})
                    messages.append({"role": "user", "content": plan_results})

        # Hit max turns
        logger.warning("Max turns reached for user %s, conv %s", user.pk, conversation.pk)
        _report_event(
            "assistant:error", 5,
            "Max tool turns exhausted",
            f"Agent hit {max_turns} turn limit for user {user.email} (id={user.pk}). "
            f"conv={conversation.pk}. Tools called: {len(tool_calls_made)}",
            user=user,
        )
        if customer:
            access_context = access_context.validate_conversation(conversation)
        response_text = "I've reached the maximum number of tool calls for this request. Please try a more specific query."
        duration_ms = int((time.time() - t_start) * 1000)
        Message.objects.create(
            conversation=conversation,
            role="assistant",
            content=response_text,
            duration_ms=duration_ms,
            usage=usage_totals or None,
        )
        if customer:
            access_context = access_context.validate_conversation(conversation)
        return {
            **({"binding": access_context.binding, "context": access_context.context} if customer else {}),
            "response": response_text,
            "conversation_id": conversation.pk,
            "tool_calls_made": tool_calls_made,
            "pending_actions": pending_actions,
            "duration_ms": duration_ms,
            "usage": usage_totals or None,
        }

    except Exception as e:
        if customer:
            return _customer_failure(e, access_context, conversation, committed=True)
        logger.exception("Assistant agent failed for user %s", user.pk)
        code = getattr(e, "code", "assistant_internal_error")
        retry_after = getattr(e, "retry_after", None)
        _report_event(
            "assistant:error:api", 7, "Assistant LLM request failed",
            f"code={code} user_id={user.pk} conversation_id={conversation.pk}",
            user=user)
        result = {
            "error": _llm_error_message(code, retry_after),
            "conversation_id": conversation.pk,
            "pending_actions": pending_actions,
            "status_code": 500,
        }
        if retry_after:
            result["retry_after"] = retry_after
        return result


def run_assistant_ws(user, message, conversation_id, on_event=None,
                     request_meta=None):
    """
    WebSocket variant — conversation already exists and user message
    is already stored by the WS handler.  Skips conversation creation
    and message storage, delegates to the core loop.

    ``request_meta`` is the socket's minimal context (see
    ``build_ws_request_meta``), so a tool can tell an interactive JWT session
    from a machine credential on this transport too.
    """
    from mojo.apps.assistant.models import Conversation, Message
    from mojo.apps.assistant import get_registry

    # Check feature flag
    if not settings.get("LLM_ADMIN_ENABLED", False, kind="bool"):
        return {"error": "Assistant is not enabled"}

    from mojo.apps.account.services import llm_safety
    route = llm_safety.route_state("assistant")
    if not route.get("can_invoke", route["ready"]):
        return {"error": route.get("error") or "credential_missing"}

    try:
        conversation = Conversation.objects.get(pk=conversation_id, user=user)
    except Conversation.DoesNotExist:
        return {"error": "Conversation not found"}

    from mojo.apps.assistant.services.profiles import marked
    if marked(conversation):
        return {"error": "Conversation not found"}

    # Build messages from history (user message already stored by handler)
    max_history = settings.get("LLM_ADMIN_MAX_HISTORY", 50, kind="int")
    messages = _build_conversation_messages(conversation, max_history)

    # Build tool list — two-tier: core + active domains, or all for old conversations
    limit = max_tools(route.get("provider"))
    conversation._tool_limit = limit
    tools = _offered_tools(user, conversation, messages, limit)
    if not tools:
        response_text = "You don't have permissions for any assistant tools."
        Message.objects.create(
            conversation=conversation, role="assistant", content=response_text,
        )
        return {"response": response_text, "conversation_id": conversation.pk, "tool_calls_made": []}

    # Resolve group from conversation for memory injection
    conv_group = getattr(conversation, "group", None)

    # Attach group to user for tool access
    user._assistant_group = conv_group

    system_prompt = _get_system_prompt(user=user, group=conv_group)
    max_turns = settings.get("LLM_ADMIN_MAX_TURNS", 25, kind="int")
    registry = get_registry()
    tool_calls_made = []
    context_refs = []
    pending_actions = []
    usage_totals = {}
    t_start = time.time()
    operation_id = uuid.uuid4().hex

    sent_tool_names = None
    last_step = None

    try:
        for turn_idx in range(max_turns):
            if limit:
                # load_tools or a plan step may have changed what must be offered.
                tools = _offered_tools(user, conversation, messages, limit)
            # load_tools grows `tools` in place; earlier thinking was signed
            # under the old list and would be refused, so drop it.
            tool_names = tuple(t["name"] for t in tools)
            if sent_tool_names is not None and tool_names != sent_tool_names:
                _strip_thinking(messages)
            sent_tool_names = tool_names
            result = llm.call(
                _replayable(messages, user, tools) if limit else messages,
                system=system_prompt, tools=tools,
                feature="assistant", context={
                    "conversation_id": conversation.pk, "operation_id": operation_id})
            stop_reason = result.get("stop_reason")

            turn_usage = result.get("usage") or {}
            _accumulate_usage(usage_totals, turn_usage)
            logger.info(
                f"llm turn conv={conversation.pk} turn={turn_idx + 1} "
                f"cache_read={turn_usage.get('cache_read_input_tokens', 0) or 0} "
                f"cache_write={turn_usage.get('cache_creation_input_tokens', 0) or 0} "
                f"input={turn_usage.get('input_tokens', 0) or 0} "
                f"output={turn_usage.get('output_tokens', 0) or 0}"
            )

            messages.append({
                "role": "assistant",
                "content": _reply_content_for_request(result["content"]),
            })

            if stop_reason != "tool_use":
                # Over WS the step text was already sent live as `text`, so a
                # reply that repeats it keeps `response` as stored (empty) and
                # carries the flags instead; the panel would show it twice.
                reply = _final_reply(result["content"], stop_reason, last_step)
                blocks = reply["stored_blocks"]
                duration_ms = int((time.time() - t_start) * 1000)

                if context_refs:
                    blocks = blocks or []
                    blocks.append({"type": "context", "references": context_refs})

                msg = Message.objects.create(
                    conversation=conversation, role="assistant",
                    content=reply["stored_text"], blocks=blocks or None,
                    duration_ms=duration_ms,
                    usage=usage_totals or None,
                )
                logger.info(
                    f"assistant ws done conv={conversation.pk} stop_reason={stop_reason} "
                    f"repeats_step={reply['repeats_step']}")
                response = {
                    "response": reply["stored_text"],
                    "blocks": blocks,
                    "message_id": msg.pk,
                    "created": msg.created.isoformat(),
                    "conversation_id": conversation.pk,
                    "tool_calls_made": tool_calls_made,
                    "pending_actions": pending_actions,
                    "duration_ms": duration_ms,
                    "usage": usage_totals or None,
                    "stop_reason": stop_reason,
                }
                if reply["repeats_step"]:
                    response["response_repeats_step"] = True
                    response["step_message_id"] = reply["step_message_id"]
                return response

            # Split content into text vs tool_use; emit intermediate text
            # over WS so users see the model's reasoning before tool calls fire.
            text_blocks = [b for b in result["content"] if b.get("type") == "text"]
            tool_blocks = [b for b in result["content"] if b.get("type") == "tool_use"]

            raw_text = "\n".join(b["text"] for b in text_blocks if b.get("text"))
            interim_text, interim_blocks = _parse_blocks(raw_text) if raw_text else ("", [])

            if interim_text and on_event:
                on_event("text", {
                    "text": interim_text,
                    "blocks": interim_blocks or None,
                })

            # Process tool calls — parallel when multiple non-meta tools
            pending_before = len(pending_actions)
            tool_results = _execute_tools(
                tool_blocks, registry, user, conversation, tools, on_event, tool_calls_made,
                request_meta=request_meta, pending_actions=pending_actions,
            )

            # Accumulate context references from add_context calls
            context_refs.extend(_extract_context_refs(tool_blocks, tool_results))

            # Approval cards proposed this turn ride the turn's own message, so
            # a later crash cannot lose them.
            turn_blocks = list(interim_blocks or [])
            turn_blocks.extend(pending_actions[pending_before:])

            step_msg = Message.objects.create(
                conversation=conversation, role="assistant",
                content=interim_text, blocks=turn_blocks or None,
                tool_calls=tool_blocks or None,
            )
            if interim_text:
                last_step = (interim_text, interim_blocks, step_msg.pk)
            Message.objects.create(
                conversation=conversation, role="tool_result", content="", tool_calls=tool_results,
            )
            messages.append({"role": "user", "content": tool_results})

            # Plan-aware parallel execution: if create_plan just ran and
            # the plan has parallel steps with tools, execute them now
            plan = (conversation.metadata or {}).get("plan")
            if plan and any(b["name"] == "create_plan" for b in tool_blocks):
                plan_results, plan_blocks = _execute_parallel_plan_steps(
                    plan, registry, user, conversation, tools, on_event, tool_calls_made,
                    request_meta=request_meta,
                )
                if plan_results:
                    Message.objects.create(
                        conversation=conversation, role="assistant", content="", tool_calls=plan_blocks,
                    )
                    Message.objects.create(
                        conversation=conversation, role="tool_result", content="", tool_calls=plan_results,
                    )
                    messages.append({"role": "assistant", "content": plan_blocks})
                    messages.append({"role": "user", "content": plan_results})

        logger.warning("WS max turns reached for user %s, conv %s", user.pk, conversation.pk)
        _report_event(
            "assistant:error", 5,
            "Max tool turns exhausted",
            f"WS agent hit {max_turns} turn limit for user {user.email} (id={user.pk}). "
            f"conv={conversation.pk}. Tools called: {len(tool_calls_made)}",
            user=user,
        )
        response_text = "I've reached the maximum number of tool calls for this request. Please try a more specific query."
        duration_ms = int((time.time() - t_start) * 1000)
        Message.objects.create(
            conversation=conversation, role="assistant", content=response_text,
            duration_ms=duration_ms, usage=usage_totals or None,
        )
        return {
            "response": response_text, "conversation_id": conversation.pk,
            "tool_calls_made": tool_calls_made, "duration_ms": duration_ms,
            "pending_actions": pending_actions,
            "usage": usage_totals or None,
        }

    except Exception as e:
        logger.exception("Assistant WS agent failed for user %s", user.pk)
        code = getattr(e, "code", "assistant_internal_error")
        _report_event(
            "assistant:error:api", 7, "Assistant WS LLM request failed",
            f"code={code} user_id={user.pk} conversation_id={conversation.pk}",
            user=user)
        retry_after = getattr(e, "retry_after", None)
        result = {"error": _llm_error_message(code, retry_after),
                  "pending_actions": pending_actions}
        if retry_after:
            result["retry_after"] = retry_after
        return result


def _customer_failure(exc, access, conversation=None, *, committed):
    """Only stable error codes, and only freshly authorized correlation data."""
    from mojo.apps.assistant.services import profiles
    from mojo.apps.account.services.llm_safety import SAFE_CODES
    if isinstance(exc, profiles.CustomerRefused):
        code, status = exc.code, exc.status
    else:
        code = getattr(exc, "code", "llm_unavailable")
        code = code if code in SAFE_CODES else "llm_unavailable"
        status = 429 if code in {"budget_exhausted", "request_exceeds_budget",
                                "provider_rate_limited", "concurrency_exhausted"} else 503
    data = {"error": "Customer Assistant request could not be completed.",
            "error_code": code, "status_code": status, "request_committed": committed}
    retry = getattr(exc, "retry_after", None)
    if type(retry) is int and retry > 0:
        data["retry_after"] = retry
    try:
        fresh = access.validate_conversation(conversation) if conversation else access.refresh()
        data["binding"] = fresh.binding
        if conversation is not None:
            data["conversation_id"] = conversation.pk
    except Exception:
        pass
    return data


def _execute_customer_tool(block, access, conversation, request_meta, tool_calls_made):
    """Customer dispatch shares the loop/parallel scheduler, never its admin bypasses."""
    from mojo.apps.assistant.services import profiles
    access = access.validate_conversation(conversation)
    name, params = block["name"], block.get("input")
    entry = access.profile.tool_registry.get(name)
    result = {"error": "Tool is unavailable for this customer context."}
    if profiles.tool_allowed(access, name, params):
        try:
            params = approvals.normalize_args(entry["definition"].get("input_schema"), params)
            access = access.validate_conversation(conversation)
            if not profiles.tool_allowed(access, name, params):
                raise profiles.CustomerRefused()
            raw = _call_handler(entry["handler"], params, access.user, request_meta,
                                conversation, access_context=access)
            access = access.validate_conversation(conversation)
            result = profiles._json(raw, 65536)
            tool_calls_made.append({"tool": name, "input": params})
            _report_event(
                f"assistant:tool:{name}", 3, "Customer Assistant read",
                f"profile={access.profile.name} group={access.group.pk} "
                f"access_path={access.authority} conversation={conversation.pk}", user=access.user)
        except profiles.CustomerRefused:
            raise
        except Exception:
            # Includes accidental ORM/queryset returns. No automatic serializer,
            # provider details, application exceptions or arbitrary object reprs.
            result = {"error": "Customer tool could not return a safe result."}
    return {"type": "tool_result", "tool_use_id": block["id"],
            "content": json.dumps(result)}
