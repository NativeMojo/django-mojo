"""The packaged node scripts, exercised by their shell harnesses.

The remaining harnesses exercise certificate sync and provisioning in a
throwaway project with external commands stubbed on PATH. The project-owned
deployment scripts have focused coverage in `bootstrap_regression.py`.

The harnesses live INSIDE this package (not a sibling tests/ directory) so
testit never lists a phantom zero-test module for them.
"""

import os
import subprocess
import sys

from testit import helpers as th

HARNESS_TIMEOUT = 300


def _repo_root():
    import mojo
    return os.path.dirname(os.path.dirname(os.path.abspath(mojo.__file__)))


def _run_harness(name):
    root = _repo_root()
    script = os.path.join(root, "tests", "test_deploy_scripts", "harness", name)
    return subprocess.run(
        ["bash", script], cwd=root, capture_output=True, text=True,
        timeout=HARNESS_TIMEOUT)


def _assert_harness_green(done, name):
    tail = "\n".join((done.stdout or "").splitlines()[-25:])
    th.assert_eq(done.returncode, 0,
                 f"{name} must pass — its own report tail:\n{tail}\n"
                 f"stderr: {done.stderr[-2000:]}")


@th.django_unit_test()
def test_certbot_sync_harness(opts):
    """The certificate plane's gating paths under a poisoned boto3: staging
    invariant, role-aware --renew, dormant-when-unconfigured."""
    _assert_harness_green(_run_harness("test_certbot_sync.sh"),
                          "test_certbot_sync.sh")


@th.django_unit_test()
def test_stage1_sh_harness(opts):
    """The packaged stage1.sh, in the order that makes it correct: untar before
    bootstrap, the version pin after it, var/profile before config_sync, the
    CloudWatch agent configured and enabled before the restart, and a re-run
    that skips an already-installed agent."""
    _assert_harness_green(_run_harness("test_stage1_sh.sh"),
                          "test_stage1_sh.sh")


# ── #14765: post_deploy repairs the OS Python tools on every activation ──────

_REPAIR = "/usr/bin/python3 -E -P -s -m mojo.deploy.os_python repair"


class _PostDeploy:
    """A disposable copy of the packaged post_deploy.sh.

    `/usr/bin/python3` is rewritten onto a recording stub (after proving the
    shipped script names it), and an `id` stub on PATH says whether this run
    is root. The node type is `code`, so no path writes outside the temp dir
    even on the root branch.
    """

    def __init__(self, root):
        source = os.path.join(_repo_root(), "mojo", "deploy", "project_scripts",
                              "post_deploy.sh")
        with open(source) as handle:
            shipped = handle.read()
        th.assert_true(_REPAIR in shipped,
                       "the shipped post_deploy.sh must call the repair through /usr/bin/python3")
        self.stubs = os.path.join(root, "bin")
        self.project = os.path.join(root, "project")
        self.state = os.path.join(root, "state")
        self.log = os.path.join(root, "commands")
        for path in (self.stubs, os.path.join(self.project, "aws"), self.state):
            os.makedirs(path, exist_ok=True)
        stub_python = os.path.join(self.stubs, "python3")
        copy = shipped.replace("/usr/bin/python3", stub_python)
        th.assert_true("/usr/bin/python3" not in copy, "the rewrite reaches every system Python call")
        self.script = os.path.join(self.project, "aws", "post_deploy.sh")
        with open(self.script, "w") as handle:
            handle.write(copy)
        self._stub("python3",
                   "echo \"python3 $*\" >> \"$COMMAND_LOG\"\n"
                   "case \"$*\" in *mojo.deploy.os_python\\ repair*) "
                   "exit \"${REPAIR_RC:-0}\" ;; esac\n"
                   "cat >/dev/null 2>&1 || true\nexit 0\n")
        self._stub("id",
                   "case \"${1:-}\" in -u) echo \"${FAKE_UID:-1000}\" ;; *) exit 0 ;; esac\n")
        for name in ("systemctl", "nginx", "curl", "pip", "git"):
            self._stub(name, "echo \"%s $*\" >> \"$COMMAND_LOG\"\nexit 0\n" % name)

    def _stub(self, name, body):
        path = os.path.join(self.stubs, name)
        with open(path, "w") as handle:
            handle.write("#!/bin/bash\n" + body)
        os.chmod(path, 0o755)

    def run(self, *args, uid="0", repair_rc="0", state=True):
        if os.path.exists(self.log):
            os.remove(self.log)
        argv = ["bash", self.script] + list(args)
        if state:
            argv += ["--node-type", "code", "--state", self.state]
        env = os.environ.copy()
        env.update({
            "PATH": self.stubs + ":/usr/bin:/bin",
            "COMMAND_LOG": self.log,
            "PROJ_PATH": self.project,
            "FAKE_UID": uid,
            "REPAIR_RC": repair_rc,
        })
        done = subprocess.run(argv, env=env, capture_output=True, text=True,
                              timeout=60, stdin=subprocess.DEVNULL)
        commands = ""
        if os.path.exists(self.log):
            with open(self.log) as handle:
                commands = handle.read()
        return done, commands.count("mojo.deploy.os_python repair"), commands


@th.django_unit_test("#14765: a root activation repairs the OS Python tools once")
def test_post_deploy_root_activation_repairs(opts):
    import tempfile
    with tempfile.TemporaryDirectory() as root:
        h = _PostDeploy(root)
        done, repairs, commands = h.run("--activate")
        th.assert_eq(done.returncode, 0, done.stderr)
        th.assert_eq(repairs, 1, f"one repair per activation: {commands}")
        th.assert_true("python3 -E -P -s -m mojo.deploy.os_python repair --json" in commands,
                       f"a running node reloads systemd, so no --no-reload: {commands}")


@th.django_unit_test("#14765: a failed repair warns and the activation goes on")
def test_post_deploy_repair_failure_is_warn_only(opts):
    import tempfile
    with tempfile.TemporaryDirectory() as root:
        h = _PostDeploy(root)
        done, repairs, _ = h.run("--activate", repair_rc="3")
        th.assert_eq(done.returncode, 0, f"a refused repair never fails the deploy: {done.stderr}")
        th.assert_eq(repairs, 1, "it was attempted once")
        output = done.stdout + done.stderr
        th.assert_true("OS Python repair did not complete" in output, output)
        th.assert_true("python3 -E -P -s -m mojo.deploy.os_python check" in output,
                       f"the warning names the documented check command: {output}")
        th.assert_true(output.index("OS Python repair did not complete")
                       < output.index("Code-only deployment complete"),
                       "the warning comes before the activation, which still runs")


@th.django_unit_test("#14765: no repair on a rejected argument, a rollback or a non-root run")
def test_post_deploy_repair_only_on_validated_root_activate(opts):
    import tempfile
    with tempfile.TemporaryDirectory() as root:
        h = _PostDeploy(root)
        for label, args, kwargs in (
                ("rejected argument", ("--activate", "--bogus"), {}),
                ("missing state", ("--activate",), {"state": False}),
                ("rollback candidate", ("--rollback-candidate",), {}),
                ("activate previous", ("--activate-previous",), {}),
                ("non-root", ("--activate",), {"uid": "1000"})):
            done, repairs, commands = h.run(*args, **kwargs)
            th.assert_eq(repairs, 0, f"{label}: no repair ({commands})")
            if label in ("rejected argument", "missing state"):
                th.assert_true(done.returncode != 0, f"{label}: still rejected")
