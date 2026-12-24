"""A test run that stops making progress ends itself and says where it stuck.

A full run once deadlocked on the logging locks and sat idle for nine hours:
nothing in the runner noticed, and the slow-test watchdog that should have
reported it was blocked too, because it logged. Each check here starts a real
run of a small temp project in its own process, so the stuck run is never this
one.
"""
import json
import os
import subprocess
import sys
import tempfile

from testit import helpers as th

TESTIT_TIER = "framework"

# Holds the global logging lock for good, as the original deadlock did.
STUCK = '''
import logging, threading
from testit import helpers as th

@th.django_unit_test()
def test_never_returns(opts):
    with logging._lock:
        threading.Event().wait()
'''

SLOW = '''
import time
from testit import helpers as th

@th.django_unit_test()
def test_takes_a_while(opts):
    time.sleep(4)
'''

QUICK = '''
from testit import helpers as th

@th.django_unit_test()
def test_finishes_at_once(opts):
    pass
'''

LAUNCHER = '''
import os, sys
root = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, root)
from mojo.helpers import paths
paths.configure_paths(os.path.join(root, "project", "config", "settings", "__init__.py"), 1)
sys.path.insert(0, os.path.join(str(paths.APPS_ROOT), "tests"))
from django.conf import settings
settings.configure(INSTALLED_APPS=[], DATABASES={}, ROOT_URLCONF="no_urls")
import django
django.setup()
from testit import runner
argv = ["--agent", "--no-maestro", "-j", "2"]
runner.claim_run(argv)
runner.main(runner.setup_parser(argv))
'''

# Maestro runs its test files in worker processes of its own: it replaces
# `_run_module_in_thread`, and this process only waits. The wait here outlasts
# the limit, and no test file has started in this process by then.
OWN_WORKERS = LAUNCHER.replace("argv = [", '''
import time
run_here = runner._run_module_in_thread
def dispatch(opts, record, tracker):
    watch = runner._SlowTestWatchdog(runner._slow_dump_threshold())
    watch.start()
    time.sleep(4)
    watch.stop()
    return run_here(opts, record, tracker)
runner._run_module_in_thread = dispatch
argv = [''', 1)


def _repo_root():
    import testit
    return os.path.dirname(os.path.dirname(os.path.abspath(testit.__file__)))


def _run_project(root, packages, script=LAUNCHER, **env):
    """Run the runner over `packages` ({name: test source}) in a temp project.
    Returns (completed process, report, var root)."""
    for name in ("mojo", "testit"):
        os.symlink(os.path.join(_repo_root(), name), os.path.join(root, name))
    project = os.path.join(root, "project")
    for name, source in packages.items():
        package = os.path.join(project, "apps", "tests", name)
        os.makedirs(package)
        with open(os.path.join(package, "__init__.py"), "w") as fh:
            fh.write('TESTIT = {"tier": "core"}\n')
        with open(os.path.join(package, "probe.py"), "w") as fh:
            fh.write(source)
    launcher = os.path.join(root, "launch.py")
    with open(launcher, "w") as fh:
        fh.write(script)
    child_env = {key: value for key, value in os.environ.items()
                 if key != "DJANGO_SETTINGS_MODULE"}
    child_env.update(env)
    proc = subprocess.run([sys.executable, launcher], env=child_env, cwd=root,
                          capture_output=True, text=True, timeout=40)
    var_root = os.path.join(project, "var")
    with open(os.path.join(var_root, "test_failures.json"), encoding="utf-8") as fh:
        return proc, json.load(fh), var_root


@th.unit_test("a stuck run stops itself, says why and saves every thread's stack")
def test_stuck_run_stops_with_stacks(opts):
    with tempfile.TemporaryDirectory() as root:
        proc, report, var_root = _run_project(
            root, {"test_stuck": STUCK, "test_quick": QUICK},
            TESTIT_STALL_SECS="2", TESTIT_SLOW_DUMP_SECS="1")
        output = proc.stdout + proc.stderr
        assert proc.returncode == 1, \
            f"a stuck run must exit 1, got {proc.returncode}: {output[-2000:]}"
        assert report["status"] == "refused", \
            f"a stuck run is not a result, got status {report['status']!r}"
        codes = [reason["code"] for reason in report["reasons"]]
        assert codes == ["stalled"], f"the report must say the run stalled, got {codes}"
        message = report["reasons"][0]["message"]
        assert "test_stuck:probe:test_never_returns" in message, \
            f"the reason must name the test that was running, got {message!r}"
        assert "test_finishes_at_once" not in message, \
            f"a test that finished was not running, got {message!r}"
        assert message.strip() in output, \
            f"the reason must be printed too, got {output[-2000:]}"

        stacks_path = os.path.join(var_root, "logs", "testit_stall.log")
        assert stacks_path in message, f"the reason must point at the stacks, got {message!r}"
        with open(stacks_path, encoding="utf-8") as fh:
            stacks = fh.read()
        assert "in test_never_returns" in stacks, \
            f"the stacks must show where the test is stuck, got {stacks[-2000:]}"


@th.unit_test("a finished worker is not reported as a slow test")
def test_finished_worker_is_not_slow(opts):
    with tempfile.TemporaryDirectory() as root:
        proc, report, var_root = _run_project(
            root, {"test_slow": SLOW, "test_quick": QUICK},
            TESTIT_STALL_SECS="0", TESTIT_SLOW_DUMP_SECS="1")
        assert proc.returncode == 0 and report["status"] == "passed", \
            f"control: the run must pass, got rc={proc.returncode}: {proc.stdout[-2000:]}{proc.stderr[-2000:]}"
        slow = [entry["test"] for entry in report["slow_stacks"]]
        assert slow == ["test_slow:probe:test_takes_a_while"], \
            f"only the test still running is slow, got {slow}"
        with open(os.path.join(var_root, "logs", "testit.log"), encoding="utf-8") as fh:
            log = fh.read()
        assert "SLOW TEST" in log and "in test_takes_a_while" in log, \
            f"testit.log must hold the slow test's stacks, got {log[-1000:]}"


@th.unit_test("a run whose tests run in a project's own worker processes is not stuck")
def test_own_workers_are_not_a_stall(opts):
    with tempfile.TemporaryDirectory() as root:
        proc, report, _var_root = _run_project(
            root, {"test_one": QUICK, "test_two": QUICK}, script=OWN_WORKERS,
            TESTIT_STALL_SECS="2", TESTIT_SLOW_DUMP_SECS="30")
        output = proc.stdout + proc.stderr
        assert proc.returncode == 0 and report["status"] == "passed", \
            f"the run must pass, got rc={proc.returncode} {report.get('reasons')}: {output[-2000:]}"
        assert report["passed"] == 2, f"both tests must run, got {report['passed']}"
