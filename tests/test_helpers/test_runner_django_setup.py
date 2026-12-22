"""The Django decorators set Django up once per process, not before every test.

`django.setup()` reconfigures logging: it holds the global logging lock while it
takes each handler's lock in turn. Closing a file handler takes the same two
locks in the opposite order. With `django.setup()` in front of every test, a
test closing its log file on one worker could deadlock with the next test
starting on another, and the whole run froze. The check runs in a fresh
interpreter: a blocked worker in this process would stall the real run.
"""
import json
import os
import subprocess
import sys
import tempfile

from testit import helpers as th

TESTIT_TIER = "bug"

SCRIPT = """
import json, logging, os, sys, threading
root, tmpdir = sys.argv[1:]
sys.path.insert(0, root)
from mojo.helpers import paths
paths.configure_paths(os.path.join(tmpdir, "config", "settings", "__init__.py"), 1)
from django.apps import apps
from django.conf import settings
settings.configure(INSTALLED_APPS=[], DATABASES={})
from testit import helpers as th

calls = []

@th.django_unit_setup()
def setup_probe(opts):
    calls.append(("setup", apps.ready))

@th.django_unit_test("probe")
def test_probe(opts):
    calls.append(("test", apps.ready))

ready_at_start = apps.ready
setup_probe(None)
test_probe(None)
first_calls = list(calls)

def finishes_while_a_handler_is_locked(func):
    # A new handler each time: a reconfigure drops the ones it has closed.
    handler = logging.FileHandler(os.path.join(tmpdir, func.__name__ + ".log"))
    worker = threading.Thread(target=func, args=(None,), daemon=True)
    handler.acquire()
    try:
        worker.start()
        worker.join(5)
        return not worker.is_alive()
    finally:
        handler.release()
        worker.join(5)
        handler.close()

result = {
    "ready_at_start": ready_at_start,
    "first_calls": first_calls,
    "setup_finished": finishes_while_a_handler_is_locked(setup_probe),
    "test_finished": finishes_while_a_handler_is_locked(test_probe),
}
print()
print(json.dumps(result))
"""


def _repo_root():
    import testit
    return os.path.dirname(os.path.dirname(os.path.abspath(testit.__file__)))


@th.unit_test("a test starts while another thread holds a log handler's lock")
def test_decorators_do_not_wait_for_log_handlers(opts):
    with tempfile.TemporaryDirectory() as tmpdir:
        proc = subprocess.run([sys.executable, "-c", SCRIPT, _repo_root(), tmpdir],
                              capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, \
        f"the probe process failed (rc={proc.returncode}): {proc.stderr[-2000:]}"
    result = json.loads(proc.stdout.strip().splitlines()[-1])

    assert result["ready_at_start"] is False, \
        "control: Django was already set up, so the first-call check proves nothing"
    assert result["first_calls"] == [["setup", True], ["test", True]], \
        f"both decorators must run their function with Django set up, got {result['first_calls']}"
    assert result["setup_finished"], \
        "django_unit_setup waited for a log handler's lock: it reconfigured logging again"
    assert result["test_finished"], \
        "django_unit_test waited for a log handler's lock: it reconfigured logging again"
