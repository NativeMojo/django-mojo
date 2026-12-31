"""
A database with no free connection answers 503 with ``Retry-After`` (maestro
item #8776).

A pool timeout used to escape the login check and the dispatcher as Django's
bare HTML 500, and inside a view it filed an incident, which is one more write
to a full database. These tests drive the real middleware and dispatcher in
process and check that every other error keeps its old answer.
"""
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

from objict import objict
from testit import helpers as th
from testit.helpers import assert_eq, assert_true

TESTIT_TIER = "bug"

PREFIX = "busy8776"
ROUTE = "test8776__busy"
BROWSER = "text/html,application/xhtml+xml,*/*;q=0.8"
BUSY_BODY = {"error": "Service is busy, retry shortly", "code": 503,
             "status": False, "retry_after": 3}


def _pool_timeout():
    """Django's OperationalError caused by a pool timeout, as a view sees it."""
    from django.db import utils
    from psycopg_pool import PoolTimeout

    try:
        try:
            raise PoolTimeout("couldn't get a connection after 5.00 sec")
        except PoolTimeout as err:
            raise utils.OperationalError(str(err)) from err
    except utils.OperationalError as err:
        return err


def _request(accept="application/json", **extra):
    data = objict(extra.pop("DATA", {}))
    return objict(
        META={"HTTP_ACCEPT": accept, **extra.pop("META", {})}, DATA=data,
        QUERY_PARAMS=objict(), method="GET", path="/api/test8776", ip="127.0.0.1",
        user=objict(is_authenticated=False, id=None), group=None, bearer=None,
        api_key=None, **extra)


def _authenticate(error, accept="application/json"):
    """Run the auth middleware with a bearer handler that raises ``error``."""
    from mojo.middleware import auth

    def handler(token, request=None):
        raise error

    with mock.patch.dict(auth.AUTH_BEARER_HANDLERS_CACHE, {PREFIX: handler}):
        return auth.AuthenticationMiddleware(lambda request: None).process_request(
            _request(accept, META={"HTTP_AUTHORIZATION": f"{PREFIX} token"}))


def _dispatch(view, **request):
    """Dispatch to ``view`` through the route table that ``@md`` fills."""
    from mojo.decorators import http

    with mock.patch.dict(http.URLPATTERN_METHODS, {f"{ROUTE}__GET": view}):
        return http.dispatcher(_request(**request), __mojo_rest_root_key__=ROUTE)


def _raising(error):
    def view(request):
        raise error
    return view


@contextmanager
def _settings(**values):
    from mojo.helpers.settings import settings

    real_get = settings.get

    def patched(name, *args, **kwargs):
        return values[name] if name in values else real_get(name, *args, **kwargs)

    with mock.patch.object(settings, "get", side_effect=patched):
        yield


@contextmanager
def _incidents():
    from mojo.models import rest

    with mock.patch.object(rest.MojoModel, "class_report_incident_for_user",
                           return_value=None) as report:
        yield report


def _assert_busy_json(response, wait=3):
    assert_true(response is not None, "the error must be answered")
    assert_eq(response.status_code, 503, "a busy database answers 503")
    assert_eq(response["Retry-After"], str(wait), "the header carries the wait")
    body = json.loads(response.content)
    body.pop("server", None)  # JsonResponse adds the host name to every body
    assert_eq(body, {**BUSY_BODY, "retry_after": wait},
              "the body has the same keys as the 429")


@th.django_unit_test("regression #8776: a pool timeout in the login check escapes as a bare 500")
def test_auth_pool_timeout_json(opts):
    _assert_busy_json(_authenticate(_pool_timeout()))


@th.django_unit_test()
def test_auth_pool_timeout_browser(opts):
    response = _authenticate(_pool_timeout(), accept=BROWSER)
    assert_eq(response.status_code, 503, "a browser gets the 503 page")
    assert_true(response["Content-Type"].startswith("text/html"), "the browser answer is HTML")
    assert_true(b"Back in a few minutes" in response.content, "it is the existing 503 page")
    assert_eq(response["Retry-After"], "3", "the page carries the same header")


@th.django_unit_test()
def test_auth_other_error_still_escapes(opts):
    from django.db import utils

    error = utils.IntegrityError("duplicate key")
    try:
        _authenticate(error)
    except utils.IntegrityError as err:
        assert_true(err is error, "the original error is re-raised unchanged")
    else:
        raise AssertionError("an error that is not 'busy' must still escape")


@th.django_unit_test("regression #8776: a pool timeout in the group lookup escapes as a bare 500")
def test_group_lookup_pool_timeout(opts):
    from mojo.apps.account.models import Group

    view = mock.Mock(return_value={"ok": True})
    with mock.patch.object(Group, "get_active", side_effect=_pool_timeout()):
        response = _dispatch(view, DATA={"group": "1"})
    _assert_busy_json(response)
    assert_eq(view.call_count, 0, "the view must not run without its group")


@th.django_unit_test()
def test_group_lookup_other_error_still_escapes(opts):
    from django.db import utils
    from mojo.apps.account.models import Group

    for error in (utils.ProgrammingError("x"), OverflowError("x")):
        try:
            with mock.patch.object(Group, "get_active", side_effect=error):
                _dispatch(lambda request: {"ok": True}, DATA={"group": "1"})
        except type(error) as err:
            assert_true(err is error, f"{type(error).__name__} is re-raised unchanged")
        else:
            raise AssertionError(f"{type(error).__name__} must still escape")


@th.django_unit_test("regression #8776: a pool timeout in a view files an incident and answers 500")
def test_view_pool_timeout(opts):
    from mojo.apps import metrics

    with _settings(API_METRICS=True, EVENTS_ON_ERRORS=True), _incidents() as report, \
            mock.patch.object(metrics, "record") as record:
        response = _dispatch(_raising(_pool_timeout()))
    _assert_busy_json(response)
    assert_eq(report.call_count, 0, "no incident: it would be a write to a full database")
    slugs = [call.args[0] for call in record.call_args_list]
    assert_eq(slugs, ["api_calls", "api_db_unavailable"],
              "it counts as api_db_unavailable, not as api_errors")
    assert_eq(record.call_args.kwargs.get("category"), "mojo_api", "with the other API metrics")


@th.django_unit_test()
def test_view_other_error_is_unchanged(opts):
    from mojo.apps import metrics

    with _settings(API_METRICS=True, EVENTS_ON_ERRORS=True), _incidents() as report, \
            mock.patch.object(metrics, "record") as record:
        response = _dispatch(_raising(RuntimeError("broken")))
    assert_eq(response.status_code, 500, "a real error is still a 500")
    assert_true("Retry-After" not in response, "a real error does not ask for a retry")
    assert_eq(report.call_count, 1, "a real error still files its incident")
    assert_eq(report.call_args.kwargs["event_type"], "rest_error", "with the same event type")
    assert_eq([call.args[0] for call in record.call_args_list], ["api_calls", "api_errors"],
              "and the same metric")


def _assert_keeps_own_answer(error, status, event_type):
    """A typed error caused by a pool timeout is answered as that type."""
    error.__cause__ = _pool_timeout()
    with _settings(EVENTS_ON_ERRORS=True), _incidents() as report:
        response = _dispatch(_raising(error))
    assert_eq(response.status_code, status, f"{type(error).__name__} keeps its own status")
    assert_true("Retry-After" not in response, "it does not ask for a retry")
    assert_eq(report.call_count, 1, "it still files one incident")
    assert_eq(report.call_args.kwargs["event_type"], event_type, "with its own event type")


@th.django_unit_test()
def test_value_error_from_pool_timeout_is_a_400(opts):
    _assert_keeps_own_answer(ValueError("bad input"), 400, "rest_value_error")


@th.django_unit_test()
def test_mojo_error_from_pool_timeout_keeps_its_status(opts):
    from mojo.errors import MojoException

    _assert_keeps_own_answer(MojoException("conflict", 409, status=409), 409, "mojo_rest_error")


@th.django_unit_test()
def test_error_raised_from_none_is_still_busy(opts):
    def view(request):
        try:
            raise _pool_timeout()
        except Exception:
            raise RuntimeError("cleanup failed") from None

    with _settings(EVENTS_ON_ERRORS=True), _incidents() as report:
        response = _dispatch(view)
    _assert_busy_json(response)
    assert_eq(report.call_count, 0, "a busy database files no incident")


@th.django_unit_test()
def test_metrics_failure_does_not_break_the_answer(opts):
    from mojo.helpers import db_unavailable
    from mojo.apps import metrics

    with _settings(API_METRICS=True), \
            mock.patch.object(metrics, "record", side_effect=RuntimeError("redis down")):
        db_unavailable.note(_pool_timeout())


@th.django_unit_test()
def test_never_folded_to_200(opts):
    with _settings(MOJO_APP_STATUS_200_ON_ERROR=True):
        _assert_busy_json(_dispatch(_raising(_pool_timeout())))


@contextmanager
def _retry_after_settings(file_value):
    """Settings whose file and database values for the wait differ.

    Fails if the database value is asked for: that lookup cannot be answered
    while the pool is full.
    """
    from mojo.helpers import db_unavailable

    name, real, asked = "MOJO_DB_BUSY_RETRY_AFTER", db_unavailable.settings, []

    def get(key, *args, **kwargs):
        asked.append(key)
        return 45 if key == name else real.get(key, *args, **kwargs)

    def get_static(key, *args, **kwargs):
        return file_value if key == name else real.get_static(key, *args, **kwargs)

    with mock.patch.object(db_unavailable, "settings", SimpleNamespace(get=get, get_static=get_static)):
        yield
    assert_true(name not in asked, "the wait must never be looked up in the database")


@th.django_unit_test()
def test_retry_after_setting(opts):
    from mojo.helpers import db_unavailable

    for value, wait in ((10, 10), ("7", 7), ("soon", 3), (None, 3), (0, 1), (-5, 1), (900, 60),
                        (float("inf"), 3)):
        with _retry_after_settings(value):
            assert_eq(db_unavailable.retry_after(), wait, f"setting {value!r}")
    with _retry_after_settings(10):
        _assert_busy_json(_authenticate(_pool_timeout()), wait=10)


@th.django_unit_test()
def test_one_log_line_a_minute(opts):
    from mojo.helpers import db_unavailable

    clock = [1000.0]
    with mock.patch.object(db_unavailable, "_gate", {"next": 0.0, "suppressed": 0}), \
            mock.patch.object(db_unavailable.time, "monotonic", side_effect=lambda: clock[0]), \
            mock.patch.object(db_unavailable.logger, "error") as log:
        for _ in range(50):
            db_unavailable.note(_pool_timeout())
        assert_eq(log.call_count, 1, "50 errors in a minute write one line")
        clock[0] += 61
        db_unavailable.note(_pool_timeout())
        assert_eq(log.call_count, 2, "the next minute writes one more")
        line = log.call_args.args[0]
    assert_true("PoolTimeout" in line and "49" in line,
                f"the line names the error and how many were not logged, got {line!r}")
    assert_true("couldn't get" not in line, "the line carries no message text")


@th.django_unit_test()
def test_project_without_psycopg(opts):
    import sys
    from mojo.helpers import db_unavailable

    error = _pool_timeout()
    with mock.patch.dict(sys.modules, {"psycopg": None}):
        assert_eq(db_unavailable.is_database_unavailable(error), False,
                  "with no driver to import, nothing is recognised")


POOL_ALIAS = "busy8776_pool"


@contextmanager
def _full_pool():
    """A one-connection pool on a private alias, with its connection taken."""
    import copy
    from django.db import connections

    cfg = copy.deepcopy(connections.settings["default"])
    cfg.update(CONN_MAX_AGE=0, CONN_HEALTH_CHECKS=False)
    cfg.setdefault("OPTIONS", {})
    cfg["OPTIONS"]["pool"] = {"min_size": 0, "max_size": 1, "timeout": 0.2}
    connections.settings[POOL_ALIAS] = cfg
    pool = connections[POOL_ALIAS].pool
    pool.open()
    held = pool.getconn(timeout=5)
    try:
        yield
    finally:
        pool.putconn(held)
        connections[POOL_ALIAS].close_pool()
        del connections[POOL_ALIAS]
        connections.settings.pop(POOL_ALIAS, None)


@th.django_unit_test()
def test_real_full_pool(opts):
    from mojo.apps.account.models import User
    from mojo.middleware import auth

    def query(*args):
        return User.objects.using(POOL_ALIAS).filter(id=1).first(), None

    with _full_pool(), _incidents() as report:
        with mock.patch.dict(auth.AUTH_BEARER_HANDLERS_CACHE, {PREFIX: query}):
            login = auth.AuthenticationMiddleware(lambda request: None).process_request(
                _request(META={"HTTP_AUTHORIZATION": f"{PREFIX} token"}))
        view = _dispatch(query)
    _assert_busy_json(login)
    _assert_busy_json(view)
    assert_eq(report.call_count, 0, "a full pool files no incident")
