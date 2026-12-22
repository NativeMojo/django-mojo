#!/usr/bin/env python3
"""Detect, repair, verify and undo the Amazon Linux 2023 OS Python mismatch.

The deploy plane points the system `python3` at 3.12 for the app. AL2023's own
cloud-init, cloud-id, dnf and the AWS command-line tool are packaged for the
system's Python 3.9, and their `/usr/bin/python3` shebangs then run them under
3.12, where their packages do not exist, so they stop working. A package
update restores the broken shebang with no signal, so editing it does not last.

This tool shadows them instead, and never edits a package-owned file:

    /usr/bin/python3 -E -P -m mojo.deploy.os_python check   [--json]
    /usr/bin/python3 -E -P -m mojo.deploy.os_python repair  [--json] [--no-reload]
    /usr/bin/python3 -E -P -m mojo.deploy.os_python undo    [--json] [--no-reload]

repair writes only:

    /etc/systemd/system/{cloud-init,cloud-config,cloud-final}.service.d/10-python39.conf
    /usr/local/bin/cloud-init, /usr/local/bin/cloud-id     (byte-identical to
        Maestro's aws/pin_cloud_init.sh, #4076, so the two never fight)
    /usr/local/bin/dnf
    /usr/local/bin/aws                                     (only with awscli-2,
        the skeleton README's exact text)

A problem is "known" only when every condition holds: AL2023, `/usr/bin/python3`
is 3.11 or newer, `/usr/bin/python3.9` is executable, the tool's package
imports under 3.9, and the vendor script has a `/usr/bin/python3` shebang or
fails with its known signature. Anything else failing is `unknown`, and nothing
is written. A known problem that cannot be repaired safely (3.9's package
missing, a vendor ExecStart= that changed) is `refused`, also with nothing
written. A destination holding anything but this tool's exact bytes (an
operator's file, a symlink, a directory) is never overwritten: that tool is
`refused` and the others proceed.

Never: alternatives, editing an RPM-owned file, dnf install or reinstall,
starting a cloud-init stage, reboot. systemd is reloaded (and the three units'
failed markers reset) only when a drop-in changed, and never with --no-reload.

Exit codes: 0 ok, repaired, undone or not_applicable; 2 mismatch found
(check); 3 refused or unknown; 1 repaired but verification failed.

Standard library only; it never imports Django or the rest of mojo, because it
must run under the bare system interpreter. Every probe goes through a `run`
seam, like check_node, and every path through a `root` prefix (`--root`, for
fixtures; it also turns reloading off).
"""

import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import tempfile

PY39 = "/usr/bin/python3.9"
PY3 = "/usr/bin/python3"
RECORD_DIR = "/var/lib/mojo"
RECORD = RECORD_DIR + "/os_python.json"
LOCK = RECORD_DIR + "/os_python.lock"

CLOUD_UNITS = (
    ("cloud-init", "init"),
    ("cloud-config", "modules --mode=config"),
    ("cloud-final", "modules --mode=final"),
)

# These texts are contracts. The cloud-init five match Maestro's
# aws/pin_cloud_init.sh at 379f942e2 byte for byte; the aws wrapper matches
# django-mojo-skeleton aws/README.md. Tests pin both.
DROPIN = ("#4076: use the distro Python for cloud-init.\n[Service]\nExecStart=\n"
          "ExecStart=/usr/bin/python3.9 /usr/bin/cloud-init {args}\n")
WRAPPER = '#!/bin/sh\nexec /usr/bin/python3.9 /usr/bin/{name} "$@"\n'
AWS_WRAPPER = '#!/bin/bash\nexec /usr/bin/python3.9 -s /usr/bin/aws "$@"\n'

# What each tool's package import looks like under 3.9, and the error its
# vendor script prints when it runs under the wrong Python.
TOOLS = {
    "cloud-init": {
        "probe": 'import importlib.metadata as m; m.version("cloud-init")',
        "signatures": ("PackageNotFoundError", "No package metadata was found for cloud-init"),
    },
    "dnf": {
        "probe": "import dnf",
        "signatures": ("No module named 'dnf'",),
    },
    "aws": {
        "probe": "import awscli",
        "signatures": ("No module named 'awscli'",),
    },
}

OUTCOME_EXIT = {"ok": 0, "repaired": 0, "undone": 0, "not_applicable": 0,
                "mismatch": 2, "refused": 3, "unknown": 3, "failed": 1}


def default_run(argv, timeout=30):
    """(rc, stdout, stderr) for one command, never through a shell."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    except OSError as err:
        return 127, "", str(err)
    return done.returncode, done.stdout.strip(), done.stderr.strip()


# ---------------------------------------------------------------------------
# what repair owns
# ---------------------------------------------------------------------------

def owned_files(tool):
    """[(path, mode, bytes)] this tool's repair writes."""
    if tool == "cloud-init":
        files = [(f"/etc/systemd/system/{unit}.service.d/10-python39.conf", 0o644,
                  DROPIN.format(args=args)) for unit, args in CLOUD_UNITS]
        files += [(f"/usr/local/bin/{name}", 0o755, WRAPPER.format(name=name))
                  for name in ("cloud-init", "cloud-id")]
        return files
    if tool == "dnf":
        return [("/usr/local/bin/dnf", 0o755, WRAPPER.format(name="dnf"))]
    if tool == "aws":
        return [("/usr/local/bin/aws", 0o755, AWS_WRAPPER)]
    raise ValueError(tool)


def _read_text(path, limit=65536):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return None
        return handle.read(limit).decode("utf-8", "replace")


def _destination_state(full, content, mode):
    """absent | ours (bytes and mode match) | ours_mode (bytes match, mode
    differs) | foreign (anything else, including a symlink or directory)."""
    try:
        info = os.lstat(full)
    except FileNotFoundError:
        return "absent"
    if not stat.S_ISREG(info.st_mode):
        return "foreign"
    text = _read_text(full, len(content.encode()) + 2)
    if text != content:
        return "foreign"
    return "ours" if stat.S_IMODE(info.st_mode) == mode else "ours_mode"


# ---------------------------------------------------------------------------
# detection
# ---------------------------------------------------------------------------

def _os_release(root):
    text = _read_text(root + "/etc/os-release") or ""
    values = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values.get("ID", ""), values.get("VERSION_ID", "")


def _python3_version(run):
    rc, out, _ = run([PY3, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"])
    match = re.match(r"^(\d+)\.(\d+)$", out.strip()) if rc == 0 else None
    return (int(match.group(1)), int(match.group(2))) if match else None


def _shebang_is_python3(root, tool):
    first = (_read_text(root + f"/usr/bin/{tool}", 256) or "").split("\n", 1)[0]
    return re.match(r"^#!\s*/usr/bin/python3(\s|$)", first) is not None


def _aws_installed(root, run):
    if not os.path.isfile(root + "/usr/bin/aws"):
        return False
    return run(["rpm", "-q", "awscli-2"])[0] == 0


def _vendor_execstart_problems(root):
    """Units whose vendor ExecStart= is not exactly what the drop-ins replace."""
    problems = []
    for unit, args in CLOUD_UNITS:
        text = _read_text(root + f"/usr/lib/systemd/system/{unit}.service")
        if text is None:
            problems.append(f"{unit}.service: vendor unit missing")
            continue
        lines = [ln.strip() for ln in text.splitlines()
                 if re.match(r"^\s*ExecStart\s*=", ln)]
        if lines != [f"ExecStart=/usr/bin/cloud-init {args}"]:
            problems.append(f"{unit}.service: unexpected ExecStart ({'; '.join(lines) or 'none'})")
    return problems


def _assess(root, run):
    """(outcome or None, context, items). outcome is not_applicable when this
    is not AL2023; otherwise items carry each tool's status:
    healthy | applied | mismatch | refused | unknown | absent."""
    os_id, version = _os_release(root)
    if os_id != "amzn" or version != "2023":
        return "not_applicable", {"os": f"{os_id or 'unknown'} {version}".strip()}, {}
    py3 = _python3_version(run)
    py39 = os.path.isfile(root + PY39) and os.access(root + PY39, os.X_OK)
    context = {"os": "amzn 2023", "python3": "%d.%d" % py3 if py3 else None,
               "python3.9": py39}
    tools = ["cloud-init", "dnf"] + (["aws"] if _aws_installed(root, run) else [])
    items = {}
    for tool in tools:
        if not os.path.isfile(root + f"/usr/bin/{tool}"):
            items[tool] = {"status": "absent"}
            continue
        states = [_destination_state(root + path, content, mode)
                  for path, mode, content in owned_files(tool)]
        if all(s == "ours" for s in states):
            items[tool] = {"status": "applied"}
            continue
        rc, out, err = run([f"/usr/bin/{tool}", "--version"])
        if rc == 0:
            items[tool] = {"status": "healthy"}
            continue
        signature = any(s in (err + out) for s in TOOLS[tool]["signatures"])
        recognised = (py3 is not None and py3 >= (3, 11)
                      and (_shebang_is_python3(root, tool) or signature))
        if not recognised:
            items[tool] = {"status": "unknown",
                           "detail": f"/usr/bin/{tool} --version exited {rc}: {(err or out)[:200]}"}
            continue
        if not py39:
            items[tool] = {"status": "refused", "detail": f"{PY39} is missing or not executable"}
            continue
        if run([PY39, "-c", TOOLS[tool]["probe"]])[0] != 0:
            items[tool] = {"status": "refused",
                           "detail": f"{tool}'s package does not import under {PY39}"}
            continue
        items[tool] = {"status": "mismatch",
                       "detail": f"/usr/bin/{tool} runs under python3 {context['python3']}"}
    return None, context, items


# ---------------------------------------------------------------------------
# verification (read-only)
# ---------------------------------------------------------------------------

def _verify(run, items):
    """Problems found after repair, or for a tool already applied."""
    problems = []
    if items.get("cloud-init", {}).get("status") in ("applied", "repaired"):
        rc, out, err = run(["/usr/local/bin/cloud-init", "--version"])
        if rc != 0:
            problems.append(f"/usr/local/bin/cloud-init --version exited {rc}: {(err or out)[:200]}")
        rc, out, _ = run(["systemctl", "cat", "cloud-final.service"])
        starts = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("ExecStart=")]
        if rc != 0 or not starts or not starts[-1].startswith(f"ExecStart={PY39} "):
            problems.append("cloud-final.service does not end on a python3.9 ExecStart=")
        rc, out, _ = run(["systemctl", "list-units", "--failed", "--plain", "--no-legend", "cloud-*"])
        failed = [ln.split()[0] for ln in out.splitlines() if ln.strip()]
        if rc != 0:
            problems.append("could not list failed cloud-* units")
        elif failed:
            problems.append("failed units: " + ", ".join(failed))
    for tool in ("dnf", "aws"):
        if items.get(tool, {}).get("status") in ("applied", "repaired"):
            rc, out, err = run([f"/usr/local/bin/{tool}", "--version"])
            if rc != 0:
                problems.append(f"/usr/local/bin/{tool} --version exited {rc}: {(err or out)[:200]}")
    return problems


# ---------------------------------------------------------------------------
# writes
# ---------------------------------------------------------------------------

def _atomic_write(full, content, mode):
    parent = os.path.dirname(full)
    os.makedirs(parent, mode=0o755, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".os-python-", dir=parent)
    try:
        with os.fdopen(fd, "w") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, full)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _safe_dir(path, owner_uid):
    os.makedirs(path, mode=0o700, exist_ok=True)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner_uid or info.st_mode & 0o022:
        raise RuntimeError(f"unsafe record directory {path}")


@contextlib.contextmanager
def _locked(root, owner_uid):
    _safe_dir(root + RECORD_DIR, owner_uid)
    fd = os.open(root + LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid or info.st_mode & 0o077:
            raise RuntimeError("unsafe lock file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _record_safe(root, owner_uid):
    """Raise unless the outcome record is absent or a plain, single-link file
    owned by owner_uid. Checked before any repair write and again at write."""
    full = root + RECORD
    if os.path.lexists(full):
        info = os.lstat(full)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid or info.st_nlink != 1:
            raise RuntimeError("unsafe outcome record " + RECORD)


def _record(root, owner_uid, result, write=None):
    """The one outcome record: no secrets, root-owned, never followed."""
    _record_safe(root, owner_uid)
    value = dict(result)
    value["at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    (write or _atomic_write)(root + RECORD, json.dumps(value, sort_keys=True) + "\n", 0o644)


def _result(action, outcome, context, items, problems=()):
    return {"schema": 1, "action": action, "outcome": outcome, "exit": OUTCOME_EXIT[outcome],
            "context": context, "items": items, "problems": list(problems)}


def _reload(run, units):
    run(["systemctl", "daemon-reload"])
    if units:
        run(["systemctl", "reset-failed"] + [f"{u}.service" for u in units])


# ---------------------------------------------------------------------------
# the three actions
# ---------------------------------------------------------------------------

def check(root="", run=default_run):
    """Read-only: what repair would find. Writes nothing."""
    outcome, context, items = _assess(root, run)
    if outcome:
        return _result("check", outcome, context, items)
    statuses = {i["status"] for i in items.values()}
    if "unknown" in statuses:
        return _result("check", "unknown", context, items)
    if "refused" in statuses:
        return _result("check", "refused", context, items)
    if "mismatch" in statuses:
        return _result("check", "mismatch", context, items)
    problems = _verify(run, items)
    return _result("check", "failed" if problems else "ok", context, items, problems)


def repair(root="", run=default_run, reload=True, owner_uid=0, write=None, write_record=None):
    """Repair the known mismatch. ``write`` and ``write_record`` are seams for
    fixture tests (default: the atomic writer). ``unknown`` and a preflight
    ``refused`` write nothing. A foreign destination refuses only its own tool,
    so a ``refused`` result can come with other tools ``repaired``: read
    ``items`` and ``written``. A failure after the first write is ``failed``
    (exit 1) and lists what was written."""
    outcome, context, items = _assess(root, run)
    if outcome:
        return _result("repair", outcome, context, items)
    with _locked(root, owner_uid):
        # Preflight: an unsafe record would only be found after the repair
        # was written, and then reported as "nothing written".
        try:
            _record_safe(root, owner_uid)
        except (OSError, RuntimeError) as err:
            return _result("repair", "refused", context, items, [str(err)])
        result = _repair_locked(root, run, reload, context, items, write or _atomic_write)
        try:
            _record(root, owner_uid, result, write_record)
        except (OSError, RuntimeError) as err:
            if result["outcome"] in ("repaired", "failed"):
                problems = result["problems"] + [f"outcome record not written: {err}"]
                result = dict(_result("repair", "failed", context, items, problems),
                              written=result.get("written", []))
            else:
                result = dict(result, problems=result["problems"] + [f"outcome record not written: {err}"])
    return result


def _repair_locked(root, run, reload, context, items, write=_atomic_write):
    statuses = {i["status"] for i in items.values()}
    if "unknown" in statuses:
        return _result("repair", "unknown", context, items)
    if "refused" in statuses:
        return _result("repair", "refused", context, items)
    todo = [t for t, i in items.items() if i["status"] == "mismatch"]
    # Preflight, before any write: an updated cloud-init unit must be
    # reviewed before its vendor command is replaced.
    if "cloud-init" in todo:
        problems = _vendor_execstart_problems(root)
        if not os.access(root + "/usr/bin/cloud-id", os.X_OK):
            problems.append("/usr/bin/cloud-id is missing or not executable")
        if problems:
            items["cloud-init"] = {"status": "refused", "detail": "; ".join(problems)}
            return _result("repair", "refused", context, items, problems)
    # A destination that is not ours is never overwritten: that tool is
    # refused as a whole, so cloud-init is never half-applied.
    for tool in todo:
        foreign = [path for path, mode, content in owned_files(tool)
                   if _destination_state(root + path, content, mode) == "foreign"]
        if foreign:
            items[tool] = {"status": "refused",
                           "detail": "not ours, left as is: " + ", ".join(foreign)}
    dropins_changed = False
    written = []
    try:
        for tool in todo:
            if items[tool]["status"] != "mismatch":
                continue
            for path, mode, content in owned_files(tool):
                if _destination_state(root + path, content, mode) == "ours":
                    continue
                write(root + path, content, mode)
                written.append(path)
                if path.endswith(".conf"):
                    dropins_changed = True
            items[tool] = {"status": "repaired"}
    except (OSError, RuntimeError) as err:
        # Something was (or may have been) written: never "refused".
        problems = [f"write failed after {len(written)} file(s): {err}"]
        if dropins_changed and reload:
            _reload(run, [unit for unit, _ in CLOUD_UNITS])
        return dict(_result("repair", "failed", context, items, problems), written=written)
    if dropins_changed and reload:
        _reload(run, [unit for unit, _ in CLOUD_UNITS])
    problems = _verify(run, items)
    if problems:
        return dict(_result("repair", "failed", context, items, problems), written=written)
    if any(i["status"] == "refused" for i in items.values()):
        return _result("repair", "refused", context, items)
    repaired = any(i["status"] == "repaired" for i in items.values())
    return dict(_result("repair", "repaired" if repaired else "ok", context, items), written=written)


def undo(root="", run=default_run, reload=True, owner_uid=0):
    """Remove only destinations holding exactly what repair writes."""
    os_id, version = _os_release(root)
    if os_id != "amzn" or version != "2023":
        return _result("undo", "not_applicable", {"os": f"{os_id} {version}".strip()}, {})
    items = {}
    dropins_removed = False
    with _locked(root, owner_uid):
        for tool in TOOLS:
            removed, kept = [], []
            for path, mode, content in owned_files(tool):
                state = _destination_state(root + path, content, mode)
                if state in ("ours", "ours_mode"):
                    os.unlink(root + path)
                    removed.append(path)
                    dropins_removed = dropins_removed or path.endswith(".conf")
                elif state == "foreign":
                    kept.append(path)
            items[tool] = {"status": "undone" if removed else "untouched",
                           "removed": removed, "kept": kept}
        if dropins_removed and reload:
            _reload(run, [])
        result = _result("undo", "undone", {"os": "amzn 2023"}, items)
        _record(root, owner_uid, result)
    return result


def main(argv):
    parser = argparse.ArgumentParser(
        prog="python3 -E -P -m mojo.deploy.os_python",
        description="Detect, repair, verify or undo the AL2023 OS Python mismatch "
                    "that breaks cloud-init, dnf and the aws command-line tool")
    parser.add_argument("action", choices=("check", "repair", "undo"))
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    parser.add_argument("--root", default="", help="path prefix, for fixtures (turns reloading off)")
    parser.add_argument("--no-reload", action="store_true",
                        help="never run systemctl daemon-reload or reset-failed")
    args = parser.parse_args(argv)
    root = args.root.rstrip("/")
    reload = not (args.no_reload or root)
    owner = os.geteuid() if root else 0
    try:
        if args.action == "check":
            result = check(root)
        elif args.action == "repair":
            result = repair(root, reload=reload, owner_uid=owner)
        else:
            result = undo(root, reload=reload, owner_uid=owner)
    except (OSError, RuntimeError) as err:
        result = {"schema": 1, "action": args.action, "outcome": "refused", "exit": 3,
                  "problems": [str(err)]}
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"os_python {result['action']}: {result['outcome']}")
        for tool, item in sorted(result.get("items", {}).items()):
            print(f"  {tool}: {item['status']}" + (f" — {item['detail']}" if item.get("detail") else ""))
        for problem in result.get("problems", []):
            print(f"  problem: {problem}")
    return result["exit"]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
