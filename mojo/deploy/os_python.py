#!/usr/bin/env python3
"""Detect, repair, verify and undo the Amazon Linux 2023 OS Python mismatch.

The deploy plane points the system `python3` at 3.12 for the app. AL2023's own
cloud-init, cloud-id, dnf and the AWS command-line tool are packaged for the
system's Python 3.9, and their `/usr/bin/python3` shebangs then run them under
3.12, where their packages do not exist, so they stop working. A package
update restores the broken shebang with no signal, so editing it does not last.

This tool shadows them instead, and never edits a package-owned file:

    /usr/bin/python3 -E -P -s -m mojo.deploy.os_python check   [--json]
    /usr/bin/python3 -E -P -s -m mojo.deploy.os_python repair  [--json] [--no-reload]
    /usr/bin/python3 -E -P -s -m mojo.deploy.os_python undo    [--json] [--no-reload]

repair writes only:

    /etc/systemd/system/{cloud-init,cloud-config,cloud-final}.service.d/10-python39.conf
    /usr/local/bin/cloud-init, /usr/local/bin/cloud-id     (byte-identical to
        Maestro's aws/pin_cloud_init.sh, #4076, so the two never fight)
    /usr/local/bin/dnf
    /usr/local/bin/aws                                     (only with awscli-2,
        the skeleton README's exact text)

The node's identity comes from /etc/os-release (a link is followed only inside
the root, as AL2023 links it to ../usr/lib/os-release) or /usr/lib/os-release.
Another OS is `not_applicable`; an unreadable identity is `unknown`.

A problem is "known" only when every condition holds: AL2023, `/usr/bin/python3`
is 3.11 or newer, `/usr/bin/python3.9` is executable, the tool's package
imports under 3.9, and the vendor script has a `/usr/bin/python3` shebang or
fails with its known signature. Anything else failing is `unknown`, and nothing
is written. A known problem that cannot be repaired safely (3.9's package
missing, a vendor ExecStart= that changed) is `refused`, also with nothing
written. A destination holding anything but this tool's exact bytes (an
operator's file, a symlink, a directory) is never overwritten: that tool is
`refused` and the others proceed. Each destination is checked again right
before it is written, and a new file is only ever created where nothing is.

Never: alternatives, editing an RPM-owned file, dnf install or reinstall,
starting a cloud-init stage, reboot. systemd is reloaded (and the three units'
failed markers reset) only when a drop-in changed or an earlier run left the
unit check deferred, and never with --no-reload; a failed reload or reset is
`failed`. With --no-reload only the read-only `systemctl cat` and `list-units`
run, and the result says the unit check is deferred; that deferral is carried
in the outcome record until a run completes the reload. The outcome record
holds only bounded fields (no probe output). Mode is never fixed through a
hard-linked file, and undo deletes only the very file it checked.

Exit codes: 0 ok, repaired, undone or not_applicable; 2 mismatch found
(check); 3 refused or unknown; 1 failed after a change (a write, removal,
reload or the record failed, or verification failed).

Standard library only; it never imports Django or the rest of mojo, because it
must run under the bare system interpreter. Every probe goes through a `run`
seam, like check_node, and every path through a `root` prefix (`--root`, for
fixtures; it also turns reloading off).
"""

import argparse
import contextlib
import datetime
import fcntl
import hashlib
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
    try:
        regular = stat.S_ISREG(os.fstat(fd).st_mode)
    except OSError:
        regular = False
    if not regular:  # checked before os.fdopen, which raises on a directory
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as handle:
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

def _identity_text(root):
    """The os-release text, or None when no identity can be read.

    ``<root>/etc/os-release`` is read first. On AL2023 (and per os-release(5))
    it is a relative link to ``../usr/lib/os-release``: a link is followed only
    when it resolves inside the root. Otherwise ``<root>/usr/lib/os-release``
    is the fallback. Destinations are never read this way; they stay
    O_NOFOLLOW."""
    base = os.path.realpath(root or "/")
    etc = root + "/etc/os-release"
    if os.path.islink(etc):
        target = os.path.realpath(etc)
        if os.path.commonpath([base, target]) == base:
            text = _read_text(target)
            if text is not None:
                return text
    else:
        text = _read_text(etc)
        if text is not None:
            return text
    return _read_text(root + "/usr/lib/os-release")


def _os_release(root):
    """(id, version_id), or None when the identity is unreadable or names no ID."""
    text = _identity_text(root)
    if text is None:
        return None
    values = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    if not values.get("ID"):
        return None
    return values["ID"], values.get("VERSION_ID", "")


def _identity_outcome(root):
    """(outcome, context) when this is not an AL2023 node we can act on, else
    (None, context). Unreadable identity is unknown (exit 3), never
    not_applicable."""
    identity = _os_release(root)
    if identity is None:
        return "unknown", {"os": "unreadable", "reason": "identity_unreadable"}
    os_id, version = identity
    if os_id != "amzn" or version != "2023":
        return "not_applicable", {"os": f"{os_id} {version}".strip()}
    return None, {"os": "amzn 2023"}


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
    outcome, context = _identity_outcome(root)
    if outcome:
        return outcome, context, {}
    py3 = _python3_version(run)
    py39 = os.path.isfile(root + PY39) and os.access(root + PY39, os.X_OK)
    context.update({"python3": "%d.%d" % py3 if py3 else None, "python3.9": py39})
    tools = ["cloud-init", "dnf"] + (["aws"] if _aws_installed(root, run) else [])
    items = {}
    for tool in tools:
        if not os.path.isfile(root + f"/usr/bin/{tool}"):
            items[tool] = {"status": "absent", "reason": "not_installed"}
            continue
        states = [_destination_state(root + path, content, mode)
                  for path, mode, content in owned_files(tool)]
        if all(s == "ours" for s in states):
            items[tool] = {"status": "applied", "reason": "ours"}
            continue
        rc, out, err = run([f"/usr/bin/{tool}", "--version"])
        if rc == 0:
            items[tool] = {"status": "healthy", "reason": "runs"}
            continue
        signature = any(s in (err + out) for s in TOOLS[tool]["signatures"])
        recognised = (py3 is not None and py3 >= (3, 11)
                      and (_shebang_is_python3(root, tool) or signature))
        if not recognised:
            items[tool] = {"status": "unknown", "reason": "unrecognised_failure",
                           "detail": f"/usr/bin/{tool} --version exited {rc}: {(err or out)[:200]}"}
            continue
        if not py39:
            items[tool] = {"status": "refused", "reason": "python39_missing",
                           "detail": f"{PY39} is missing or not executable"}
            continue
        if run([PY39, "-c", TOOLS[tool]["probe"]])[0] != 0:
            items[tool] = {"status": "refused", "reason": "package_not_importable",
                           "detail": f"{tool}'s package does not import under {PY39}"}
            continue
        items[tool] = {"status": "mismatch", "reason": "python3_shebang",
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

class Appeared(RuntimeError):
    """Something not ours turned up at a destination between check and write."""


def _create_new(full, content, mode):
    """Create ``full`` only if nothing is there: the text goes to a temp file
    in the same directory, which is then hard-linked to the name. link() fails
    if the name exists, so a file another writer dropped there meanwhile is
    never replaced (Appeared)."""
    parent = os.path.dirname(full)
    os.makedirs(parent, mode=0o755, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".os-python-", dir=parent)
    try:
        with os.fdopen(fd, "w") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, full)
        except FileExistsError:
            raise Appeared(f"{full} appeared during repair; left as is") from None
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _fix_mode(full, content, mode):
    """Our exact bytes with the wrong mode: chmod through a no-follow handle
    after re-reading the bytes on that same handle. Never replaces the file."""
    try:
        fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as err:
        raise Appeared(f"{full} changed during repair; left as is") from err
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        data = handle.read(len(content.encode()) + 2)
        if not stat.S_ISREG(info.st_mode) or data != content.encode():
            raise Appeared(f"{full} changed during repair; left as is")
        if info.st_nlink != 1:
            # Another name shares this inode, and with it the mode: changing
            # it would change a file outside the paths repair owns.
            raise Appeared(f"{full} is hard-linked to another name; left as is")
        os.fchmod(handle.fileno(), mode)


def _atomic_write(full, content, mode):
    """Replace ``full`` atomically. Used only for the outcome record, after
    _record_safe has checked what is there."""
    parent = os.path.dirname(full)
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


UNDO_PREFIX = ".os-python-undo-"


def _remove_checked(full, content, rename=None, remove=None, read=None, link=None):
    """Delete ``full`` only if it is the file that was checked.

    The file is opened without following links, and its type (on the raw
    descriptor) and bytes are checked on that handle. The name is then moved
    to a private name in the same directory, and that name is deleted only
    if its (st_dev, st_ino) is the handle's AND the file, re-read from offset
    0 through the checked handle, still holds exactly ``content`` at exactly
    its size: an in-place edit keeps the inode, so identity alone is not
    enough. Anything else that was moved aside, and anything moved aside when
    the check after the move cannot complete (an OSError there), is linked
    back to ``full`` (link() never replaces an existing name) and kept; the
    private name is dropped only after that link succeeded. Nothing moved
    aside is ever deleted on those paths.

    Accepted residual: a writer that already holds the file open can still
    write between that final read and the unlink. After the move no new
    opener can reach the file by its public name.

    Never raises for a check: returns (state, leftover, error). state is
    "absent", "foreign" (not ours, never touched: a symlink, a directory or
    other non-regular file, or other bytes), "removed", "changed" (what was
    moved aside was not exactly ours by then; nothing of it is deleted) or
    "check_failed" (``error`` says why; nothing is deleted) or
    "remove_failed" (the verified file could not be moved, or not deleted;
    it is put back the same way). ``leftover`` is the private name when what was moved aside
    could not be put back.
    ``rename``, ``remove``, ``read`` and ``link`` are seams for fixture tests."""
    rename = rename or os.rename
    remove = remove or os.unlink
    read = read or _read_upto
    link = link or (lambda src, dst: os.link(src, dst, follow_symlinks=False))
    try:
        fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return "absent", None, None
    except OSError:
        return "foreign", None, None  # a symlink (ELOOP), or not openable
    # The type is checked on the raw descriptor: os.fdopen raises on a
    # directory, and that must not stop undo for the other destinations.
    try:
        checked = os.fstat(fd)
    except OSError:
        os.close(fd)
        return "foreign", None, None
    if not stat.S_ISREG(checked.st_mode):
        os.close(fd)
        return "foreign", None, None
    expected = content.encode()
    with os.fdopen(fd, "rb") as handle:
        try:
            first = read(handle.fileno(), len(expected) + 1)
        except OSError as err:
            return "check_failed", None, err  # nothing moved yet
        if first != expected:
            return "foreign", None, None
        tmp = os.path.join(os.path.dirname(full),
                           f"{UNDO_PREFIX}{os.path.basename(full)}-{os.getpid()}-{os.urandom(6).hex()}")
        try:
            rename(full, tmp)
        except FileNotFoundError:
            return "changed", None, None  # gone meanwhile: nothing of ours to delete
        except OSError as err:
            return "remove_failed", None, err  # not moved: still at its name
        # Everything after the move is guarded: an error here takes the same
        # way back as a byte mismatch.
        error = None
        try:
            moved = os.lstat(tmp)
            same_file = (moved.st_dev, moved.st_ino) == (checked.st_dev, checked.st_ino)
            exact = same_file and os.fstat(handle.fileno()).st_size == len(expected) \
                and read(handle.fileno(), len(expected) + 1) == expected
        except OSError as err:
            exact, error = False, err
        if exact:
            try:
                remove(tmp)
            except OSError as err:
                # Put our own file back rather than leave it under a private
                # name; the caller fails this tool and carries on (315542).
                return "remove_failed", _put_back(tmp, full, link), err
            return "removed", None, None
    # Not exactly ours any more (another file, or ours edited in place), or
    # not checkable: put it back, never over a newer name.
    return ("check_failed" if error else "changed"), _put_back(tmp, full, link), error


def _put_back(tmp, full, link):
    """Link ``tmp`` back to ``full`` (never over an existing name), then drop
    ``tmp``. Returns ``tmp`` if it is still there, else None."""
    try:
        link(tmp, full)
    except OSError:
        return tmp
    try:
        os.unlink(tmp)
    except OSError:
        return tmp
    return None


def _stranded(root):
    """({tool: [private paths]}, {tool: [problems]}).

    The first maps names an earlier undo left aside in a destination
    directory: a name that carries a destination's file name belongs to that
    tool; any other belongs to every tool with a destination in that
    directory. The second names every tool with a destination in a directory
    that could not be listed: only a missing directory means "nothing here",
    so any other error must not read as clean. Read only: nothing is deleted
    or renamed."""
    dirs = {}
    for tool in TOOLS:
        for path, _mode, _content in owned_files(tool):
            dirs.setdefault(os.path.dirname(path), []).append((tool, os.path.basename(path)))
    found, unscanned = {}, {}
    for directory, owners in sorted(dirs.items()):
        try:
            names = sorted(os.listdir(root + directory))
        except FileNotFoundError:
            continue
        except OSError as err:
            problem = f"{directory} could not be listed for names an earlier undo left aside ({err})"
            for tool in sorted({tool for tool, _base in owners}):
                unscanned.setdefault(tool, []).append(problem)
            continue
        for name in names:
            if not name.startswith(UNDO_PREFIX):
                continue
            rest = name[len(UNDO_PREFIX):]
            tools = {tool for tool, base in owners if rest.startswith(base + "-")} \
                or {tool for tool, _base in owners}
            for tool in sorted(tools):
                found.setdefault(tool, []).append(f"{directory}/{name}")
    return found, unscanned


def _read_upto(fd, limit):
    """Up to ``limit`` bytes from offset 0 through ``fd`` (pread: the shared
    offset is never used). Reading one byte past the expected length makes a
    longer file compare unequal."""
    chunks, offset = [], 0
    while offset < limit:
        chunk = os.pread(fd, limit - offset, offset)
        if not chunk:
            break
        chunks.append(chunk)
        offset += len(chunk)
    return b"".join(chunks)


def _safe_dir(path, owner_uid):
    os.makedirs(path, mode=0o700, exist_ok=True)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner_uid or info.st_mode & 0o022:
        raise RuntimeError(f"unsafe record directory {path}")


@contextlib.contextmanager
def _locked(root, owner_uid):
    """The tool's lock: a regular, single-link file owned by owner_uid with no
    group or other access (post_deploy.sh :20-31,40)."""
    _safe_dir(root + RECORD_DIR, owner_uid)
    fd = os.open(root + LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise RuntimeError("unsafe lock file " + LOCK)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _record_safe(root, owner_uid):
    """Raise unless the outcome record is absent or a regular, single-link
    file owned by owner_uid with no group or other write. Checked under the
    lock before the first change, and again when the record is written."""
    full = root + RECORD
    if os.path.lexists(full):
        info = os.lstat(full)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid
                or info.st_nlink != 1 or info.st_mode & 0o022):
            raise RuntimeError("unsafe outcome record " + RECORD)


def _record_value(result):
    """Only bounded, server-made fields: no probe output, no free text."""
    value = {key: result[key] for key in ("schema", "action", "outcome", "exit") if key in result}
    value["items"] = {tool: {"status": item.get("status"), "reason": item.get("reason")}
                      for tool, item in result.get("items", {}).items()}
    for key in PATH_LISTS:
        if key in result:
            value[key] = list(result[key])
    _cap_lists(value)
    value["at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return value


RECORD_READ_LIMIT = 65536  # every reader of the record reads at most this much
RECORD_SIZE_LIMIT = 60 * 1024  # the writer keeps the serialised record under this
LIST_CAP = 20  # paths kept per list once a list has to be cut; the rest is counted
PATH_LISTS = ("written", "removed", "kept_aside")


def _old_record(root, read=None):
    """(value, state) for the record about to be replaced. state: ``absent``;
    ``ok`` (value is a JSON object); ``unreadable`` (it exists but could not be
    fully read, is over RECORD_READ_LIMIT, or is not a JSON object). Read only
    under the lock after _record_safe, without following a link."""
    full = root + RECORD
    if not os.path.lexists(full):
        return None, "absent"
    try:
        text = (read or _read_text)(full, RECORD_READ_LIMIT + 1)
    except OSError:  # a read error after the open: never fatal, counts as pending
        return None, "unreadable"
    if text is None or len(text.encode("utf-8")) > RECORD_READ_LIMIT:
        return None, "unreadable"
    try:
        value = json.loads(text)
    except ValueError:
        return None, "unreadable"
    return (value, "ok") if isinstance(value, dict) else (None, "unreadable")


def _deferral_pending(root, read=None):
    """True when the last outcome record says the unit check is still
    deferred, or when it cannot be fully read or parsed: an unknown state
    counts as pending, so the next run with reload issues both commands and
    --no-reload keeps the deferral (harmless if nothing was pending)."""
    value, state = _old_record(root, read)
    if state == "absent":
        return False
    return state == "unreadable" or value.get("deferred") is True


HISTORY_LIMIT = 10
RECORD_FIELDS = ("schema", "action", "outcome", "exit", "items", "written", "removed",
                 "kept_aside", "written_more", "removed_more", "kept_aside_more",
                 "written_sha256", "removed_sha256", "kept_aside_sha256",
                 "deferred", "history_dropped", "history_truncated", "at")


def _cap_lists(entry):
    """Cut each path list to LIST_CAP. A cut list keeps ``<list>_more`` (how
    many were cut) and ``<list>_sha256`` (SHA-256 of the full list joined by
    newlines, in order), so two lists sharing their first LIST_CAP paths stay
    distinct. A list already cut is left as it is, so a record moves into
    history unchanged."""
    for key in PATH_LISTS:
        paths = entry.get(key)
        if isinstance(paths, list) and len(paths) > LIST_CAP:
            full = "\n".join(str(path) for path in paths).encode("utf-8", "replace")
            entry[key + "_more"] = len(paths) - LIST_CAP
            entry[key + "_sha256"] = hashlib.sha256(full).hexdigest()
            entry[key] = paths[:LIST_CAP]
    return entry


def _history(old, state):
    """(history, dropped) for the record about to be replaced: the old record's
    own fields (not its history) then its history, newest first, at most
    HISTORY_LIMIT, each path list capped. An old record that cannot be fully
    read or is not a JSON object is dropped (``dropped``)."""
    if state != "ok":
        return [], state == "unreadable"
    earlier = old.get("history") if isinstance(old.get("history"), list) else []
    entries = [old] + [entry for entry in earlier if isinstance(entry, dict)]
    return [_cap_lists({key: entry[key] for key in RECORD_FIELDS if key in entry})
            for entry in entries][:HISTORY_LIMIT], False


def _serialised(value):
    return json.dumps(value, sort_keys=True) + "\n"


def _record(root, owner_uid, result, write=None, reloaded=False, read=None):
    """The one outcome record: no secrets, root-owned, never followed.

    ``deferred`` is never cleared by a write alone: it is set when the record
    it replaces was deferred (or could not be read), or when this run deferred
    the unit check, unless this run (``reloaded``) completed both
    daemon-reload and reset-failed. The old record is read under the lock.

    It keeps the records it replaces in ``history`` (newest first, at most
    HISTORY_LIMIT), so an outcome not yet reported survives a later run.
    Path lists are always capped (_cap_lists), in this record too, so an
    entry moves into history byte for byte; the CLI result keeps the full
    lists. ``history_dropped`` says an old record that could not be read was dropped,
    and stays on that entry in later records' history. The serialised record
    stays under RECORD_SIZE_LIMIT: history path lists are capped at LIST_CAP
    with a ``<list>_more`` count, then the oldest history entries are dropped,
    counted in ``history_truncated`` (this write's drops; each history entry
    keeps its own count)."""
    _record_safe(root, owner_uid)
    old, state = _old_record(root, read)
    pending = state == "unreadable" or (state == "ok" and old.get("deferred") is True)
    value = _record_value(result)
    value["deferred"] = bool(result.get("deferred")) or (pending and not reloaded)
    history, dropped = _history(old, state)
    if dropped:
        value["history_dropped"] = True
    value["history"] = history
    truncated = 0
    while len(_serialised(value).encode("utf-8")) >= RECORD_SIZE_LIMIT and history:
        history.pop()
        truncated += 1
        value["history_truncated"] = truncated
    (write or _atomic_write)(root + RECORD, _serialised(value), 0o644)


def _record_early(root, owner_uid, result, write=None, read=None):
    """Record an outcome found before any target is touched (an unreadable
    identity): under the lock, with the same _record_safe check and writer.
    Nothing is written when the record is unsafe; the problem is added."""
    try:
        with _locked(root, owner_uid):
            _record(root, owner_uid, result, write, read=read)
    except (OSError, RuntimeError) as err:
        result = dict(result, problems=result["problems"] + [f"outcome record not written: {err}"])
    return result


def _result(action, outcome, context, items, problems=(), **extra):
    result = {"schema": 1, "action": action, "outcome": outcome, "exit": OUTCOME_EXIT[outcome],
              "context": context, "items": items, "problems": list(problems)}
    result.update(extra)
    return result


def _reload(run, units):
    """daemon-reload, then reset-failed on ``units``. Problems, if any: a
    failed reload skips the reset, so failed markers are not cleared for
    units the manager did not reload."""
    rc, out, err = run(["systemctl", "daemon-reload"])
    if rc != 0:
        return [f"systemctl daemon-reload exited {rc}"]
    if units:
        rc, out, err = run(["systemctl", "reset-failed"] + [f"{u}.service" for u in units])
        if rc != 0:
            return [f"systemctl reset-failed exited {rc}"]
    return []


DEFERRED = ("systemd has not loaded the drop-ins (--no-reload): the unit check "
            "runs after the next systemctl daemon-reload")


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


def repair(root="", run=default_run, reload=True, owner_uid=0, write=None, write_record=None,
           read_record=None):
    """Repair the known mismatch. ``write``, ``write_record`` and ``read_record``
    are seams for fixture tests (default: _create_new, the atomic record
    writer and _read_text for the old record).
    ``unknown`` and a preflight ``refused`` write no target file; the outcome
    record is still written, unless the record itself is unsafe. A foreign
    destination refuses only its own tool, so a ``refused`` result can come
    with other tools ``repaired``: read ``items`` and ``written``, which every
    result past preflight carries. A failure after the first change is
    ``failed`` (exit 1) and lists what was written."""
    outcome, context, items = _assess(root, run)
    if outcome == "unknown":
        return _record_early(root, owner_uid, _result("repair", outcome, context, items), write_record,
                             read_record)
    if outcome:
        return _result("repair", outcome, context, items)
    with _locked(root, owner_uid):
        # Preflight: an unsafe record would only be found after the repair
        # was written, and then reported as "nothing written".
        try:
            _record_safe(root, owner_uid)
        except (OSError, RuntimeError) as err:
            return _result("repair", "refused", context, items, [str(err)])
        pending = _deferral_pending(root, read_record)
        result = _repair_locked(root, run, reload, context, items, write or _create_new, pending)
        reloaded = result.pop("_reloaded", False)
        try:
            _record(root, owner_uid, result, write_record, reloaded, read_record)
        except (OSError, RuntimeError) as err:
            problems = result["problems"] + [f"outcome record not written: {err}"]
            if result.get("written"):
                result = dict(result, outcome="failed", exit=OUTCOME_EXIT["failed"], problems=problems)
            else:
                result = dict(result, problems=problems)
    return result


def _systemd(run, reload, dropins_changed, pending, units=None):
    """(problems, extra) for the systemd step. A run that changed a drop-in,
    or that found an earlier run's unit check still deferred, reloads when it
    may. The deferral stays set until daemon-reload and reset-failed both
    succeed, so it is never lost to a --no-reload rerun or a failure."""
    if not (dropins_changed or pending):
        return [], {}
    if not reload:
        return [], {"deferred": [DEFERRED]}
    if units is None:
        units = [unit for unit, _ in CLOUD_UNITS]
    problems = _reload(run, units)
    # "_reloaded" is internal: repair and undo pop it and pass it to _record.
    return problems, ({"deferred": [DEFERRED]} if problems else {"_reloaded": True})


def _repair_locked(root, run, reload, context, items, write=_create_new, pending=False):
    written = []
    # A run that stops before any write keeps an earlier deferral as it is.
    keep = {"deferred": [DEFERRED]} if pending else {}
    statuses = {i["status"] for i in items.values()}
    if "unknown" in statuses:
        return _result("repair", "unknown", context, items, written=written, **keep)
    if "refused" in statuses:
        return _result("repair", "refused", context, items, written=written, **keep)
    todo = [t for t, i in items.items() if i["status"] == "mismatch"]
    # Preflight, before any write: an updated cloud-init unit must be
    # reviewed before its vendor command is replaced.
    if "cloud-init" in todo:
        problems = _vendor_execstart_problems(root)
        if not os.access(root + "/usr/bin/cloud-id", os.X_OK):
            problems.append("/usr/bin/cloud-id is missing or not executable")
        if problems:
            items["cloud-init"] = {"status": "refused", "reason": "vendor_unit_changed",
                                   "detail": "; ".join(problems)}
            return _result("repair", "refused", context, items, problems, written=written, **keep)
    # A destination that is not ours is never overwritten: that tool is
    # refused as a whole, so cloud-init is not started half-applied.
    for tool in todo:
        foreign = [path for path, mode, content in owned_files(tool)
                   if _destination_state(root + path, content, mode) == "foreign"]
        if foreign:
            items[tool] = {"status": "refused", "reason": "foreign_destination",
                           "detail": "not ours, left as is: " + ", ".join(foreign)}
    dropins_changed = False
    problems = []
    try:
        for tool in todo:
            if items[tool]["status"] != "mismatch":
                continue
            refused = None
            before = len(written)
            for path, mode, content in owned_files(tool):
                # Re-checked right before each write: the lock keeps out other
                # runs of this tool, not other writers.
                state = _destination_state(root + path, content, mode)
                try:
                    if state == "ours":
                        continue
                    if state == "ours_mode":
                        _fix_mode(root + path, content, mode)
                    elif state == "absent":
                        write(root + path, content, mode)
                    else:
                        raise Appeared(f"{path} is not ours; left as is")
                except Appeared as err:
                    refused = str(err)
                    break
                written.append(path)
                if path.endswith(".conf"):
                    dropins_changed = True
            if refused and len(written) > before:
                # Some of this tool's files went in before the clash: it is
                # half-applied, which only a failed result may say.
                items[tool] = {"status": "failed", "reason": "partly_applied", "detail": refused}
                problems.append(f"{tool} partly applied: {refused}")
            elif refused:
                items[tool] = {"status": "refused", "reason": "foreign_destination", "detail": refused}
                problems.append(refused)
            else:
                items[tool] = {"status": "repaired", "reason": "wrapped"}
    except (OSError, RuntimeError) as err:
        # Something was (or may have been) written: never "refused". Earlier
        # refusals stay in problems next to the write error.
        problems.append(f"write failed after {len(written)} file(s): {err}")
        reload_problems, extra = _systemd(run, reload, dropins_changed, pending)
        return _result("repair", "failed", context, items, problems + reload_problems,
                       written=written, **extra)
    reload_problems, extra = _systemd(run, reload, dropins_changed, pending)
    extra["written"] = written
    if reload_problems:
        return _result("repair", "failed", context, items, problems + reload_problems, **extra)
    verify_problems = _verify(run, items)
    if any(i["status"] == "failed" for i in items.values()):
        return _result("repair", "failed", context, items, problems + verify_problems, **extra)
    if verify_problems:
        return _result("repair", "failed", context, items, problems + verify_problems, **extra)
    if any(i["status"] == "refused" for i in items.values()):
        return _result("repair", "refused", context, items, problems, **extra)
    repaired = any(i["status"] == "repaired" for i in items.values())
    return _result("repair", "repaired" if repaired else "ok", context, items, problems, **extra)


# _remove_checked states that keep the file and fail its tool -> reason.
FAILED_REASONS = {"changed": "changed_during_undo", "check_failed": "undo_check_failed",
                  "remove_failed": "remove_failed"}


def undo(root="", run=default_run, reload=True, owner_uid=0, remove=None, rename=None,
         read=None, link=None, read_record=None):
    """Remove only destinations holding exactly what repair writes, and only
    the very file that was checked (see _remove_checked). A file that changed
    between the check and the removal is kept, and its tool is ``failed``
    (``changed_during_undo``); one whose check could not complete is kept and
    ``failed`` (``undo_check_failed``), and so is one that could not be
    moved or deleted (``remove_failed``); undo carries on. A file moved
    aside that could not be
    put back is named in ``problems`` and ``kept_aside``. A name an earlier
    undo left aside makes its tool ``failed`` (``stranded_from_earlier_undo``)
    and is never touched. A destination directory that cannot be listed
    (anything but a missing one) makes every tool with a destination there
    ``failed`` (``stranded_scan_failed``); none of their files is touched,
    and undo carries on with the other tools. An unreadable identity is
    ``unknown`` and recorded, with nothing removed. The record is checked before the first removal; a
    failure after it is ``failed`` (exit 1) and lists ``removed``.
    ``remove``, ``rename``, ``read``, ``link`` and ``read_record`` (the old
    record's reader) are seams for fixture tests."""
    outcome, context = _identity_outcome(root)
    if outcome == "unknown":
        return _record_early(root, owner_uid, _result("undo", outcome, context, {}), read=read_record)
    if outcome:
        return _result("undo", outcome, context, {})
    items = {}
    removed = []
    kept_aside = []
    problems = []
    dropins_changed = False
    with _locked(root, owner_uid):
        try:
            _record_safe(root, owner_uid)
        except (OSError, RuntimeError) as err:
            return _result("undo", "refused", context, items, [str(err)], removed=removed)
        pending = _deferral_pending(root, read_record)
        stranded, unscanned = _stranded(root)
        for tool, tool_problems in unscanned.items():
            for problem in tool_problems:
                if problem not in problems:
                    problems.append(problem)
        for tool, paths in stranded.items():
            for path in paths:
                if path not in kept_aside:
                    kept_aside.append(path)
                    problems.append(f"{path} was left aside by an earlier undo; it is kept for "
                                    "the operator to restore or remove")
        try:
            for tool in TOOLS:
                gone, kept = [], []
                if tool in unscanned:
                    # A directory of this tool could not be checked for names
                    # an earlier undo left aside: none of its files is touched.
                    items[tool] = {"status": "failed", "reason": "stranded_scan_failed",
                                   "removed": gone, "kept": kept}
                    continue
                failed = tool in stranded
                items[tool] = ({"status": "failed", "reason": "stranded_from_earlier_undo"} if failed
                               else {"status": "untouched", "reason": "nothing_ours"})
                items[tool].update(removed=gone, kept=kept)
                for path, _mode, content in owned_files(tool):
                    state, leftover, error = _remove_checked(root + path, content, rename, remove,
                                                             read, link)
                    if leftover:
                        kept_aside.append(leftover[len(root):])
                    if state in ("removed", "changed", "check_failed", "remove_failed") \
                            and path.endswith(".conf") \
                            and not os.path.lexists(root + path):
                        # A drop-in gone from its public name, removed or left
                        # aside, changes what systemd must load.
                        dropins_changed = True
                    if state == "removed":
                        gone.append(path)
                        removed.append(path)
                        if not failed:
                            items[tool].update(status="undone", reason="removed")
                        continue
                    if state not in FAILED_REASONS:
                        if state == "foreign":
                            kept.append(path)
                        continue
                    kept.append(path)
                    if not failed:
                        items[tool].update(status="failed", reason=FAILED_REASONS[state])
                    failed = True
                    what = {"changed": "changed during undo",
                            "check_failed": f"could not be checked ({error})",
                            "remove_failed": f"could not be deleted ({error})"}[state]
                    if leftover:
                        problems.append(f"{path} {what} and could not be put back; it is kept at "
                                        f"{leftover[len(root):]}")
                    else:
                        problems.append(f"{path} {what}; left as is")
        except OSError as err:
            problems.append(f"remove failed after {len(removed)} file(s): {err}")
        # The same three units as repair: reset-failed on a unit whose drop-in
        # is gone is harmless, and a pending check clears only when both
        # daemon-reload and reset-failed succeed.
        reload_problems, extra = _systemd(run, reload, dropins_changed, pending)
        problems += reload_problems
        extra["removed"] = removed
        if kept_aside:
            extra["kept_aside"] = kept_aside
        reloaded = extra.pop("_reloaded", False)
        result = _result("undo", "failed" if problems else "undone", context, items, problems, **extra)
        try:
            _record(root, owner_uid, result, reloaded=reloaded, read=read_record)
        except (OSError, RuntimeError) as err:
            problems = result["problems"] + [f"outcome record not written: {err}"]
            result = dict(result, problems=problems)
            if removed:
                result.update(outcome="failed", exit=OUTCOME_EXIT["failed"])
    return result


def main(argv):
    parser = argparse.ArgumentParser(
        prog="python3 -E -P -s -m mojo.deploy.os_python",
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
