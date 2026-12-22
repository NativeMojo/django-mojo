# from django.http import JsonResponse
from mojo.helpers.response import JsonResponse
from mojo.middleware.mojo import ANONYMOUS_USER
from mojo.serializers import get_serializer_manager
from mojo.helpers.settings import settings
from mojo import errors as me
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import DataError, IntegrityError, connection, transaction, models as dm
from django.db.models import ForeignObjectRel
import json
import objict
import datetime
import decimal
from mojo.helpers import dates, logit
from mojo.helpers.safe_text import (
    is_not_finite, is_too_deep, sent_too_deep, unstorable_reason, TOO_DEEP_REFUSED)
from mojo.helpers.request import (
    is_request_user, is_key_backed_session, is_override_user_session,
    restricted_identity)
from contextvars import ContextVar


logger = logit.get_logger("debug", "debug.log")
ACTIVE_REQUEST = ContextVar("ACTIVE_REQUEST", default=None)
LOGGING_CLASS = None
MOJO_APP_STATUS_200_ON_ERROR = settings.MOJO_APP_STATUS_200_ON_ERROR
MOJO_REST_LIST_PERM_DENY = settings.get_static("MOJO_REST_LIST_PERM_DENY", True)
# A list filter (or targeted search) the caller may not use is refused with a
# 400 naming the key (#10675). False keeps the pre-1.43 silent drop, for a
# deployment whose screens still send such filters. Deprecated from day one,
# removed in a later minor. Conf-file only (get_static): a Setting row must
# never be able to turn the refusal off.
MOJO_REST_REFUSE_UNAVAILABLE_FILTERS = settings.get_static(
    "MOJO_REST_REFUSE_UNAVAILABLE_FILTERS", True)

# Graph names that describe HOW MUCH of a record to return, not a purpose-built
# view. An undefined COMMON name falls back to `default` (ordinary list/detail
# traffic sends these, so they must keep working); an undefined *special* name
# is a deliberate request for a particular view and is refused at the REST
# boundary — answering it with `default` would mislead the caller and hand a
# prober a 200 for every name they try. Conf-file-only override (get_static): a
# Setting row must never be able to widen the fallback set.
COMMON_GRAPH_NAMES = frozenset(settings.get_static(
    "REST_COMMON_GRAPH_NAMES",
    ("default", "basic", "list", "simple", "detail", "detailed", "full")))

# Grants that never make a caller "platform" for the list group policy
# (MojoModel.rest_is_platform_list_caller).
_NOT_PLATFORM_PERMS = frozenset(("all", "authenticated", "owner", "member"))
# Models already logged for LIST_REQUIRES_GROUP without group scoping.
_LIST_GROUP_MISCONFIG_LOGGED = set()

# Sentinel: the request carried no `graph` key (see on_rest_save).
_GRAPH_UNSET = object()

# Names the REST save never takes from a request body, on every model,
# including the encrypted secrets column (MojoSecrets.mojo_secrets). A model's
# RestMeta.NO_SAVE_FIELDS adds to these (see get_no_save_fields).
DEFAULT_NO_SAVE_FIELDS = ("id", "pk", "created", "uuid", "mojo_secrets")
# Request-transport keys the parser merges into request.DATA from the query
# string: `group` / `group_uuid` bind request.group (decorators/http.py),
# `_mtab` is the middleware's tab id (middleware/mojo.py) and `graph` picks the
# response graph (on_rest_get). On an existing row, one that would write
# nothing is not field data, so it cannot turn an action-only request into a
# full save of the loaded (possibly stale) row (#9250).
REST_TRANSPORT_KEYS = frozenset({"graph", "group", "group_uuid", "_mtab"})
# The only framework names RestMeta.ALLOW_SAVE_FIELDS can hand back.
ALLOWABLE_SAVE_FIELDS = ("created", "uuid")


def _restore_request_graph(request, graph):
    """Put request.DATA["graph"] back to the caller's value (or remove a key a
    permission check added) after an FK-attach check in on_rest_save."""
    data = getattr(request, "DATA", None)
    if data is None or not hasattr(data, "get"):
        return
    if graph is _GRAPH_UNSET:
        if "graph" in data:
            try:
                del data["graph"]
            except Exception:
                data.pop("graph", None)
    elif data.get("graph", _GRAPH_UNSET) != graph:
        data["graph"] = graph

# Django ORM date-component lookup suffixes. Values are integers, not dates,
# so normalize_rest_value must skip its datetime-parse branch when it sees one.
_DATE_COMPONENT_LOOKUPS = {
    "year", "iso_year", "month", "day",
    "week", "week_day", "iso_week_day",
    "quarter", "hour", "minute", "second",
}
_DATE_FIELD_TYPES = ("DateTimeField", "DateField")

# Distinguishes "caller passed request=None" from "caller passed no request at
# all". The two must not behave alike: an explicit None is the documented
# fail-closed idiom (see _can_edit_protected_json), while an absent argument
# falls back to the omnipotent system context.
_UNSET = object()


def system_request():
    """A fresh stand-in request for code running outside an HTTP request
    (jobs, crons, management commands, shell).

    Build one PER CALL. The REST machinery writes to whatever request it is
    given — _evaluate_permission rebinds request.group to a row's owning tenant
    on every FK attach (documented in its docstring) — so a shared instance
    carries one call's tenant into the next, where on_rest_save stamps it onto
    the new row. Same hazard for .DATA, which perm hooks also write to.
    """
    request = objict.objict()
    request.user = objict.objict()
    request.user.id = 1
    request.user.display_name = "System"
    request.user.username = "system"
    request.user.email = ""
    request.user.is_authenticated = True
    request.user.has_permission = lambda perm: True
    request.DATA = objict.objict()
    return request


# DEPRECATED — one shared instance, kept so existing imports keep working.
# Call system_request() instead: passing THIS object into a save path more than
# once lets the previous call's tenant reach the next row.
SYSTEM_REQUEST = system_request()


def _resolve_stamp_actor(request):
    """The user to attribute a write to, or None when there is nobody real.

    request.acting_user — the member an ApiKey acts as (account.ApiKey.user) —
    wins when present, in BOTH key modes: attributing a key's writes to a real
    member is the point of the link, and it is independent of whether the key
    also assumes that member's authority.

    Otherwise request.user, but ONLY when it is an actual model instance.
    is_request_user() cannot tell the system request's user from a real User:
    it is a signed-in objict, and objict.__getattr__ answers EVERY attribute,
    marker included (see board item 46; ANONYMOUS_USER is refused since #9125
    because it is not signed in). Assigning one to a ForeignKey raises
    ValueError: Cannot assign "{...}" ... must be a "User" instance.

    A non-attributable actor leaves the owner field alone — already the
    behavior for an unlinked ApiKey, which is what the per-app shims did by
    hand (see phonehub/rest/sms.py).
    """
    actor = getattr(request, "acting_user", None)
    if actor is None:
        user = getattr(request, "user", None)
        if (user is not None and getattr(user, "is_authenticated", False)
                and is_request_user(request)):
            actor = user
    if (not isinstance(actor, dm.Model)
            or getattr(getattr(actor, "_meta", None), "label_lower", None) != "account.user"):
        return None
    return actor


# Process-local set of class names that have already emitted the CAN_SAVE
# deprecation warning. Keeps the log once-per-class-per-process rather than
# repeating on every request.
_DEPRECATED_CAN_SAVE_WARNED = set()


# Columns no model may ever be filtered, searched or sorted on, whatever it
# declares. `mojo_secrets` is the MojoSecrets/KSMSecrets encrypted blob and it
# lives on an ABSTRACT base shared by ~16 concrete models — several of which
# have no list endpoint of their own but are still reachable through a related
# model's filter. Listing it per subclass would be a standing invitation to
# forget one.
_ALWAYS_SENSITIVE_FIELDS = frozenset(["mojo_secrets"])


def _dotted_protected_keys(value):
    """The top-level keys of a JSON write that spell a path into the
    "protected" root key ("protected.x"), sorted. objict item assignment
    follows dots, so a merge into an objict would write them into it."""
    return sorted(key for key in value
                  if isinstance(key, str) and key.startswith("protected."))


def _model_sensitive_fields(model):
    """RestMeta.SENSITIVE_FIELDS for `model`, unioned with the baseline.

    Read pattern deliberately matches rest_aggregation._validate_field: a plain
    getattr, tolerant of a model with no RestMeta at all — a related model
    reached by traversal is not necessarily a MojoModel subclass.
    """
    rest_meta = getattr(model, "RestMeta", None)
    declared = getattr(rest_meta, "SENSITIVE_FIELDS", None) if rest_meta else None
    if not declared:
        return _ALWAYS_SENSITIVE_FIELDS
    return _ALWAYS_SENSITIVE_FIELDS.union(declared)


def _declared_sensitive(model, field):
    """True when `field`, resolved on `model`, is declared sensitive under its
    name or its column name. A reverse relation has no column of its own: it is
    judged by the foreign key it mirrors, on the model that holds that key."""
    if isinstance(field, ForeignObjectRel):
        names = {field.field.name, field.field.attname}
        return bool(names & _model_sensitive_fields(field.related_model))
    names = {field.name, getattr(field, "attname", None)}
    return bool(names & _model_sensitive_fields(model))


# The parser's own operators. They are valid only as a key's last segment;
# anywhere else the walk would stop at them and judge less than the key names.
_INTERIOR_REFUSED = frozenset(("not", "not_in"))


def is_sensitive_filter_path(model, key):
    """True when any segment of an ORM lookup path names a sensitive field.

    Why a WALK and not a check on key.split("__")[0]: the filter path passes
    relation lookups through untouched, so `?user__auth_key__startswith=a`
    reaches User.auth_key from a model that declares nothing. Reverse relations
    are reachable too, because __rest_field_names__ is built from
    _meta.get_fields() whose ForeignObjectRel.name is the related query name —
    so `?api_keys__token_hash__startswith=a` works from Group. Hopping to the
    related model at each segment is what makes the guard hold on both.

    Sensitivity is tested twice per segment. First AS WRITTEN, before
    resolving, which is the fail-closed order for a declared name that does not
    resolve. Then by the RESOLVED field (_declared_sensitive), because
    get_field accepts the column name too: a foreign key declared as `user` is
    refused as `user_id`, and one declared as `user_id` is refused as `user`.
    `pk` resolves to the model's primary key. A reverse relation is judged by
    its foreign key's declaration on the model that holds it, so every path
    through it is refused, `__isnull` included. A hidden reverse relation
    (`related_name="+"`, which Django still registers under the literal name
    "+") is always refused, at any segment. A trailing lookup token
    (startswith / in / isnull / month) is not a field, so the previous
    iteration leaves `current` None and the next one returns False before any
    sensitivity test — a lookup token can therefore never collide with a field
    name to produce a false positive. The parser's own operators, `not` and
    `not_in`, are refused anywhere but the last segment: the walk cannot see
    past them, and the parser strips only the trailing one.

    JSON columns terminate the walk as SENSITIVE rather than as unknown:
    `?metadata__client_secret=x` is a JSON-path extraction the ORM applies
    verbatim, and rest_aggregation._validate_field already refuses exactly this
    shape on the aggregation surface. A model storing secrets in a JSON column
    must name the column itself in SENSITIVE_FIELDS.
    """
    parts = key.split("__")
    if any(part in _INTERIOR_REFUSED for part in parts[:-1]):
        return True
    current = model
    for part in parts:
        if current is None:
            return False
        if part in _model_sensitive_fields(current):
            return True
        try:
            if part == "pk":
                field = current._meta.pk
            else:
                field = current._meta.get_field(part)
        except Exception:
            return False
        if getattr(field, "hidden", False):
            return True
        if _declared_sensitive(current, field):
            return True
        if field.is_relation:
            current = getattr(field, "related_model", None)
        elif field.get_internal_type() == "JSONField":
            return True
        else:
            current = None
    return False


_BOOL_TRUE_TOKENS = frozenset(("true", "1", "t", "y", "yes", "on"))
_BOOL_FALSE_TOKENS = frozenset(("false", "0", "f", "n", "no", "off"))

# Lookups whose value Django compares as the field's own type. A relation-path
# value is normalized only under these; text lookups (startswith, icontains,
# regex, range, ...) reach the ORM exactly as sent.
_TYPED_LOOKUPS = frozenset(("exact", "in", "gt", "gte", "lt", "lte")) | _DATE_COMPONENT_LOOKUPS


def _parse_rest_bool(value, label):
    """One strict boolean parser for every filter surface (#8556).

    Accepts a real bool, int 0/1 and the usual tokens in any case. Anything
    else is a 400 naming the key: silently reading a typo as False answered a
    different question than the caller asked.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _BOOL_TRUE_TOKENS:
            return True
        if token in _BOOL_FALSE_TOKENS:
            return False
    raise me.ValueException(
        f"Invalid boolean for {label}: {value!r}", code=400, status=400)


def _normalize_scalar(field, value, label, typed=True):
    """Coerce ONE filter value to `field`'s Python type.

    `typed` is False under a text lookup (startswith, icontains, ...): an
    integer column then keeps the caller's text, so `?id__startswith=026`
    still means the pattern "026", not 26.
    """
    internal = field.get_internal_type()
    if internal == "BooleanField":
        # ?flag=null has always meant False on a top-level Boolean; kept.
        if value is None:
            return False
        return _parse_rest_bool(value, label)
    if value is None or isinstance(value, bool):
        return value
    if internal in _DATE_FIELD_TYPES:
        if isinstance(value, (datetime.datetime, datetime.date)):
            return value
        try:
            return dates.parse_datetime(value)
        except (TypeError, ValueError, OverflowError, OSError):
            # OSError: an out-of-range epoch number (fromtimestamp, EOVERFLOW).
            raise me.ValueException(
                f"Invalid date for {label}: {value!r}", code=400, status=400)
    # Integer columns under a typed lookup: a numeric string becomes an int;
    # anything else goes to the ORM unchanged, which answers 400. Text lookups
    # keep the string as sent.
    if typed and (internal.endswith("IntegerField") or internal.endswith("AutoField")):
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return int(value)
    return value


def _normalize_field_value(field, value, label, lookup=None):
    """Normalize a filter value for `field`, per element for a list.

    `lookup` is a date-component lookup token (month, year, ...), a text
    lookup token (startswith, icontains, ...) or None. A list stays a list:
    turning `?flag__in=true,false` into one bool was the 500 behind #8556.
    """
    if lookup in _DATE_COMPONENT_LOOKUPS:
        try:
            if isinstance(value, list):
                return [int(v) for v in value]
            return int(value)
        except (TypeError, ValueError):
            raise me.ValueException(
                f"Invalid value for {label}: {value!r}", code=400, status=400)
    typed = lookup is None or lookup in _TYPED_LOOKUPS
    if isinstance(value, list):
        return [_normalize_scalar(field, v, label, typed) for v in value]
    return _normalize_scalar(field, value, label, typed)


def _paging_number(request, names, default):
    """A list's `size` or `start`, under the first of `names` the caller sent.

    The database takes LIMIT and OFFSET as a non-negative bigint, so a number
    outside that range is a 400. Text that is not a number is the default.
    """
    value = request.DATA.get_typed(names, default, int)
    if not 0 <= value <= dm.BigIntegerField.MAX_BIGINT:
        name = next((n for n in names if n in request.DATA), names[0])
        raise me.ValueException(
            f"Invalid {name}: must be between 0 and {dm.BigIntegerField.MAX_BIGINT}")
    return value


# The field types whose max_length PostgreSQL enforces, as a varchar column. A
# TextField's max_length is a form hint only.
_VARCHAR_TYPES = ("CharField", "SlugField", "FileField", "FilePathField")


def _too_long_reason(field, value):
    """Why the text `field` would store for `value` does not fit its column, or None.

    PostgreSQL drops spaces past the end of a varchar, so they do not count.
    """
    if field is None or field.get_internal_type() not in _VARCHAR_TYPES or not field.max_length:
        return None
    if value is None or len(str(value).rstrip(" ")) <= field.max_length:
        return None
    return f"cannot be longer than {field.max_length} characters"


# The most decimal places PostgreSQL reads in a number, before it rounds.
_DECIMAL_PLACES = 16383


def _out_of_range_reason(field, value):
    """Why the number `field` would store for `value` does not fit its column, or None."""
    kind = field.get_internal_type() if field is not None else None
    try:
        if kind == "DecimalField":
            digits = field.max_digits - field.decimal_places
            # PostgreSQL rounds to the column's places first, half away from zero.
            limit = 10 ** digits - decimal.Decimal(5).scaleb(-field.decimal_places - 1)
            number = field.get_prep_value(value)
            if abs(number) >= limit:
                return f"cannot have more than {digits} digits before the decimal point"
            if number.as_tuple().exponent < -_DECIMAL_PLACES:
                return f"cannot have more than {_DECIMAL_PLACES} decimal places"
        elif kind in connection.ops.integer_field_ranges:
            low, high = connection.ops.integer_field_range(kind)
            if not low <= int(value) <= high:
                return f"must be between {low} and {high}"
    except (TypeError, ValueError, ArithmeticError, ValidationError):
        pass  # not a number at all
    return None


def _no_number_reason(field, value):
    """Why the number column of `field` cannot read `value`, or None."""
    kind = field.get_internal_type() if field is not None else None
    whole = kind in connection.ops.integer_field_ranges
    if not whole and kind not in ("FloatField", "DecimalField"):
        return None
    if hasattr(value, "resolve_expression"):
        return None  # an F() and the like: the database makes the number
    try:
        field.get_prep_value(value)
    except (TypeError, ValueError, ValidationError):
        return "must be a whole number" if whole else "must be a number"
    return None


# What PostgreSQL's refusal of a value means: string_data_right_truncation,
# numeric_value_out_of_range, and check_violation, which is how it refuses a
# negative number in a Positive*IntegerField.
_MISFIT_REASONS = {
    "22001": _too_long_reason, "22003": _out_of_range_reason, "23514": _out_of_range_reason}


def _is_not_finite_for(field, value):
    """True when `value` is an infinite number or a NaN, or text or digits a
    float or decimal column would read as one."""
    if (isinstance(value, (str, int)) and not field.is_relation
            and field.get_internal_type() in ("FloatField", "DecimalField")):
        try:
            value = float(value)
        except OverflowError:
            return True
        except ValueError:
            return False
    return is_not_finite(value)


def _is_within(data, value):
    """True when `value` is `data` itself or anywhere inside it."""
    pending = [data]
    while pending:
        item = pending.pop()
        if item is value or item == value:
            return True
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return False


def _was_sent(data, keys, value):
    """True when a request holds `value` under one of `keys`, at any depth.

    For an id or a number, often small: the same one under another name is a
    coincidence, and so is a true, which Python counts as equal to 1.
    """
    pending = [data]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            for key in keys:
                sent = item.get(key)
                if type(sent) is type(value) and sent == value:
                    return True
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return False


def _split_in_value(value):
    """An __in value as a list: split a query string on commas, wrap a JSON
    scalar from a `_stats` bundle, keep a list as it is."""
    if isinstance(value, str):
        return value.split(",")
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _resolve_filter_field(model, key):
    """Walk an ORM lookup path; return (field, lookups) or (None, None).

    The same `_meta` walk as is_sensitive_filter_path. `lookups` is what
    follows the last field (["in"], ["month", "in"], [] for exact). Only ever
    called AFTER the sensitive and viewer-restricted guards have passed the
    key, and it reads nothing but `_meta`.
    """
    current, field = model, None
    parts = key.split("__")
    for index, part in enumerate(parts):
        if current is None:
            return field, parts[index:]
        try:
            found = current._meta.get_field(part)
        except Exception:
            if field is None:
                return None, None
            return field, parts[index:]
        field = found
        current = getattr(found, "related_model", None) if found.is_relation else None
    return field, []


def is_viewer_restricted_path(model, key, request):
    """True when an ORM lookup path crosses a relation into a model that
    declares NESTED_PRIVATE_LOOKUPS, names one of them, and the viewer lacks
    that model's account view (#8648).

    The filter and search twin of the serializer's nested strip:
    `?user__requires_mfa=True` on the member list would otherwise tell the
    viewer which members have a field they are not shown. A deny-list, so
    email, username and name filters and search are untouched. Membership is
    tested before the segment is resolved, so an unresolvable private name is
    still refused. Only a hop INTO such a model is checked; the served
    model's own fields are gated by its own read. No request (a job or the
    shell building filters) leaves the path alone.
    """
    if request is None:
        return False
    current = model
    for index, part in enumerate(key.split("__")):
        if current is None:
            return False
        if index > 0:
            private = getattr(getattr(current, "RestMeta", None), "NESTED_PRIVATE_LOOKUPS", None)
            if (private and part in private
                    and not current.rest_viewer_has_account_view(request)):
                return True
        try:
            field = current._meta.get_field(part)
        except Exception:
            return False
        current = getattr(field, "related_model", None) if field.is_relation else None
    return False


# Operator suffixes the REST filter parser rewrites itself (#8680).
_PSEUDO_LOOKUPS = frozenset(("not", "not_in"))


def _path_field(model, part):
    """`part` resolved on `model`, `pk` included, or None."""
    if model is None or part is None:
        return None
    try:
        if part == "pk":
            return model._meta.pk
        return model._meta.get_field(part)
    except Exception:
        return None


def _is_lookup_token(field, part):
    if part in _PSEUDO_LOOKUPS:
        return True
    try:
        return bool(field.get_lookup(part) or field.get_transform(part))
    except Exception:
        return False


def _local_column_names(field):
    """The names after a forward relation that still compare the local column:
    `user__id`, `user__pk`, and the FK's to_field."""
    names = {"id", "pk"}
    names.update(name for name in (getattr(field, "to_fields", None) or []) if name)
    target = getattr(field, "target_field", None)
    if target is not None and getattr(target, "name", None):
        names.add(target.name)
    return names


def _walk_lookup_path(model, key):
    """Walk an ORM lookup key; return (path, hops, hidden) or None (#8680).

    `path` is the field segments with trailing lookup tokens removed. `hops`
    is every related model the key walks INTO: a reverse or many-to-many
    relation always, whatever follows it, and a forward FK / O2O only when a
    further field follows that is not its own column (`user__email` hops; `user`,
    `user_id`, `user__id`, `user__in` and `user__isnull` do not). `hidden` is
    True at the first hidden (`+`) relation, wherever it sits. None means a
    forward segment did not resolve: the ORM refuses that key itself.
    """
    parts = key.split("__")
    current, path, hops = model, [], []
    index = 0
    while index < len(parts):
        part = parts[index]
        if part.endswith("+"):
            return path, hops, True
        field = _path_field(current, part)
        if field is None:
            return None
        if getattr(field, "hidden", False):
            return path, hops, True
        path.append(part)
        index += 1
        if not field.is_relation:
            break
        related = getattr(field, "related_model", None)
        nxt = parts[index] if index < len(parts) else None
        if nxt is not None and nxt.endswith("+"):
            return path, hops, True
        nxt_field = _path_field(related, nxt)
        # A many-to-many has no column on this model: `tags`, `tags__id` and
        # `tags__in` all join the through table, so it hops like a reverse.
        reverse = (field.auto_created and not field.concrete) or field.many_to_many
        if not reverse:
            if nxt is None:
                break
            if nxt_field is None:
                if _is_lookup_token(field, nxt):
                    break
                return None
            if nxt in _local_column_names(field):
                break
        hops.append(related)
        if related is None or nxt_field is None:
            break
        current = related
    return path, hops, False


def _viewer_can_list_all(model, request):
    """Rule 3 of walk_denied: the viewer could list `model` in full."""
    hook = getattr(model, "rest_viewer_can_list_all", None)
    if hook is not None:
        return bool(hook(request))
    # Not a MojoModel (a through table, a Django model): only a signed-in
    # superuser, never a key, a key-backed session or a group token.
    user = getattr(request, "user", None)
    return bool(getattr(user, "is_superuser", False)
                and is_request_user(request)
                and not is_key_backed_session(request)
                and getattr(request, "api_key", None) is None
                and getattr(request, "group_token", None) is None)


def walk_verdict(model, key, request, search=False):
    """None when `key` may walk where it goes, else "hidden" or "denied".

    The list surfaces' relation rule (#8680). A key that hops into a related
    model passes only when it is the root model's own RestMeta.GROUP_FIELD
    path, a path the root declares in RestMeta.FILTER_RELATED (or, for
    search, in SEARCH_FIELDS), or every model it hops into reports
    rest_viewer_can_list_all for this viewer. A hidden (`+`) relation is
    always refused, and so is `not` / `not_in` anywhere but the last
    segment. Paths are compared with trailing lookups removed. Runs after the
    sensitive and viewer-restricted guards, on the key as sent (before the
    parser strips a trailing __not / __not_in). No request (a job or the shell
    building filters) leaves the key alone.
    """
    if request is None:
        return None
    # `not` / `not_in` are operators only at the end of a key; the parser
    # strips the suffix alone. Anywhere else the walk below would stop at it
    # as a terminal lookup and judge a shorter path than the key names.
    if any(part in _PSEUDO_LOOKUPS for part in key.split("__")[:-1]):
        return "denied"
    walked = _walk_lookup_path(model, key)
    if walked is None:
        return None
    path, hops, hidden = walked
    if hidden:
        return "hidden"
    if not hops:
        return None
    joined = "__".join(path)
    rest_meta = getattr(model, "RestMeta", None)
    group_field = getattr(rest_meta, "GROUP_FIELD", None)
    if group_field and joined == group_field:
        return None
    declared = list(getattr(rest_meta, "FILTER_RELATED", None) or [])
    if search:
        declared.extend(getattr(rest_meta, "SEARCH_FIELDS", None) or [])
    if joined in declared:
        return None
    for related in hops:
        if related is None or not _viewer_can_list_all(related, request):
            return "denied"
    return None


def walk_denied(model, key, request, search=False):
    """True when walk_verdict refuses `key` for this viewer (#8680)."""
    return walk_verdict(model, key, request, search=search) is not None


def raise_unavailable_filter(model, key):
    """Refuse a list filter or targeted search the caller may not use (#10675).

    Worded like the `_field` refusal in rest_aggregation. Names the key as
    sent, so the caller knows which one to declare in FILTER_RELATED.
    """
    raise me.ValueException(f"filter '{key}' is not available on {model.__name__}")


def _warn_can_save_deprecated(cls_name):
    if cls_name in _DEPRECATED_CAN_SAVE_WARNED:
        return
    _DEPRECATED_CAN_SAVE_WARNED.add(cls_name)
    logit.warn(
        f"RestMeta.CAN_SAVE is deprecated on {cls_name}; rename to CAN_UPDATE. "
        "Both names are honored for one release (CAN_UPDATE wins when both are set)."
    )


class MojoModel:
    """Base model class for REST operations with GraphSerializer integration."""

    @property
    def active_request(self):
        """Returns the active request being processed."""
        return ACTIVE_REQUEST.get()

    @property
    def active_user(self):
        """Returns the active user being processed."""
        req = ACTIVE_REQUEST.get()
        if req:
            return req.user
        return None

    @classmethod
    def get_rest_meta_prop(cls, name, default=None):
        """
        Retrieve a property from the RestMeta class if it exists.

        Args:
            name (str or list): Name of the property to retrieve.
            default: Default value to return if the property does not exist.

        Returns:
            The value of the requested property or the default value.
        """
        if getattr(cls, "RestMeta", None) is None:
            return default
        if isinstance(name, list):
            for n in name:
                res = getattr(cls.RestMeta, n, None)
                if res is not None:
                    return res
            return default
        return getattr(cls.RestMeta, name, default)

    @classmethod
    def _is_group_scoped(cls):
        """True when the model has a direct ``group`` FK or declares a
        ``RestMeta.GROUP_FIELD`` (which may be a related path). The ONE
        definition the permission check and the list group policy share, so
        they cannot drift."""
        return bool(cls.get_rest_meta_prop("GROUP_FIELD", None)) or hasattr(cls, "group")

    @classmethod
    def rest_viewer_can_list_all(cls, request):
        """True when `request` could list every row of this model (#8680).

        The instance-free check walk_verdict asks of a model a filter, search,
        sort or `_agg` path walks into. VIEW_PERMS without `owner` and
        `member`; `all` and `authenticated` count only on a model that is not
        group-scoped. An ApiKey needs ALLOW_API_KEY_GLOBAL; a group token
        never passes. No VIEW_PERMS fails closed. User overrides this with its
        account-view rule (#8648).
        """
        if getattr(request, "group_token", None) is not None:
            return False
        perms = [p for p in (cls.get_rest_meta_prop("VIEW_PERMS", None) or [])
                 if p not in ("owner", "member")]
        if cls._is_group_scoped():
            perms = [p for p in perms if p not in ("all", "authenticated")]
        if not perms:
            return False
        api_key = getattr(request, "api_key", None)
        if api_key is not None:
            return bool(cls.get_rest_meta_prop("ALLOW_API_KEY_GLOBAL", False)
                        and api_key.has_permission(perms))
        if "all" in perms:
            return True
        user = getattr(request, "user", None)
        if not getattr(user, "is_authenticated", False):
            return False
        return bool(user.has_permission(perms))

    @classmethod
    def rest_list_requires_group(cls):
        """True when non-platform list callers must name a group.

        Either the model opts in with ``RestMeta.LIST_REQUIRES_GROUP = True``,
        or the site lists it in ``REST_LIST_REQUIRES_GROUP`` (model labels,
        e.g. ``["account.GroupMember"]``) — the way in for models a site does
        not own. Read per call so the setting needs no restart.
        """
        if cls.get_rest_meta_prop("LIST_REQUIRES_GROUP", False):
            return True
        labels = settings.get_static("REST_LIST_REQUIRES_GROUP", None)
        if not labels:
            return False
        if isinstance(labels, str):
            labels = [labels]
        wanted = {str(label).lower() for label in labels}
        return cls._meta.label_lower in wanted

    @classmethod
    def rest_is_platform_list_caller(cls, request):
        """The platform-authority predicate for the list group policy.

        Mirrors ``requires_global_perms``: a real User, not key-backed and not
        a group token, who is a superuser or holds one of the model's
        VIEW_PERMS in their GLOBAL permissions. ``all``, ``authenticated``,
        ``owner`` and ``member`` never count — and a GroupMember grant can
        never make a caller platform. Session, JWT, OAuth-grant and per-user
        API key sessions all act as the person and qualify; an ApiKey, a group
        token or a custom bearer identity never does.
        """
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return False
        if getattr(request, "group_token", None) is not None:
            return False
        if is_key_backed_session(request) or not is_request_user(request):
            return False
        if getattr(user, "is_superuser", False):
            return True
        perms = cls.get_rest_meta_prop("VIEW_PERMS", []) or []
        if isinstance(perms, str):
            perms = [perms]
        perms = [p for p in perms if p not in _NOT_PLATFORM_PERMS]
        return bool(perms) and user.has_permission(perms)

    @classmethod
    def rest_check_list_group(cls, request):
        """Refuse a list with no resolved group when the model requires one.

        Returns None to let the list continue; raises
        ``ValueException("group required")`` (400) otherwise. It only narrows:
        it never sets ``request.group`` and never authorizes anything, so every
        request it lets through meets the unchanged permission checks.
        Custom list endpoints that build their own querysets may call it.
        """
        if not cls.rest_list_requires_group():
            return None
        group_scoped = cls._is_group_scoped()
        if group_scoped and getattr(request, "group", None) is not None:
            return None
        if restricted_identity(request) is not None:
            # An ApiKey or group token always carries its group; None means
            # its tenant is suspended, which already answers 403 with no rows.
            return None
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            # Keep today's 401.
            return None
        if cls.rest_is_platform_list_caller(request):
            return None
        if not group_scoped and cls.__name__ not in _LIST_GROUP_MISCONFIG_LOGGED:
            _LIST_GROUP_MISCONFIG_LOGGED.add(cls.__name__)
            logit.error(
                f"LIST_REQUIRES_GROUP on {cls.__name__}, which is not group-scoped "
                "— every non-platform list is refused (fail-closed). Add a group "
                "FK or RestMeta.GROUP_FIELD, or remove the flag.")
        raise me.ValueException("group required")

    @classmethod
    def get_no_save_fields(cls):
        """
        Names the REST save never takes from a request body.

        The framework's own names (DEFAULT_NO_SAVE_FIELDS) are always in the
        list; a model's RestMeta.NO_SAVE_FIELDS ADDS to them. A declared list
        used to replace the default, so a model that pinned one field of its
        own silently made `id` writable: a posted `id` was assigned to the
        loaded row and the save updated the row with that id, after the
        permission check had passed on the caller's own row.

        RestMeta.ALLOW_SAVE_FIELDS hands a framework name back, and only
        `created` and `uuid` (ALLOWABLE_SAVE_FIELDS). `id`, `pk` and a model's
        own declared names cannot be allowed back.

        Returns:
            list: the framework names, then the model's own, no repeats.
        """
        declared = cls.get_rest_meta_prop("NO_SAVE_FIELDS", None) or []
        allowed = cls.get_rest_meta_prop("ALLOW_SAVE_FIELDS", None) or []
        allowed = [name for name in allowed
                   if name in ALLOWABLE_SAVE_FIELDS and name not in declared]
        fields = []
        for name in (*DEFAULT_NO_SAVE_FIELDS, *declared):
            if name not in allowed and name not in fields:
                fields.append(name)
        return fields

    def _rest_transport_noop(self, key, value):
        """True when `key` is a transport key that would write nothing here.

        Only on an existing row, only for REST_TRANSPORT_KEYS, and never when
        the model has its own `set_<key>` setter. With no model field of that
        name the key writes nothing. A many-to-one field (e.g. a `group` FK)
        writes nothing only when the value is a plain id equal to the stored
        one; a different id, a dict, a list or None takes the normal path, so
        re-parenting and its permission check are unchanged (#9250).
        """
        if self.pk is None or key not in REST_TRANSPORT_KEYS:
            return False
        if callable(getattr(self, f"set_{key}", None)):
            return False
        field = self.get_model_field(key)
        if field is None:
            return True
        if not (field.is_relation and field.many_to_one):
            return False
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            return False
        current = getattr(self, field.attname, None)
        return current is not None and str(value).strip() == str(current)

    @classmethod
    def get_rest_meta_graph(cls, graph_name):
        graphs = cls.get_rest_meta_prop("GRAPHS", {})
        if isinstance(graph_name, list):
            for n in graph_name:
                res = graphs.get(n, None)
                if res is not None:
                    return res
            return None
        return graphs.get(graph_name, None)

    @classmethod
    def rest_error_response(cls, request, status=500, **kwargs):
        """
        Create a JsonResponse for an error.

        Args:
            request: Django HTTP request object.
            status (int): HTTP status code for the response.
            kwargs: Additional data to include in the response.

        Returns:
            JsonResponse representing the error.
        """
        payload = dict(kwargs)
        payload["is_authenticated"] = False
        if hasattr(request, "user") and request.user is not None:
            payload["is_authenticated"] = request.user.is_authenticated
        payload["status"] = False
        if "code" not in payload:
            payload["code"] = status
        payload["error_status"] = status
        if MOJO_APP_STATUS_200_ON_ERROR:
            status = 200
        return JsonResponse(payload, status=status)

    @classmethod
    def on_rest_request(cls, request, pk=None):
        """
        Handle REST requests dynamically based on HTTP method.

        Args:
            request: Django HTTP request object.
            pk: Primary key of the object, if available.

        Returns:
            JsonResponse representing the result of the request.
        """
        cls.__rest_field_names__ = [f.name for f in cls._meta.get_fields()]
        if pk:
            instance = cls.get_instance_or_404(pk)
            if isinstance(instance, dict):  # If it's a response, return early
                return instance

            if request.method == 'GET':
                return cls.on_rest_handle_get(request, instance)

            elif request.method in ['POST', 'PUT', 'PATCH']:
                return cls.on_rest_handle_save(request, instance)

            elif request.method == 'DELETE':
                return cls.on_rest_handle_delete(request, instance)
        else:
            return cls.on_handle_list_or_create(request)

        return cls.rest_error_response(request, 500, error=f"{cls.__name__} not found")

    @classmethod
    def get_instance_or_404(cls, pk):
        """
        Helper method to get an instance or return a 404 response.

        Args:
            pk: Primary key of the instance to retrieve.

        Returns:
            The requested instance or raises ValueException for 404 error.
        """
        alt_pk_field = cls.get_rest_meta_prop("ALT_PK_FIELD", "uuid")
        obj = None
        if isinstance(pk, int):
            obj = cls.objects.filter(pk=pk).first()
        elif isinstance(pk, str) and pk.isdigit():
            # String that looks like a number - convert to int
            obj = cls.objects.filter(pk=int(pk)).first()
        elif isinstance(pk, str) and cls.has_field(alt_pk_field):
            # Non-numeric string - use alt_pk_field (UUID, slug, etc.)
            obj = cls.objects.filter(**{alt_pk_field: pk}).first()
        else:
            # Fallback: try pk directly (e.g. models with string primary keys)
            obj = cls.objects.filter(pk=pk).first()
        if obj is None:
            raise me.ValueException(f"{cls.__name__} not found", code=404, status=404)
        return obj

    @classmethod
    def get_instance_from_request(cls, request, field_name=None):
        if field_name is None:
            field_name = cls.__name__.lower()
        if field_name not in request.DATA:
            field_name = f"{field_name}_id"
            if field_name not in request.DATA:
                return None
        return cls.objects.filter(pk=request.DATA.get(field_name)).last()

    @classmethod
    def _evaluate_permission(cls, request, permission_keys, instance=None):
        """
        Evaluate the permission for a request without side effects on the
        incident system.

        Returns a tuple ``(allowed, denial)``:
          - allowed: bool — True if the request has the necessary permissions.
          - denial: objict|None — None when allowed; otherwise an objict with
            ``branch``, ``event_type``, ``status`` so callers (e.g. the raiser)
            can build a PermissionDeniedException with full context. The
            ``perms`` and ``permission_keys`` from the call are caller-known
            and are NOT duplicated here — the raiser stitches them in.

        Side effects: when ``instance`` is provided and exposes ``.group``
        and the predicate falls through to the group-permission branch,
        ``request.group`` is set to ``instance.group``. This mirrors the
        legacy behavior used by downstream handlers and is harmless for
        callers that recover from a False return.
        """
        perms = cls.get_rest_meta_prop(permission_keys, [])
        return cls._evaluate_perms(
            request, perms, permission_keys, instance=instance)

    @classmethod
    def _evaluate_perms(cls, request, perms, permission_keys, instance=None,
                        apply_instance_hooks=True):
        """
        The permission predicate proper, evaluated against an ALREADY-RESOLVED
        ``perms`` list instead of RestMeta key names.

        ``_evaluate_permission`` resolves ``permission_keys`` → ``perms`` and
        delegates here; every existing caller reaches this through it, unchanged.
        The graph-permission gate is the second caller: it passes a raw perms
        list (``GRAPH_PERMISSIONS[graph]``) that names no RestMeta key, which the
        key-based signature could not express.

        ``apply_instance_hooks`` (default True): when False the instance's
        ``check_view_permission`` / ``check_edit_permission`` hooks are skipped
        while every other instance-aware step is kept — the api_key
        inactive-group pre-gate, the owner match, and the unconditional
        ``request.group`` rebind to the row's true tenant. The graph gate skips
        the hooks deliberately: ``Group.check_view_permission`` admits any active
        member while ignoring ``perms``, so routing a graph check through it
        would silently pass on every hook-bearing model.
        """
        if perms is None or len(perms) == 0:
            return True, None

        # A model is group-scoped when it has a direct `group` FK OR declares a
        # RestMeta.GROUP_FIELD (which may be a related path, e.g.
        # "original_file__group" or "agent__project"). Both forms must gate the
        # group-membership branch below and the instance-group resolution —
        # otherwise a GROUP_FIELD-only model falls through to a flat, tenantless
        # user.has_permission check and leaks every tenant's rows.
        is_group_scoped = cls._is_group_scoped()

        if "all" not in perms:
            if request.user is None or not request.user.is_authenticated:
                return False, objict.objict(
                    branch="unauthenticated",
                    event_type="unauthenticated",
                    status=401,
                )

        if "authenticated" in perms:
            return True, None

        # An authenticated MACHINE identity (no is_request_user marker — see
        # mojo/helpers/request.py) that did not register itself as
        # request.api_key has no branch below: falling through to the USER
        # branches would authorize its self-claimed has_permission with no
        # group confinement and no inactive-group gating (DM-019/DM-037). Fail
        # closed. ApiKey always sets request.api_key (validate_token), so this
        # is a no-op today; it exists for custom AUTH_BEARER_HANDLERS
        # identities (mojo/middleware/auth.py), which must either set
        # request.api_key or define the is_request_user marker (DM-045).
        if (request.user is not None
                and getattr(request.user, "is_authenticated", False)
                and not is_request_user(request)
                and not getattr(request, "api_key", None)):
            return False, objict.objict(
                branch="non_user_no_api_key",
                event_type="user_permission_denied",
                status=403,
            )

        if instance is not None:
            # For a machine (api_key) identity, an instance owned by an
            # INACTIVE group is denied BEFORE any instance hook can run — the
            # hooks below return directly, so without this gate a hook that
            # grants via bare api_key.has_permission would reopen the
            # self-reversible-suspension class on detail ops (DM-037/DM-045).
            # The api_key branch's is_active gate further down still covers the
            # instance-less re-bind paths. NOTE: a future "parent key may
            # manage an inactive descendant group's rows" carve-out (see
            # planning item apikey-parent-key-inactive-descendant-one-way-door)
            # belongs HERE, not in the hooks.
            if is_group_scoped and restricted_identity(request) is not None:
                # Same resolver as the re-bind below — see _instance_group.
                inst_group = cls._instance_group(instance)
                # Effective activeness (DM-048): an active group under a
                # deactivated ancestor is inactive too.
                if inst_group is not None and not inst_group.is_effectively_active():
                    return False, objict.objict(
                        branch="api_key.group_inactive",
                        event_type="user_permission_denied",
                        status=403,
                    )
            # Classify the operation from the permission keys: a WRITE carries a
            # write perm-key (CREATE/SAVE/DELETE_PERMS); a read carries only
            # VIEW_PERMS. A read prefers the instance's view hook. A write MUST
            # skip it — otherwise a read affordance (e.g. Group.check_view_permission
            # admits ANY active member with a basic-graph downgrade) would
            # authorize the write. A write is gated by check_edit_permission when
            # the instance defines one, else it falls through to the
            # owner/group/flat branches below.
            WRITE_KEYS = ("CREATE_PERMS", "SAVE_PERMS", "DELETE_PERMS")
            if isinstance(permission_keys, str):
                is_write = permission_keys in WRITE_KEYS
            else:
                is_write = any(k in WRITE_KEYS for k in permission_keys)

            # The graph-permission gate passes apply_instance_hooks=False: a
            # view/edit hook that admits on membership alone (Group's does)
            # would nullify the graph check. Every other instance-aware step
            # below still runs.
            if apply_instance_hooks:
                if not is_write and hasattr(instance, "check_view_permission"):
                    allowed = instance.check_view_permission(perms, request)
                    if allowed:
                        return True, None
                    return False, objict.objict(
                        branch="instance.check_view_permission",
                        event_type="view_permission_denied",
                        status=403,
                    )

                if hasattr(instance, "check_edit_permission"):
                    allowed = instance.check_edit_permission(perms, request)
                    if allowed:
                        return True, None
                    return False, objict.objict(
                        branch="instance.check_edit_permission",
                        event_type="edit_permission_denied",
                        status=403,
                    )

            if "owner" in perms:
                owner_field = instance.get_rest_meta_prop("OWNER_FIELD", "user")
                owner = getattr(instance, owner_field, None)
                # A key-backed session never satisfies "owner", even when it
                # carries the owner's identity (ApiKey.override_user). This is
                # the single choke point that keeps API keys away from the
                # owner-scoped models holding a member's CREDENTIALS — Passkey,
                # UserAPIKey, UserTOTP, OAuthConnection, RegisteredDevice — and
                # it covers any such model added later, with nothing to
                # enumerate.
                #
                # Before override_user existed this was accidental: an ApiKey
                # simply lacked the is_request_user marker and fell through to
                # the groupless-deny branch below. Binding a real User to
                # request.user removes that accident, so the intent has to be
                # stated explicitly here.
                #
                # The rule is about REVOCABILITY, not power: a key that can
                # register a passkey or mint a long-lived token as the member
                # turns a credential you can delete into access you cannot.
                if is_request_user(request) and not is_key_backed_session(request):
                    if owner is not None and owner.id == request.user.id:
                        return True, None
            # Bind request.group to the INSTANCE's owning group so the
            # membership check runs against the row's true tenant, not a
            # caller-supplied ?group=. GROUP_FIELD wins (and may be a related
            # path); a direct `.group` attribute is the legacy fallback.
            #
            # UNCONDITIONAL, INCLUDING None (maestro item 953). A row whose
            # tenant path resolves to null belongs to NO tenant, so the correct
            # binding is None: the group branch below is skipped and the check
            # falls through to request.user.has_permission — the caller's GLOBAL
            # permissions only. Re-binding only when non-null (what GROUP_FIELD
            # used to do) left the caller's ?group= standing, and
            # Group.user_has_permission honors GroupMember grants, so any tenant
            # admin could read another tenant's — or the platform's — null-parent
            # rows. The direct-FK branch always assigned unconditionally; this is
            # that same fail-closed behavior, now for both shapes.
            inst_group = cls._instance_group(instance)
            if request.group and inst_group is None and not getattr(
                    request, "_mojo_group_rebind_logged", False):
                request._mojo_group_rebind_logged = True
                logit.warning(
                    "rest.permission",
                    f"{cls.__name__}(pk={getattr(instance, 'pk', None)}) has no owning "
                    f"group; clearing caller-supplied group "
                    f"{getattr(request.group, 'pk', request.group)} before the "
                    f"permission check")
            request.group = inst_group

        if request.group and is_group_scoped:
            identity = restricted_identity(request)
            if identity is not None:
                # TENANT BOUND. The instance re-bind above sets request.group
                # from the ROW's group, which is what stops a caller-supplied
                # ?group= from widening access. For a key that assumes a member
                # (ApiKey.override_user) that is no longer sufficient on its
                # own: the member may belong to other tenants, so a row in one
                # of those would rebind request.group there and then pass the
                # membership check below. The key's own group tree is the
                # boundary in BOTH modes — a key issued for one tenant must
                # never become a cross-tenant credential because of who it acts
                # as. is_group_allowed covers "the key's group or a descendant,
                # and effectively active" for an ApiKey; for a GroupScopedToken
                # it is the signed group alone, no descendants.
                if not identity.is_group_allowed(request.group):
                    return False, objict.objict(
                        branch="api_key.cross_tenant_denied",
                        event_type="user_permission_denied",
                        status=403,
                    )
                if not request.group.is_effectively_active():
                    # The instance re-bind above can repopulate request.group
                    # from a detail instance owned by a now-inactive group; gate
                    # it here so detail/save/delete fail closed too, not just the
                    # list path (validate_token already strips context there).
                    # Effective activeness (DM-048): a deactivated ancestor
                    # darkens the group too. ApiKey-only — user semantics
                    # unchanged. Instance detail ops are ALSO gated pre-hook at
                    # the top of the instance block (DM-045) — keep both: this
                    # one covers non-instance paths where request.group arrives
                    # inactive.
                    return False, objict.objict(
                        branch="api_key.group_inactive",
                        event_type="user_permission_denied",
                        status=403,
                    )
                # A credential that ASSUMES a member falls through to the normal
                # GroupMember check below — that is the whole point of
                # override_user: one place to manage access, and it is how a
                # GroupScopedToken resolves too (its own has_permission is
                # always False). A reference-mode or unlinked key keeps using
                # its own permissions dict.
                if not identity.override_user:
                    allowed = identity.has_permission(perms)
                    if allowed:
                        return True, None
                    return False, objict.objict(
                        branch="api_key.has_permission",
                        event_type="group_member_permission_denied",
                        status=403,
                    )
            # check_user=False for a key session: Group.user_has_permission
            # short-circuits on the member's GLOBAL permission dict, which has
            # no tenant bound. An override key must be authorized by what its
            # member holds IN THIS GROUP — otherwise the key inherits
            # platform-wide grants, survives removal of the GroupMember row,
            # and (since User.has_permission returns True for everything when
            # is_superuser) would silently become a superuser key the moment
            # the linked member is promoted.
            allowed = request.group.user_has_permission(
                request.user, perms, not is_override_user_session(request))
            if allowed:
                return True, None
            return False, objict.objict(
                branch="group.user_has_permission",
                event_type="group_member_permission_denied",
                status=403,
            )
        elif restricted_identity(request) is not None:
            # Reaching this branch means the request is NOT confined to a group
            # (a groupless model, or a null-group instance of a group-FK model).
            # A group-scoped ApiKey must not get unconfined/cross-tenant access:
            # on_rest_list cannot group-filter a groupless model, so a
            # self-claimed permission would read every tenant's rows. Deny by
            # default; a model may opt in via RestMeta.ALLOW_API_KEY_GLOBAL
            # (parallel to the requires_global_perms decorator's allow_api_keys).
            # Group-scoped models take the Branch above (request.group +
            # hasattr(cls,"group")) and are unaffected.
            #
            # A GroupScopedToken is denied HERE, before ALLOW_API_KEY_GLOBAL is
            # even read: that flag is an ApiKey-specific opt-in (a provisioned
            # server credential is the intended caller) and a visitor-grade
            # token must not inherit it. Without this elif covering group
            # tokens at all, one would fall past the branch to the flat
            # request.user.has_permission below and a visitor holding any
            # global grant would read every groupless model.
            if getattr(request, "group_token", None) is not None:
                return False, objict.objict(
                    branch="group_token.groupless_denied",
                    event_type="user_permission_denied",
                    status=403,
                )
            allow_global = cls.get_rest_meta_prop("ALLOW_API_KEY_GLOBAL", False)
            if allow_global and is_group_scoped:
                # Misconfiguration: a group-scoped model must never opt into
                # global api-key access — a key could reach unscoped rows by
                # arriving with no active group context. Fail closed and shout
                # so it's discoverable.
                logit.error(
                    f"ALLOW_API_KEY_GLOBAL=True on group-scoped model {cls.__name__} "
                    "— ignored (fail-closed). Remove the flag or the group FK.")
                allow_global = False
            if not allow_global:
                return False, objict.objict(
                    branch="api_key.groupless_denied",
                    event_type="user_permission_denied",
                    status=403,
                )
            allowed = request.api_key.has_permission(perms)
            if allowed:
                return True, None
            return False, objict.objict(
                branch="api_key.has_permission",
                event_type="user_permission_denied",
                status=403,
            )
        if request.user is None or not request.user.is_authenticated:
            return False, objict.objict(
                branch="unauthenticated",
                event_type="unauthenticated",
                status=401,
            )
        allowed = request.user.has_permission(perms)
        if allowed:
            return True, None
        return False, objict.objict(
            branch="user.has_permission",
            event_type="user_permission_denied",
            status=403,
        )

    @classmethod
    def rest_check_permission(cls, request, permission_keys, instance=None):
        """
        Pure boolean predicate — returns True/False with no event emission.

        Use this when the caller wants to recover gracefully from a denial
        (e.g. fall through to a scoped/empty list, silently skip an FK
        attach). For HTTP handlers that should respond 401/403 on denial,
        use :meth:`rest_check_permission_or_raise` instead so the dispatcher
        emits a single, properly-categorized incident event.

        Args:
            request: Django HTTP request object.
            permission_keys: RestMeta key(s) (e.g. "VIEW_PERMS", or
                ["SAVE_PERMS", "VIEW_PERMS"]) whose perm lists are checked.
            instance: Optional instance for instance-level checks
                (check_view_permission / check_edit_permission, owner match).

        Side effects: see :meth:`_evaluate_permission` for the
        ``request.group`` write that may occur when ``instance`` exposes
        ``.group``.

        Returns:
            True when allowed, False otherwise.
        """
        allowed, _ = cls._evaluate_permission(request, permission_keys, instance)
        return allowed

    @classmethod
    def rest_check_permission_or_raise(cls, request, permission_keys, instance=None):
        """
        Permission predicate that raises on denial.

        Like :meth:`rest_check_permission`, but raises
        ``PermissionDeniedException`` with full metadata
        (``branch``, ``perms``, ``permission_keys``, ``model_name``,
        ``instance``, ``event_type``, ``status``) when the predicate
        returns False. The dispatcher in mojo/decorators/http.py catches
        the exception, emits exactly one incident event, and serializes
        the JSON response.

        Returns True on allow.
        """
        allowed, denial = cls._evaluate_permission(request, permission_keys, instance)
        if allowed:
            return True
        perms = cls.get_rest_meta_prop(permission_keys, [])
        reason = f"Permission denied: {denial.event_type}"
        raise me.PermissionDeniedException(
            reason=reason,
            status=denial.status,
            code=denial.status,
            branch=denial.branch,
            perms=list(perms) if perms else None,
            permission_keys=permission_keys,
            model_name=cls.__name__,
            instance=repr(instance) if instance is not None else None,
            event_type=denial.event_type,
        )

    @classmethod
    def rest_check_graph_permission_or_raise(cls, request, graph, instance=None):
        """
        Enforce ``RestMeta.GRAPH_PERMISSIONS`` for the graph ACTUALLY served,
        additive to ``VIEW_PERMS``. Opt-in: a model that declares no
        ``GRAPH_PERMISSIONS``, or has no entry for this graph, is allowed and
        serializes byte-identically to before.

        Denied → 403 naming the graph and the permissions required (never a
        silent downgrade — an operator seeing missing fields must be able to
        tell "withheld" from "absent").

        The instance is passed but its view/edit hooks are skipped
        (``apply_instance_hooks=False``) — see ``_evaluate_perms``. The
        ``request.group`` rebind still runs, so a member-level grant is checked
        against the row's own tenant. On a model with no derivable tenancy
        (groupless, or a hook-only model whose ``_instance_group`` is None) only
        a GLOBAL grant satisfies the graph gate — fail-closed by construction.
        """
        graph_perms = cls.get_rest_meta_prop("GRAPH_PERMISSIONS", None)
        if not graph_perms:
            return True
        perms = graph_perms.get(graph)
        if not perms:
            return True
        allowed, denial = cls._evaluate_perms(
            request, perms, f"GRAPH_PERMISSIONS.{graph}", instance=instance,
            apply_instance_hooks=False)
        if allowed:
            return True
        raise me.PermissionDeniedException(
            reason=f"graph '{graph}' requires one of {list(perms)}",
            status=denial.status,
            code=denial.status,
            branch=denial.branch,
            perms=list(perms),
            permission_keys=f"GRAPH_PERMISSIONS.{graph}",
            model_name=cls.__name__,
            instance=repr(instance) if instance is not None else None,
            event_type="graph_permission_denied",
        )

    @classmethod
    def rest_resolve_graph_or_raise(cls, request, requested, instance=None):
        """
        Resolve a caller-supplied graph name to the graph that will actually be
        served, refusing the two things a caller must never silently get:

          - an undefined *special* graph name → ``ValueException`` 400;
          - a graph the caller may not see (``GRAPH_PERMISSIONS``) → 403.

        An undefined *common* name (``COMMON_GRAPH_NAMES``) falls back to
        ``default``, exactly as the serializer does. A model that declares no
        ``GRAPHS`` (a deliberate whole-model API) is returned untouched, ungated.

        Returns the ORIGINAL requested name: the serializer performs the real
        fallback, so the response envelope's ``graph`` field stays byte-identical
        to today. The permission check runs against the EFFECTIVE (served) graph.
        """
        graphs = cls.get_rest_meta_prop("GRAPHS", None)
        if not graphs:
            return requested
        effective = requested
        if requested not in graphs:
            if requested in COMMON_GRAPH_NAMES:
                effective = "default"
            else:
                raise me.ValueException(
                    f"Unknown graph '{requested}' for {cls.__name__}",
                    code=400, status=400)
        cls.rest_check_graph_permission_or_raise(request, effective, instance)
        return requested

    @classmethod
    def rest_resolve_request_graph(cls, request, default_graph, instance=None):
        """Read the caller's ``graph`` param (default ``default_graph``) and
        resolve+gate it. The single choke point the three request-graph read
        sites and the write pre-flights all share."""
        requested = request.DATA.get("graph", default_graph)
        return cls.rest_resolve_graph_or_raise(
            request, requested, instance=instance)

    @classmethod
    def on_rest_handle_get(cls, request, instance):
        """
        Handle GET requests with permission checks.

        Args:
            request: Django HTTP request object.
            instance: The instance to retrieve.

        Returns:
            JsonResponse representing the result of the GET request.
        """
        cls.rest_check_permission_or_raise(request, "VIEW_PERMS", instance)
        return instance.on_rest_get(request)

    @classmethod
    def on_rest_handle_save(cls, request, instance):
        """
        Handle POST and PUT requests on an existing instance with permission checks.

        Gated by the ``CAN_UPDATE`` RestMeta flag (default True). ``CAN_SAVE``
        is accepted as a deprecated alias for one release — a once-per-process
        warning is emitted if only ``CAN_SAVE`` is set. When both are set,
        ``CAN_UPDATE`` wins.

        Args:
            request: Django HTTP request object.
            instance: The instance to save or update.

        Returns:
            JsonResponse representing the result of the save operation.
        """
        if not cls._resolve_can_update():
            raise me.PermissionDeniedException(
                reason=f"UPDATE not allowed: {cls.__name__}",
                model_name=cls.__name__,
                event_type="feature_disabled",
                branch="can_update_false",
            )

        cls.rest_check_permission_or_raise(request, ["SAVE_PERMS", "VIEW_PERMS"], instance)
        # Pre-flight the response graph BEFORE mutating: the save runs before
        # on_rest_get serializes, so gating only at the read site would apply
        # the write and then 403 the response.
        cls.rest_resolve_request_graph(request, "default", instance=instance)
        return instance.on_rest_save_and_respond(request)

    @classmethod
    def _resolve_can_update(cls):
        """
        Resolve the effective ``CAN_UPDATE`` flag (default True), honoring the
        deprecated ``CAN_SAVE`` alias for one release: if ``CAN_UPDATE`` is unset
        but ``CAN_SAVE`` is set, ``CAN_SAVE`` is used and a once-per-process
        deprecation warning is emitted. Shared by ``on_rest_handle_save`` and the
        per-row batch gate so the alias/default semantics never drift.
        """
        can_update = cls.get_rest_meta_prop("CAN_UPDATE", None)
        if can_update is None:
            can_save = cls.get_rest_meta_prop("CAN_SAVE", None)
            if can_save is not None:
                _warn_can_save_deprecated(cls.__name__)
                can_update = can_save
            else:
                can_update = True
        return can_update

    @classmethod
    def on_rest_handle_delete(cls, request, instance):
        """
        Handle DELETE requests with permission checks.

        Args:
            request: Django HTTP request object.
            instance: The instance to delete.

        Returns:
            JsonResponse representing the result of the delete operation.
        """
        if not cls.get_rest_meta_prop("CAN_DELETE", False):
            raise me.PermissionDeniedException(
                reason=f"DELETE not allowed: {cls.__name__}",
                model_name=cls.__name__,
                event_type="feature_disabled",
                branch="can_delete_false",
            )

        cls.rest_check_permission_or_raise(request, ["DELETE_PERMS", "SAVE_PERMS", "VIEW_PERMS"], instance)
        return instance.on_rest_delete(request)

    @classmethod
    def on_rest_handle_list(cls, request):
        """
        Handle GET requests for listing resources with permission checks.

        Args:
            request: Django HTTP request object.

        Returns:
            JsonResponse representing the list of resources.
        """
        # cls.debug("on_rest_handle_list")
        # FIRST, before any permission branch: a model whose VIEW_PERMS say
        # "authenticated" or "all" passes the check below and would serve the
        # whole table. Count, _stats and download share this entry point.
        cls.rest_check_list_group(request)
        if cls.rest_check_permission(request, "VIEW_PERMS"):
            return cls.on_rest_list(request)

        # Advanced permission checks if basic check fails
        perms = cls.get_rest_meta_prop("VIEW_PERMS", [])

        # Check for owner permission.
        #
        # The `not is_key_backed_session` clause is the LIST-path twin of the
        # detail-path guard in _evaluate_permission. Both must be present: a key
        # that assumes a member (ApiKey.override_user) puts a real User in
        # request.user, so the marker test alone becomes True and every
        # owner-scoped model opens up — GET /api/user would return the member's
        # own row (email, phone, dob, permissions, is_superuser) to a caller
        # that /api/user/<pk> correctly refuses, and /api/account/api_keys,
        # /passkeys, /oauth_connection would return their credential records.
        # Neither model defines an instance hook and none are group-scoped, so
        # nothing downstream catches it.
        if (perms and "owner" in perms and request.user.is_authenticated
                and is_request_user(request)
                and not is_key_backed_session(request)):
            owner_field = cls.get_rest_meta_prop("OWNER_FIELD", "user")
            if owner_field == "self":
                q = {"pk": request.user.pk}
            else:
                q = {owner_field: request.user}
            return cls.on_rest_list(request, cls.objects.filter(**q))

        # Check if the model is group-scoped (direct `group` FK OR a
        # RestMeta.GROUP_FIELD path) and the user might have group-level
        # permissions on some tenant even without a system-level grant.
        group_field = cls.get_rest_meta_prop("GROUP_FIELD", None)
        if request.user.is_authenticated and (group_field or hasattr(cls, "group")):
            # User doesn't have system-level permissions, but might have group-level permissions.
            #
            # Derive from the KEY for a key-backed session, never from the
            # member it acts as. ApiKey.get_groups_with_permission returns
            # none() for an effectively-inactive chain, which is what makes
            # tenant suspension (DM-037/DM-048) actually suspend. Reading
            # request.user here would return every tenant the member belongs
            # to — and when the key's own group is deactivated,
            # validate_token leaves request.group None, so on_rest_list applies
            # NO group filter and those other tenants' rows would be served.
            # Suspension would become a cross-tenant reader.
            identity = restricted_identity(request) or request.user
            groups_with_perms = identity.get_groups_with_permission(perms)
            if groups_with_perms.exists():
                # Filter queryset to only include objects from groups where user has permission
                q = {f"{group_field or 'group'}__in": groups_with_perms}
                return cls.on_rest_list(request, cls.objects.filter(**q))

        if not request.user.is_authenticated:
            raise me.PermissionDeniedException(
                reason=f"GET permission denied: {cls.__name__}",
                status=401,
                code=401,
                model_name=cls.__name__,
                perms=list(perms) if perms else None,
                permission_keys="VIEW_PERMS",
                branch="list_unauthenticated",
                event_type="unauthenticated",
            )

        if MOJO_REST_LIST_PERM_DENY:
            raise me.PermissionDeniedException(
                reason=f"GET permission denied: {cls.__name__}",
                model_name=cls.__name__,
                perms=list(perms) if perms else None,
                permission_keys="VIEW_PERMS",
                branch="list_perm_deny",
                event_type="user_permission_denied",
            )
        return cls.on_rest_list_response(request, cls.objects.none())

    def update_from_dict(self, dict_data):
        request = ACTIVE_REQUEST.get() or system_request()
        return self.on_rest_save(request, dict_data)

    @classmethod
    def create_from_dict(cls, dict_data, **kwargs):
        # _UNSET, not None: an explicitly passed request=None keeps reaching
        # on_rest_save (and raising) exactly as before. The sentinel also stops
        # the fallback being built on every call that supplies its own request.
        request = kwargs.pop('request', _UNSET)
        if request is _UNSET:
            request = ACTIVE_REQUEST.get() or system_request()
        instance = cls(**kwargs)
        instance.on_rest_save(request, dict_data)
        instance.on_rest_created()
        if cls.get_rest_meta_prop("LOG_CHANGES", False):
            instance.log(kind="model:created", log=f"{request.user.username} created {instance.pk}")
        return instance

    @classmethod
    def create_from_request(cls, request, **kwargs):
        instance = cls(**kwargs)
        instance.on_rest_save(request, request.DATA)
        instance.on_rest_created()
        if cls.get_rest_meta_prop("LOG_CHANGES", False):
            instance.log(kind="model:created", log=f"{request.user.username} created {instance.pk}")
        return instance

    @classmethod
    def on_rest_handle_create(cls, request):
        """
        Handle POST and PUT requests for creating resources with permission checks.

        Args:
            request: Django HTTP request object.

        Returns:
            JsonResponse representing the result of the create operation.
        """
        if not cls.get_rest_meta_prop("CAN_CREATE", True):
            raise me.PermissionDeniedException(
                reason=f"CREATE not allowed: {cls.__name__}",
                model_name=cls.__name__,
                event_type="feature_disabled",
                branch="can_create_false",
            )

        cls.rest_check_permission_or_raise(request, ["CREATE_PERMS", "SAVE_PERMS", "VIEW_PERMS"])
        # Pre-flight the response graph BEFORE creating, same reason as save.
        cls.rest_resolve_request_graph(request, "default")
        instance = cls.create_from_request(request)
        return instance.on_rest_get(request)

    @classmethod
    def on_handle_list_or_create(cls, request):
        """
        Handle listing (GET without pk) and creating (POST/PUT without pk) operations.

        Args:
            request: Django HTTP request object.

        Returns:
            JsonResponse representing the result of the operation.
        """
        if request.method == 'GET':
            return cls.on_rest_handle_list(request)
        elif request.method in ['POST', 'PUT', 'PATCH']:
            # Batch save mode: if 'batched' list is present and model allows batching
            batched = request.DATA.get("batched")
            if batched and isinstance(batched, list) and cls.get_rest_meta_prop("CAN_BATCH", False):
                return cls.on_rest_handle_batch(request)
            return cls.on_rest_handle_create(request)

    @classmethod
    def on_rest_handle_batch(cls, request):
        """
        Handle batch create/update when request.DATA includes a 'batched' list
        and RestMeta.CAN_BATCH is True.

        Each item in 'batched':
          - If contains 'id' or 'pk', attempts to update that instance via update_from_dict
          - Otherwise creates a new instance via create_from_dict

        Every row is re-checked per instance with the same permission keys as
        the single-instance paths (owner match, group/GROUP_FIELD tenant
        binding, check_view/edit_permission hooks). A denied row is dropped
        with a per-row error entry and a `batch_row_denied` incident — the
        rest of the batch proceeds (rows are written sequentially with no
        transaction, so failing the whole batch could not undo earlier rows).

        Returns a JSON response with serialized results and optional errors.
        """
        if not cls.get_rest_meta_prop("CAN_BATCH", False):
            raise me.PermissionDeniedException(
                reason=f"BATCH not allowed: {cls.__name__}",
                model_name=cls.__name__,
                event_type="feature_disabled",
                branch="can_batch_false",
            )

        cls.rest_check_permission_or_raise(request, ["SAVE_PERMS", "VIEW_PERMS"])
        # Pre-flight the response graph BEFORE the row loop writes anything —
        # the batch has no transaction, so a graph 403 after the loop would
        # leave written rows behind and refuse the whole response.
        cls.rest_resolve_request_graph(request, "list")

        batched = request.DATA.get("batched")
        if not isinstance(batched, list):
            return cls.rest_error_response(request, 400, error="Invalid 'batched' payload: expected a list")

        # Per-verb feature flags are class-level and static — resolve once. Update
        # rows honor CAN_UPDATE (with the CAN_SAVE alias, via the shared resolver);
        # create rows honor CAN_CREATE. A disabled verb drops its rows with the same
        # drop-with-audit convention as the permission checks, so a mixed batch on a
        # single-verb-disabled model still applies the rows for the enabled verb.
        can_update = cls._resolve_can_update()
        can_create = cls.get_rest_meta_prop("CAN_CREATE", True)

        results = []
        errors = []
        original_group = getattr(request, "group", None)
        for idx, item in enumerate(batched):
            # Reset the tenant binding a previous row's permission check may
            # have left on the request (_evaluate_permission sets request.group
            # to the row's owning group as a side effect).
            request.group = original_group
            try:
                if not isinstance(item, dict):
                    raise ValueError("Batch item must be an object")
                pk = item.get("id") or item.get("pk")
                instance = cls.objects.filter(pk=pk).first() if pk else None
                if instance is not None:
                    # Feature gate before the permission gate, mirroring
                    # on_rest_handle_save's ordering.
                    if not can_update:
                        cls._report_batch_row_feature_disabled(
                            request, instance, idx, branch="batch_can_update_false")
                        errors.append({"index": idx, "error": "UPDATE not allowed"})
                        continue
                    # Same keys + instance as on_rest_handle_save. Boolean
                    # check (not _or_raise): a raise here would be swallowed
                    # by the except below and lose the audit event.
                    if not cls.rest_check_permission(request, ["SAVE_PERMS", "VIEW_PERMS"], instance):
                        cls._report_batch_row_denied(request, instance, idx, branch="batch_update")
                        errors.append({"index": idx, "error": "permission denied"})
                        continue
                    instance.update_from_dict(item)
                else:
                    # Feature gate before the permission gate, mirroring
                    # on_rest_handle_create's ordering.
                    if not can_create:
                        cls._report_batch_row_feature_disabled(
                            request, None, idx, branch="batch_can_create_false")
                        errors.append({"index": idx, "error": "CREATE not allowed"})
                        continue
                    # Same keys as on_rest_handle_create.
                    if not cls.rest_check_permission(request, ["CREATE_PERMS", "SAVE_PERMS", "VIEW_PERMS"]):
                        cls._report_batch_row_denied(request, None, idx, branch="batch_create")
                        errors.append({"index": idx, "error": "permission denied"})
                        continue
                    instance = cls.create_from_dict(item, request=request)
                results.append(instance)
            except Exception as e:
                errors.append({"index": idx, "error": str(e)})

        # The last row's check may have left its tenant bound on the request;
        # downstream incident reporting auto-stamps request.group, so restore
        # the caller's group before anything after the loop can observe it.
        request.group = original_group

        # Serialize results using the same serializer manager used elsewhere
        graph = request.DATA.get("graph", "list")
        manager = get_serializer_manager()
        serializer = manager.get_serializer(results, graph=graph, many=True)
        data = serializer.serialize()

        payload = {"items": data, "count": len(results)}
        if errors:
            payload["errors"] = errors
        return cls.return_rest_response(payload)

    @classmethod
    def on_rest_list(cls, request, queryset=None):
        """
        List objects with filtering, sorting, and pagination.

        Args:
            request: Django HTTP request object.
            queryset: Optional initial queryset to use.

        Returns:
            JsonResponse representing the paginated and serialized list of objects.
        """
        if queryset is None:
            queryset = cls.objects.all()
        # for better query perfomance we want raw request GET data
        request.QUERY_PARAMS = request.GET.copy()
        if request.group is not None:
            GROUP_FIELD = cls.get_rest_meta_prop("GROUP_FIELD", None)
            if GROUP_FIELD or hasattr(cls, "group"):
                if "group" in request.QUERY_PARAMS:
                    del request.QUERY_PARAMS["group"]
                if GROUP_FIELD:
                    q = {GROUP_FIELD: request.group}
                else:
                    q = {"group": request.group}
                queryset = queryset.filter(**q)
        queryset = cls.on_rest_list_filter(request, queryset)
        queryset = cls.on_rest_list_date_range_filter(request, queryset)
        mode = request.DATA.get("_mode")
        if mode and mode != "list":
            from mojo.models.rest_aggregation import on_rest_list_aggregate
            return on_rest_list_aggregate(cls, request, queryset)
        queryset = cls.on_rest_list_sort(request, queryset)
        return cls.on_rest_list_response(request, queryset)

    @classmethod
    def rest_list_row_graph(cls, request, obj, graph):
        """The graph one list row is served in; ``graph`` is the request's.

        Override to narrow single rows below the requested graph, the way a
        detail read can (#11001: Group caps a plain member's rows at
        ``basic``). Only a model that overrides this hook is serialized row by
        row; the envelope's ``graph`` stays the requested name.
        """
        return graph

    @classmethod
    def rest_list_export_fields(cls, request, fields):
        """The columns a non-JSON list export (CSV, …) writes.

        Override to drop columns the caller may not read; the default keeps
        ``fields`` unchanged.
        """
        return fields

    @classmethod
    def on_rest_list_response(cls, request, queryset):
        # Implement pagination
        page_size = _paging_number(request, ["size", "limit"], 10)
        page_start = _paging_number(request, ["start", "offset"], 0)
        page_end = page_start+page_size
        paged_queryset = queryset[page_start:page_end]
        graph = cls.rest_resolve_request_graph(request, "list")
        format = request.DATA.get("download_format", "json")
        count = queryset.count()
        # Use serializer manager for optimal performance
        manager = get_serializer_manager()
        if format != "json":
            format_key = format.split("_")[0]
            serializer = manager.get_format_serializer(format_key)
            formats = cls.get_rest_meta_prop("FORMATS")
            localize = None

            if formats is not None and format in formats:
                fields = formats[format]
            else:
                graph_obj = cls.get_rest_meta_graph(["basic", "default"])
                if not graph_obj or not graph_obj.get("fields"):
                    raise me.ValueException("No valid graph found")
                fields = graph_obj.get("fields")
                # Get localize config from graph if available
                localize = graph_obj.get("localize")

            # Check if localize is defined in FORMATS_LOCALIZE
            formats_localize = cls.get_rest_meta_prop("FORMATS_LOCALIZE")
            if formats_localize and format in formats_localize:
                localize = formats_localize[format]

            fields = cls.rest_list_export_fields(request, fields)

            # Get timezone from request for localization
            timezone = request.DATA.get("timezone")

            # logger.info(f"Serializing queryset with fields: {fields}")
            return serializer.serialize_queryset(
                queryset,
                fields=fields,
                filename=request.DATA.get("filename", f"{cls.__name__}.csv"),
                localize=localize,
                timezone=timezone
            )
        # Only a model that overrides rest_list_row_graph is serialized row by
        # row, so every other model (and any custom serializer class) gets the
        # exact call it got before.
        extra = {}
        if cls.rest_list_row_graph.__func__ is not MojoModel.rest_list_row_graph.__func__:
            extra["row_graph"] = lambda obj: cls.rest_list_row_graph(request, obj, graph)
        serializer = manager.get_serializer(paged_queryset, graph=graph, many=True, **extra)
        resp = serializer.to_response(request, count=count, start=page_start, size=page_size)
        resp.log_context = {
            "endpoint": "list",
            "model": cls.__name__,
            "page_size": page_size,
            "page_start": page_start,
            "page_end": page_end,
            "graph": graph,
            "count": count
        }
        return resp

    @classmethod
    def _resolve_filter_timezone(cls, request):
        """Pick the timezone for partial-date expansion.

        Precedence: explicit ``timezone`` request param → ``request.group.timezone``
        → UTC. Mirrors how CSV localization at on_rest_list_response resolves it.
        """
        tz = request.DATA.get("timezone") if hasattr(request, "DATA") else None
        if tz:
            return tz
        group = getattr(request, "group", None)
        if group is not None:
            tz = getattr(group, "timezone", None)
            if tz:
                return tz
        return None

    @classmethod
    def _resolve_date_range_field(cls, dr_field):
        """The column `dr_field` names, or a 400.

        dr_field is client-chosen and is spliced into a filter() key, so an
        unchecked value is an arbitrary filter path: ``dr_field=user__last_login``
        (or a sensitive column, or a JSON path) would narrow the list ``count``
        on a related row the caller cannot read, with none of the guards
        build_rest_filters applies. Only a LOCAL concrete DateField /
        DateTimeField of this model is accepted: no ``__``, no relation, not
        RestMeta.SENSITIVE_FIELDS. Empty means the default, ``created``.
        """
        if dr_field in (None, ""):
            dr_field = "created"
        if not isinstance(dr_field, str) or "__" in dr_field or "." in dr_field \
                or dr_field in _model_sensitive_fields(cls):
            raise me.ValueException(f"Invalid dr_field: {dr_field}", code=400, status=400)
        field = cls.get_model_field(dr_field)
        if field is None or not getattr(field, "concrete", False) or field.is_relation \
                or not isinstance(field, dm.DateField):
            raise me.ValueException(f"Invalid dr_field: {dr_field}", code=400, status=400)
        return field.name

    @classmethod
    def on_rest_list_date_range_filter(cls, request, queryset):
        """
        Filter queryset based on a date range provided in the request.

        Accepts both full ISO datetimes (existing behavior) and partial dates
        (``2026``, ``2026-04``, ``2026-04-02``). When a partial date is given,
        ``dr_start`` expands to the start of the period and ``dr_end`` to the
        end, anchored in the request's timezone (``request.DATA["timezone"]``
        → ``request.group.timezone`` → UTC).

        Args:
            request: Django HTTP request object.
            queryset: The queryset to filter.

        Returns:
            The filtered queryset.
        """
        dr_field = request.DATA.get("dr_field", "created")
        dr_start = request.DATA.get("dr_start")
        dr_end = request.DATA.get("dr_end")
        if not dr_start and not dr_end:
            return queryset
        dr_field = cls._resolve_date_range_field(dr_field)

        tz = cls._resolve_filter_timezone(request)

        if dr_start:
            parts = dates.parse_partial_date(dr_start)
            if parts is not None:
                try:
                    dr_start_dt, _ = dates.partial_date_to_range(parts, timezone=tz)
                except ValueError as e:
                    raise me.ValueException(f"Invalid dr_start: {e}", code=400, status=400)
            else:
                dr_start_dt = dates.parse_datetime(dr_start)
                if request.group:
                    dr_start_dt = request.group.get_local_time(dr_start_dt)
            queryset = queryset.filter(**{f"{dr_field}__gte": dr_start_dt})

        if dr_end:
            parts = dates.parse_partial_date(dr_end)
            if parts is not None:
                try:
                    _, dr_end_dt = dates.partial_date_to_range(parts, timezone=tz)
                except ValueError as e:
                    raise me.ValueException(f"Invalid dr_end: {e}", code=400, status=400)
            else:
                dr_end_dt = dates.parse_datetime(dr_end)
                if request.group:
                    dr_end_dt = request.group.get_local_time(dr_end_dt)
            queryset = queryset.filter(**{f"{dr_field}__lte": dr_end_dt})
        return queryset

    @classmethod
    def normalize_rest_value(cls, request, field_name, value, lookup=None):
        """Coerce a raw query-param value to the right Python type for filter().

        ``lookup`` is the trailing ``__<suffix>`` token from the filter key.
        Under a text lookup (``startswith``, ``icontains``, ...) an integer
        column keeps the value as sent.
        When it names a date-component lookup (``year``, ``month``, ``day``,
        ``quarter``, …), the value is coerced to int (or list-of-int for
        ``__in``) instead of being parsed as a datetime — this lets
        ``?created__month=4`` work on a ``DateTimeField`` without the value
        being mangled by ``dates.parse_datetime``.

        A list (``__in`` / ``__not_in``) is normalized per element and stays a
        list. Booleans go through the one strict parser: an unrecognized value
        is a 400, never a silent False (#8556).
        """
        if lookup in _DATE_COMPONENT_LOOKUPS:
            return _normalize_field_value(
                None, value, f"{field_name}__{lookup}", lookup=lookup)
        field = cls.get_model_field(field_name)
        return _normalize_field_value(field, value, field_name, lookup=lookup)

    @classmethod
    def _report_sensitive_probe(cls, request, key):
        """Raise a security event for a dropped sensitive filter.

        The drop itself is silent to the CALLER by design, but it must not be
        silent to the operator: filtering on a secret column is, by definition,
        a credential-enumeration attempt, and it is the highest-signal event on
        the whole list surface. Mirrors the assistant tool layer, which reports
        the same probe class at severity 7.

        Best-effort — a reporting failure must never break a list request. Only
        the KEY is reported, never the value: the key is attacker-supplied but
        reaching here means a segment matched a name the model itself declares.
        """
        try:
            from mojo.apps.incident import reporter
            reporter.report_event(
                f"Sensitive field filter attempt: {key} on {cls.__name__}",
                title="Sensitive field filter blocked",
                category="sensitive_field_probe",
                level=7,
                request=request)
        except Exception:
            logit.exception("failed to report sensitive-field probe")

    @classmethod
    def build_rest_filters(cls, request, params):
        """
        Parse a query-param-shaped mapping into (filters, excludes) dicts.

        Shared by the list-filter path (``request.QUERY_PARAMS``) and the
        aggregation ``_stats`` bundle counter, so a stat bundle's filter
        semantics are identical to the equivalent list query params — same
        operators (__in / __not / __not_in / __isnull), same value coercion,
        same silent skip of reserved and ``_``-prefixed keys. Values may be
        raw strings (query params) or JSON-native (bundles: list / int / bool
        / None).

        A related-model walk or viewer-restricted User field the caller may
        not use raises ``ValueException`` (400) naming the key (#10675);
        ``_stats`` turns that into a ``null`` bundle. Sensitive columns are
        still dropped silently. ``MOJO_REST_REFUSE_UNAVAILABLE_FILTERS =
        False`` restores the drop for the relation guards.

        Returns:
            (filters, excludes) — two dicts for ``queryset.filter(**filters)``
            / ``queryset.exclude(**excludes)``. Search and application stay
            with the caller.
        """
        reserved_keys = ["start", "size", "download_format", "dr_start", "dr_end", "limit", "offset"]
        filters = {}
        excludes = {}
        if not hasattr(cls, '__rest_field_names__'):
            cls.__rest_field_names__ = [f.name for f in cls._meta.get_fields()]

        for key, value in params.items():
            # Framework-reserved namespace: every `_`-prefixed key is
            # consumed by the aggregation surface (or other framework
            # features). Never confuse with a model field.
            if key.startswith("_"):
                continue
            sent_key = key
            # Split key to check for foreign key relationships
            if "." in key:
                key = key.replace(".", "__")
            key_parts = key.split('__')
            field_name = key_parts[0]
            if field_name in reserved_keys:
                continue

            # Sensitive columns are not filterable. The COUNT a filter produces
            # is itself the leak: ?auth_key__startswith=a vs =ab recovers the
            # stored value one character at a time from the list envelope's
            # `count` alone, with no need to ever read the field.
            #
            # This sits at the shared parser rather than at on_rest_list_filter
            # because rest_aggregation._count_bundles calls build_rest_filters
            # directly — guarding the wrapper would leave `_stats` open. One
            # placement here covers the plain list path, _mode=count and _stats,
            # and it runs BEFORE the __not/__not_in rewrites below so every
            # operator form of a sensitive key is dropped, not just the bare one.
            #
            # DROP-SILENT, not 400: a sensitive key must look like an unknown
            # one, so list, count and `_stats` all act as if it were never
            # sent, which is also how this parser treats unknown and reserved
            # keys. (The two relation guards below refuse instead, #10675.)
            if is_sensitive_filter_path(cls, key):
                logit.warn(f"dropped sensitive filter on {cls.__name__}: {key}")
                cls._report_sensitive_probe(request, key)
                continue
            # A field the viewer is not shown on a nested User is not
            # filterable by them either (#8648). Refused with a 400 naming
            # the key (#10675), with no incident: ordinary portal searches
            # reach here. The verdict depends only on the key, the schema and
            # the viewer, never on row data, so the refusal is no oracle.
            if is_viewer_restricted_path(cls, key, request):
                if MOJO_REST_REFUSE_UNAVAILABLE_FILTERS:
                    raise_unavailable_filter(cls, sent_key)
                continue
            # A path into a related model the viewer cannot list in full is
            # the same count oracle one hop further (#8680). Refused with a
            # 400 naming the key (#10675): dropping it handed back every row
            # as if filtered. A hidden `+` link has no legitimate caller, so
            # that one also raises an incident first. `_stats` turns the
            # raise into a null bundle.
            verdict = walk_verdict(cls, key, request)
            if verdict is not None:
                if verdict == "hidden":
                    cls._report_sensitive_probe(request, key)
                if MOJO_REST_REFUSE_UNAVAILABLE_FILTERS:
                    raise_unavailable_filter(cls, sent_key)
                logit.warn(f"dropped related filter on {cls.__name__}: {key}")
                continue

            # Determine if this is an exclusion filter
            is_exclusion = key.endswith("__not") or key.endswith("__not_in")
            target_dict = excludes if is_exclusion else filters

            # Trailing lookup token (e.g. "month" in "created__month") — used
            # to recognize Django date-component lookups so we don't try to
            # parse the value as a datetime.
            trailing_lookup = key_parts[-1] if len(key_parts) > 1 else None

            if field_name in cls.__rest_field_names__ and cls._meta.get_field(field_name).is_relation:
                if key.endswith("__in"):
                    value = _split_in_value(value)
                elif key.endswith("__not_in"):
                    # Convert the trailing __not_in to __in for exclude(). Only
                    # the suffix: the guards judged the key as sent (#8680).
                    key = key[:-len("__not_in")] + "__in"
                    value = _split_in_value(value)
                elif key.endswith("__not"):
                    # Remove the trailing __not for exclude(). Only the suffix:
                    # the guards judged the key as sent (#8680).
                    key = key[:-len("__not")]
                elif key.endswith("__isnull"):
                    value = _parse_rest_bool(value, key)
                elif value == "null":
                    value = None
                # The value is normalized through the field the path ends on,
                # exactly as a top-level filter is (#8556). This runs only
                # after both guards above passed the key, and changes the
                # value's type only, never the key or the queryset. A path
                # ending on a relation compares pks and is left alone, as are
                # text lookups and an explicit null.
                field, lookups = _resolve_filter_field(cls, key)
                if (field is not None and not field.is_relation and value is not None
                        and all(part in _TYPED_LOOKUPS for part in lookups)):
                    component = next(
                        (part for part in lookups if part in _DATE_COMPONENT_LOOKUPS), None)
                    value = _normalize_field_value(field, value, key, lookup=component)
                target_dict[key] = value
            elif hasattr(cls, field_name):
                # Partial-date field shorthand: ?created=2026-04 expands to a
                # local-tz UTC range so __month/__year semantics are correct
                # under non-UTC databases. Only fires on the bare exact-match
                # key (no operator suffix) and only on date/datetime fields.
                if trailing_lookup is None:
                    field_obj = cls.get_model_field(field_name)
                    if field_obj is not None and field_obj.get_internal_type() in _DATE_FIELD_TYPES:
                        parts = dates.parse_partial_date(value)
                        if parts is not None:
                            tz = cls._resolve_filter_timezone(request)
                            try:
                                start, end = dates.partial_date_to_range(parts, timezone=tz)
                            except ValueError as e:
                                raise me.ValueException(
                                    f"Invalid {field_name}: {e}", code=400, status=400,
                                )
                            filters[f"{field_name}__gte"] = start
                            filters[f"{field_name}__lte"] = end
                            continue

                if key.endswith("__in"):
                    value = _split_in_value(value)
                elif key.endswith("__not_in"):
                    # Convert the trailing __not_in to __in for exclude(). Only
                    # the suffix: the guards judged the key as sent (#8680).
                    key = key[:-len("__not_in")] + "__in"
                    value = _split_in_value(value)
                elif key.endswith("__not"):
                    # Remove the trailing __not for exclude(). Only the suffix:
                    # the guards judged the key as sent (#8680).
                    key = key[:-len("__not")]
                elif key.endswith("__isnull"):
                    value = _parse_rest_bool(value, key)
                elif value == "null":
                    value = None

                # Detect a date-component lookup anywhere in the key parts.
                # ``created__month`` is parts[-1], ``created__month__in`` is
                # parts[-2] after the __in suffix, etc. Scan all parts after
                # the field name so the int coercion fires regardless of
                # which operator suffix is composed on top.
                normalized_lookup = None
                for part in key.split("__")[1:]:
                    if part in _DATE_COMPONENT_LOOKUPS:
                        normalized_lookup = part
                        break
                if normalized_lookup is None:
                    # A text lookup (startswith, icontains, ...) is passed on
                    # so an integer column keeps the caller's pattern.
                    normalized_lookup = next(
                        (part for part in key.split("__")[1:]
                         if part not in _TYPED_LOOKUPS), None)
                target_dict[key] = cls.normalize_rest_value(
                    request, field_name, value, lookup=normalized_lookup,
                )

        return filters, excludes

    @classmethod
    def on_rest_list_filter(cls, request, queryset):
        """
        Apply query-param filtering to the list queryset.

        Parses ``request.QUERY_PARAMS`` via ``build_rest_filters`` then applies
        search, inclusion filters, and exclusion filters. Supported operators:
        - Regular filters: ?category=ossec (include)
        - __in filters: ?category__in=ossec,system (include multiple)
        - __not filters: ?category__not=ossec (exclude single value)
        - __not_in filters: ?category__not_in=ossec,system (exclude multiple)
        - __isnull filters: ?category__isnull=true (NULL check)

        Any ``RestMeta.LIST_DEFAULT_FILTERS`` the model declares are layered in
        first as a baseline the request can override — see
        ``on_rest_list_default_filters``.

        Args:
            request: Django HTTP request object.
            queryset: The queryset to filter.

        Returns:
            The filtered queryset.
        """
        filters, excludes = cls.build_rest_filters(request, request.QUERY_PARAMS)
        queryset = cls.on_rest_list_default_filters(request, queryset, filters, excludes)
        cls.on_rest_list_refuse_unavailable_search(request)
        queryset = cls.on_rest_list_search(request, queryset)
        queryset = queryset.filter(**filters)
        if excludes:
            queryset = queryset.exclude(**excludes)
        return queryset

    @classmethod
    def on_rest_list_default_filters(cls, request, queryset, filters, excludes):
        """
        Apply RestMeta.LIST_DEFAULT_FILTERS as a baseline the request can override.

        The declared filters narrow a list endpoint by default — a notification
        list showing only unread rows, say. They are a baseline, not a cage:

        - A request param naming the same BASE FIELD replaces that default
          entirely. ``?is_unread=false``, ``?is_unread__not=true``,
          ``?is_unread__in=true,false`` and ``?user.id=3`` all suppress a
          default keyed on that field. Suppression is per field rather than per
          key, and covers exclusion filters as well as inclusion ones — a
          key-level check would leave an ``is_unread=True`` default sitting in
          ``filters`` while the caller's ``__not`` landed in ``excludes``, and
          AND the two into a guaranteed-empty list.
        - ``?_no_defaults=1`` drops every default for the request, for admin
          surfaces that must see the full set. Read via ``get_typed(..., bool)``
          because the raw query-param value ``"0"`` is a truthy string.

        Defaults AND onto whatever queryset the caller supplied, so the
        permission-scoped querysets ``on_rest_handle_list`` passes in keep their
        scoping — a default can only narrow a list, never widen it.

        Args:
            request: Django HTTP request object.
            queryset: The queryset to narrow.
            filters: Inclusion filters already parsed from the request.
            excludes: Exclusion filters already parsed from the request.

        Returns:
            The queryset, narrowed by whichever defaults still apply.
        """
        defaults = cls.get_rest_meta_prop("LIST_DEFAULT_FILTERS", None)
        if not defaults:
            return queryset
        if request.DATA.get_typed("_no_defaults", False, bool):
            return queryset
        named = {key.split("__")[0] for key in filters}
        named.update(key.split("__")[0] for key in excludes)
        applied = {k: v for k, v in defaults.items() if k.split("__")[0] not in named}
        if applied:
            queryset = queryset.filter(**applied)
        return queryset

    @classmethod
    def on_rest_list_refuse_unavailable_search(cls, request):
        """Refuse a targeted ``search=field:value`` on a field the guards
        remove for this viewer (#10675).

        on_rest_list_search drops such a field silently, and with every other
        term gone the search could return every row as if it had matched. Only
        a field the walk rule or the viewer check removed is refused; an
        undeclared or sensitive field is still ignored, and free-text search
        is unchanged. Runs on the REST list only, so the Assistant tools,
        which call on_rest_list_search directly, keep their own handling.
        """
        import re

        if not MOJO_REST_REFUSE_UNAVAILABLE_FILTERS:
            return
        search_query = (request.DATA.get('search', None) or "").strip()
        if not search_query:
            return
        search_fields = getattr(cls.RestMeta, 'SEARCH_FIELDS', None)
        if search_fields is None:
            search_fields = [
                field.name for field in cls._meta.get_fields()
                if field.get_internal_type() in ["CharField", "TextField"]
            ]
        # Same tokenizer as on_rest_list_search: group 3 is a field name.
        pattern = r'"([^"]+)"|(-?)(\w+):(\S+)|(-?)(\S+)'
        for match in re.findall(pattern, search_query):
            field_name = match[2]
            if not field_name or field_name not in search_fields:
                continue
            if is_sensitive_filter_path(cls, field_name):
                continue
            if (is_viewer_restricted_path(cls, field_name, request)
                    or walk_denied(cls, field_name, request, search=True)):
                raise me.ValueException(
                    f"search field '{field_name}' is not available on {cls.__name__}")

    @classmethod
    def on_rest_search_term(cls, request, term):
        """One more way a free-text search word can match a row, or None.

        ``on_rest_list_search`` ORs the returned ``Q`` into the fields a word
        is matched against: for a plain word (so AND across words still
        holds) and for a ``-word`` (so the exclusion covers it too).
        ``field:value`` searches never reach it. Return a ``Q`` that cannot
        duplicate rows, such as an ``Exists`` subquery; a join through a
        reverse relation would. The default, None, changes nothing.
        """
        return None

    @classmethod
    def on_rest_list_search(cls, request, queryset):
        """
        Search queryset based on 'search' param in the request for fields defined in 'SEARCH_FIELDS'.

        Supports advanced search syntax:
        - "bob smith" - searches for the exact phrase "bob smith"
        - bob smith - searches for records matching BOTH "bob" AND "smith" (default AND logic)
        - -excluded - exclude records containing "excluded"
        - field:value - search only in a specific field (e.g., email:john@example.com)
        - Combined: term1 term2 -excluded field:value "exact phrase"

        Note: By default, multiple unquoted terms use AND logic (all must match).
        Use quotes for exact phrase matching.

        Args:
            request: Django HTTP request object.
            queryset: The queryset to search.

        Returns:
            The filtered queryset based on the search criteria.
        """
        import re

        search_query = request.DATA.get('search', None)
        if not search_query:
            return queryset

        # Trim whitespace
        search_query = search_query.strip()
        if not search_query:
            return queryset

        search_fields = getattr(cls.RestMeta, 'SEARCH_FIELDS', None)
        if search_fields is None:
            search_fields = [
                field.name for field in cls._meta.get_fields()
                if field.get_internal_type() in ["CharField", "TextField"]
            ]

        # Same oracle as the filter path, different door. With no SEARCH_FIELDS
        # declared the fallback above is EVERY CharField/TextField, which on
        # ApiKey means token_hash and mojo_secrets — so `?search=<prefix>` (and
        # the targeted `?search=token_hash:<prefix>` form) recovers a secret by
        # icontains. An explicitly declared SEARCH_FIELDS naming a sensitive
        # column is filtered too: SENSITIVE_FIELDS wins, mirroring how
        # AGGREGATION_FIELDS cannot widen past the sensitive gate.
        # Declared SEARCH_FIELDS are the author's consent to walk (#8680).
        search_fields = [
            f for f in search_fields if not is_sensitive_filter_path(cls, f)
            and not is_viewer_restricted_path(cls, f, request)
            and not walk_denied(cls, f, request, search=True)
        ]
        if not search_fields:
            # Nothing left to match against. Returning `queryset` unchanged
            # would hand back the FULL list for a search that can match
            # nothing — the query below builds Q() per term, and `Q() & Q()` is
            # a no-op, so queryset.filter(Q()) returns everything. A search
            # that cannot match must return nothing.
            return queryset.none()

        # Parse search query to extract different term types
        # Pattern matches: quoted strings, field:value pairs, or words with optional - prefix
        pattern = r'"([^"]+)"|(-?)(\w+):(\S+)|(-?)(\S+)'
        matches = re.findall(pattern, search_query)

        search_terms = []  # Terms that must match (AND logic by default)
        excluded_terms = []  # Terms to exclude (NOT logic)
        field_searches = []  # Field-specific searches

        for match in matches:
            quoted, field_prefix, field_name, field_value, prefix, term = match

            if quoted:
                # Quoted phrase - always required (AND logic)
                search_terms.append(quoted)
            elif field_name and field_value:
                # Field-specific search (field:value)
                # Check if field exists in search_fields
                if field_name in search_fields:
                    is_excluded = field_prefix == '-'
                    field_searches.append((field_name, field_value, is_excluded))
            elif term:
                # Regular term with optional - prefix
                term = term.strip()
                if len(term) < 1:  # Skip empty terms
                    continue

                if prefix == '-':
                    excluded_terms.append(term)
                else:
                    # Default behavior: unquoted terms use AND logic
                    search_terms.append(term)

        # Build the query
        final_query = dm.Q()

        # Add search terms (AND logic - all must match)
        # Each term can match ANY of the search fields
        for term in search_terms:
            term_filter = dm.Q()
            for field in search_fields:
                term_filter |= dm.Q(**{f"{field}__icontains": term})
            extra = cls.on_rest_search_term(request, term)
            if extra is not None:
                term_filter |= extra
            final_query &= term_filter

        # Add field-specific searches
        for field_name, field_value, is_excluded in field_searches:
            field_filter = dm.Q(**{f"{field_name}__icontains": field_value})
            if is_excluded:
                final_query &= ~field_filter
            else:
                final_query &= field_filter

        # Add excluded terms (NOT logic)
        for term in excluded_terms:
            exclude_filter = dm.Q()
            for field in search_fields:
                exclude_filter |= dm.Q(**{f"{field}__icontains": term})
            extra = cls.on_rest_search_term(request, term)
            if extra is not None:
                exclude_filter |= extra
            final_query &= ~exclude_filter

        # Only apply filter if we have any search criteria
        if search_terms or excluded_terms or field_searches:
            # logger.info("search_filters", search_query, final_query)
            return queryset.filter(final_query)

        return queryset

    @classmethod
    def on_rest_list_sort(cls, request, queryset):
        """
        Apply sorting to the queryset.

        Nullable date/datetime fields always sort NULLs LAST regardless of
        direction or database backend. SQLite and MySQL otherwise place
        NULLs at the top of a descending sort (and the bottom of ascending),
        which is rarely what callers want when sorting an event log by
        ``-resolved_at`` or similar.

        Args:
            request: Django HTTP request object.
            queryset: The queryset to sort.

        Returns:
            The sorted queryset.
        """
        if not hasattr(cls, '__rest_field_names__'):
            cls.__rest_field_names__ = [f.name for f in cls._meta.get_fields()]
        sort_field = request.DATA.pop("sort", "-id")
        bare = sort_field.lstrip('-')
        if bare not in cls.__rest_field_names__:
            return queryset
        # Ordering by a secret column is a weaker but real oracle — the caller
        # learns the relative order of values they cannot read. Ignored rather
        # than rejected, matching how this method already treats an unknown
        # sort field one line above.
        if is_sensitive_filter_path(cls, bare):
            return queryset
        descending = sort_field.startswith('-')
        # A relation sorts by its own column (#8680). `sort=<fk>` would
        # otherwise order by the related model's Meta.ordering, and a reverse
        # or many-to-many relation joins rows the caller may not see; those
        # have no column here and are ignored.
        relation = _path_field(cls, bare)
        if relation is not None and relation.is_relation:
            if (not relation.concrete or relation.many_to_many
                    or not getattr(relation, "attname", None)):
                return queryset
            column = relation.attname
            return queryset.order_by(f"-{column}" if descending else column)
        field = cls.get_model_field(bare)
        if field is not None and getattr(field, "null", False) \
                and field.get_internal_type() in _DATE_FIELD_TYPES:
            expr = dm.F(bare)
            expr = expr.desc(nulls_last=True) if descending else expr.asc(nulls_last=True)
            return queryset.order_by(expr)
        return queryset.order_by(sort_field)

    @classmethod
    def return_rest_response(cls, data, flat=False):
        """
        Return the passed in data as a JSONResponse with root values of status=True and data=.

        Args:
            data: Data to include in the response.

        Returns:
            JsonResponse representing the data.
        """
        if flat:
            response_payload = data
        else:
            response_payload = {
                "status": True,
                "data": data
            }
        return JsonResponse(response_payload)

    def on_rest_created(self):
        """
        Handle the creation of an object.

        Args:
            request: Django HTTP request object.

        Returns:
            None
        """
        # Perform any additional actions after object creation
        pass

    def on_rest_pre_save(self, changed_fields, created):
        """
        Handle the pre-save of an object.

        Args:
            created: Boolean indicating whether the object is being created.
            changed_fields: Dictionary of fields that have changed.
        Returns:
            None
        """
        # Perform any additional actions before object save
        pass

    def on_rest_saved(self, changed_fields, created):
        """
        Handle the saving of an object.

        Args:
            created: Boolean indicating whether the object is being created.
            changed_fields: Dictionary of fields that have changed.
        Returns:
            None
        """
        # Perform any additional actions after object creation
        pass

    def on_rest_response(self, request, graph="default"):
        """
        Handle the response after a REST request.

        Args:
            request: Django HTTP request object.
            graph: String representing the graph to use for serialization.

        Returns:
            JsonResponse representing the object.
        """
        return self.on_rest_get(request, graph=graph)

    def on_rest_get(self, request, graph="default"):
        """
        Handle the retrieval of a single object.

        Args:
            request: Django HTTP request object.

        Returns:
            JsonResponse representing the object.
        """
        graph = self.rest_resolve_request_graph(request, graph, instance=self)
        # Use serializer manager for optimal performance
        manager = get_serializer_manager()
        serializer = manager.get_serializer(self, graph=graph)
        return serializer.to_response(request)

    def _set_field_change(self, key, old_value=None, new_value=None):
        if not hasattr(self, "__changed_fields__"):
            self.__changed_fields__ = objict.objict()
        if old_value != new_value:
            self.__changed_fields__[key] = old_value

    def has_field_changed(self, key):
        return key in self.__changed_fields__

    def has_changed(self):
        return bool(self.__changed_fields__)

    def get_changes(self, data):
        changes = {}
        for key, value in self.__changed_fields__.items():
            if "password" in key or "key" in key:
                changes[key] = "*** -> ***"
            else:
                changes[key] = f"{value} -> {data.get(key, None)}"
        return changes

    def _rest_save_disposition(self, key, value, no_save_fields, post_save_actions):
        """How the REST save loop treats one body key: "skip", "action" (a
        POST_SAVE_ACTION run after the save) or "field" (on_rest_save_field).
        Shared by the loop and _rest_refuse_unsettable_keys so they agree."""
        # Skip fields that shouldn't be saved
        if key in no_save_fields:
            return "skip"
        # A foreign key answers to two names, `user` and its column
        # `user_id`. get_model_field resolves either and the related save
        # assigns the field itself, so a list that blocks one name blocks
        # both: otherwise `{"user_id": 7}` re-owns a row whose `user` is
        # declared unwritable.
        aliased = self.get_model_field(key)
        if aliased is not None and (
                aliased.name in no_save_fields
                or getattr(aliased, "attname", None) in no_save_fields):
            return "skip"
        if key in post_save_actions:
            return "action"
        if self._rest_transport_noop(key, value):
            return "skip"
        return "field"

    def _rest_refuse_unsettable_keys(self, data_dict, no_save_fields, post_save_actions):
        """Refuse, with a 400 naming the key, any body key whose `set_<key>`
        cannot take the one value on_rest_save_field passes it (#7478).

        Several models define a two-argument `set_<name>(key, value)` helper
        (`set_secret`, `set_protected_metadata`, `set_twilio_credentials`, ...).
        Called with one value it raised TypeError, a 500, after earlier keys in
        the body were already applied. Binding the signature is exact: only a
        call that would raise TypeError is refused, and a TypeError raised
        inside a valid setter is not hidden. A setter whose signature cannot
        be inspected keeps today's behaviour.
        """
        import inspect
        for key, value in data_dict.items():
            if not isinstance(key, str):
                continue
            setter = getattr(self, f"set_{key}", None)
            if not callable(setter):
                continue
            if self._rest_save_disposition(
                    key, value, no_save_fields, post_save_actions) != "field":
                continue
            try:
                signature = inspect.signature(setter)
            except (TypeError, ValueError):
                continue
            try:
                signature.bind(value)
            except TypeError:
                raise me.ValueException(f"'{key}' cannot be saved here") from None

    def on_rest_save(self, request, data_dict):
        """
        Create a model instance from a dictionary.

        Args:
            request: Django HTTP request object.
            data_dict: Dictionary containing the data to save.

        Returns:
            None
        """
        self.__changed_fields__ = objict.objict()
        # Get fields that should not be saved
        no_save_fields = self.get_no_save_fields()
        post_save_actions = self.get_rest_meta_prop("POST_SAVE_ACTIONS", ['action'])
        post_save_data = {}
        field_data = {}
        action_resp = None  # an action may have a specific response
        actions_only = True  # track if request contains only post_save_actions (no real field data)
        # The field loop runs an FK-attach VIEW check per related field, and
        # _evaluate_permission re-binds request.group to the TARGET row's owning
        # tenant as a side effect — including to None when that row has no
        # tenant. The create-time auto-stamp below reads request.group, so
        # without this snapshot attaching a tenant-less FK would silently create
        # the new row with no group instead of the caller's. Same restore
        # on_rest_handle_batch already does between rows.
        _caller_group = getattr(request, "group", None)
        # The same FK-attach VIEW check can also downgrade the caller's
        # RESPONSE graph: Group.check_view_permission's any-member fallthrough
        # sets request.DATA["graph"] = "basic" to limit what a plain member
        # sees of that GROUP. That is about the related row, never about the
        # row being saved, yet on_rest_get serializes the saved row with
        # request.DATA["graph"] — so a member saving any model that carries a
        # `group` FK and defines its own `basic` graph got the slim graph back
        # (the pre-flight in on_rest_handle_save already resolved the caller's
        # real graph). Snapshot it and restore it with request.group.
        _request_data = getattr(request, "DATA", None)
        _caller_graph = (_request_data.get("graph", _GRAPH_UNSET)
                         if hasattr(_request_data, "get") else _GRAPH_UNSET)
        # Iterate a snapshot — perm checks (e.g. Group.check_view_permission)
        # legitimately mutate request.DATA mid-save (graph downgrade etc.), so a
        # live view trips CPython's dict-mutation guard.
        # Refuse a key whose set_<key> needs more than one value before any
        # key is applied (#7478), so a bad body changes nothing.
        self._rest_refuse_unsettable_keys(data_dict, no_save_fields, post_save_actions)
        for key, value in list(data_dict.items()):
            disposition = self._rest_save_disposition(
                key, value, no_save_fields, post_save_actions)
            if disposition == "skip":
                continue
            if disposition == "action":
                post_save_data[key] = value
                continue
            actions_only = False
            field_data[key] = value
            # Related-model permission evaluation may bind request.group to the
            # candidate's tenant (including None). Restore after EVERY field,
            # including exception paths, so one relation cannot influence a
            # later relation, inline upload, validator, or the caller after a
            # failed save.
            try:
                self.on_rest_save_field(key, value, request)
            finally:
                request.group = _caller_group
                _restore_request_graph(request, _caller_graph)

        created = self.pk is None
        if not actions_only or created:
            if created:
                owner_field = self.get_rest_meta_prop("CREATED_BY_OWNER_FIELD", "user")
                if self.get_model_field(owner_field):
                    # Resolve the actor to stamp. request.acting_user is the
                    # member an ApiKey acts as (account.ApiKey.user) and wins
                    # when present, in BOTH key modes — attributing a key's
                    # writes to a real member is the point of the link, and it
                    # is independent of whether the key also assumes that
                    # member's authority.
                    #
                    # The actor resolution is load-bearing, not defensive: this
                    # used to stamp request.user unconditionally, so an api-key
                    # create of any model with a user FK assigned an ApiKey to
                    # it and Django raised
                    # ValueError: Cannot assign "<ApiKey>" ... must be a "User"
                    # instance — a 500. _resolve_stamp_actor returns None for
                    # any non-model identity — ApiKey, ANONYMOUS_USER, the
                    # system pseudo-user — leaving the field null, which is
                    # what the per-app shims did by hand (phonehub/rest/sms.py).
                    #
                    # Only auto-stamp when the body did not provide a value.
                    # Mirrors the "group" behavior directly below: body wins.
                    # Models that want strict self-ownership must opt out with
                    # CREATED_BY_OWNER_FIELD = None and re-stamp in on_rest_pre_save.
                    actor = _resolve_stamp_actor(request)
                    if actor is not None and getattr(self, owner_field, None) is None:
                        setattr(self, owner_field, actor)
                if request.group:
                    # Auto-assign the group-scoping FK on create when the body
                    # omitted it (body wins), mirroring the historical `group`
                    # behavior. Honors a RestMeta.GROUP_FIELD that names a
                    # DIRECT FK; a related path (e.g. "agent__project") has no
                    # local field to assign — its tenant is derived from the
                    # FK the body provides.
                    gf = self.get_rest_meta_prop("GROUP_FIELD", None)
                    if gf and "__" not in gf and self.get_model_field(gf):
                        if getattr(self, gf, None) is None:
                            setattr(self, gf, request.group)
                    elif self.get_model_field("group"):
                        if getattr(self, "group", None) is None:
                            self.group = request.group
            else:
                owner_field = self.get_rest_meta_prop("UPDATED_BY_OWNER_FIELD", "modified_by")
                if self.get_model_field(owner_field):
                    # Same resolution as the create branch above: prefer the
                    # member an ApiKey acts as, and never assign a non-User.
                    # Without the type guard an api-key UPDATE of any model with
                    # a modified_by FK raises the same ValueError the create
                    # branch used to — and reference-mode attribution, the
                    # whole point of ApiKey.user, would be missing on updates.
                    #
                    # No "already set" guard here, unlike create: "who last
                    # modified" is an actor fact, so it overwrites on every
                    # update. That is also why an unresolvable actor MUST leave
                    # the field alone rather than clear it.
                    actor = _resolve_stamp_actor(request)
                    if actor is not None:
                        setattr(self, owner_field, actor)
            self.on_rest_pre_save(self.__changed_fields__, created)
            if "files" in data_dict:
                self.on_rest_save_files(data_dict["files"])
            try:
                self.atomic_save()
            except (DataError, IntegrityError, TypeError, ValueError, ValidationError) as err:
                self._refuse_misfit(err, request, field_data)
                raise
            self.on_rest_saved(self.__changed_fields__, created)
        for key, value in post_save_data.items():
            # post save fields can only be called via on_action_
            handler = getattr(self, f'on_action_{key}', None)
            if callable(handler):
                action_resp = handler(value)

        if self.get_rest_meta_prop("LOG_CHANGES", False) and self.has_changed():
            self.log(kind="model:changed", log=self.get_changes(data_dict))
        return action_resp

    def _refuse_misfit(self, err, request, field_data):
        """Answer 400, naming the field, for text or a number the caller sent
        that its column has no room for, or a value that is no number at all.
        Returns when that is not why the save failed.

        Asked only once the save has failed: a setter, on_rest_pre_save or
        save() may shorten the text, or cap or convert the number, and that
        still saves. The value must have come with the request and still not fit
        on the row. Any other misfit was written by our own code, so the caller
        re-raises it.
        """
        state = getattr(err.__cause__, "sqlstate", None)
        # Django itself refuses what is no number, before the database sees it.
        reason_for = (_MISFIT_REASONS.get(state) if isinstance(err, (DataError, IntegrityError))
                      else _no_number_reason)
        if reason_for is None:
            return
        data = getattr(request, "DATA", None)
        for key, value in field_data.items():
            field = self.get_model_field(key)
            reason = reason_for(field, value)
            if reason is None or reason_for(field, getattr(self, key, None)) is None:
                continue
            # Long text is the caller's wherever it stands in the request; a
            # number, which may be as small as -1, only under the same name.
            if (_is_within(data, value) if state == "22001" else _was_sent(data, (key,), value)):
                raise me.ValueException(f"{key} {reason}") from None

    def on_rest_save_field(self, key, value, request):
        # First check for custom setter method
        set_field_method = getattr(self, f'set_{key}', None)
        if callable(set_field_method):
            if self.has_field(key):
                old_value = getattr(self, key, None)
                set_field_method(value)
                new_value = getattr(self, key, None)
                self._set_field_change(key, old_value, new_value)
            else:
                set_field_method(value)
            return

        # Check if this is a model field
        field = self.get_model_field(key)
        if field is None:
            return
        if _is_not_finite_for(field, value) and _is_within(getattr(request, "DATA", None), value):
            # A float column would store it, and then no read of the row is JSON.
            raise me.ValueException(f"{key} must be a finite number")
        if field.is_relation:
            self.on_rest_save_related_field(field, value, request)
        elif field.get_internal_type() == "JSONField":
            self.on_rest_update_jsonfield(key, value, request)
        else:
            if field.get_internal_type() == "BooleanField":
                if isinstance(value, str):
                    value = value.lower() in ("true", "1")
                elif isinstance(value, int):
                    value = bool(value)
                else:
                    value = bool(value)
            elif value == "" and field.null:
                value = None
            elif value is not None:
                if field.get_internal_type() in ["DateTimeField", "DateField"]:
                    if not isinstance(value, (datetime.datetime, datetime.date)):
                        try:
                            value = dates.parse_datetime(value)
                        except (TypeError, ValueError, OverflowError, OSError):
                            # No date at all, or one past the range of a date.
                            if not _is_within(getattr(request, "DATA", None), value):
                                raise
                            raise me.ValueException(f"{key} is not a valid date") from None
                elif value == "" and field.get_internal_type() in ["IntegerField", "FloatField", "BigIntegerField"]:
                    value = 0
            self._set_field_change(key, getattr(self, key, None), value)
            setattr(self, key, value)

    def on_rest_save_files(self, files):
        for name, file in files.items():
            self.on_rest_save_file(name, file)

    def on_rest_save_file(self, name, file):
        # Implement file saving logic here
        # self.debug("Finding file for field: %s", name)
        field = self.get_model_field(name)
        if field is None:
            return
        # self.debug("Saving file for field: %s", name)
        if field.related_model and hasattr(field.related_model, "create_from_file"):
            # self.debug("Found file for field: %s", name)
            related_model = field.related_model
            instance = related_model.create_from_file(file, name)
            setattr(self, name, instance)

    def on_rest_save_and_respond(self, request):
        resp = self.on_rest_save(request, request.DATA)
        if resp is None:
            return self.on_rest_get(request)
        return JsonResponse(resp)

    @classmethod
    def _report_batch_row_denied(cls, request, instance, index, branch):
        """
        Emit a `batch_row_denied` incident when a batch row is dropped because
        the requester fails the per-row permission check in
        on_rest_handle_batch. Mirrors _report_fk_attach_denied: the check
        itself is the event-free boolean rest_check_permission, so the audit
        event is emitted here.
        """
        try:
            cls.class_report_incident_for_user(
                details=f"Batch row denied: index {index} on {cls.__name__}",
                event_type="batch_row_denied",
                level=2,
                request=request,
                branch=branch,
                index=index,
                instance_id=getattr(instance, "pk", None),
                model_name=cls.__name__,
                request_path=getattr(request, "path", None),
            )
        except Exception:
            # Audit reporting must never block a save flow.
            pass

    @classmethod
    def _report_batch_row_feature_disabled(cls, request, instance, index, branch):
        """
        Emit a `feature_disabled` incident when a batch row is dropped because
        the row's verb is hard-disabled by a RestMeta flag (CAN_UPDATE for
        update rows, CAN_CREATE for create rows) in on_rest_handle_batch. Uses
        the same event category as the single-instance feature gates so the
        block reads as policy, not a per-user permission shortfall; the branch
        (`batch_can_update_false`/`batch_can_create_false`) marks the batch
        origin.
        """
        try:
            cls.class_report_incident_for_user(
                details=f"Batch row feature-disabled: index {index} on {cls.__name__}",
                event_type="feature_disabled",
                level=2,
                request=request,
                branch=branch,
                index=index,
                instance_id=getattr(instance, "pk", None),
                model_name=cls.__name__,
                request_path=getattr(request, "path", None),
            )
        except Exception:
            # Audit reporting must never block a save flow.
            pass

    def _report_fk_attach_denied(self, field, related_instance, request, branch):
        """
        Emit an `fk_attach_denied` incident when an FK assignment is silently
        skipped because the requester lacks VIEW_PERMS on the related model.
        Replaces the previous side-effect reporting that lived inside
        rest_check_permission.
        """
        try:
            self.__class__.class_report_incident_for_user(
                details=f"FK attach denied: {field.name} on {self.__class__.__name__}",
                event_type="fk_attach_denied",
                level=2,
                request=request,
                branch=branch,
                field_name=field.name,
                related_model=field.related_model.__name__,
                related_id=getattr(related_instance, "id", None),
                model_name=self.__class__.__name__,
                request_path=getattr(request, "path", None),
            )
        except Exception:
            # Audit reporting must never block a save flow.
            pass

    def _get_related_by_id(self, field, pk, field_value, request):
        """The record `pk` names for a relation, or a 400 naming the field when
        there is none. `field_value` is the id as it was sent: an id that did
        not come with the request is our own mistake and stays unhandled.
        """
        try:
            return field.related_model.objects.get(pk=pk)
        except field.related_model.DoesNotExist:
            names = (field.name, getattr(field, "attname", field.name))
            if not _was_sent(getattr(request, "DATA", None), names, field_value):
                raise
        raise me.ValueException(f"{field.name} is not the id of an existing record")

    def on_rest_save_related_field(self, field, field_value, request):
        # Explicit null always means detach. This must precede custom-related
        # dispatch: File's legacy hook accepts only strings/integers and used
        # to turn `avatar: null` into a successful no-op.
        if field_value is None:
            old_value = getattr(self, field.name, None)
            self._set_field_change(field.name, old_value, None)
            setattr(self, field.name, None)
            return
        candidate_resolver = getattr(
            field.related_model, "resolve_rest_related_candidate", None)
        if callable(candidate_resolver):
            current_instance = getattr(self, field.name)
            candidate = candidate_resolver(
                self, field.name, field_value, current_instance, request)
            self._set_field_change(field.name, current_instance, candidate)
            setattr(self, field.name, candidate)
            return
        if isinstance(field_value, dict):
            # we want to check if we have an existing field and if so we will update it after security
            try:
                related_instance = getattr(self, field.name)
            except ObjectDoesNotExist:
                # A reverse one-to-one with no row raises rather than returning
                # None. Refuse with a 400 naming the field; nothing is saved
                # (item #8184). Any other missing-object error is unchanged.
                if isinstance(field, dm.OneToOneRel):
                    raise me.ValueException(f"{field.name} has no record to update")
                raise
            if related_instance is None:
                # skip None fields for now
                # FUTURE look at creating a new instance
                return
            if hasattr(field.related_model, "rest_check_permission"):
                if field.related_model.rest_check_permission(request, ["SAVE_PERMS", "VIEW_PERMS"], related_instance):
                    related_instance.on_rest_save(request, field_value)
                else:
                    self._report_fk_attach_denied(field, related_instance, request, branch="related_dict_save")
            return
        if hasattr(field.related_model, "on_rest_related_save"):
            related_instance = getattr(self, field.name)
            # Attach-by-id must clear the related model's VIEW_PERMS on the
            # target instance, exactly like the scalar-pk branch below. A custom
            # on_rest_related_save (e.g. fileman.File) otherwise attaches ANY
            # record by id with no permission check — a cross-user/cross-tenant
            # FK-attach hole. Gate on `isinstance(int)` ALONE, matching the exact
            # condition of the branch this guards (File.on_rest_related_save's
            # `elif isinstance(field_value, int)`): a `> 0` guard here would let
            # id 0 / False (bool is an int subclass, coerced to pk 0) skip the
            # gate yet still reach that ungated fetch-and-attach. String payloads
            # (base64 / data URLs) are an inline CREATE the caller implicitly
            # owns — not an "attach existing" — so they skip this gate.
            # NO_FK_VIEW_CHECK_FIELDS exempts a field just as for the scalar-pk
            # branch below.
            if isinstance(field_value, int):
                no_fk_check = self.get_rest_meta_prop("NO_FK_VIEW_CHECK_FIELDS", [])
                if field.name not in no_fk_check and hasattr(field.related_model, "rest_check_permission"):
                    target = self._get_related_by_id(field, field_value, field_value, request)
                    if not field.related_model.rest_check_permission(request, "VIEW_PERMS", target):
                        self._report_fk_attach_denied(field, target, request, branch="related_save_pk_assign")
                        return
            field.related_model.on_rest_related_save(self, field.name, field_value, related_instance)
        elif isinstance(field_value, int) or (isinstance(field_value, str)):
            # self.debug(f"Related Model: {field.related_model.__name__}, Field Value: {field_value}")
            # A blank string FK ("" or whitespace) means "not provided" — coerce
            # it to None instead of letting int("") raise ValueError. The falsy
            # check below was always meant to map "" → None (see its comment),
            # but the int() ran first and crashed before it could fire.
            if isinstance(field_value, str) and not field_value.strip():
                old_value = getattr(self, field.name, None)
                self._set_field_change(field.name, old_value, None)
                setattr(self, field.name, None)
                return
            sent_value = field_value
            field_value = int(field_value)
            if not bool(field_value):
                # None, 0 will set it to None
                # logger.info(f"Setting field {field.name} to None")
                old_value = getattr(self, field.name, None)
                self._set_field_change(field.name, old_value, None)
                setattr(self, field.name, None)
                return
            if field.related_model == type(self) and self.pk == field_value:
                self.debug("Skipping self-reference")
                return
            related_instance = self._get_related_by_id(field, field_value, sent_value, request)
            # Gate the assignment by VIEW_PERMS on the related instance —
            # otherwise a user with SAVE_PERMS on this model could attach FKs
            # to records they cannot otherwise see. Mirrors the dict-value
            # branch's perm check above. Silent skip on denial, with an
            # explicit `fk_attach_denied` incident event so the audit trail
            # survives now that rest_check_permission is event-free.
            #
            # Models can exempt specific FK fields from this check by listing
            # them in RestMeta.NO_FK_VIEW_CHECK_FIELDS — use this when the
            # model's own on_rest_pre_save already enforces field-level access
            # (e.g. User.org is guarded by MANAGE_USERS_ONLY_FIELDS).
            no_fk_check = self.get_rest_meta_prop("NO_FK_VIEW_CHECK_FIELDS", [])
            if field.name not in no_fk_check and hasattr(field.related_model, "rest_check_permission"):
                if not field.related_model.rest_check_permission(
                    request, "VIEW_PERMS", related_instance,
                ):
                    self._report_fk_attach_denied(field, related_instance, request, branch="related_pk_assign")
                    return
            old_value = getattr(self, field.name, None)
            self._set_field_change(field.name, old_value, related_instance)
            setattr(self, field.name, related_instance)

    def on_rest_update_jsonfield(self, field_name, field_value, request=None):
        """Update a JSONField via merge or replace.

        By default, dicts are merged into the existing value (partial updates).
        Full replace happens when:
        - The field is listed in RestMeta.JSON_REPLACE_FIELDS, OR
        - The incoming dict contains "__replace": true (stripped before saving)

        The "protected" root key is guarded on every path — merge, replace, and
        non-dict overwrite — whether the incoming value carries it (as "protected"
        or as a dotted "protected.x" key) or an existing one would be clobbered.
        """
        # parse JSON strings into dicts/lists (e.g. form submissions send strings)
        if isinstance(field_value, str):
            try:
                field_value = json.loads(field_value)
            except RecursionError:
                if not sent_too_deep(getattr(request, "DATA", None)):
                    raise
                raise me.ValueException(TOO_DEEP_REFUSED) from None
            except (json.JSONDecodeError, ValueError):
                pass
            # JSON sent as text hides a NUL or a lone surrogate as an escape
            # until it is parsed.
            reason = unstorable_reason(field_value)
            if reason:
                raise me.ValueException(reason)
        # A model may have unpacked the text itself, so this judges any value.
        # No read of the row would work once it is saved.
        if is_too_deep(field_value) and sent_too_deep(getattr(request, "DATA", None)):
            raise me.ValueException(TOO_DEEP_REFUSED)
        existing_value = getattr(self, field_name, {}) or {}
        if isinstance(field_value, dict) and isinstance(existing_value, dict):
            # Check for replace mode: RestMeta.JSON_REPLACE_FIELDS or __replace signal
            replace_fields = self.get_rest_meta_prop("JSON_REPLACE_FIELDS", [])
            should_replace = field_name in replace_fields or field_value.pop("__replace", False)

            # guard the "protected" root key — only superuser or users with PROTECTED_JSON_PERMS
            # can modify it; a merge touches it only when the incoming dict carries it, but a
            # replace also clobbers any existing protected subtree
            # A dotted key ("protected.x") is a path into "protected" once the
            # existing value is an objict, whose item assignment follows dots.
            dotted = _dotted_protected_keys(field_value)
            touches_protected = "protected" in field_value or bool(dotted) or \
                (should_replace and "protected" in existing_value)
            if touches_protected:
                if not self._can_edit_protected_json(request):
                    raise me.PermissionDeniedException("Permission denied: cannot modify protected metadata")
                # always audit protected metadata changes regardless of LOG_CHANGES/LOG_META_CHANGES
                username = getattr(getattr(request, "user", None), "username", "unknown")
                incoming_prot = field_value.get("protected")
                existing_prot = existing_value.get("protected")
                if isinstance(incoming_prot, (dict, type(None))) and isinstance(existing_prot, (dict, type(None))):
                    # a replace drops unsent keys; merging an explicit null wipes the whole subtree
                    wipes_existing = should_replace or ("protected" in field_value and incoming_prot is None)
                    incoming_prot = incoming_prot or {}
                    existing_prot = existing_prot or {}
                    keys = set(incoming_prot) | (set(existing_prot) if wipes_existing else set())
                    changed_keys = sorted(k for k in keys if incoming_prot.get(k) != existing_prot.get(k))
                else:
                    changed_keys = ["*"]
                changed_keys = changed_keys + dotted
                self.model_logit(request, f"{username} modified {field_name}.protected keys: {', '.join(changed_keys)} on pk={self.pk}", kind="meta:protected_changed")

            if should_replace:
                setattr(self, field_name, field_value)
            else:
                merged_value = objict.merge_dicts(existing_value, field_value)
                setattr(self, field_name, merged_value)
            # log all jsonfield key changes if enabled
            if self.get_rest_meta_prop("LOG_META_CHANGES", False):
                changed_keys = [k for k, v in field_value.items() if v != existing_value.get(k)]
                if changed_keys:
                    username = getattr(getattr(request, "user", None), "username", "unknown")
                    self.model_logit(request, f"{username} modified {field_name} keys: {', '.join(changed_keys)} on pk={self.pk}", kind="meta:changed")
        else:
            # wholesale overwrite with/of a non-dict can also create or clobber "protected"
            if (isinstance(existing_value, dict) and "protected" in existing_value) or \
                    (isinstance(field_value, dict) and (
                        "protected" in field_value or _dotted_protected_keys(field_value))):
                if not self._can_edit_protected_json(request):
                    raise me.PermissionDeniedException("Permission denied: cannot modify protected metadata")
                username = getattr(getattr(request, "user", None), "username", "unknown")
                self.model_logit(request, f"{username} modified {field_name}.protected keys: * on pk={self.pk}", kind="meta:protected_changed")
            setattr(self, field_name, field_value)

    def _can_edit_protected_json(self, request):
        """returns True if the request user can modify the 'protected' key in any JSONField"""
        if request is None:
            return False
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return False
        # A key or group token acting as a member would read that member's
        # global list, or their superuser flag; neither is the credential's
        # authority (#6363). A key in reference mode reads its own list below.
        if is_override_user_session(request):
            return False
        # request.user may be an ApiKey (no is_superuser attribute)
        if getattr(user, "is_superuser", False):
            return True
        perms = self.get_rest_meta_prop("PROTECTED_JSON_PERMS", [])
        if perms:
            return user.has_permission(perms)
        return False

    def jsonfield_as_objict(self, field_name):
        existing_value = getattr(self, field_name, {})
        if not isinstance(existing_value, objict.objict):
            existing_value = objict.objict.fromdict(existing_value)
            setattr(self, field_name, existing_value)
        return existing_value

    def on_rest_pre_delete(self):
        """
        Handle the pre-deletion of an object.

        Args:
            request: Django HTTP request object.

        Returns:
            JsonResponse representing the result of the pre-delete operation.
        """
        pass

    def on_rest_delete(self, request):
        """
        Handle the deletion of an object.

        Args:
            request: Django HTTP request object.

        Returns:
            JsonResponse representing the result of the delete operation.
        """
        try:
            self.on_rest_pre_delete()
            with transaction.atomic():
                self.delete()
            return JsonResponse({"status": "deleted"}, status=200)
        except Exception as e:
            return JsonResponse({"error": str(e)}, status=400)

    def to_dict(self, graph="default"):
        # Use serializer manager for optimal performance
        manager = get_serializer_manager()
        return manager.serialize(self, graph=graph)

    @classmethod
    def to_csv(cls, queryset, format="csv", timezone=None):
        # Use serializer manager for optimal performance
        manager = get_serializer_manager()
        format_key = format.split("_")[0]
        serializer = manager.get_format_serializer(format_key)
        formats = cls.get_rest_meta_prop("FORMATS")
        localize = None
        if formats is not None and format in formats:
            fields = formats[format]
        else:
            graph_obj = cls.get_rest_meta_graph(["basic", "default"])
            if not graph_obj or not graph_obj.get("fields"):
                raise me.ValueException("No valid graph found")
            fields = graph_obj.get("fields")
            # Get localize config from graph if available
            localize = graph_obj.get("localize")
        # Check if localize is defined in FORMATS_LOCALIZE
        formats_localize = cls.get_rest_meta_prop("FORMATS_LOCALIZE")
        if formats_localize and format in formats_localize:
            localize = formats_localize[format]
        return serializer.serialize_queryset(
            queryset,
            fields=fields,
            localize=localize,
            timezone=timezone,
            raw_data=True
        )

    @classmethod
    def queryset_to_dict(cls, qset, graph="default"):
        # Use serializer manager for optimal performance
        manager = get_serializer_manager()
        return manager.serialize(qset, graph=graph, many=True)

    def save_now(self):
        self.save()
        transaction.commit()

    def atomic_save(self):
        return self.save_now()

    def report_incident(self, details, event_type="info", level=1, request=None, scope=None, **context):
        """
        Instance-level audit/event reporting. Automatically includes model+id
        and stamps ``group`` from ``self.group`` when the model exposes that
        relationship — instance group beats request group, matching the
        precedence documented in mojo/apps/incident/reporter.py.
        Caller-supplied ``group=`` (including explicit ``None``) wins.
        """
        context = dict(context)
        context.setdefault("model_name", self.__class__.get_model_string())
        if hasattr(self, 'id') and self.id is not None:
            context.setdefault("model_id", self.id)
        if "group" not in context:
            instance_group = getattr(self, "group", None)
            try:
                from mojo.apps.account.models import Group
                if isinstance(instance_group, Group):
                    context["group"] = instance_group
            except Exception:
                pass
        return self.__class__.class_report_incident(
            details, event_type=event_type, level=level, request=request, scope=scope, **context
        )

    @classmethod
    def class_report_incident_for_user(cls, details, event_type="info", level=1, request=None, scope=None, **context):
        """
        Class-level audit/event reporting for a specific user.

        Auto-stamps ``group`` from ``request.group`` when the request
        carries one and the caller did not supply ``group=`` explicitly.
        Caller-supplied ``group=`` (including ``None``) always wins.

        details: Human description.
        event_type: Category/kind (e.g. "permission_denied", "security_alert").
        level: Numeric severity.
        request: Optional HTTP request or actor.
        **context: Any additional context.
        """
        if request is None:
            request = ACTIVE_REQUEST.get()
        if "group" not in context and request is not None:
            req_group = getattr(request, "group", None)
            try:
                from mojo.apps.account.models import Group
                if isinstance(req_group, Group):
                    context["group"] = req_group
            except Exception:
                pass
        if request and request.user.is_authenticated:
            return request.user.report_incident(details, event_type=event_type, level=level, request=request, scope=scope, **context)
        return cls.class_report_incident(details, event_type=event_type, level=level, request=request, scope=scope, **context)

    @classmethod
    def class_report_incident(cls, details, event_type="info", level=1, request=None, scope=None, **context):
        """
        Class-level audit/event reporting. Auto-stamps ``group`` from
        ``request.group`` when the request carries one and the caller
        did not supply ``group=`` explicitly.

        details: Human description.
        event_type: Category/kind (e.g. "permission_denied", "security_alert").
        level: Numeric severity.
        request: Optional HTTP request or actor.
        **context: Any additional context.
        """
        from mojo.apps import incident
        context = dict(context)
        context.setdefault("model_name", cls.__name__)
        if request is None:
            request = ACTIVE_REQUEST.get()
        if "group" not in context and request is not None:
            req_group = getattr(request, "group", None)
            try:
                from mojo.apps.account.models import Group
                if isinstance(req_group, Group):
                    context["group"] = req_group
            except Exception:
                pass
        if scope is None:
            if hasattr(cls, "_meta"):
                scope = cls._meta.app_config.label
            else:
                scope = "global"
        # Returned, not discarded: the 500 error page shows the incident id as
        # its reference, and this is the only place that knows it. Callers that
        # ignore the return value are unaffected — this used to return None.
        return incident.report_event(
            details,
            title=details[:80],
            category=event_type,
            scope=scope,
            level=level,
            request=request,
            **context
        )

    def log(self, log="", kind="model_log", level="info", **kwargs):
        if "gid" not in kwargs:
            group_id = getattr(self, "group_id", None)
            if group_id:
                kwargs["gid"] = group_id
        return self.class_logit(ACTIVE_REQUEST.get(), log, kind, self.id, level, **kwargs)

    def model_logit(self, request, log, kind="model_log", level="info", **kwargs):
        return self.class_logit(request, log, kind, self.id, level, **kwargs)

    @classmethod
    def debug(cls, log, *args):
        return logger.info(log, *args)

    @classmethod
    def get_model_string(cls):
        return f"{ cls._meta.app_label.lower()}.{cls.__name__}"

    @classmethod
    def class_logit(cls, request, log, kind="cls_log", model_id=0, level="info", **kwargs):
        from mojo.apps.logit.models import Log
        return Log.logit(request, log, kind, cls.get_model_string(), model_id, level, **kwargs)

    @classmethod
    def get_model_field(cls, field_name):
        """
        Get a model field by name.
        """
        try:
            return cls._meta.get_field(field_name)
        except Exception:
            return None

    @classmethod
    def has_field(cls, field_name):
        return cls.get_model_field(field_name) is not None

    @classmethod
    def _instance_group(cls, instance):
        """Resolve the owning Group for an instance, GROUP_FIELD or direct FK.

        The single answer to "which tenant does this row belong to?". Both seams
        in `_evaluate_permission` — the ApiKey pre-gate and the `request.group`
        re-bind — go through here so they cannot drift apart.

        Returns None when the row has no owning tenant, which is a real answer
        and not an absence of one: callers MUST treat None as "no group" and
        fall through to the flat user/superuser check. They must NOT skip the
        re-bind and leave a caller-supplied ?group= standing — that was the
        GROUP_FIELD branch's bug (maestro item 953), and it let a GroupMember
        grant in an unrelated tenant authorize a read of a null-tenant row.
        """
        group_field = cls.get_rest_meta_prop("GROUP_FIELD", None)
        if group_field:
            return cls._resolve_group_from_instance(instance, group_field)
        return getattr(instance, "group", None)

    @classmethod
    def _resolve_group_from_instance(cls, instance, group_field):
        """Resolve the owning Group for an instance given a GROUP_FIELD name.

        ``group_field`` may be a Django related path (e.g. "original_file__group"
        or "agent__project"); each hop is traversed with getattr, returning None
        if any link along the path is null. A plain field name (e.g. "group" or
        "project") is a single getattr. Used by the permission layer to scope
        detail access to the row's true tenant regardless of the FK's name.
        """
        if not instance or not group_field:
            return None
        obj = instance
        for part in group_field.split("__"):
            if obj is None:
                return None
            obj = getattr(obj, part, None)
        return obj
