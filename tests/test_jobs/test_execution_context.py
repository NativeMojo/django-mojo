from testit import helpers as th
import threading


@th.unit_test("job execution context is immutable nested-safe and cleared")
def test_execution_context_lifecycle(opts):
    from mojo.apps.jobs.execution_context import current, execution

    th.assert_eq(current(), None, "worker threads must begin without inherited job identity")
    with execution("job-1", "pkg.func", 2, "priority", "runner-1", broadcast=False) as value:
        th.assert_eq(current(), value, "the active job must be visible to trusted call sites")
        with th.assert_raises(RuntimeError):
            with execution("job-2", "pkg.other", 1, "priority", "runner-1"):
                pass
    th.assert_eq(current(), None, "job identity must clear in finally")


@th.unit_test("execution identity is generated rather than caller supplied")
def test_execution_identity_is_generated(opts):
    from mojo.apps.jobs.execution_context import execution

    with execution("job-1", "pkg.func", 1, "default", "runner-1") as value:
        th.assert_true(len(value["execution_id"]) == 32,
                       "each execution needs a fresh bounded correlation identity")


@th.unit_test("job execution context does not leak into a fresh worker thread")
def test_execution_context_thread_isolation(opts):
    from mojo.apps.jobs.execution_context import current, execution, request_engine_shutdown

    observed = []
    drain = threading.Event()
    with execution("job-1", "pkg.func", 1, "default", "runner-1", shutdown=drain.set):
        thread = threading.Thread(target=lambda: observed.append((current(), request_engine_shutdown())))
        thread.start()
        thread.join(timeout=2)
    th.assert_eq(observed, [(None, False)], "a new thread inherited job identity or engine control")
    th.assert_true(not drain.is_set(), "another thread triggered this job's drain")


@th.unit_test("engine shutdown stays private and clears when the job raises")
def test_execution_shutdown_lifecycle(opts):
    from mojo.apps.jobs import execution_context as context

    drain = threading.Event()
    with th.assert_raises(RuntimeError):
        with context.execution("job-1", "pkg.func", 1, "default", "runner-1",
                               runner_started="2027-01-01T00:00:00Z", shutdown=drain.set) as value:
            identity = context.current()
            th.assert_eq(set(identity), {"execution_id", "job_id", "function", "attempt",
                                         "channel", "runner", "broadcast"},
                         "job identity must contain only serializable provenance")
            th.assert_eq(value, {**identity, "_runner_started": "2027-01-01T00:00:00Z"},
                         "execution yielded private engine state")
            th.assert_eq(context.current_runner_incarnation(),
                         {"runner_id": "runner-1", "started": "2027-01-01T00:00:00Z"},
                         "runner identity exposed private engine control")
            th.assert_true(context.request_engine_shutdown(), "job lacked its shutdown binding")
            th.assert_true(drain.is_set(), "shutdown request missed its engine")
            raise RuntimeError("handler failed")
    th.assert_eq(context.current(), None, "failed job left identity behind")
    th.assert_eq(context.request_engine_shutdown(), False, "failed job left engine control behind")


@th.unit_test("a delayed handoff targets only the engine that scheduled it")
def test_delayed_shutdown_targets_original_engine(opts):
    from mojo.apps.jobs import execution_context as context

    original, replacement = threading.Event(), threading.Event()
    with context.execution("job-1", "pkg.func", 1, "default", "runner-1", shutdown=original.set):
        shutdown = context._current_shutdown()
    th.assert_eq(context._current_shutdown(), None, "completed job left its engine bound")
    with context.execution("job-2", "pkg.func", 1, "default", "runner-2", shutdown=replacement.set):
        shutdown()
    th.assert_true(original.is_set(), "handoff failed to retire the original engine")
    th.assert_true(not replacement.is_set(), "handoff retired a replacement engine")
