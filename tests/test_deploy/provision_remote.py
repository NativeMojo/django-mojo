"""#14765: a fresh build that waits on cloud-init recovers the OS Python error once.

`remote.wait_for_cloud_init` is driven against a fake node: a runner that
answers by command, a fake monotonic clock and a sleeper that advances it.
Nothing here reaches a network or a real host.

The version the node is checked against is the one stage1 wrote to its per-boot
marker after its own successful pin (apply's stamped version, A). The CLI
running `configure` may be a different release (B); it must play no part.
"""

import json

from testit import helpers as th


SIGNATURE = ("Traceback (most recent call last):\n"
             "importlib.metadata.PackageNotFoundError: "
             "No package metadata was found for cloud-init")
APPLY_PIN = "1.40.2"        # A: what apply stamped into stage1
REPAIRED = json.dumps({"outcome": "repaired", "exit": 0})


def _cli_version():
    import mojo
    return mojo.__version__


class Node:
    """A booting node, seen over SSH.

    `states` is what the node looks like at each readiness poll, in order; the
    last one repeats. Each is (marker_root_owned, marker_text, installed),
    where marker_text None means no marker and installed None means the
    helper does not import.
    """

    def __init__(self, states, first=(1, "", SIGNATURE), repair=(0, REPAIRED, ""),
                 second=(0, "status: done", ""), first_cost=60, root_installed=None):
        self.states = list(states)
        # The version root's interpreter imports, when it differs from what
        # the SSH account's would (user site-packages; Brenda 315158 #2).
        self.root_installed = root_installed
        self.starts = []
        self.first = first
        self.repair = repair
        self.second = second
        self.first_cost = first_cost
        self.now = 1000.0
        self.calls = []
        self.timeouts = []
        self.poll = -1

    def clock(self):
        return self.now

    def sleeper(self, seconds):
        self.calls.append(f"sleep {seconds}")
        self.now += seconds

    def _state(self):
        return self.states[min(self.poll, len(self.states) - 1)]

    def run(self, cmd, timeout=900):
        self.calls.append(cmd)
        self.timeouts.append((cmd, timeout))
        self.starts.append((cmd, self.now - 1000.0))
        self.now += 1
        if cmd == "cloud-init status --wait":
            self.now += self.first_cost
            return self.first
        if cmd.startswith("sudo test -O "):
            self.poll += 1
            owned, marker, _ = self._state()
            return (0, "", "") if (owned and marker is not None) else (1, "", "")
        if cmd.startswith("sudo cat "):
            _, marker, _ = self._state()
            return (0, marker, "") if marker is not None else (1, "", "No such file")
        if cmd.startswith(("/usr/bin/python3 -E -P", "sudo /usr/bin/python3 -E -P")) \
                and " -c " in cmd:
            _, _, installed = self._state()
            if cmd.startswith("sudo ") and self.root_installed is not None:
                installed = self.root_installed
            if installed is None:
                return 1, "", "ModuleNotFoundError: No module named 'mojo.deploy.os_python'"
            return 0, installed, ""
        if "mojo.deploy.os_python repair" in cmd:
            return self.repair
        if cmd == "/usr/local/bin/cloud-init status --wait":
            return self.second
        if "config_sync" in cmd:
            return 0, "", ""
        return 0, "", ""

    def count(self, needle):
        return sum(1 for c in self.calls if needle in c)


def _wait(node):
    from mojo.deploy.provision import remote
    findings = []
    ok = remote.wait_for_cloud_init(node.run, "node-1", findings,
                                    sleeper=node.sleeper, clock=node.clock)
    return ok, findings


def _codes(findings):
    return [f.code for f in findings]


def _blind(findings):
    from mojo.deploy.provision import report
    return [f for f in findings if f.status == report.BLIND]


REPAIR = "sudo /usr/bin/python3 -E -P -s -m mojo.deploy.os_python repair --no-reload --json"
DEADLINE = 1800
SECOND = "/usr/local/bin/cloud-init status --wait"


@th.django_unit_test("#14765: the bootstrap window waits; this boot's pin then gets one no-reload repair")
def test_waits_for_pinned_helper_then_repairs_once(opts):
    cli = _cli_version()
    th.assert_true(cli != APPLY_PIN, "the fixture needs the CLI at a different version from apply's pin")
    node = Node([
        (False, None, cli),            # bootstrap: unpinned B imports, no marker yet
        (False, None, cli),
        (True, APPLY_PIN, APPLY_PIN),  # pinned to A, marker published
    ])
    ok, findings = _wait(node)
    th.assert_true(ok, f"a repaired node must pass: {findings}")
    th.assert_eq(node.count("os_python repair"), 1, f"exactly one repair: {node.calls}")
    th.assert_true(REPAIR in node.calls, f"the repair is the pinned helper, without a reload: {node.calls}")
    th.assert_eq(node.calls.count(SECOND), 1, "exactly one second wait, through the shadowed cloud-init")
    first_repair = node.calls.index(REPAIR)
    marker_reads = [i for i, c in enumerate(node.calls) if c.startswith("sudo cat ")]
    th.assert_true(marker_reads and first_repair > marker_reads[-1],
                   "the repair runs only after the marker was read")
    th.assert_eq(node.count("sudo test -O"), 3, "it polled until the marker existed")
    th.assert_true(any(c.startswith("sleep 15") for c in node.calls), "it polls every 15 seconds")
    th.assert_true("cloud_init.repaired" in _codes(findings), f"the repair is reported: {_codes(findings)}")
    th.assert_eq(_blind(findings), [], "no BLIND finding on a recovered node")


@th.django_unit_test("#14765: a marker for A with B installed is never ready")
def test_marker_installed_mismatch_is_not_ready(opts):
    node = Node([(True, APPLY_PIN, _cli_version())])
    ok, findings = _wait(node)
    th.assert_true(not ok, "a version mismatch must not pass")
    th.assert_eq(node.count("os_python repair"), 0, "no repair without a matching helper")
    th.assert_eq(node.count(SECOND), 0, "no second wait")
    blind = _blind(findings)
    th.assert_true(blind and blind[-1].code == "cloud_init.failed", f"BLIND cloud_init.failed: {findings}")
    th.assert_true("pinned repair helper not ready" in blind[-1].message, blind[-1].message)
    th.assert_true(node.now <= 1000.0 + 1800 + 20, f"the poll stays inside the one deadline: {node.now - 1000}")


@th.django_unit_test("#14765: a marker not owned by root, or malformed, is never ready")
def test_untrusted_marker_is_not_ready(opts):
    for label, state in (
            ("not root-owned", (False, APPLY_PIN, APPLY_PIN)),
            ("two lines", (True, APPLY_PIN + "\n1.0.0", APPLY_PIN)),
            ("spaces", (True, "1.40.2 && reboot", "1.40.2 && reboot")),
            ("empty", (True, "", ""))):
        node = Node([state])
        ok, findings = _wait(node)
        th.assert_true(not ok, f"{label}: must not pass")
        th.assert_eq(node.count("os_python repair"), 0, f"{label}: no repair")
        th.assert_true(_blind(findings), f"{label}: stays BLIND")


@th.django_unit_test("#14765: same-version control: A equal to the CLI passes the same way")
def test_same_version_control(opts):
    cli = _cli_version()
    node = Node([(False, None, cli), (True, cli, cli)])
    ok, findings = _wait(node)
    th.assert_true(ok, f"same version must pass: {findings}")
    th.assert_eq(node.count("os_python repair"), 1, "one repair")


@th.django_unit_test("#14765: a refused or failed repair, or a failed second wait, stays BLIND")
def test_repair_or_second_wait_failure_stays_blind(opts):
    refused = json.dumps({"outcome": "refused", "exit": 3})
    for label, kwargs, outcome in (
            ("refused", {"repair": (3, refused, "refused: /usr/local/bin/cloud-init is not ours")}, "refused"),
            ("failed", {"repair": (1, json.dumps({"outcome": "failed", "exit": 1}), "verify failed")}, "failed"),
            ("no json", {"repair": (1, "", "Traceback\nImportError: boom")}, None),
            ("second wait", {"second": (1, "status: error", "PackageNotFoundError")}, None)):
        node = Node([(True, APPLY_PIN, APPLY_PIN)], **kwargs)
        ok, findings = _wait(node)
        th.assert_true(not ok, f"{label}: must not pass")
        th.assert_eq(node.count("os_python repair"), 1, f"{label}: one repair, never retried")
        th.assert_true(node.calls.count(SECOND) <= 1, f"{label}: at most one second wait")
        if label != "second wait":
            th.assert_eq(node.calls.count(SECOND), 0, f"{label}: no second wait after a failed repair")
        blind = _blind(findings)
        th.assert_true(blind and blind[-1].code == "cloud_init.failed", f"{label}: {findings}")
        if outcome:
            th.assert_true(outcome in blind[-1].message, f"{label}: names the outcome: {blind[-1].message}")


@th.django_unit_test("#14765: a generic error, a timeout or an SSH failure gets no poll and no repair")
def test_other_failures_are_left_alone(opts):
    long_err = "\n".join(f"line {i} " + "x" * 200 for i in range(12))
    for label, first in (
            ("generic", (1, "status: error", "some other failure\n" + long_err)),
            ("timeout", (124, "", "timed out after 1800s " + SIGNATURE)),
            ("ssh", (255, "", "ssh: connect to host: Connection refused " + SIGNATURE))):
        node = Node([(True, APPLY_PIN, APPLY_PIN)], first=first)
        ok, findings = _wait(node)
        th.assert_true(not ok, f"{label}: must not pass")
        th.assert_eq(node.calls, ["cloud-init status --wait"], f"{label}: nothing after the first wait: {node.calls}")
        message = _blind(findings)[-1].message
        if label == "generic":
            th.assert_true("line 11" in message and "line 6" not in message,
                           f"{label}: the last five non-empty stderr lines: {message}")
            th.assert_true(len(message) < 700, f"{label}: the tail is bounded: {len(message)}")


@th.django_unit_test("#14765: the poll and the second wait share the first wait's deadline")
def test_one_deadline(opts):
    node = Node([(False, None, None)], first_cost=1790)
    ok, findings = _wait(node)
    th.assert_true(not ok, "never ready")
    th.assert_true(node.now - 1000.0 <= DEADLINE, f"bounded by one deadline: {node.now - 1000.0}")
    _assert_nothing_starts_late(node, "never ready")
    node = Node([(True, APPLY_PIN, APPLY_PIN)], first_cost=1700)
    ok, _ = _wait(node)
    th.assert_true(ok, "ready within the deadline")
    second = [t for c, t in node.timeouts if c == SECOND]
    th.assert_true(second and second[0] <= 100, f"the second wait gets only the remaining time: {second}")


@th.django_unit_test("#14765: a failed recovery stops converge before config sync")
def test_converge_stops_before_config_sync(opts):
    from mojo.deploy.provision import remote
    for kwargs, states in (
            ({}, [(True, APPLY_PIN, _cli_version())]),
            ({"repair": (3, json.dumps({"outcome": "refused"}), "")}, [(True, APPLY_PIN, APPLY_PIN)]),
            ({"second": (1, "", "error")}, [(True, APPLY_PIN, APPLY_PIN)]),
            ({"first": (1, "", "generic")}, [(True, APPLY_PIN, APPLY_PIN)])):
        node = Node(states, **kwargs)
        remote.converge_node("node-1", primary=True, runner=node.run,
                             sleeper=node.sleeper, clock=node.clock)
        th.assert_eq(node.count("config_sync"), 0, f"no config_sync after a failed recovery: {kwargs}")
    node = Node([(True, APPLY_PIN, APPLY_PIN)])
    remote.converge_node("node-1", runner=node.run, sleeper=node.sleeper, clock=node.clock)
    th.assert_eq(node.count("config_sync"), 1, "a recovered node goes on to config sync")


def _assert_nothing_starts_late(node, label):
    late = [(c, at) for c, at in node.starts if at >= DEADLINE]
    th.assert_eq(late, [], f"{label}: no command starts once the deadline has passed")
    for (cmd, timeout), (_, at) in zip(node.timeouts, node.starts):
        if cmd == "cloud-init status --wait":
            continue
        th.assert_true(timeout >= 1 and at + timeout <= DEADLINE + 1,
                       f"{label}: {cmd!r} at {at}s may run {timeout}s, past the deadline")


@th.django_unit_test("#14765 315158 #3: no probe or repair starts after the deadline")
def test_nothing_starts_after_the_deadline(opts):
    for label, first_cost, states in (
            ("ready at 1797", 1797, [(True, APPLY_PIN, APPLY_PIN)]),
            ("ready on poll two at 1782", 1782,
             [(False, None, None), (True, APPLY_PIN, APPLY_PIN)])):
        node = Node(states, first_cost=first_cost)
        ok, findings = _wait(node)
        th.assert_true(not ok, f"{label}: out of time must not pass: {node.starts}")
        th.assert_eq(node.count("os_python repair"), 0, f"{label}: no repair: {node.starts}")
        th.assert_eq(node.count(SECOND), 0, f"{label}: no second wait")
        th.assert_true(_blind(findings), f"{label}: stays BLIND")
        _assert_nothing_starts_late(node, label)


@th.django_unit_test("#14765 315158 #3: converge stops before sync when time runs out")
def test_late_readiness_stops_converge(opts):
    from mojo.deploy.provision import remote
    node = Node([(True, APPLY_PIN, APPLY_PIN)], first_cost=1797)
    remote.converge_node("node-1", runner=node.run, sleeper=node.sleeper, clock=node.clock)
    th.assert_eq(node.count("os_python repair"), 0, f"no repair: {node.calls}")
    th.assert_eq(node.count("config_sync"), 0, "no config_sync")


@th.django_unit_test("#14765 315158 #2: readiness is checked as root, exactly as the repair runs")
def test_split_account_is_not_ready(opts):
    from mojo.deploy.provision import remote
    node = Node([(True, APPLY_PIN, APPLY_PIN)], root_installed="2.0.0")
    remote.converge_node("node-1", runner=node.run, sleeper=node.sleeper, clock=node.clock)
    th.assert_eq(node.count("os_python repair"), 0, f"no repair when root imports another version: {node.calls}")
    th.assert_eq(node.count("config_sync"), 0, "no config_sync")
    probes = [c for c in node.calls if " -c " in c and "importlib.metadata" in c]
    th.assert_true(probes and all(c.startswith("sudo /usr/bin/python3 -E -P -s -c ") for c in probes),
                   f"the version probe runs as root with -E -P -s: {probes}")
    th.assert_eq(remote.OS_PYTHON_REPAIR, REPAIR, "the repair runs with the same flags")


@th.django_unit_test("#14765 315158 #4: an unrelated missing package is not the cloud-init error")
def test_unrelated_package_error_is_left_alone(opts):
    from mojo.deploy.provision import remote
    first = (1, "", "Traceback (most recent call last):\n"
             "importlib.metadata.PackageNotFoundError: "
             "No package metadata was found for unrelated-fixture")
    node = Node([(True, APPLY_PIN, APPLY_PIN)], first=first)
    ok, findings = _wait(node)
    th.assert_true(not ok, "must not pass")
    th.assert_eq(node.calls, ["cloud-init status --wait"], f"the first wait is the only call: {node.calls}")
    th.assert_true(_blind(findings), "stays BLIND")
    node = Node([(True, APPLY_PIN, APPLY_PIN)], first=first)
    remote.converge_node("node-1", runner=node.run, sleeper=node.sleeper, clock=node.clock)
    th.assert_eq(node.count("config_sync"), 0, "no config_sync")


@th.django_unit_test("#14765 315158 #1: an old marker removed by a rerun is never ready")
def test_removed_old_marker_is_not_ready(opts):
    # stage1 removes /run/mojo-stage1/pinned before bootstrap (Rick 315173 #1),
    # so a rerun whose pin or publication failed leaves no marker at all, even
    # though the previous install (1.40.2) is still in place.
    node = Node([(False, None, APPLY_PIN)])
    ok, findings = _wait(node)
    th.assert_true(not ok, "no marker must not pass")
    th.assert_eq(node.count("os_python repair"), 0, "no repair")
    th.assert_true(_blind(findings), "stays BLIND")
