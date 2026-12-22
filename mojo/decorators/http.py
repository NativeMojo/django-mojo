import re
import sys
import traceback
from mojo.helpers.settings import settings
from mojo.helpers import modules as jm
from mojo.helpers import logit
from mojo.helpers.request import restricted_identity, is_host_sensitive
from mojo.helpers import error_pages
from mojo.helpers.safe_text import (
    sent_not_finite, sent_nul, sent_surrogate, sent_too_deep, unstorable_reason,
    NOT_FINITE_REFUSED, NUL_REFUSED, SURROGATE_REFUSED, TOO_DEEP_REFUSED)
import mojo.errors
from django.urls import path, re_path
# from django.http import JsonResponse
from mojo.helpers.response import JsonResponse
from functools import wraps
from mojo.models import rest
from django.db import DataError
from django.http import HttpResponse
from mojo.apps import metrics
from mojo.decorators.limits import check_api_throttle

logger = logit.get_logger("error", "error.log")
# logger.info("created")

# Global registry for REST routes
REGISTERED_URLS = {}
URLPATTERN_METHODS = {}
# Global list for absolute URLs (those starting with "/") that bypass app prefixes
ABSOLUTE_URLPATTERNS = []


def _mojo_append_slash():
    return settings.get("MOJO_APPEND_SLASH", False)


def _api_metrics_enabled():
    return settings.get("API_METRICS", False)


def _api_metrics_granularity():
    return settings.get("API_METRICS_GRANULARITY", "days")


def _events_on_errors():
    return settings.get("EVENTS_ON_ERRORS", True)


# MOJO_SENSITIVE_BODY_PATHS: on a host app's listed paths the exception message
# can echo the request body (Python and the database put input values in it),
# so incidents and logs record the exception type and stack frames only.
def _error_text(err, host_sensitive):
    return type(err).__name__ if host_sensitive else err


def _stack_trace(err, host_sensitive):
    if not host_sensitive:
        return traceback.format_exc()
    return "".join(traceback.format_tb(err.__traceback__)) + type(err).__name__


def _status_200_on_error():
    return settings.get("MOJO_APP_STATUS_200_ON_ERROR", False)


def _return_real_error():
    """Whether an unhandled 500 may return the exception text to the client.

    Read with get_static (conf-file/env only), NOT settings.get: this gates how
    much internal detail reaches an unauthenticated caller, and a DB/Redis
    Setting row must not be able to re-enable leakage on a deployment that
    turned it off in its settings file (maestro items 50/51).

    mojo/middleware/logging.py reads the same key the same way, so the two 500
    handlers cannot disagree. Default stays True — this is a bug fix making the
    flag work at all, not a change to the framework default.
    """
    return settings.get_static("LOGIT_RETURN_REAL_ERROR", True, kind="bool")


def _defer_event(status):
    """Whether this error's incident event may be written off the request thread.

    A routine 4xx (a denial, a bad value) queues its Event to the jobs app
    instead of paying the INSERT, geolocation and rule lookups before the
    response (#6565); a 5xx always writes inline. The category veto
    (INCIDENT_SYNC_CATEGORIES) and the jobs-unavailable fallback live in
    incident.reporter.report_event.
    """
    return isinstance(status, int) and 400 <= status < 500


_PERMISSION_DENIED_LEVELS = {
    "unauthenticated": 3,
    "feature_disabled": 3,
}


def _emit_permission_denied_event(err, request):
    """Report a PermissionDeniedException with full metadata to the incident system."""
    level = _PERMISSION_DENIED_LEVELS.get(err.event_type, 4)
    return rest.MojoModel.class_report_incident_for_user(
        details=f"Permission denied: {err.reason}",
        event_type=err.event_type or "user_permission_denied",
        request=request,
        level=level,
        branch=err.branch,
        perms=err.perms,
        permission_keys=err.permission_keys,
        model_name=err.model_name,
        instance=err.instance,
        request_path=getattr(request, "path", None),
        defer=_defer_event(err.status),
    )


def handles_invalid_group(func):
    """
    The route answers a malformed ``group`` itself (#4125). The dispatcher then
    sets ``request.invalid_group = True`` and calls the route, instead of
    returning its own 400 and filing a rest_error Event before the route's
    limiter runs. A well-formed id is still resolved and confined as usual.
    Only for routes that check ``request.invalid_group`` and refuse it.
    """
    func._mojo_handles_invalid_group = True
    return func


def _route_view(key, method):
    method_key = f"{key}__{method}"
    if method_key not in URLPATTERN_METHODS:
        method_key = f"{key}__ALL"
    return URLPATTERN_METHODS.get(method_key)


def dispatcher(request, *args, **kwargs):
    """
    Dispatches incoming requests to the appropriate registered URL method.
    """
    key = kwargs.pop('__mojo_rest_root_key__', None)
    view = _route_view(key, request.method)
    # Global per-identity throttle + traffic accounting (DM-042). Runs BEFORE
    # group resolution so a rejected request never touches the DB beyond the
    # auth SELECT already spent in middleware. Anonymous requests are a no-op.
    throttled = check_api_throttle(request)
    if throttled is not None:
        return throttled
    if "group" in request.DATA and request.DATA.group:
        # SECURITY: active groups only — same contract as the group_uuid
        # branch below. An inactive id must resolve exactly like a
        # nonexistent one (no touch side effect, no existence oracle).
        from mojo.apps.account.models.group import Group
        try:
            group = Group.get_active(int(request.DATA.group))
            # A confined credential (ApiKey or GroupScopedToken) may not rebind
            # request.group outside its own scope, and must not learn from the
            # answer whether an id exists: another tenant's group, an inactive
            # one and an unused id all get this one response (maestro #6986).
            # is_group_allowed is only called on a real group and a real
            # identity: an ordinary JWT user has no ident, and falls through
            # with whatever was resolved, as before.
            ident = restricted_identity(request)
            if ident and (group is None or not ident.is_group_allowed(group)):
                return JsonResponse({"error": "Group not accessible with this API key", "code": 403}, status=403)
            request.group = group
            # Stamp activity only on a group the caller may use: a refused
            # request must not write to another tenant's row.
            if group is not None:
                group.touch()
        except (TypeError, ValueError, OverflowError) as err:
            # TypeError: int() on a non-scalar (client sent a list/dict/null).
            # OverflowError: int() on a JSON float infinity (1e309).
            # This block runs BEFORE dispatch_error_handler wraps the view, so
            # anything uncaught here escapes as a bare Django 500.
            if getattr(view, "_mojo_handles_invalid_group", False):
                # The route refuses it inside its own limiter, with no Event.
                request.invalid_group = True
                return dispatch_error_handler(view)(request, *args, **kwargs)
            if _events_on_errors():
                rest.MojoModel.class_report_incident(
                    details=f"Permission denied: Invalid group ID -> {repr(request.DATA.group)[:200]}",
                    event_type="rest_error",
                    request=request,
                    level=8,
                    request_path=getattr(request, "path", None),
                )
            return JsonResponse({"error": "Invalid group ID", "code": 400}, status=400)
    # Fallback: accept ?group_uuid=<uuid> for endpoints that pass the active
    # group by UUID rather than integer-id (e.g. OAuth begin, geofence pre-flight).
    # Only used when `group` was not already resolved above.
    #
    # SECURITY: filter is_active=True (and verify the ancestor chain — DM-048:
    # a child of a deactivated parent is effectively inactive) so inactive
    # groups never become request.group via this public path — no activity
    # stamp (touch() writes only last_activity) and no slight existence-disclosure
    # via side effect. Endpoints that need to surface inactive-group state
    # (e.g. /api/geo/check) do their own lookup against Group.objects directly.
    elif "group_uuid" in request.DATA and request.DATA.group_uuid and not getattr(request, "group", None):
        from mojo.apps.account.models.group import Group
        group_uuid = str(request.DATA.group_uuid).strip()
        if unstorable_reason(group_uuid):
            # The lookup below would raise outside dispatch_error_handler.
            return JsonResponse({"error": "Invalid group UUID", "code": 400}, status=400)
        if group_uuid:
            grp = Group.objects.filter(uuid=group_uuid, is_active=True).first()
            if grp is not None and not grp.is_effectively_active():
                grp = None
            if grp is not None:
                # Check before the activity stamp, as in the `group` branch: a
                # refused request must not write to another tenant's row
                # (maestro #6986). An unknown or inactive uuid still falls
                # through to the handler; a uuid cannot be walked like an id.
                ident = restricted_identity(request)
                if ident and not ident.is_group_allowed(grp):
                    return JsonResponse({"error": "Group not accessible with this API key", "code": 403}, status=403)
                request.group = grp
                grp.touch()
    if view is not None:
        return dispatch_error_handler(view)(request, *args, **kwargs)
    return error_pages.error_response(
        request, {"error": "Endpoint not found", "code": 404}, 404)


def _is_nul_refusal(err):
    """How a NUL is refused: by the driver for plain text, with no SQLSTATE, and
    by PostgreSQL for JSON, as untranslatable_character."""
    cause = err.__cause__
    state = getattr(cause, "sqlstate", None)
    return state == "22P05" or (state is None and "NUL" in str(cause))


def _is_surrogate_refusal(err):
    """How a lone surrogate is refused: by UTF-8 encoding for plain text, and by
    PostgreSQL for JSON, as invalid_text_representation. Any malformed value has
    that SQLSTATE, a NaN in JSON included; only the detail tells them apart, and
    it says "Unicode" in every language."""
    if isinstance(err, UnicodeEncodeError):
        return err.reason == "surrogates not allowed"
    cause = err.__cause__
    detail = getattr(getattr(cause, "diag", None), "message_detail", None) or ""
    return getattr(cause, "sqlstate", None) == "22P02" and "unicode" in detail.lower()


def _is_not_finite_refusal(err):
    """How an infinite number or a NaN is refused: by Python when it is made a
    whole number, and by PostgreSQL for JSON, as invalid_text_representation
    with the word itself in the detail, whatever language the rest is in."""
    if isinstance(err, OverflowError):
        return "infinity" in str(err).lower()
    cause = err.__cause__
    detail = getattr(getattr(cause, "diag", None), "message_detail", None) or ""
    return (getattr(cause, "sqlstate", None) == "22P02"
            and re.search(r"\b(?:Infinity|NaN)\b", detail) is not None)


def _call_view(func, request, args, kwargs):
    """Run the view; a value the database refused is the caller's 400.

    That is a NUL, a lone surrogate, or an infinite number or NaN; and so is
    JSON text too deep for Python to unpack. Only that refusal, on a request
    that itself carries the value, is translated. Any other error may be our own
    bug and stays a 500. `from None`: the database's message quotes the JSON it
    refused, and the incident keeps the stack trace.

    A request whose data the parser refused never reaches the view, except a
    route that refuses bad input itself: that one runs without the data.
    """
    refused = getattr(request, "_data_refused", None)
    if refused and not getattr(func, "_mojo_handles_invalid_group", False):
        raise mojo.errors.ValueException(refused)
    try:
        return func(request, *args, **kwargs)
    except (DataError, UnicodeEncodeError, OverflowError, RecursionError) as err:
        sent = [request.DATA, args, kwargs]
        if isinstance(err, RecursionError) and sent_too_deep(request.DATA):
            raise mojo.errors.ValueException(TOO_DEEP_REFUSED) from None
        if _is_nul_refusal(err) and sent_nul(sent):
            raise mojo.errors.ValueException(NUL_REFUSED) from None
        if _is_surrogate_refusal(err) and sent_surrogate(sent):
            raise mojo.errors.ValueException(SURROGATE_REFUSED) from None
        if _is_not_finite_refusal(err) and sent_not_finite(sent):
            raise mojo.errors.ValueException(NOT_FINITE_REFUSED) from None
        raise


def dispatch_error_handler(func):
    """
    Decorator to catch and handle errors.
    It logs exceptions and returns appropriate HTTP responses.
    """
    @wraps(func)
    def wrapper(request, *args, **kwargs):
        try:
            if _api_metrics_enabled():
                metrics.record("api_calls", category="mojo_api", min_granularity=_api_metrics_granularity())
            resp = _call_view(func, request, args, kwargs)
            if isinstance(resp, HttpResponse):
                return resp
            if resp is None:
                return JsonResponse({"error": "No response", "code": 500}, status=500)
            if isinstance(resp, (list, tuple)):
                return JsonResponse({"status": True, "code": 200, "data": resp, "size": len(resp)})
            if isinstance(resp, dict):
                if isinstance(resp.get("status"), bool) and ("data" in resp or "error" in resp or "message" in resp):
                    return JsonResponse(resp, status=resp.get("code", 200))
                return JsonResponse({"status": True, "code": 200, "data": resp})
            return resp
        except mojo.errors.RateLimitException as err:
            # The same 429 the rate-limit decorators return, plus the wait in
            # the body. The limiter that raised has already recorded its metric
            # and incident, gated to once a minute — no error incident here, or
            # a retry storm would turn every refused request into an Event.
            # Never folded to 200: the decorators' 429 is not either.
            resp = JsonResponse(
                {"error": err.reason, "code": err.code, "status": False,
                 "retry_after": err.retry_after},
                status=err.status)
            resp["Retry-After"] = str(err.retry_after)
            return resp
        except mojo.errors.MojoException as err:
            is_perm_denied = isinstance(err, mojo.errors.PermissionDeniedException)
            # A step-up (440) is an expected access gate, not a server error: count
            # it like a denial, and never fire an error incident — doing so would
            # log the request body (which may carry a new email/username/TOTP code)
            # and pollute mojo_rest_error alerting on a routine re-auth prompt.
            is_reauth = isinstance(err, mojo.errors.ReauthRequiredException)
            metric_key = "api_denied" if (is_perm_denied or is_reauth) else "api_errors"
            if _api_metrics_enabled():
                metrics.record(metric_key, category="mojo_api", min_granularity=_api_metrics_granularity())
            event = None
            if _events_on_errors() and not is_reauth:
                if is_perm_denied:
                    event = _emit_permission_denied_event(err, request)
                else:
                    event = rest.MojoModel.class_report_incident_for_user(
                        details=f"Rest Mojo Error: {err.reason}",
                        event_type="mojo_rest_error",
                        request_data=request.DATA,
                        request=request,
                        level=5,
                        request_path=getattr(request, "path", None),
                        error_code=err.code,
                        stack_trace=_stack_trace(err, is_host_sensitive(request)),
                        defer=_defer_event(err.status),
                    )
            wire_status = 200 if _status_200_on_error() else err.status
            # page_status is err.status, NOT wire_status: the 200-on-error shim
            # exists for API clients only. Browsers, crawlers and monitors get
            # the true code (see mojo/helpers/error_pages.py).
            return error_pages.error_response(
                request,
                {"error": err.reason, "code": err.code, "status": False,
                 "error_status": err.status},
                wire_status,
                page_status=err.status,
                reference=getattr(event, "pk", None))
        except PermissionError as err:
            if _api_metrics_enabled():
                metrics.record("api_denied", category="mojo_api", min_granularity=_api_metrics_granularity())
            if _events_on_errors():
                rest.MojoModel.class_report_incident_for_user(
                    details=f"Permission Denied: {_error_text(err, is_host_sensitive(request))}",
                    event_type="api_denied",
                    request_data=request.DATA,
                    request=request,
                    level=4,
                    request_path=getattr(request, "path", None),
                    defer=True,
                )
            return error_pages.error_response(
                request, {"error": str(err), "code": 403, "status": False }, 403)
        except ValueError as err:
            if _api_metrics_enabled():
                metrics.record("api_errors", category="mojo_api", min_granularity=_api_metrics_granularity())
            host_sensitive = is_host_sensitive(request)
            if host_sensitive:
                logger.error(f"ValueErrror: {type(err).__name__}, Path: {request.path}, IP: {request.META.get('REMOTE_ADDR')}")
            else:
                logger.exception(f"ValueErrror: {str(err)}, Path: {request.path}, IP: {request.META.get('REMOTE_ADDR')}")
            if _events_on_errors():
                rest.MojoModel.class_report_incident_for_user(
                    details=f"Rest Value Error: {_error_text(err, host_sensitive)}",
                    event_type="rest_value_error",
                    request_data=request.DATA,
                    request=request,
                    level=4,
                    request_path=getattr(request, "path", None),
                    stack_trace=_stack_trace(err, host_sensitive),
                    defer=True,
                )
            return error_pages.error_response(
                request, {"error": str(err), "code": 400, "status": False  }, 400)
        except Exception as err:
            if _api_metrics_enabled():
                metrics.record("api_errors", category="mojo_api", min_granularity=_api_metrics_granularity())
            # logger.exception(f"Unhandled REST Exception: {request.path}")
            host_sensitive = is_host_sensitive(request)
            if host_sensitive:
                logger.error(f"Error: {type(err).__name__}, Path: {request.path}, IP: {request.META.get('REMOTE_ADDR')}")
            else:
                logger.exception(f"Error: {str(err)}, Path: {request.path}, IP: {request.META.get('REMOTE_ADDR')}")
            event = None
            if _events_on_errors():
                event = rest.MojoModel.class_report_incident_for_user(
                    details=f"Rest Exception: {_error_text(err, host_sensitive)}",
                    event_type="rest_error",
                    request_data=request.DATA,
                    request=request,
                    level=12,
                    stack_trace=_stack_trace(err, host_sensitive),
                    request_path=getattr(request, "path", None),
                )
            # Honor LOGIT_RETURN_REAL_ERROR like the middleware does — this
            # handler used to leak str(err) regardless of the flag. "system
            # error" matches mojo/middleware/logging.py verbatim; the envelope
            # (error/code/status) is unchanged.
            error = str(err) if _return_real_error() else "system error"
            # The HTML page gets ONLY the incident reference — never `error`,
            # never the stack, never the path. All of that is already on the
            # incident record, which is access-controlled.
            return error_pages.error_response(
                request,
                {"error": error, "code": 500, "status": False  },
                500,
                reference=getattr(event, "pk", None))

    return wrapper


def _register_route(method="ALL"):
    """
    Decorator to automatically register a Django view for a specific HTTP method.
    Supports defining a custom pattern inside the decorator.

    Paths starting with "/" are treated as absolute and bypass the app prefix:
    - md.URL("myapi") in "myapp" -> /api/myapp/myapi
    - md.URL("/root/myapi") in "myapp" -> /api/root/myapi (bypasses "myapp" prefix)

    :param method: The HTTP method (GET, POST, etc.).
    """
    def decorator(pattern=None, docs=None):
        def wrapper(view_func):
            module = jm.get_root_module(view_func)
            if not module:
                print("!!!!!!!")
                print(sys._getframe(2).f_code.co_filename)
                raise RuntimeError(f"Could not determine module for {view_func.__name__}")

            # Ensure `urlpatterns` exists in the calling module
            if not hasattr(module, 'urlpatterns'):
                module.urlpatterns = []

            # If no pattern is provided, use the function name as the pattern
            if pattern is None:
                pattern_used = f"{view_func.__name__}"
            else:
                pattern_used = pattern

            # Check if this is an absolute path (starts with "/")
            is_absolute = pattern_used.startswith("/")

            # Strip leading "/" for absolute paths since Django path() doesn't expect it
            if is_absolute:
                pattern_used = pattern_used.lstrip("/")

            if _mojo_append_slash():
                pattern_used = pattern if pattern_used.endswith("/") else f"{pattern_used}/"

            # Register view in URL mapping
            app_name = module.__name__.split(".")[-1]

            # For absolute paths, use a special prefix to indicate they bypass app prefix
            if is_absolute:
                root_key = f"__absolute__{pattern_used}"
            else:
                root_key = f"{app_name}__{pattern_used}"

            key = f"{root_key}__{method}"
            URLPATTERN_METHODS[key] = view_func

            # Determine whether to use path() or re_path()
            url_func = path if not (pattern_used.startswith("^") or pattern_used.endswith("$")) else re_path

            # Create the URL pattern
            url_pattern = url_func(
                pattern_used, dispatcher,
                kwargs={
                    "__mojo_rest_root_key__": root_key
                })

            # Add to appropriate urlpatterns list
            if is_absolute:
                # Absolute paths go to global list (bypass app prefix)
                ABSOLUTE_URLPATTERNS.append(url_pattern)
            else:
                # Regular paths go to module urlpatterns (get app prefix)
                module.urlpatterns.append(url_pattern)

            # Attach metadata
            view_func.__app_module_name__ = module.__name__
            view_func.__app_name__ = app_name
            view_func.__url__ = (method, pattern_used)
            view_func.__is_absolute__ = is_absolute
            view_func.__docs__ = docs or {}
            return view_func
        return wrapper
    return decorator

# Public-facing URL decorators
URL = _register_route()
GET = _register_route("GET")
POST = _register_route("POST")
PUT = _register_route("PUT")
DELETE = _register_route("DELETE")
