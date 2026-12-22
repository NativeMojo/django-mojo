"""Driving a launched node over SSH until it actually serves.

`apply` gets an instance to "running". That is not the same as "the portal
answers", and the gap between the two is where every interesting failure lives:
cloud-init still working, a config that never arrived, migrations nobody ran,
an app running on the wrong settings profile. This module closes that gap and —
the part that matters — PROVES it closed, rather than reporting success because
no command happened to exit non-zero.

SUBPROCESS SSH, NOT PARAMIKO, mirroring `check_node.build_runner`. It is the
same decision for the same reasons: the operator's own `~/.ssh/config`,
`ProxyJump`, agent forwarding and hardware keys all work with no code, and this
package acquires no dependency it would then have to ship to every node.
`BatchMode=yes` means a box that wants a password fails in seconds instead of
hanging a provisioning run forever.

THE LAST STEP IS THE ONE THAT EXISTS TO FAIL. Reading `var/profile` back and
requiring it to say `prod` is not a formality: a node whose profile file is
missing boots `settings.local`, ignores every endpoint just provisioned, and
looks completely healthy from the outside — nginx serves, the app responds,
`/api/version` returns 200. It is the failure that costs an afternoon, so it is
checked explicitly and FAILS loudly with the remedy named.
"""

import json
import re
import subprocess
import time

from mojo.deploy.provision import report


STEP = "converge"

PROJ_PATH = "/opt/api"
BOOTSTRAP_CONF = f"{PROJ_PATH}/var/bootstrap.conf"
PROFILE_PATH = f"{PROJ_PATH}/var/profile"
SERVICE = "mojo-asgi"

SSH_USER = "ec2-user"

# cloud-init on a fresh AL2023 node plus the whole of stage 1 — the OS packages,
# certbot's own venv, pip, nginx — is minutes, not seconds.
CLOUD_INIT_TIMEOUT = 1800

# #14765: the one recovery a fresh build makes when cloud-init fails with the
# known OS Python error (AL2023's cloud-init run under a newer system python3).
# At its start stage1 writes a fresh random nonce to RUN_NONCE; after its own
# successful pin it publishes apply's pin AND that nonce to PIN_MARKER (both
# per-boot, root-owned). The node is "ready" for the repair only when both files
# are root-owned, the marker's nonce is this run's nonce, and root's system
# Python, run exactly as the repair runs (-E -P -s: no user site-packages),
# imports the repair helper at exactly the marker's version. So a marker left
# by an earlier run never counts: a failed removal, a failed nonce write or an
# early exit all leave the two nonces different or the marker absent (Rick
# 315237 #1); stage1 writes the nonce, then removes the marker, before any
# other statement (315327). Each file is read on its own, `pinned` first, and
# must have exactly its own format. Two gaps are accepted: a run in which BOTH
# the nonce write and the removal fail (a double fault), and a poll whose two
# reads both finish before a second same-boot run's nonce rename, which sees
# exactly what a poll just before that run started would. The configure CLI's own version
# plays no part: apply and configure are separate runs. Only a line ending in
# cloud-init's own missing-metadata text counts as the known error, so another
# package (cloud-init2, cloud-init-fixture) never does (315158 #4, 315237 #2).
CLOUD_INIT_SIGNATURE = "No package metadata was found for cloud-init"
PIN_MARKER = "/run/mojo-stage1/pinned"
RUN_NONCE = "/run/mojo-stage1/run"
NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
READY_POLL = 15
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+!_-]{0,63}$")
OS_PYTHON = "sudo /usr/bin/python3 -E -P -s"
READY_VERSION = (f"{OS_PYTHON} -c \"import importlib.metadata as m, "
                 "mojo.deploy.os_python; print(m.version('django-mojo'))\"")
OS_PYTHON_REPAIR = f"{OS_PYTHON} -m mojo.deploy.os_python repair --no-reload --json"
SHADOWED_STATUS = "/usr/local/bin/cloud-init status --wait"
COMMAND_TIMEOUT = 900
MIGRATE_TIMEOUT = 1800

# The local health probe, polled rather than assumed: systemd returns as soon as
# it has forked, and uvicorn takes a moment to bind.
#
# HTTPS with -k, deliberately. The shipped :80 vhost 301s everything except the
# ACME path to HTTPS, so a plain-http probe can only ever see nginx's redirect —
# never the app (the live MojoLand run failed convergence on exactly that). The
# :443 vhost serves the snakeoil certificate until the certificate step runs,
# so -k is a fact of this moment in the sequence, not a shortcut: the probe's
# subject is "does nginx reach uvicorn's socket and does the app answer",
# certificate validity is the NEXT step's subject.
PROBE_URL = "https://127.0.0.1/api/version"
PROBE_ATTEMPTS = 30
PROBE_SLEEP = 4

WANTED_PROFILE = "prod"


def build_runner(ssh_host, user=SSH_USER, identity=None):
    """Return `run(cmd, timeout) -> (rc, stdout, stderr)`.

    `ssh_host` of None runs locally, which is what makes every path in this
    module testable without a network and is the same seam `check_node` uses.
    """
    target = f"{user}@{ssh_host}" if (ssh_host and user) else ssh_host

    def run(cmd, timeout=COMMAND_TIMEOUT):
        if ssh_host:
            argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                    "-o", "StrictHostKeyChecking=accept-new"]
            if identity:
                argv += ["-i", identity]
            argv += [target, cmd]
        else:
            argv = ["/bin/sh", "-c", cmd]
        try:
            done = subprocess.run(argv, capture_output=True, text=True,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, "", f"timed out after {timeout}s"
        except OSError as err:
            return 127, "", str(err)
        return done.returncode, done.stdout.strip(), done.stderr.strip()

    return run


def _fail(findings, code, message, remedy):
    findings.append(report.Finding(STEP, report.BLIND, code, message, remedy))
    return findings


def _tail(text, lines=5, limit=500):
    """The last few non-empty lines of a command's output, bounded."""
    kept = [line for line in (text or "").splitlines() if line.strip()][-lines:]
    return "\n".join(kept)[-limit:]


def _cloud_init_failed(findings, host, detail):
    _fail(findings, "cloud_init.failed",
          f"{host}: cloud-init did not finish cleanly ({detail})",
          f"ssh in and read /var/log/mojo-stage0.log and "
          f"/var/log/mojo-stage1.log — stage 1 logs every step it ran")
    return False


def _read_root_file(probe, path):
    """The text of ``path`` if it exists and is owned by root, else None."""
    done = probe(f"sudo test -O {path}", 30)
    if not done or done[0] != 0:
        return None
    done = probe(f"sudo cat {path}", 30)
    if not done or done[0] != 0:
        return None
    return done[1] or ""


def _pinned_helper_ready(run, left):
    """This stage1 run's pin marker (root-owned, its nonce equal to this run's
    nonce, well formed) matches the framework root's system Python imports the
    repair helper from.

    `left()` is the whole seconds left before the deadline. No probe starts
    without at least one, and none may run past it (315158 #3).
    """
    def probe(cmd, cap):
        budget = left()
        if budget < 1:
            return None
        return run(cmd, timeout=min(cap, budget))

    # One root-owned read per file, `pinned` FIRST (315327 #2, #3): an
    # earlier run's pair is then accepted only if both reads finish before
    # the new run's nonce rename, the same as a poll just before it started.
    marker = _read_root_file(probe, PIN_MARKER)
    if marker is None:
        return False
    run_file = _read_root_file(probe, RUN_NONCE)
    if run_file is None:
        return False
    # `pinned` is exactly two lines, a version then a nonce; `run` is exactly
    # one nonce line. Anything else is not this run's pin. build_runner strips
    # stdout, so only trailing newlines are dropped before counting lines.
    marker_lines = marker.rstrip("\n").split("\n")
    run_lines = run_file.rstrip("\n").split("\n")
    if len(marker_lines) != 2 or len(run_lines) != 1:
        return False
    version, marker_nonce = marker_lines
    run_nonce = run_lines[0]
    if (not VERSION_RE.fullmatch(version) or not NONCE_RE.fullmatch(marker_nonce)
            or not NONCE_RE.fullmatch(run_nonce) or marker_nonce != run_nonce):
        return False
    done = probe(READY_VERSION, 60)
    return bool(done) and done[0] == 0 and done[1].strip() == version


def _known_cloud_init_error(text):
    """True only when a line ends with cloud-init's own missing-metadata
    text: the package name must be exactly cloud-init."""
    return any(line.rstrip().endswith(CLOUD_INIT_SIGNATURE)
               for line in (text or "").splitlines())


def _repair_outcome(out):
    try:
        return json.loads(out or "").get("outcome")
    except (ValueError, AttributeError):
        return None


def wait_for_cloud_init(run, host, findings, sleeper=time.sleep,
                        clock=time.monotonic):
    """Block until stage 0 and stage 1 have finished, or say why they have not.

    `cloud-init status --wait` is the only honest way to ask: it returns when
    the boot pipeline is done, whatever that took. Anything else is a sleep with
    a number somebody guessed.

    One recovery (#14765), on the known OS Python error only: wait (inside the
    same deadline) until this boot has the framework apply pinned, run its
    repair once without a systemd reload, and ask once more through the
    shadowed cloud-init. Anything else, or any step of that failing, stays
    BLIND, and converge stops before config sync.
    """
    deadline = clock() + CLOUD_INIT_TIMEOUT

    def left():
        return int(deadline - clock())

    rc, out, err = run("cloud-init status --wait", timeout=CLOUD_INIT_TIMEOUT)
    if rc == 0:
        findings.append(report.existing(
            STEP, "cloud_init.done", f"{host}: cloud-init finished"))
        return True
    known = rc not in (124, 255) and _known_cloud_init_error(f"{out}\n{err}")
    if not known:
        return _cloud_init_failed(findings, host, _tail(err) or _tail(out) or f"exit {rc}")

    ready = False
    while True:
        if _pinned_helper_ready(run, left):
            ready = True
            break
        if left() <= READY_POLL:
            break
        sleeper(READY_POLL)
    if not ready:
        return _cloud_init_failed(
            findings, host,
            f"the OS Python error, and the pinned repair helper not ready: "
            f"no root-owned {PIN_MARKER} from this stage1 run matching the installed django-mojo "
            f"before the deadline")

    remaining = left()
    if remaining < 1:
        return _cloud_init_failed(
            findings, host, "the OS Python error; the pinned repair helper was "
            "ready, but no time was left before the deadline to run it")
    rc, out, err = run(OS_PYTHON_REPAIR, timeout=min(COMMAND_TIMEOUT, remaining))
    outcome = _repair_outcome(out)
    if rc != 0 or outcome not in ("ok", "repaired"):
        return _cloud_init_failed(
            findings, host,
            f"the OS Python error; the repair outcome was {outcome or 'unknown'} "
            f"(exit {rc}): {_tail(err) or _tail(out)}")

    remaining = left()
    if remaining < 1:
        return _cloud_init_failed(
            findings, host, "the OS Python error was repaired, but no time "
            "was left to wait for cloud-init again")
    rc, out, err = run(SHADOWED_STATUS, timeout=remaining)
    if rc != 0:
        return _cloud_init_failed(
            findings, host,
            f"the OS Python error was repaired ({outcome}), but cloud-init "
            f"still did not finish: {_tail(err) or _tail(out) or f'exit {rc}'}")
    findings.append(report.existing(
        STEP, "cloud_init.repaired",
        f"{host}: repaired OS-python mismatch ({outcome}); cloud-init then finished"))
    findings.append(report.existing(
        STEP, "cloud_init.done", f"{host}: cloud-init finished"))
    return True


def sync_config(run, host, findings):
    rc, out, err = run(
        f"sudo python3 -m mojo.deploy.config_sync --config {BOOTSTRAP_CONF}")
    if rc == 0:
        findings.append(report.existing(
            STEP, "config_sync.ok", f"{host}: django.conf is in place"))
        return True
    _fail(findings, "config_sync.failed",
          f"{host}: config_sync exited {rc} ({err or out})",
          "check the node role can read the config bucket, and that "
          "`configure` published django.conf under the prefix in "
          "var/bootstrap.conf")
    return False


def migrate(run, host, findings):
    """Schema migration, on node 0 only.

    `migrate_locked` rather than `migrate`: it takes an advisory lock, so the
    command is safe even if a second node runs it, and this only calls it on
    one node because a fleet-wide migration storm is a real way to deadlock a
    fresh cluster.
    """
    rc, out, err = run(
        f"cd {PROJ_PATH} && sudo -u ec2-user python3 bin/manage.py "
        f"migrate_locked --noinput", timeout=MIGRATE_TIMEOUT)
    if rc == 0:
        findings.append(report.existing(
            STEP, "migrate.ok", f"{host}: migrations applied"))
        return True
    _fail(findings, "migrate.failed",
          f"{host}: migrate_locked exited {rc} ({err or out})",
          "usually the database endpoint or password in the published "
          "django.conf — check it reaches the Aurora writer from this node")
    return False


def start_app(run, host, findings):
    rc, out, err = run(f"sudo systemctl enable --now {SERVICE}")
    if rc != 0:
        _fail(findings, "service.failed",
              f"{host}: systemctl enable --now {SERVICE} exited {rc} "
              f"({err or out})",
              f"ssh in and read `journalctl -u {SERVICE} -n 100`")
        return False
    findings.append(report.existing(
        STEP, "service.ok", f"{host}: {SERVICE} is enabled and running"))
    return True


def wait_for_api(run, host, findings, attempts=PROBE_ATTEMPTS,
                 sleep=PROBE_SLEEP, sleeper=time.sleep):
    """Poll the node's own loopback until the app answers.

    Loopback rather than the public name on purpose: this proves the APP is up,
    with no opinion about DNS, the certificate or a balancer — all of which are
    separate problems with separate remedies, and conflating them is how an
    operator ends up debugging TLS when uvicorn never started.
    """
    for attempt in range(attempts):
        rc, out, _ = run(
            f"curl -fsSk -o /dev/null -w '%{{http_code}}' {PROBE_URL}",
            timeout=30)
        if rc == 0 and out.strip() == "200":
            findings.append(report.existing(
                STEP, "api.ok", f"{host}: {PROBE_URL} answers 200"))
            return True
        if attempt < attempts - 1:
            sleeper(sleep)
    _fail(findings, "api.unreachable",
          f"{host}: {PROBE_URL} never answered 200",
          f"ssh in and read `journalctl -u {SERVICE} -n 100` plus "
          f"{PROJ_PATH}/var/logs/ — nginx is up (it answered the probe socket) "
          f"but the app behind it is not")
    return False


def check_profile(run, host, findings):
    """The read-back that catches the silent failure.

    A node missing `var/profile` runs `settings.local`: it serves, it answers
    /api/version, and it talks to none of the infrastructure just built.
    """
    rc, out, err = run(f"cat {PROFILE_PATH}", timeout=30)
    profile = (out or "").strip()
    if rc == 0 and profile == WANTED_PROFILE:
        findings.append(report.existing(
            STEP, "profile.ok", f"{host}: running the {WANTED_PROFILE} profile"))
        return True
    _fail(findings, "profile.wrong",
          f"{host}: {PROFILE_PATH} reads {profile or '(nothing)'}, not "
          f"{WANTED_PROFILE!r} — this node is running settings.local and is "
          f"ignoring every endpoint that was just provisioned "
          f"{('(' + err + ')') if err else ''}".strip(),
          f"stage 1 writes this file between ec2_deploy.sh and config_sync; "
          f"re-run /opt/api/var/stage1.sh, or as a stop-gap: "
          f"`echo {WANTED_PROFILE} | sudo tee {PROFILE_PATH} && sudo chown "
          f"ec2-user:www {PROFILE_PATH} && sudo systemctl restart {SERVICE}`")
    return False


def converge_node(host, primary=False, runner=None, sleeper=time.sleep,
                  clock=time.monotonic):
    """Take one node from "running" to "proven serving". Returns findings.

    Ordered, and it stops at the first failure: every later step reads
    something the failed one was supposed to produce, so continuing would turn
    one clear error into five confusing ones.
    """
    findings = []
    run = runner or build_runner(host)

    if not wait_for_cloud_init(run, host, findings, sleeper=sleeper, clock=clock):
        return findings
    if not sync_config(run, host, findings):
        return findings
    if primary and not migrate(run, host, findings):
        return findings
    if not start_app(run, host, findings):
        return findings
    if not wait_for_api(run, host, findings, sleeper=sleeper):
        return findings
    check_profile(run, host, findings)
    return findings


def converge(hosts, runner_for=None, sleeper=time.sleep):
    """Every node, in order, with node 0 carrying the migration.

    Sequential rather than concurrent: the first node runs the migration and
    the rest would only be waiting on the advisory lock anyway, and a serial
    run produces a log an operator can actually read.
    """
    findings = []
    for index, host in enumerate(hosts or []):
        runner = runner_for(host) if runner_for else None
        findings.extend(converge_node(host, primary=(index == 0),
                                      runner=runner, sleeper=sleeper))
    return findings
