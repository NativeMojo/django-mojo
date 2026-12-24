import json
import hashlib
import inspect
import os
import threading
import time
import functools
import traceback
import contextlib
from objict import objict
from mojo.helpers import logit


_lock = threading.Lock()

TEST_RUN = objict(
    total=0,
    passed=0,
    failed=0,
    skipped=0,
    tests=objict(active_test=None),
    results={},
    records=[],
    started_at=None,
    finished_at=None,
    # True once something cut the run short (stop-on-fail, the abort key). Such
    # a run is not the suite's verdict and must not be reported as one.
    aborted=False,
    # Counted tests that ended with no recorded outcome (item #2774): one
    # entry per test or per cut-short file, with its cause and count.
    unrecorded=[],
)
STOP_ON_FAIL = True
VERBOSE = False
INDENT = "    "

# Display callback — per-thread so parallel modules don't overwrite each other.
# Signature: display_fn(event, **kwargs)
# Events: "test_result", "setup_progress", "setup_done"
_thread_local = threading.local()

# Agent mode — when True, collect structured failure context
AGENT_MODE = False


def _get_display_fn():
    return getattr(_thread_local, "display_fn", None)


def _set_display_fn(fn):
    _thread_local.display_fn = fn


class TestitAbort(Exception):
    pass


def mark_aborted():
    """Record that this run was cut short.

    Called at every site that raises TestitAbort, not where one is caught: a
    stop-on-fail inside a parallel module raises in a worker thread whose
    handler swallows it without setting the abort event, so only the raise
    sites see every case.
    """
    TEST_RUN.aborted = True


class TestitSkip(Exception):
    pass


def is_app_installed(app_label):
    """Check if a Django app is in INSTALLED_APPS."""
    from django.apps import apps
    return apps.is_installed(app_label)


def requires_app(app_label):
    """
    Decorator that skips a test or setup function if the given app is not installed.
    Use for optional apps (e.g. chat) that may not be in INSTALLED_APPS.

    Usage:
        @th.requires_app("mojo.apps.chat")
        @th.django_unit_setup()
        def setup_chat(opts):
            ...
    """
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            if not is_app_installed(app_label):
                raise TestitSkip(f"app '{app_label}' not installed")
            return func(*args, **kwargs)
        # Preserve testit attributes
        for attr in ("_test_name", "_requires_extra", "_tier"):
            if hasattr(func, attr):
                setattr(wrapper, attr, getattr(func, attr))
        return wrapper
    return decorator


def _run_setup(func, *args, **kwargs):
    name = kwargs.get("name", func.__name__)
    dfn = _get_display_fn()
    if dfn:
        dfn("setup_progress", name=name)
    else:
        logit.color_print(f"{INDENT}{name.ljust(80, '.')}", logit.ConsoleLogger.PINK, end="")
    res = func(*args, **kwargs)
    dfn = _get_display_fn()
    if dfn:
        dfn("setup_done", name=name)
    else:
        logit.color_print("DONE", logit.ConsoleLogger.PINK, end="\n")
    return res


def unit_setup():
    """
    Decorator to mark a function as a test setup function.
    Will be run before each test in the test class.

    Usage:
    @unit_setup()
    def setup():
        # Setup code here
        pass
    """
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            return _run_setup(func, *args, **kwargs)
        wrapper._is_setup = True
        return wrapper
    return decorator


def _ensure_django():
    """Set Django up unless this process already has.

    `django.setup()` also reconfigures logging, which closes every open log
    handler and takes the logging locks in the opposite order to
    `handler.close()`. Repeating it before each test deadlocked parallel runs.
    """
    from django.apps import apps
    if apps.ready:
        return
    import django
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'settings')
    django.setup()


def django_unit_setup():
    """
    Decorator to mark a function as a test setup function.
    Will be run before each test in the test class.

    Usage:
    @django_setup()
    def setup():
        # Setup code here
        pass
    """
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            _ensure_django()
            try:
                return _run_setup(func, *args, **kwargs)
            finally:
                # TestIt reuses ThreadPoolExecutor workers across modules.
                # Close this thread's Django wrappers at the setup boundary so
                # long-lived idle workers do not retain database connections.
                from django.db import connections
                connections.close_all()
        wrapper._is_setup = True
        return wrapper
    return decorator


def _increment(field, value=1):
    """Thread-safe increment of TEST_RUN counters."""
    with _lock:
        current = getattr(TEST_RUN, field, 0)
        setattr(TEST_RUN, field, current + value)


def _collect_failure_context(func, test_name, error, status):
    """Collect structured context for agent mode failure reports."""
    context = {
        "test_name": test_name,
        "function": func.__name__,
        "status": status,
        "assertion": str(error),
    }
    # Source code of the test function
    try:
        context["test_source"] = inspect.getsource(func)
        source_file = inspect.getfile(func)
        _, line_no = inspect.getsourcelines(func)
        context["file_path"] = source_file
        context["line"] = line_no
    except (OSError, TypeError):
        pass

    # Traceback
    if status == "error":
        context["traceback"] = traceback.format_exc()

    return context


def _run_unit(func, name, *args, **kwargs):
    if TEST_RUN.started_at is None:
        TEST_RUN.started_at = time.time()
    _increment("total")
    if name:
        test_name = name
    else:
        test_name = kwargs.get("test_name", func.__name__)
        if test_name.startswith("test_"):
            test_name = test_name[5:]

    # Print test start message
    name_line = f"{INDENT}{test_name.ljust(80, '.')}"

    started = time.time()

    try:
        result = func(*args, **kwargs)
        _record_result(test_name, status="passed", duration=time.time() - started)
        _increment("passed")
        dfn = _get_display_fn()
        if dfn:
            dfn("test_result", name=test_name, status="passed")
        else:
            logit.color_print(f"{name_line}PASSED", logit.ConsoleLogger.GREEN, end="\n")
        return result

    except TestitSkip as skip:
        _record_result(test_name, status="skipped", detail=str(skip),
                       duration=time.time() - started)
        _increment("skipped")
        dfn = _get_display_fn()
        if dfn:
            dfn("test_result", name=test_name, status="skipped", detail=str(skip))
        else:
            logit.color_print(f"{name_line}SKIPPED", logit.ConsoleLogger.BLUE, end="\n")
            if str(skip):
                logit.color_print(f"{INDENT}{INDENT}{skip}", logit.ConsoleLogger.BLUE)
        return None

    except AssertionError as error:
        _increment("failed")
        fail_context = _collect_failure_context(func, test_name, error, "failed") if AGENT_MODE else None
        _record_result(test_name, status="failed", detail=str(error), agent_context=fail_context,
                       duration=time.time() - started)

        dfn = _get_display_fn()
        if dfn:
            dfn("test_result", name=test_name, status="failed", detail=str(error))
        else:
            logit.color_print(f"{name_line}FAILED", logit.ConsoleLogger.RED, end="\n")
            logit.color_print(f"{INDENT}{INDENT}{error}", logit.ConsoleLogger.PINK)

        if STOP_ON_FAIL:
            mark_aborted()
            raise TestitAbort()

    except Exception as error:
        _increment("failed")
        detail = traceback.format_exc() if VERBOSE else str(error)
        fail_context = _collect_failure_context(func, test_name, error, "error") if AGENT_MODE else None
        _record_result(test_name, status="error", detail=detail, agent_context=fail_context,
                       duration=time.time() - started)

        dfn = _get_display_fn()
        if dfn:
            dfn("test_result", name=test_name, status="error", detail=detail)
        else:
            logit.color_print(f"{name_line}FAILED", logit.ConsoleLogger.RED, end="\n")
            if VERBOSE:
                logit.color_print(traceback.format_exc(), logit.ConsoleLogger.PINK)
        if STOP_ON_FAIL:
            mark_aborted()
            raise TestitAbort()
    return False


# Active-test registry (maestro #2790): thread id -> (test_key, monotonic
# start). Feeds the slow-test stack-dump watchdog, which needs cross-thread
# visibility that thread-local state cannot give.
_ACTIVE_TESTS = {}
_ACTIVE_LOCK = threading.Lock()

# When a test or setup last started, or a file last ended, on any thread. None
# until this process runs its first file: a project may run every file in worker
# processes of its own, and then this one cannot see them move.
_last_progress = None


def note_progress():
    global _last_progress
    _last_progress = time.monotonic()


def seconds_since_progress():
    """None while no test file has run in this process."""
    return None if _last_progress is None else time.monotonic() - _last_progress


def _set_active_test(key):
    """Name what this thread is running now; None when it runs nothing."""
    note_progress()
    _thread_local.active_test = key
    with _ACTIVE_LOCK:
        if key:
            _ACTIVE_TESTS[threading.get_ident()] = (key, time.monotonic())
        else:
            _ACTIVE_TESTS.pop(threading.get_ident(), None)


def active_test_ages():
    """Snapshot of (test_key, age_seconds) for every currently-running test,
    across all worker threads. Used by the slow-test watchdog (maestro #2790)."""
    now = time.monotonic()
    with _ACTIVE_LOCK:
        return [(key, now - started) for key, started in _ACTIVE_TESTS.values()]


def _active_context():
    active = getattr(_thread_local, "active_test", None) or ""
    parts = active.split(":") if active else []
    context = objict(
        active=active or None,
        module=parts[0] if len(parts) > 0 else None,
        test_module=parts[1] if len(parts) > 1 else None,
        function=parts[2] if len(parts) > 2 else None,
    )
    return context


def _result_key(test_name):
    context = _active_context()
    if context.active:
        return f"{context.active}:{test_name}"
    return test_name


def _record_result(test_name, *, status, detail=None, agent_context=None, duration=None,
                   kind=None):
    context = _active_context()
    key = _result_key(test_name)
    record = {
        "module": context.module,
        "test_module": context.test_module,
        "function": context.function,
        "name": test_name,
        "status": status,
    }
    if kind:
        # What the record is when it is not an ordinary test outcome:
        # "setup_error" for a raising setup_ function, "not_run" for a test
        # that setup error stopped (item #4761). The run verdict counts these.
        record["kind"] = kind
    if duration is not None:
        # Wall time for this single test. The runner surfaces the slowest of these
        # in the agent report; module-level timing alone cannot tell you which test
        # inside a slow module is actually costing you.
        record["duration"] = round(max(duration, 0.0), 4)
    if detail:
        record["detail"] = detail
    if agent_context:
        record["agent_context"] = agent_context
    # Outcomes recorded by the current test call on this thread; run_test
    # resets and reads it to find tests that record nothing (item #2774).
    _thread_local.outcomes = getattr(_thread_local, "outcomes", 0) + 1

    with _lock:
        if status == "passed":
            dict.__setitem__(TEST_RUN.results, key, True)
        elif status in {"failed", "error"}:
            dict.__setitem__(TEST_RUN.results, key, False)
        else:
            dict.__setitem__(TEST_RUN.results, key, None)
        TEST_RUN.records.append(record)


def _normalize_extra(extra):
    if extra is None:
        return set()
    if isinstance(extra, str):
        items = [part.strip() for part in extra.split(",")]
        return {item for item in items if item}
    if isinstance(extra, (list, tuple, set)):
        return {str(item).strip() for item in extra if str(item).strip()}
    if isinstance(extra, dict):
        return {str(key).strip() for key, value in extra.items() if value}
    return {str(extra).strip()} if str(extra).strip() else set()


def _extra_satisfied(extra, requirement):
    values = _normalize_extra(extra)
    if requirement is None:
        return bool(values)
    return requirement in values

# Test Decorator
def unit_test(name=None):
    """
    Decorator to track unit test execution.

    Usage:
    @unit_test("Custom Test Name")
    def my_test():
        assert 1 == 1
    """
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            _run_unit(func, name, *args, **kwargs)
        if hasattr(func, "_requires_extra"):
            wrapper._requires_extra = getattr(func, "_requires_extra")
        if hasattr(func, "_tier"):
            wrapper._tier = getattr(func, "_tier")
        return wrapper
    return decorator


def django_unit_test(arg=None):
    """
    Decorator to track unit test execution.

    Usage:
    @unit_test("Custom Test Name")
    def my_test():
        assert 1 == 1
    """
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            _ensure_django()

            test_name = getattr(wrapper, '_test_name', None)
            if test_name is None:
                # Strip 'test_' if it exists
                test_name = func.__name__
                if test_name.startswith('test_'):
                    test_name = test_name[5:]

            try:
                _run_unit(func, test_name, *args, **kwargs)
            finally:
                # The runner's worker threads outlive individual tests. Close
                # their Django wrappers so idle threads do not retain database
                # connections between test boundaries.
                from django.db import connections
                connections.close_all()

        # Store the custom test name if provided
        if isinstance(arg, str):
            wrapper._test_name = arg
        if hasattr(func, "_requires_extra"):
            wrapper._requires_extra = getattr(func, "_requires_extra")
        if hasattr(func, "_tier"):
            wrapper._tier = getattr(func, "_tier")
        return wrapper

    if callable(arg):
        # Used as @django_unit_test with no arguments
        return decorator(arg)
    else:
        # Used as @django_unit_test("name") or @django_unit_test()
        return decorator


def requires_extra(flag=None):
    """
    Decorator to short-circuit tests unless a matching --extra flag is provided.
    """
    def decorator(func):
        requirement = flag

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            if not args:
                return func(*args, **kwargs)

            opts = args[0]
            extra = getattr(opts, "extra_list", None)
            if not extra:
                extra = getattr(opts, "extra", None)
            if _extra_satisfied(extra, requirement):
                return func(*args, **kwargs)

            display_name = getattr(wrapper, "_test_name", None)
            if display_name is None:
                display_name = wrapper.__name__
                if display_name.startswith("test_"):
                    display_name = display_name[5:]

            requirement_msg = (
                f"requires extra flag '{requirement}'" if requirement else "requires --extra data"
            )
            raise TestitSkip(requirement_msg)

        wrapper._test_name = getattr(func, "_test_name", None)
        wrapper._requires_extra = requirement
        return wrapper

    return decorator


def tier(bucket):
    """Tag a test with the tier BUCKET it belongs to (maestro #2790).

    A pure marker: it records ``func._tier`` and returns the function
    unchanged. The runner reads ``._tier`` before invoking and records a
    COUNTED skip when that bucket is not in the selected tier(s) — never a
    silent no-op. Composes with @unit_test / @django_unit_test in either
    order, since both propagate ``._tier``.

    Usage:
        @th.tier("bug")
        @th.django_unit_test("regression: widget 500 on empty name")
        def test_widget_empty_name(opts):
            ...
    """
    def decorator(func):
        func._tier = bucket
        return func
    return decorator


def record_tier_skip(module_name, test_name, func_name, bucket):
    """Count a test skipped because its tier bucket was not selected
    (maestro #2790). Mirrors the counted-skip path in _run_unit so the skip
    lands in the totals and the per-module report instead of vanishing."""
    display_name = func_name[5:] if func_name.startswith("test_") else func_name
    _set_active_test(f"{module_name}:{test_name}:{func_name}")
    if TEST_RUN.started_at is None:
        TEST_RUN.started_at = time.time()
    _increment("total")
    detail = f"tier '{bucket}' not selected"
    _record_result(display_name, status="skipped", detail=detail)
    _increment("skipped")
    dfn = _get_display_fn()
    if dfn:
        dfn("test_result", name=display_name, status="skipped", detail=detail)


def get_database_kind():
    """
    Returns the database engine kind as a short string: 'sqlite', 'postgresql', 'mysql', 'oracle', or the full engine string if unknown.
    Assumes Django is already configured (call only inside django_unit_test or django_unit_setup).
    """
    from django.conf import settings as django_settings
    engine = django_settings.DATABASES.get("default", {}).get("ENGINE", "")
    for kind in ("sqlite", "postgresql", "mysql", "oracle"):
        if kind in engine:
            return kind
    return engine


def is_sqlite():
    """
    Returns True if the default Django database is SQLite.
    Assumes Django is already configured (call only inside django_unit_test or django_unit_setup).
    """
    return get_database_kind() == "sqlite"


def _reset_outcomes():
    _thread_local.outcomes = 0


def _outcomes():
    return getattr(_thread_local, "outcomes", 0)


def _add_unrecorded(module, test_module, function, cause, count=1):
    """Enter a counted test, or `count` tests of a file, that ended with no
    recorded outcome (item #2774). Never counted as failed: the run verdict
    gives it its own `unrecorded` reason."""
    entry = {"module": module, "test_module": test_module, "function": function,
             "cause": cause, "count": count}
    with _lock:
        if getattr(TEST_RUN, "unrecorded", None) is None:
            TEST_RUN.unrecorded = []
        TEST_RUN.unrecorded.append(entry)
    dfn = _get_display_fn()
    if dfn:
        dfn("test_unrecorded", count=count)


def reset_test_run():
    TEST_RUN.total = 0
    TEST_RUN.passed = 0
    TEST_RUN.failed = 0
    TEST_RUN.skipped = 0
    TEST_RUN.tests.active_test = None
    TEST_RUN.results = objict()
    TEST_RUN.records = []
    TEST_RUN.started_at = None
    TEST_RUN.finished_at = None
    TEST_RUN.aborted = False
    TEST_RUN.unrecorded = []


def save_results(path):
    payload = {
        "total": TEST_RUN.total,
        "passed": TEST_RUN.passed,
        "failed": TEST_RUN.failed,
        "skipped": TEST_RUN.skipped,
        "started_at": TEST_RUN.started_at,
        "finished_at": TEST_RUN.finished_at,
        "duration": None,
        "records": TEST_RUN.records,
        "results": dict(TEST_RUN.results),
    }
    if TEST_RUN.started_at and TEST_RUN.finished_at:
        payload["duration"] = TEST_RUN.finished_at - TEST_RUN.started_at

    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)

    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)


def get_mock_request(user=None, ip="127.0.0.1", path='/', method='GET', META=None):
    """
    Creates a mock Django request object with a user and request.ip information.

    Args:
        user (User, optional): A mock user object. Defaults to None.
        ip (str, optional): The IP address for the request. Defaults to "127.0.0.1".
        path (str, optional): The path for the request. Defaults to '/'.
        method (str, optional): The HTTP method for the request. Defaults to 'GET'.
        META (dict, optional): Additional metadata for the request.
                               Merges with default if provided. Defaults to None.

    Returns:
        objict: A mock request object with request.ip, request.user, and additional attributes.
    """
    request = objict()
    request.ip = ip
    request.user = user if user else get_mock_user()
    default_META = {
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'QUERY_STRING': '',
        'HTTP_USER_AGENT': 'Mozilla/5.0',
        'HTTP_HOST': 'localhost',
    }
    request.META = {**default_META, **(META or {})}
    request.method = method
    request.path = path
    return request

def get_mock_user():
    """
    Creates a mock user object.

    Returns:
        objict: A mock user object with basic attributes.
    """
    from mojo.helpers import crypto
    user = objict()
    user.id = 1
    user.username = "mockuser"
    user.email = "mockuser@example.com"
    user.is_authenticated = True
    user.password = crypto.random_string(16)
    user.has_permission = lambda perm: True
    return user

def get_admin_user():
    """
    Creates a mock admin user object.

    Returns:
        objict: A mock admin user object with basic attributes.
    """
    user = get_mock_user()
    user.is_superuser = True
    user.is_staff = True
    return user


def assert_true(value, msg):
    assert bool(value), msg


def assert_eq(actual, expected, msg):
    assert actual == expected, f"{msg} | expected={expected} got={actual}"


def assert_in(item, container, msg):
    assert item in container, f"{msg} | missing={item} in {container}"


def expect(value, got, name="field"):
    assert value == got, f"{name} expected {value} got {got}"


def run_pending_jobs(channel=None, status="pending", func=None, payload=None,
                     loader=None):
    """
    Execute pending jobs from the DB the same way the job engine does.
    No Redis or running engine needed.

    Queries Job.objects.filter(status=status), optionally filtered by channel,
    function, and payload fields.
    For each job: imports the function via load_job_function(job.func),
    calls func(job) — exactly like job_engine.py:642.
    Marks job completed on success, failed on exception.

    `loader` swaps the function loader for this call only — parallel test
    modules must inject a local loader instead of patching the shared
    load_job_function module attribute, which every other thread sees.

    Returns count of jobs executed.
    """
    from mojo.apps.jobs.models import Job
    from django.utils import timezone

    if loader is None:
        from mojo.apps.jobs.job_engine import load_job_function
        loader = load_job_function

    qs = Job.objects.filter(status=status)
    if channel:
        qs = qs.filter(channel=channel)
    if func:
        qs = qs.filter(func=func)
    for key, value in (payload or {}).items():
        qs = qs.filter(**{f"payload__{key}": value})
    qs = qs.order_by("created")

    count = 0
    for job in qs:
        handler = loader(job.func)
        try:
            handler(job)
            next_status = "completed"
        except Exception:
            next_status = "failed"
        # Parallel test modules own separate job fixtures. If an owner removes
        # its row while this helper is finishing, a conditional UPDATE is a
        # harmless no-op instead of a stale-instance DatabaseError.
        Job.objects.filter(pk=job.pk).update(
            status=next_status, modified=timezone.now())
        count += 1
    return count


def _format_conf_value(value):
    if isinstance(value, bool):
        return 'True' if value else 'False'
    if isinstance(value, str):
        return f"'{value}'"
    return str(value)


def _conf_line_key(line):
    """The setting name a django.conf line assigns, or None if it assigns none.

    Same rules the settings loader uses (mojo/helpers/settings/parser.py):
    a line assigns when it contains '=' and is not a comment; the key is
    everything before the FIRST '='.
    """
    stripped = line.strip()
    if '=' in stripped and not stripped.startswith('#'):
        return stripped.split('=', 1)[0].strip()
    return None


def _join_conf_lines(parts):
    """Join conf lines, making sure only the last one may lack a newline."""
    out = []
    last = len(parts) - 1
    for index, part in enumerate(parts):
        if index < last and part and not part.endswith('\n'):
            part += '\n'
        out.append(part)
    return ''.join(out)


def _apply_conf_overrides(original_text, overrides):
    lines = original_text.splitlines(keepends=True)
    applied = set()
    result = []
    for line in lines:
        key = _conf_line_key(line)
        if key is not None and key in overrides:
            result.append(f"{key} = {_format_conf_value(overrides[key])}\n")
            applied.add(key)
            continue
        result.append(line)
    for key, value in overrides.items():
        if key not in applied:
            result.append(f"{key} = {_format_conf_value(value)}\n")
    return _join_conf_lines(result)


def _capture_conf_lines(text, keys):
    """Snapshot the exact source line that sets each key — None when unset.

    Only the overridden keys are recorded, never the whole file: that is what
    makes the restore subtractive and therefore safe against a concurrent
    context that is touching OTHER keys. Duplicate assignments capture the LAST
    one, matching the loader's last-wins parse.
    """
    snapshot = {key: None for key in keys}
    for line in text.splitlines(keepends=True):
        key = _conf_line_key(line)
        if key is not None and key in snapshot:
            snapshot[key] = line
    return snapshot


def _restore_conf_overrides(current_text, snapshot):
    """Undo an override against the file AS IT STANDS, key by key.

    For each captured key: put its original line back verbatim exactly once
    (collapsing duplicates, last position wins), drop the key entirely when it
    was absent at capture time, and re-append it if it has since vanished.
    Every other line in the file is left untouched — including keys another
    thread's context is holding.
    """
    if not snapshot:
        return current_text

    lines = current_text.splitlines(keepends=True)
    last_index = {}
    for index, line in enumerate(lines):
        key = _conf_line_key(line)
        if key is not None and key in snapshot:
            last_index[key] = index

    parts = []
    restored = set()
    for index, line in enumerate(lines):
        key = _conf_line_key(line)
        if key is not None and key in snapshot:
            if snapshot[key] is None:
                continue                        # absent at capture — remove it
            if index != last_index[key]:
                continue                        # duplicate — collapse to one
            parts.append(snapshot[key])
            restored.add(key)
            continue
        parts.append(line)

    for key, line in snapshot.items():
        if line is not None and key not in restored:
            parts.append(line)                  # vanished under us — put it back
    return _join_conf_lines(parts)


# Serializes the read-modify-write of django.conf itself. Held only for the
# file operation — never across a sleep, a poll or a server reload.
_CONF_MUTEX = threading.Lock()

# Test hook: called between the read and the write inside the mutex, to widen
# the window a missing mutex would lose data in. None in normal operation.
_CONF_TEST_YIELD = None


def _conf_write(conf_path, text, new_text):
    """Write new_text unless it is identical to text. Returns the sha256 of the
    file's final contents, and whether a write actually happened.

    Skipping an identical write matters: uvicorn reloads on the write event, not
    on a content diff, so rewriting the same bytes queues a worker restart whose
    fingerprint is indistinguishable from the current one. The caller would see
    its expected fingerprint immediately, return, and have the restart land in
    the middle of the next test.
    """
    changed = new_text != text
    if changed:
        conf_path.write_text(new_text)
    return hashlib.sha256(new_text.encode()).hexdigest(), changed


def _conf_apply(conf_path, overrides):
    """Apply overrides to django.conf.

    Returns (snapshot, sha, changed) — the pre-override snapshot for the keys we
    touched, the fingerprint of the file as it now stands, and whether the file
    actually changed.
    """
    with _CONF_MUTEX:
        text = conf_path.read_text()
        snapshot = _capture_conf_lines(text, overrides.keys())
        if _CONF_TEST_YIELD is not None:
            _CONF_TEST_YIELD()
        sha, changed = _conf_write(conf_path, text, _apply_conf_overrides(text, overrides))
        return snapshot, sha, changed


def _conf_restore(conf_path, snapshot):
    """Subtract an override from django.conf as it currently stands.

    Returns (sha, changed) — see _conf_apply.
    """
    with _CONF_MUTEX:
        text = conf_path.read_text()
        if _CONF_TEST_YIELD is not None:
            _CONF_TEST_YIELD()
        return _conf_write(conf_path, text, _restore_conf_overrides(text, snapshot))


def _read_dev_server_conf():
    from mojo.helpers import paths
    host = '127.0.0.1'
    port = 5555
    conf = paths.resolve_conf('dev_server.conf')
    if conf.exists():
        for line in conf.read_text().splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                k, v = k.strip(), v.strip()
                if k == 'host':
                    host = v
                elif k == 'port':
                    port = int(v)
    return host, port


def _poll_server_up(host, port, timeout=10):
    import requests as _requests
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            _requests.get(f'http://{host}:{port}/', timeout=1)
            return True
        except Exception:
            time.sleep(0.2)
    return False


def _ready_path():
    from mojo.helpers import paths
    return os.path.join(str(paths.VAR_ROOT), "asgi_ready.json")


def _read_ready():
    """Read the worker's readiness signal.

    Returns (pid, conf_sha) for the worker currently serving, or None when the
    signal is UNAVAILABLE — the file does not exist, because the server predates
    this feature or belongs to a project whose _asgi.py does not write it.

    A present-but-unreadable file (mid-write, truncated, bad JSON) is reported as
    a *stale* read, i.e. (None, None), NOT as unavailable. The distinction is
    load-bearing: "no signal at all" means fall back to sleeping, while "cannot
    read it right now" means a restart is in flight and we should keep waiting.
    Conflating them would silently turn the wait back into a sleep forever.
    """
    path = _ready_path()
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r") as fh:
            data = json.load(fh)
        return data.get("pid"), data.get("conf")
    except Exception:
        return (None, None)


# How long to wait for a reloaded worker before giving up. Generous, because
# blowing this deadline aborts the test; a real reload is ~2s. Module-level so a
# test can shorten it rather than sitting through the real thing.
_READY_TIMEOUT = 30.0


def _wait_for_worker(host, port, expected_sha, exclude_pid, timeout=None, interval=0.05):
    """Block until the worker serving this port is a NEW process running the
    config whose fingerprint is expected_sha.

    Both halves are required. The fingerprint alone is not enough — a restore
    that reproduces byte-identical content matches instantly while a restart is
    still queued. A new pid alone is not enough either, since it says nothing
    about which config that process read.

    Returns True once confirmed. Raises RuntimeError on timeout — never returns
    False, because a silent failure here reintroduces exactly the stale-override
    bug this replaced (see item #543).
    """
    if timeout is None:
        timeout = _READY_TIMEOUT
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        signal = _read_ready()
        if signal is None:
            raise RuntimeError(
                "server_settings: readiness signal disappeared mid-wait "
                f"({_ready_path()})"
            )
        pid, sha = signal
        last = (pid, sha)
        if pid is not None and pid != exclude_pid and sha == expected_sha:
            # The right process has loaded the right config; make sure it is
            # actually accepting requests before handing control back.
            if _POLL(host, port, timeout=max(1, int(deadline - time.time()))):
                return True
        time.sleep(interval)

    raise RuntimeError(
        f"server_settings: no worker came up at {host}:{port} running config "
        f"{expected_sha[:12]} within {timeout}s (last signal: pid={last[0] if last else None}, "
        f"conf={(last[1] or '')[:12] if last else None}, previous pid={exclude_pid}). "
        "Is bin/asgi_local running with --reload?"
    )


# Seams so tests can drive server_settings() without real sleeps or a real
# server. Production code paths never rebind these.
_SLEEP = time.sleep
_POLL = _poll_server_up

# Serializes whole server_settings contexts against each other. Two contexts
# overlapping is what used to strand overrides; even with the subtractive
# restore it means two live reloads fighting over one uvicorn worker, which is
# never what a test wants. Acquisition has a timeout and degrades loudly rather
# than hanging the suite (a leaked context would otherwise be terminal).
_SETTINGS_SERIALIZE = threading.Lock()
_SETTINGS_SERIALIZE_TIMEOUT = 120.0


@contextlib.contextmanager
def server_settings(**overrides):
    """
    Context manager that temporarily applies Django settings overrides on the
    running asgi_local test server, then restores the original settings on exit.

    WHY THIS EXISTS — and why override_settings() does NOT work here:
    ----------------------------------------------------------------
    opts.client makes real HTTP calls to a separate asgi_local uvicorn process.
    Django's override_settings() only patches the *test process* — the server
    process has its own Django settings loaded at startup and never sees the
    patch. Code like this silently does nothing to the server:

        with override_settings(BOUNCER_REQUIRE_TOKEN=True):   # WRONG
            resp = opts.client.post('/api/login', ...)

    The correct way is to write the override to var/django.conf and let uvicorn
    reload. asgi_local is started with --reload-include '*.conf' specifically to
    support this pattern.

    Usage:
        with th.server_settings(BOUNCER_REQUIRE_TOKEN=True):
            resp = opts.client.post('/api/login', {'username': 'x', 'password': 'y'})
            assert_eq(resp.status_code, 403, ...)

    The context manager:
      1. Writes the overrides into var/django.conf (merging with existing values)
      2. Waits for the NEW uvicorn worker to come up running that config
      3. Yields — your test runs here against the live server with new settings
      4. Removes ONLY the keys it set, restoring their previous lines
      5. Waits for the new worker again

    Raises RuntimeError if the server does not come back up within the timeout.

    HOW THE WAIT WORKS
    ------------------
    Steps 2 and 5 used to be fixed sleeps — 1.5s in, 3s out — sized so the OLD
    worker had certainly exited before we polled. It could not simply poll,
    because the old process keeps answering until it dies, so "the server
    responds" did not mean "the server responds with my config". At ~4.5s per
    context that was most of the cost of every module that overrides settings.

    Now the worker writes var/asgi_ready.json at startup with its pid and the
    sha256 of the django.conf it loaded, and we wait for a signal that is BOTH a
    different pid and the fingerprint we just wrote. That is an exact answer to
    the question the sleep was approximating, so the wait costs what the reload
    actually costs.

    Two subtleties worth keeping:
      - A write that does not change the file is skipped entirely, and so is its
        wait. uvicorn reloads on the write event rather than a content diff, so
        rewriting identical bytes would queue a restart whose fingerprint already
        matches — we would return immediately and the restart would land inside
        the next test.
      - If var/asgi_ready.json does not exist at all, the old sleep-based path is
        used unchanged. django-mojo ships testit to projects whose _asgi.py does
        not write the signal, and they must keep working.

    Assumes ONE uvicorn worker, which is what bin/asgi_local starts. Under
    multiple workers a probe answered by a different, un-restarted worker would
    satisfy "different pid" while the old settings were still live somewhere.

    RESTORE IS SUBTRACTIVE (maestro item 543)
    -----------------------------------------
    Step 4 used to write back a whole-file snapshot taken on the way in. Test
    modules run as THREADS, so a second context could snapshot the file while
    the first one's override was live and then write that stale snapshot back on
    exit — re-introducing the first context's key and stranding it in
    var/django.conf for good. Now the snapshot is taken INSIDE the lock and
    holds only the lines for the keys being overridden; the restore removes
    exactly those keys from the file as it stands and leaves every other line
    alone. Whole contexts are serialized against each other on top of that.

    CAUTION: overrides are written to var/django.conf in CLEARTEXT. Do not pass
    a real credential you would mind sitting in a gitignored file — and if a
    run does strand one, the runner's end-of-run drift check names the key (it
    never prints the value).
    """
    from mojo.helpers import paths
    host, port = _read_dev_server_conf()
    logger = logit.get_logger("testit", "testit.log")

    # Both reloads below kill the uvicorn worker, and with it every in-flight
    # HTTP or websocket request. Hold the server exclusively so no RestClient
    # request or WsClient socket spans either restart (see testit/server_lock.py).
    # Degrades to the old unsynchronized behavior on timeout rather than hanging
    # the suite.
    from testit import server_lock

    # One settings context at a time, process-wide. The timeout is the liveness
    # valve: a context that somehow never released must not deadlock the run.
    serialized = _SETTINGS_SERIALIZE.acquire(timeout=_SETTINGS_SERIALIZE_TIMEOUT)
    if not serialized:
        logger.error(
            f"[server_settings] proceeding WITHOUT the serialization lock after "
            f"{_SETTINGS_SERIALIZE_TIMEOUT}s — another settings context is still "
            f"open. Overrides {sorted(overrides.keys())} may interleave with it."
        )
    try:
        # Resolved under the lock so a test that redirects VAR_ROOT cannot be
        # seen half-applied by a context waiting to start.
        conf_path = paths.VAR_ROOT / 'django.conf'
        with server_lock.exclusive(logger=logger):
            # Which worker is serving right now? Captured before the write so we
            # can insist on a DIFFERENT process afterwards.
            before = _read_ready()
            signalled = before is not None

            snapshot, sha, changed = _conf_apply(conf_path, overrides)

            if signalled:
                if changed:
                    # The overrides are already on disk. If the wait fails we MUST
                    # take them back off before propagating: this raise happens
                    # before the try/yield/finally below is entered, so nothing
                    # else would ever restore them, and uvicorn (--reload-include
                    # '*.conf') would then serve them to every later test. That is
                    # the #543 leak reached through a different door.
                    try:
                        _wait_for_worker(host, port, sha, before[0])
                    except Exception:
                        _conf_restore(conf_path, snapshot)
                        raise
                elif before[1] is not None and before[1] != sha:
                    # Nothing to reload, but the worker is not running the file we
                    # just read either — someone else wrote it, or a previous
                    # context stranded a key. Proceeding would run the test against
                    # settings nobody chose, so fail loudly instead.
                    _conf_restore(conf_path, snapshot)
                    raise RuntimeError(
                        "server_settings: django.conf needed no change, but the "
                        f"running worker (pid {before[0]}) reports config "
                        f"{(before[1] or '')[:12]} rather than {sha[:12]}. Another "
                        "writer or a stranded override is in play — refusing to "
                        f"run with overrides {sorted(overrides.keys())} unverified."
                    )
                # else: the file already said what we wanted AND the running
                # worker confirms it loaded exactly this file. Nothing to wait for.
            else:
                # No readiness signal (older testproject, or a consumer project
                # whose _asgi.py does not write one). Fall back to the timing
                # guess this replaced.
                _SLEEP(1.5)
                if not _POLL(host, port, timeout=10):
                    _conf_restore(conf_path, snapshot)
                    raise RuntimeError(
                        f"server_settings: server at {host}:{port} did not come back up "
                        f"after writing overrides {sorted(overrides.keys())}"
                    )

            try:
                yield
            finally:
                during = _read_ready() if signalled else None
                restored_sha, restored_changed = _conf_restore(conf_path, snapshot)
                if signalled:
                    if restored_changed:
                        _wait_for_worker(host, port, restored_sha,
                                         during[0] if during else None)
                else:
                    # Fallback only. The sleep must outlast the OLD worker (still
                    # holding the overrides), or the poll answers from it and the
                    # next test still sees this context's settings.
                    _SLEEP(3)
                    if not _POLL(host, port, timeout=10):
                        raise RuntimeError(
                            f"server_settings: server at {host}:{port} did not come back up "
                            f"after restoring django.conf"
                        )
    finally:
        if serialized:
            _SETTINGS_SERIALIZE.release()


class assert_raises:
    def __init__(self, expected_exception):
        self.expected_exception = expected_exception

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            raise AssertionError(f"Expected {self.expected_exception.__name__} to be raised, but nothing was raised")

        if not issubclass(exc_type, self.expected_exception):
            raise AssertionError(f"Expected {self.expected_exception.__name__}, but got {exc_type.__name__}")

        self.exception = exc_val
        return True  # suppresses the exception


# ---------------------------------------------------------------------------
# Job execution
# ---------------------------------------------------------------------------
#
# WHY A SYNCHRONOUS DRAIN — and why tests must NOT rely on a job daemon:
# ---------------------------------------------------------------------
# Job handlers are exactly the code that talks to AWS, ACME and DNS providers,
# so a test has to be able to `mock.patch` them. A real job engine daemon runs
# in a SEPARATE process and would never see those patches — the same trap that
# makes `override_settings()` useless against `opts.client` (see
# `server_settings` above). It would also execute a snapshot of the code it
# imported at startup, and force every test into poll-and-sleep.
#
# So `run_jobs()` executes pending jobs INLINE, in the test process:
#   - `mock.patch` works, because it is the same interpreter
#   - it runs the code you are editing right now, not a daemon's stale copy
#   - it is an explicit barrier: publish, drain, assert. No sleeps, no races.
#
# The real `jobs.publish()` path is still exercised end to end — a Job row is
# written, the payload round-trips through JSON, and the id is popped off the
# real Redis queue — so serialization and channel-routing bugs still surface.
#
# NOTE: do not run a job-engine daemon during the suite. It would race this
# drain for the same queue, and any job it won would execute in the daemon's
# process where the test's patches do not apply.


def _drain_engine(channels):
    """A JobEngine used only for its synchronous `execute_job`, never started."""
    from mojo.apps.jobs.job_engine import JobEngine

    engine = getattr(_thread_local, "drain_engine", None)
    if engine is None:
        engine = JobEngine(channels=list(channels), runner_id="testit-drain")
        _thread_local.drain_engine = engine
    return engine


def _job_channels(channel=None):
    from mojo.helpers.settings import settings
    from mojo.apps.jobs import DEFAULT_CHANNELS

    if channel:
        return [channel] if isinstance(channel, str) else list(channel)
    # publish() no longer reroutes unlisted channels onto "default", so the
    # drain has to cover every channel the framework actually publishes to.
    channels = settings.get("JOBS_CHANNELS", DEFAULT_CHANNELS)
    if isinstance(channels, str):
        channels = [channels]
    return list(channels)


def promote_scheduled_jobs(channel=None, now=None):
    """
    Move due jobs out of the scheduled ZSET into their queue.

    This is the one thing the Scheduler daemon does that matters for a test:
    a job published with `delay=`/`run_at=` lands in a ZSET and is invisible to
    the queue until promoted. Returns how many were promoted.
    """
    from mojo.apps.jobs.adapters import get_adapter
    from mojo.apps.jobs.keys import JobKeys
    from mojo.helpers import dates

    redis = get_adapter()
    keys = JobKeys()
    now = now or dates.utcnow()
    cutoff = now.timestamp() * 1000
    promoted = 0

    for ch in _job_channels(channel):
        for zset in (keys.sched(ch), keys.sched_broadcast(ch)):
            due = redis.zrangebyscore(zset, 0, cutoff) or []
            for job_id in due:
                redis.rpush(keys.queue(ch), job_id)
                redis.zrem(zset, job_id)
                promoted += 1
    return promoted


@contextlib.contextmanager
def capture_publishes(match, side_effect=None, result=None):
    """
    Capture the `jobs.publish` calls a test cares about — forward the rest.

    `mock.patch.object(jobs, "publish", <recorder>)` is process-global while
    test modules run as parallel threads: a foreign module's REAL publish that
    lands inside the patched window is swallowed, its job ids come back fake,
    and its tests fail with nothing on the queue (the 15_deploy_orchestrate /
    test_run_jobs_helper flake). This capture keeps the recording semantics
    but only for calls the predicate claims; everything else goes through to
    the real publish untouched. It registers through jobs' _capture_router
    hook (item #2558) rather than rebinding the module attribute, so
    import-time binders are covered and any number of concurrent captures
    compose without a wrap/restore race.

        with th.capture_publishes(lambda c: c["func"] == MY_JOB) as calls:
            service.do_thing()
        assert calls[0]["channel"] == "mine"

    Args:
        match: predicate(call_dict) -> bool. REQUIRED — an always-True match
            recreates the cross-thread bug, so scope it to the funcs or
            channels the test owns. Positional (func, payload) arguments are
            normalized into the dict before matching.
        side_effect: exception instance to raise for MATCHING calls, for
            tests exercising their own publish-failure path.
        result: fixed return value for matching calls; default
            "fake-job-<n>".

    Yields the list of captured call dicts. Captured calls are NOT queued.
    """
    import mojo.apps.jobs as jobs_module

    captured = []
    entry = {"match": match, "side_effect": side_effect,
             "result": result, "captured": captured}
    with _PUBLISH_CAPTURE_LOCK:
        _PUBLISH_CAPTURES.append(entry)
        jobs_module._capture_router = _publish_capture_router
    try:
        yield captured
    finally:
        with _PUBLISH_CAPTURE_LOCK:
            _PUBLISH_CAPTURES.remove(entry)
            if not _PUBLISH_CAPTURES:
                jobs_module._capture_router = None


_PUBLISH_CAPTURES = []
_PUBLISH_CAPTURE_LOCK = threading.Lock()


def _publish_capture_router(call):
    """jobs.publish consults this via its _capture_router hook (item #2558).

    Registry-based instead of wrap-based: rebinding jobs.publish missed
    import-time binders and two overlapping wrap/restore pairs could strand a
    stale wrapper. First matching capture wins; an unmatched call returns
    (False, None) and publish proceeds for real.
    """
    with _PUBLISH_CAPTURE_LOCK:
        entries = list(_PUBLISH_CAPTURES)
    for entry in entries:
        if entry["match"](call):
            entry["captured"].append(call)
            if entry["side_effect"] is not None:
                raise entry["side_effect"]
            if entry["result"] is not None:
                return True, entry["result"]
            return True, f"fake-job-{len(entry['captured'])}"
    return False, None


def run_jobs(channel=None, max_jobs=100, include_scheduled=True):
    """
    Execute every pending job synchronously, in THIS process, then return.

    The explicit barrier between publishing and asserting:

        jobs.publish(func="app.asyncjobs.do_thing", payload={...})
        th.run_jobs()
        assert row.status == "done"

    Args:
        channel: one channel, a list of them, or None for JOBS_CHANNELS.
        max_jobs: safety stop, so a handler that re-publishes itself cannot
            spin forever.
        include_scheduled: also promote due `delay=`/`run_at=` jobs first.

    Returns:
        objict(count, job_ids, hit_limit)
    """
    from mojo.apps.jobs.adapters import get_adapter
    from mojo.apps.jobs.keys import JobKeys

    channels = _job_channels(channel)
    redis = get_adapter()
    keys = JobKeys()

    if include_scheduled:
        promote_scheduled_jobs(channel=channels)

    engine = _drain_engine(channels)
    executed = []
    hit_limit = False

    while True:
        if len(executed) >= max_jobs:
            hit_limit = True
            break

        # llen first so an empty queue costs nothing — brpop would block for
        # its full timeout on every drain that finds nothing left.
        target = None
        for ch in channels:
            if redis.llen(keys.queue(ch)) > 0:
                target = ch
                break
        if target is None:
            break

        popped = redis.brpop([keys.queue(target)], timeout=1)
        if not popped:
            break
        _queue_key, job_id = popped

        engine.execute_job(target, job_id)
        executed.append(job_id)

    return objict(count=len(executed), job_ids=executed, hit_limit=hit_limit)


def clear_jobs(channel=None, delete_rows=True):
    """
    Drop pending jobs so a module starts from a known state.

    Tests run against a long-lived database and a shared Redis, so a job left
    queued by an earlier module would otherwise be picked up by the first
    `run_jobs()` that happens to run after it.

    `channel` scopes the WHOLE call, rows included. Modules run as parallel
    threads against one Redis and one database, so a module that isolates
    itself on a private channel has to stay invisible to everyone else's
    cleanup: a global row delete would strip the Job rows out from under jobs
    still queued on a channel this call never touched, leaving queue entries
    with nothing behind them.
    """
    from mojo.apps.jobs.adapters import get_adapter
    from mojo.apps.jobs.keys import JobKeys

    redis = get_adapter()
    keys = JobKeys()
    channels = _job_channels(channel)

    for ch in channels:
        redis.delete(keys.queue(ch))
        redis.delete(keys.sched(ch))
        redis.delete(keys.sched_broadcast(ch))
        redis.delete(keys.processing(ch))

    if delete_rows:
        from mojo.apps.jobs.models import Job
        Job.objects.filter(status__in=["pending", "running"],
                           channel__in=channels).delete()


def pending_job_count(channel=None):
    """How many jobs are sitting in the immediate queues right now."""
    from mojo.apps.jobs.adapters import get_adapter
    from mojo.apps.jobs.keys import JobKeys

    redis = get_adapter()
    keys = JobKeys()
    return sum(redis.llen(keys.queue(ch)) for ch in _job_channels(channel))
