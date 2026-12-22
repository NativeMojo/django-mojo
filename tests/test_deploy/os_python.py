"""#14764: mojo.deploy.os_python — detect, repair, verify and undo the AL2023
OS Python mismatch, on fixture --root trees with a scripted runner.

No live node and no real systemctl: every probe goes through the injected run
seam, and every file the tool reads or writes lives under a temporary root.
The five cloud-init files must stay byte-identical to Maestro's
aws/pin_cloud_init.sh at 379f942e2 (#4076), so the two never fight; that text
is kept here as a fixture.
"""
import contextlib
import json
import os
import shutil
import stat
import tempfile

from testit import helpers as th

PY39 = "/usr/bin/python3.9"

# Maestro aws/pin_cloud_init.sh at 379f942e2: what its write_if_changed calls
# produce (printf '%s\n'), reproduced from the script's own text.
MAESTRO_ARGS = {"cloud-init": "init", "cloud-config": "modules --mode=config",
                "cloud-final": "modules --mode=final"}
MAESTRO_DROPIN = ("#4076: use the distro Python for cloud-init.\n[Service]\nExecStart=\n"
                  "ExecStart=/usr/bin/python3.9 /usr/bin/cloud-init {args}\n")
MAESTRO_WRAPPER = '#!/bin/sh\nexec /usr/bin/python3.9 /usr/bin/{name} "$@"\n'
# django-mojo-skeleton aws/README.md:301-305 at 29fd8c4.
SKELETON_AWS = '#!/bin/bash\nexec /usr/bin/python3.9 -s /usr/bin/aws "$@"\n'

FORBIDDEN = ("alternatives", "dnf install", "reinstall", "rpm -e", "reboot", "systemctl start")


class FakeRunner:
    """run(argv) double: the first rule whose needle is in the joined command
    wins; anything unmatched succeeds with no output. Records every command."""

    def __init__(self, rules=None):
        self.rules = list(rules or [])
        self.commands = []

    def __call__(self, argv, timeout=30):
        cmd = " ".join(argv)
        self.commands.append(cmd)
        for needle, response in self.rules:
            if needle in cmd:
                return response
        return (0, "", "")


def _write(root, path, text, mode=0o644):
    full = root + path
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as handle:
        handle.write(text)
    os.chmod(full, mode)


def _node(awscli=True, os_id="amzn", version="2023"):
    """A fixture AL2023 node in the broken state: python3 is 3.12, the vendor
    scripts carry a /usr/bin/python3 shebang, 3.9 is present."""
    root = tempfile.mkdtemp(prefix="testit_os_python.")
    _write(root, "/etc/os-release", f'NAME="Amazon Linux"\nID="{os_id}"\nVERSION_ID="{version}"\n')
    _write(root, PY39, "", 0o755)
    for name in ("cloud-init", "cloud-id", "dnf"):
        _write(root, f"/usr/bin/{name}", "#!/usr/bin/python3\nimport sys\n", 0o755)
    if awscli:
        _write(root, "/usr/bin/aws", "#! /usr/bin/python3 -s\nimport awscli\n", 0o755)
    for unit, args in MAESTRO_ARGS.items():
        _write(root, f"/usr/lib/systemd/system/{unit}.service",
               f"[Unit]\nDescription={unit}\n[Service]\nType=oneshot\nExecStart=/usr/bin/cloud-init {args}\n")
    _write(root, "/etc/systemd/system/cloud-init-local.service.d/skip-ec2.conf",
           "[Unit]\nConditionPathExists=!/etc/cloud/ec2\n")
    return root


def _broken_runner(extra=None, awscli=True):
    """The node before repair: python3 is 3.12, vendor tools fail with their
    known signatures, everything imports under 3.9, and after repair the
    wrappers and the unit work."""
    rules = list(extra or [])
    rules += [
        ("/usr/bin/python3 -c", (0, "3.12\n", "")),
        (f"{PY39} -c import importlib.metadata", (0, "", "")),
        (f"{PY39} -c import dnf", (0, "", "")),
        (f"{PY39} -c import awscli", (0, "", "") if awscli else (1, "", "No module named 'awscli'")),
        ("rpm -q awscli-2", (0, "awscli-2-2.15.30-1.amzn2023.noarch", "") if awscli else (1, "", "")),
        ("/usr/bin/cloud-init --version", (1, "", "importlib.metadata.PackageNotFoundError: "
                                                  "No package metadata was found for cloud-init")),
        ("/usr/bin/dnf --version", (1, "", "ModuleNotFoundError: No module named 'dnf'")),
        ("/usr/bin/aws --version", (1, "", "ModuleNotFoundError: No module named 'awscli'")),
        ("systemctl cat cloud-final.service", (0, "[Service]\nExecStart=/usr/bin/cloud-init modules --mode=final\n"
                                                  "ExecStart=\nExecStart=/usr/bin/python3.9 /usr/bin/cloud-init modules --mode=final\n", "")),
        ("systemctl list-units --failed", (0, "", "")),
    ]
    return FakeRunner(rules)


def _read(root, path):
    with open(root + path) as handle:
        return handle.read()


def _destinations(root):
    found = []
    for base in ("/etc/systemd/system", "/usr/local/bin"):
        for directory, _, files in os.walk(root + base):
            for name in files:
                found.append(os.path.join(directory, name)[len(root):])
    return sorted(p for p in found if not p.endswith("skip-ec2.conf"))


def _no_forbidden(run, label):
    for cmd in run.commands:
        for word in FORBIDDEN:
            assert word not in cmd, f"{label}: forbidden command issued: {cmd}"


def _repair(root, run, reload=True):
    from mojo.deploy import os_python
    return os_python.repair(root=root, run=run, reload=reload, owner_uid=os.geteuid())


@th.django_unit_test("#14764: a known mismatch is repaired with exactly the expected files")
def test_repair_writes_expected_files(opts):
    root = _node()
    try:
        before = {p: _read(root, p) for p in ("/usr/bin/cloud-init", "/usr/bin/dnf", "/usr/bin/aws")}
        skip = _read(root, "/etc/systemd/system/cloud-init-local.service.d/skip-ec2.conf")
        run = _broken_runner()
        result = _repair(root, run)
        assert result["outcome"] == "repaired", result
        assert result["exit"] == 0, result
        expected = sorted([f"/etc/systemd/system/{u}.service.d/10-python39.conf" for u in MAESTRO_ARGS]
                          + ["/usr/local/bin/cloud-init", "/usr/local/bin/cloud-id",
                             "/usr/local/bin/dnf", "/usr/local/bin/aws"])
        assert _destinations(root) == expected, _destinations(root)
        for unit, args in MAESTRO_ARGS.items():
            path = f"/etc/systemd/system/{unit}.service.d/10-python39.conf"
            assert _read(root, path) == MAESTRO_DROPIN.format(args=args), f"{path} differs from Maestro #4076"
            assert stat.S_IMODE(os.stat(root + path).st_mode) == 0o644, path
        for name in ("cloud-init", "cloud-id"):
            assert _read(root, f"/usr/local/bin/{name}") == MAESTRO_WRAPPER.format(name=name), name
        assert _read(root, "/usr/local/bin/dnf") == MAESTRO_WRAPPER.format(name="dnf")
        assert _read(root, "/usr/local/bin/aws") == SKELETON_AWS
        for name in ("cloud-init", "cloud-id", "dnf", "aws"):
            assert stat.S_IMODE(os.stat(root + f"/usr/local/bin/{name}").st_mode) == 0o755, name
        for path, text in before.items():
            assert _read(root, path) == text, f"{path} is package-owned and must not change"
        assert _read(root, "/etc/systemd/system/cloud-init-local.service.d/skip-ec2.conf") == skip
        reloads = [c for c in run.commands if "daemon-reload" in c]
        assert len(reloads) == 1, run.commands
        resets = [c for c in run.commands if "reset-failed" in c]
        assert resets == ["systemctl reset-failed cloud-init.service cloud-config.service cloud-final.service"], resets
        _no_forbidden(run, "repair")
        record = json.loads(_read(root, "/var/lib/mojo/os_python.json"))
        assert record["outcome"] == "repaired", record
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764: without awscli-2 only three wrappers are written")
def test_repair_without_awscli(opts):
    root = _node(awscli=False)
    try:
        run = _broken_runner(awscli=False)
        result = _repair(root, run)
        assert result["outcome"] == "repaired", result
        wrappers = [p for p in _destinations(root) if p.startswith("/usr/local/bin/")]
        assert wrappers == ["/usr/local/bin/cloud-id", "/usr/local/bin/cloud-init", "/usr/local/bin/dnf"], wrappers
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764: a second run is ok, changes nothing and issues no reload; --no-reload issues no systemctl")
def test_second_run_and_no_reload(opts):
    root = _node()
    try:
        _repair(root, _broken_runner())
        mtimes = {p: os.stat(root + p).st_mtime_ns for p in _destinations(root)}
        run = _broken_runner()
        result = _repair(root, run)
        assert result["outcome"] == "ok", result
        assert result["exit"] == 0, result
        assert {p: os.stat(root + p).st_mtime_ns for p in _destinations(root)} == mtimes, "nothing rewritten"
        assert not [c for c in run.commands if "daemon-reload" in c or "reset-failed" in c], run.commands
    finally:
        shutil.rmtree(root)
    root = _node()
    try:
        run = _broken_runner()
        result = _repair(root, run, reload=False)
        assert result["outcome"] == "repaired", result
        changing = [c for c in run.commands if c.startswith("systemctl") and ("reload" in c or "reset" in c)]
        assert not changing, f"--no-reload must issue no systemctl change: {changing}"
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764: a changed vendor ExecStart is refused with nothing written, naming the unit")
def test_changed_execstart_refused(opts):
    root = _node()
    try:
        _write(root, "/usr/lib/systemd/system/cloud-config.service",
               "[Service]\nExecStart=/usr/bin/cloud-init modules --mode=config --new-flag\n")
        run = _broken_runner()
        result = _repair(root, run)
        assert result["outcome"] == "refused" and result["exit"] == 3, result
        assert "cloud-config.service" in json.dumps(result), result
        assert _destinations(root) == [], _destinations(root)
        _no_forbidden(run, "changed ExecStart")
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764: a foreign aws wrapper is left alone and its item refused; a symlink destination is refused")
def test_foreign_destinations(opts):
    root = _node()
    try:
        _write(root, "/usr/local/bin/aws", "#!/bin/sh\n# operator's own\nexec /opt/aws/bin/aws \"$@\"\n", 0o755)
        result = _repair(root, _broken_runner())
        assert result["outcome"] == "refused" and result["exit"] == 3, result
        assert result["items"]["aws"]["status"] == "refused", result["items"]
        assert result["items"]["dnf"]["status"] == "repaired", result["items"]
        assert "operator's own" in _read(root, "/usr/local/bin/aws"), "the foreign wrapper must be untouched"
    finally:
        shutil.rmtree(root)
    root = _node()
    try:
        os.makedirs(root + "/usr/local/bin", exist_ok=True)
        os.symlink("/usr/bin/true", root + "/usr/local/bin/cloud-id")
        result = _repair(root, _broken_runner())
        assert result["items"]["cloud-init"]["status"] == "refused", result["items"]
        assert os.path.islink(root + "/usr/local/bin/cloud-id"), "the symlink must stay"
        assert not os.path.exists(root + "/etc/systemd/system/cloud-init.service.d/10-python39.conf"), \
            "no cloud-init file may be written when one of its destinations is refused"
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764: cloud-init metadata missing under 3.9 is refused; an unrelated failing tool is unknown; nothing written")
def test_refused_and_unknown(opts):
    root = _node()
    try:
        run = _broken_runner([(f"{PY39} -c import importlib.metadata", (1, "", "PackageNotFoundError"))])
        result = _repair(root, run)
        assert result["outcome"] == "refused" and result["exit"] == 3, result
        assert _destinations(root) == [], _destinations(root)
    finally:
        shutil.rmtree(root)
    root = _node()
    try:
        run = _broken_runner([("/usr/bin/dnf --version", (1, "", "Segmentation fault"))])
        _write(root, "/usr/bin/dnf", "#!/usr/libexec/platform-python\n", 0o755)
        result = _repair(root, run)
        assert result["outcome"] == "unknown" and result["exit"] == 3, result
        assert result["items"]["dnf"]["status"] == "unknown", result["items"]
        assert _destinations(root) == [], "an unknown problem anywhere means no write"
        _no_forbidden(run, "unknown")
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764: Ubuntu is not_applicable with no probe after os-release")
def test_not_applicable(opts):
    from mojo.deploy import os_python
    root = _node(os_id="ubuntu", version="24.04")
    try:
        run = _broken_runner()
        result = _repair(root, run)
        assert result["outcome"] == "not_applicable" and result["exit"] == 0, result
        assert run.commands == [], run.commands
        result = os_python.check(root=root, run=run)
        assert result["outcome"] == "not_applicable" and run.commands == [], (result, run.commands)
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764: check reports a mismatch with exit 2 and writes nothing")
def test_check_mismatch(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        run = _broken_runner()
        result = os_python.check(root=root, run=run)
        assert result["exit"] == 2, result
        assert result["items"]["cloud-init"]["status"] == "mismatch", result["items"]
        assert _destinations(root) == [] and not os.path.exists(root + "/var/lib/mojo"), "check is read-only"
        _repair(root, _broken_runner())
        result = os_python.check(root=root, run=_broken_runner())
        assert result["outcome"] == "ok" and result["exit"] == 0, result
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764: a repair whose verification fails is failed, exit 1")
def test_verify_failure(opts):
    root = _node()
    try:
        run = _broken_runner([("systemctl list-units --failed", (0, "cloud-final.service loaded failed failed", ""))])
        result = _repair(root, run)
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        assert "cloud-final.service" in json.dumps(result), result
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764: undo removes only exact matches")
def test_undo(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        with open(root + "/usr/local/bin/dnf", "a") as handle:
            handle.write("# edited by an operator\n")
        run = FakeRunner()
        result = os_python.undo(root=root, run=run, reload=True, owner_uid=os.geteuid())
        assert result["outcome"] == "undone" and result["exit"] == 0, result
        assert _destinations(root) == ["/usr/local/bin/dnf"], _destinations(root)
        assert "edited by an operator" in _read(root, "/usr/local/bin/dnf")
        assert [c for c in run.commands if "daemon-reload" in c], "removing drop-ins reloads"
        _no_forbidden(run, "undo")
        assert _read(root, "/usr/bin/cloud-init").startswith("#!/usr/bin/python3"), "vendor files untouched"
    finally:
        shutil.rmtree(root)


# ── review 315071 #1: a failure after a write is never "refused, nothing written" ──

@th.django_unit_test("#14764 review 315071: a write failing after the first file is failed, exit 1, with the written paths")
def test_write_fails_after_first_file(opts):
    from mojo.deploy import os_python
    root = _node()
    real = _creator(os_python)  # read, never patched
    calls = []

    def flaky(full, content, mode):
        calls.append(full)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        return real(full, content, mode)

    try:
        run = _broken_runner()
        result = os_python.repair(root=root, run=run, owner_uid=os.geteuid(), write=flaky)
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        written = result.get("written")
        assert written and len(written) == 1 and written[0].endswith(".conf"), result
        assert _destinations(root) == written, (_destinations(root), written)
        assert "No space left on device" in json.dumps(result["problems"]), result
        assert [c for c in run.commands if "daemon-reload" in c], "a changed drop-in is still reloaded"
        record = json.loads(_read(root, "/var/lib/mojo/os_python.json"))
        assert record["outcome"] == "failed" and record["written"] == written, record
        _no_forbidden(run, "partial write")
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315071: a partial write with --no-reload issues no systemctl")
def test_write_fails_no_reload(opts):
    from mojo.deploy import os_python
    root = _node()
    real = _creator(os_python)  # read, never patched
    calls = []

    def flaky(full, content, mode):
        calls.append(full)
        if len(calls) == 2:
            raise OSError(30, "Read-only file system")
        return real(full, content, mode)

    try:
        run = _broken_runner()
        result = os_python.repair(root=root, run=run, reload=False, owner_uid=os.geteuid(), write=flaky)
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        assert not [c for c in run.commands if "daemon-reload" in c or "reset-failed" in c], run.commands
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315071: an unsafe record found before repair is refused with nothing written")
def test_unsafe_record_preflight(opts):
    root = _node()
    try:
        os.makedirs(root + "/var/lib/mojo", mode=0o700, exist_ok=True)
        os.symlink(root + "/etc/os-release", root + "/var/lib/mojo/os_python.json")
        run = _broken_runner()
        result = _repair(root, run)
        assert result["outcome"] == "refused" and result["exit"] == 3, result
        assert "outcome record" in json.dumps(result["problems"]), result
        assert _destinations(root) == [], f"nothing written: {_destinations(root)}"
        assert os.path.islink(root + "/var/lib/mojo/os_python.json"), "the record is left as is"
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315071: a record that cannot be written after a repair is failed, exit 1")
def test_record_fails_after_repair(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        run = _broken_runner()
        def no_space(full, content, mode):
            raise OSError(28, "No space left on device")

        result = os_python.repair(root=root, run=run, owner_uid=os.geteuid(), write_record=no_space)
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        assert "outcome record" in json.dumps(result["problems"]), result
        assert len(_destinations(root)) == 7, "the repair itself was written"
    finally:
        shutil.rmtree(root)


# ── review 315140 (Brenda), Lead decisions 315144 ──

def _creator(os_python):
    """The destination writer the tool uses by default (never patched)."""
    return getattr(os_python, "_create_new", None) or os_python._atomic_write


@th.django_unit_test("#14764 review 315140 #1: a file that appears at a destination during repair is never overwritten")
def test_foreign_appears_during_repair(opts):
    from mojo.deploy import os_python
    root = _node()
    real = _creator(os_python)
    operator = "#!/bin/sh\n# operator's own dnf\nexec /opt/dnf \"$@\"\n"
    calls = []

    def racing(full, content, mode):
        calls.append(full)
        if len(calls) == 1:
            # another writer (not this tool, so not under its lock) drops a file
            _write(root, "/usr/local/bin/dnf", operator, 0o755)
        return real(full, content, mode)

    try:
        run = _broken_runner()
        result = os_python.repair(root=root, run=run, owner_uid=os.geteuid(), write=racing)
        assert _read(root, "/usr/local/bin/dnf") == operator, "the operator's dnf must be left as is"
        assert result["items"]["dnf"]["status"] == "refused", result["items"]
        assert result["outcome"] in ("refused", "failed") and result["exit"] != 0, result
        assert "/usr/local/bin/dnf" not in result.get("written", []), result
        assert result.get("written"), f"what was written is listed: {result}"
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315140 #2: /etc/os-release as a link to ../usr/lib/os-release is AL2023")
def test_os_release_symlink_and_fallback(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        text = _read(root, "/etc/os-release")
        os.unlink(root + "/etc/os-release")
        _write(root, "/usr/lib/os-release", text)
        os.symlink("../usr/lib/os-release", root + "/etc/os-release")
        result = _repair(root, _broken_runner())
        assert result["outcome"] == "repaired", f"standard AL2023 layout: {result}"
    finally:
        shutil.rmtree(root)
    root = _node()
    try:
        text = _read(root, "/etc/os-release")
        os.unlink(root + "/etc/os-release")
        _write(root, "/usr/lib/os-release", text)
        result = os_python.check(root=root, run=_broken_runner())
        assert result["outcome"] == "mismatch", f"falls back to /usr/lib/os-release: {result}"
    finally:
        shutil.rmtree(root)
    root = _node()
    try:
        os.unlink(root + "/etc/os-release")
        run = _broken_runner()
        result = _repair(root, run)
        assert result["outcome"] == "unknown" and result["exit"] == 3, f"no identity is unknown: {result}"
        assert _destinations(root) == [] and run.commands == [], (result, run.commands)
        os.symlink("/proc/self/environ", root + "/etc/os-release")
        result = os_python.check(root=root, run=run)
        assert result["outcome"] == "unknown", f"a link out of the root is not followed: {result}"
        result = os_python.undo(root=root, run=run, owner_uid=os.geteuid())
        assert result["outcome"] == "unknown" and result["exit"] == 3, result
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315140 #3: a failed daemon-reload or reset-failed is failed, exit 1")
def test_systemd_failures(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        run = _broken_runner([("systemctl daemon-reload", (1, "", "Failed to reload daemon"))])
        result = _repair(root, run)
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        assert len(result.get("written", [])) == 7, result
        assert "daemon-reload" in json.dumps(result["problems"]), result
        assert not [c for c in run.commands if "reset-failed" in c], "no reset after a failed reload"
    finally:
        shutil.rmtree(root)
    root = _node()
    try:
        run = _broken_runner([("systemctl reset-failed", (1, "", "Unit not loaded"))])
        result = _repair(root, run)
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        assert "reset-failed" in json.dumps(result["problems"]), result
    finally:
        shutil.rmtree(root)
    root = _node()
    try:
        _repair(root, _broken_runner())
        run = FakeRunner([("systemctl daemon-reload", (1, "", "Failed to reload daemon"))])
        result = os_python.undo(root=root, run=run, owner_uid=os.geteuid())
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        assert len(result.get("removed", [])) == 7, result
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315140 #4: --no-reload issues only read-only systemctl verbs and says the unit check is deferred")
def test_no_reload_command_list(opts):
    root = _node()
    try:
        run = _broken_runner()
        result = _repair(root, run, reload=False)
        assert result["outcome"] == "repaired", result
        verbs = sorted({c.split()[1] for c in run.commands if c.startswith("systemctl ")})
        assert set(verbs) <= {"cat", "list-units"}, f"only read-only systemctl verbs: {run.commands}"
        assert result.get("deferred"), f"the unit check is reported as deferred: {result}"
        assert "daemon-reload" in json.dumps(result["deferred"]), result
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315140 #5: a group/other-writable record or a linked lock is refused, nothing written")
def test_record_and_lock_checks(opts):
    root = _node()
    try:
        _write(root, "/var/lib/mojo/os_python.json", "{}\n", 0o666)
        os.chmod(root + "/var/lib/mojo", 0o700)
        os.chmod(root + "/var/lib/mojo/os_python.json", 0o666)
        result = _repair(root, _broken_runner())
        assert result["outcome"] == "refused" and result["exit"] == 3, result
        assert _destinations(root) == [], _destinations(root)
    finally:
        shutil.rmtree(root)
    root = _node()
    try:
        os.makedirs(root + "/var/lib/mojo", mode=0o700)
        _write(root, "/var/lib/mojo/os_python.lock", "", 0o600)
        os.link(root + "/var/lib/mojo/os_python.lock", root + "/var/lib/mojo/other")
        try:
            result = _repair(root, _broken_runner())
        except RuntimeError as err:
            result = {"outcome": "refused", "exit": 3, "problems": [str(err)]}
        assert result["outcome"] == "refused" and result["exit"] == 3, result
        assert _destinations(root) == [], _destinations(root)
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315140 #5: the record keeps no raw probe text")
def test_record_has_no_probe_text(opts):
    root = _node()
    try:
        marker = "PROBE-MARKER-7f3a"
        run = _broken_runner([("/usr/bin/dnf --version", (1, "", f"Segmentation fault {marker}"))])
        _write(root, "/usr/bin/dnf", "#!/usr/libexec/platform-python\n", 0o755)
        result = _repair(root, run)
        assert result["outcome"] == "unknown", result
        record = _read(root, "/var/lib/mojo/os_python.json")
        assert marker not in record, f"raw probe text persisted: {record}"
        value = json.loads(record)
        assert value["items"]["dnf"]["status"] == "unknown" and value["items"]["dnf"].get("reason"), value
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315140 #6: refused or a failed record after other repairs lists written; record failure is failed")
def test_partial_refusal_history(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _write(root, "/usr/local/bin/aws", "#!/bin/sh\n# operator's own\n", 0o755)
        result = _repair(root, _broken_runner())
        assert result["outcome"] == "refused" and result["exit"] == 3, result
        assert len(result.get("written", [])) == 6, f"refused after other repairs keeps written: {result}"
    finally:
        shutil.rmtree(root)
    root = _node()
    try:
        _write(root, "/usr/local/bin/aws", "#!/bin/sh\n# operator's own\n", 0o755)

        def no_space(full, content, mode):
            raise OSError(28, "No space left on device")

        result = os_python.repair(root=root, run=_broken_runner(), owner_uid=os.geteuid(), write_record=no_space)
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        assert len(result.get("written", [])) == 6, result
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315140 #7: undo checks the record before removing anything")
def test_undo_record_preflight(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        os.unlink(root + "/var/lib/mojo/os_python.json")
        os.symlink(root + "/etc/os-release", root + "/var/lib/mojo/os_python.json")
        try:
            result = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid())
        except RuntimeError as err:
            result = {"outcome": "refused", "exit": 3, "problems": [str(err)]}
        assert result["outcome"] == "refused" and result["exit"] == 3, result
        assert len(_destinations(root)) == 7, f"nothing removed: {_destinations(root)}"
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315140 #7: undo failing after the first removal is failed, lists removed and still reloads")
def test_undo_fails_after_first_removal(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        calls = []

        def flaky(full):
            calls.append(full)
            if len(calls) == 2:
                raise OSError(30, "Read-only file system")
            os.unlink(full)

        run = FakeRunner()
        try:
            result = os_python.undo(root=root, run=run, owner_uid=os.geteuid(), remove=flaky)
        except TypeError as err:
            result = {"outcome": "no remove seam", "error": str(err)}
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        # 315542: undo carries on past the failed delete (it used to stop after one).
        assert len(result.get("removed", [])) == len(calls) - 1, result
        assert [c for c in run.commands if "daemon-reload" in c], "a removed drop-in is still reloaded"
        record = json.loads(_read(root, "/var/lib/mojo/os_python.json"))
        assert record["outcome"] == "failed", record
    finally:
        shutil.rmtree(root)


# ── review 315216 (Brenda), Lead decisions 315221 ──

def _swap_in(root, path, text):
    """Another writer replaces ``path`` with a new file (a new inode)."""
    full = root + path
    tmp = full + ".operator-new"
    with open(tmp, "w") as handle:
        handle.write(text)
    os.chmod(tmp, 0o755)
    os.replace(tmp, full)


@th.django_unit_test("#14764 review 315216 #1: undo never deletes a file swapped in after its check")
def test_undo_swap_after_check(opts):
    from mojo.deploy import os_python
    root = _node()
    operator = "#!/bin/sh\n# operator's own dnf\nexec /opt/dnf \"$@\"\n"
    try:
        _repair(root, _broken_runner())

        def swapping_rename(src, dst):
            if src.endswith("/usr/local/bin/dnf"):
                _swap_in(root, "/usr/local/bin/dnf", operator)
            os.rename(src, dst)

        run = FakeRunner()
        try:
            result = os_python.undo(root=root, run=run, owner_uid=os.geteuid(), rename=swapping_rename)
        except TypeError:
            # 92cf4d61 has no rename seam: swap through its remove seam instead,
            # right after its check (Brenda's reproduction).
            def swapping_remove(full):
                if full.endswith("/usr/local/bin/dnf"):
                    _swap_in(root, "/usr/local/bin/dnf", operator)
                os.unlink(full)

            result = os_python.undo(root=root, run=run, owner_uid=os.geteuid(), remove=swapping_remove)
        assert os.path.exists(root + "/usr/local/bin/dnf"), "the operator's dnf was deleted"
        assert _read(root, "/usr/local/bin/dnf") == operator, "the operator's bytes survive"
        assert "/usr/local/bin/dnf" not in result.get("removed", []), result
        dnf = result["items"]["dnf"]
        assert dnf["status"] == "failed" and dnf["reason"] == "changed_during_undo", dnf
        assert "/usr/local/bin/dnf" in dnf["kept"], dnf
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        assert _destinations(root) == ["/usr/local/bin/dnf"], f"only the operator's file is left: {_destinations(root)}"
        leftovers = [n for n in os.listdir(root + "/usr/local/bin") if n.startswith(".os-python")]
        assert not leftovers, leftovers
        record = json.loads(_read(root, "/var/lib/mojo/os_python.json"))
        assert record["items"]["dnf"] == {"status": "failed", "reason": "changed_during_undo"}, record
        assert "/usr/local/bin/dnf" not in record["removed"], record
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315216 #1: undo puts a swapped-in file back but never over a newer one")
def test_undo_swap_name_taken_again(opts):
    from mojo.deploy import os_python
    root = _node()
    first = "#!/bin/sh\n# first operator file\n"
    second = "#!/bin/sh\n# second operator file\n"
    try:
        _repair(root, _broken_runner())

        def racing_rename(src, dst):
            if src.endswith("/usr/local/bin/dnf"):
                _swap_in(root, "/usr/local/bin/dnf", first)
                os.rename(src, dst)
                _write(root, "/usr/local/bin/dnf", second, 0o755)
                return
            os.rename(src, dst)

        try:
            result = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid(), rename=racing_rename)
        except TypeError as err:
            result = {"outcome": "no rename seam", "error": str(err)}
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        assert _read(root, "/usr/local/bin/dnf") == second, "the newer file is never overwritten"
        kept = [n for n in os.listdir(root + "/usr/local/bin") if n.startswith(".os-python-undo-")]
        assert len(kept) == 1 and _read(root, "/usr/local/bin/" + kept[0]) == first, kept
        assert kept[0] in json.dumps(result["problems"]), "the kept name is reported"
        assert result["items"]["dnf"]["reason"] == "changed_during_undo", result["items"]
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315216 #2: a hard-linked destination never gets its mode fixed")
def test_fix_mode_refuses_hard_link(opts):
    root = _node()
    try:
        wrapper = MAESTRO_WRAPPER.format(name="dnf")
        _write(root, "/opt/operator/bin/dnf", wrapper, 0o600)
        os.makedirs(root + "/usr/local/bin", exist_ok=True)
        os.link(root + "/opt/operator/bin/dnf", root + "/usr/local/bin/dnf")
        result = _repair(root, _broken_runner())
        for path in ("/opt/operator/bin/dnf", "/usr/local/bin/dnf"):
            mode = stat.S_IMODE(os.stat(root + path).st_mode)
            assert mode == 0o600, f"{path} keeps 0600, got {oct(mode)}"
        assert "/usr/local/bin/dnf" not in result.get("written", []), result
        assert result["items"]["dnf"]["status"] == "refused", result["items"]
        assert "hard-linked" in result["items"]["dnf"].get("detail", ""), result["items"]["dnf"]
        assert result["items"]["cloud-init"]["status"] == "repaired", result["items"]
        assert result["outcome"] == "refused" and result["exit"] == 3, result
    finally:
        shutil.rmtree(root)


def _record_of(root):
    return json.loads(_read(root, "/var/lib/mojo/os_python.json"))


@th.django_unit_test("#14764 review 315216 #3: a deferred unit check survives a second --no-reload run and clears only on a reload")
def test_deferral_carried_until_reload(opts):
    root = _node()
    try:
        first = _repair(root, _broken_runner(), reload=False)
        assert first["outcome"] == "repaired" and first.get("deferred"), first
        assert _record_of(root)["deferred"] is True

        run = _broken_runner()
        second = _repair(root, run, reload=False)
        assert second["outcome"] == "ok", second
        assert second.get("deferred"), f"the earlier deferral is still reported: {second}"
        assert _record_of(root)["deferred"] is True, "the record keeps the deferral"
        verbs = [c for c in run.commands if c.startswith("systemctl")]
        assert all(c.startswith(("systemctl cat", "systemctl list-units")) for c in verbs), verbs

        run = _broken_runner()
        third = _repair(root, run)
        assert [c for c in run.commands if c == "systemctl daemon-reload"], f"a pending deferral reloads: {run.commands}"
        assert [c for c in run.commands if c.startswith("systemctl reset-failed")], run.commands
        assert third["outcome"] == "ok" and not third.get("deferred"), third
        assert _record_of(root)["deferred"] is False, "a completed reload clears it"

        run = _broken_runner()
        _repair(root, run)
        assert not [c for c in run.commands if "daemon-reload" in c], "once cleared, nothing reloads"
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315216 #3: a failed reload keeps the deferral")
def test_deferral_kept_on_failed_reload(opts):
    root = _node()
    try:
        _repair(root, _broken_runner(), reload=False)
        run = _broken_runner([("systemctl daemon-reload", (1, "", "Access denied"))])
        result = _repair(root, run)
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        assert result.get("deferred"), result
        assert _record_of(root)["deferred"] is True, _record_of(root)
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315216 #3: a partial write under --no-reload reports and records the deferral")
def test_deferral_on_partial_write(opts):
    from mojo.deploy import os_python
    root = _node()
    real = _creator(os_python)
    calls = []

    def flaky(full, content, mode):
        calls.append(full)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        return real(full, content, mode)

    try:
        run = _broken_runner()
        result = os_python.repair(root=root, run=run, reload=False, owner_uid=os.geteuid(), write=flaky)
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        assert len(result["written"]) == 1 and result["written"][0].endswith(".conf"), result
        assert result.get("deferred"), f"the changed drop-in's unit check is deferred: {result}"
        assert _record_of(root)["deferred"] is True, _record_of(root)
        assert not [c for c in run.commands if "daemon-reload" in c or "reset-failed" in c], run.commands
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315216 warning: a later write error is added to earlier problems")
def test_problems_appended(opts):
    from mojo.deploy import os_python
    root = _node()
    real = _creator(os_python)
    operator = "#!/bin/sh\n# operator's own dnf\n"
    calls = []

    def racing(full, content, mode):
        calls.append(full)
        if len(calls) == 1:
            _write(root, "/usr/local/bin/dnf", operator, 0o755)
        if full.endswith("/usr/local/bin/aws"):
            raise OSError(28, "No space left on device")
        return real(full, content, mode)

    try:
        result = os_python.repair(root=root, run=_broken_runner(), owner_uid=os.geteuid(), write=racing)
        text = json.dumps(result["problems"])
        assert "/usr/local/bin/dnf" in text, f"the dnf refusal is kept: {result['problems']}"
        assert "No space left on device" in text, f"the write error is added: {result['problems']}"
        assert result["items"]["dnf"]["status"] == "refused", result["items"]
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        assert _read(root, "/usr/local/bin/dnf") == operator
        assert "No space" not in _read(root, "/var/lib/mojo/os_python.json"), "the record keeps no raw errors"
    finally:
        shutil.rmtree(root)


# ── review 315287 (decisions 315292) ──

@th.django_unit_test("#14764 review 315287 #1: undo never deletes a file edited in place after its check")
def test_undo_in_place_edit_after_check(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        before = os.stat(root + "/usr/local/bin/dnf")

        def appending_rename(src, dst):
            if src.endswith("/usr/local/bin/dnf"):
                with open(src, "a") as handle:  # same inode, new bytes
                    handle.write("# operator line\n")
            os.rename(src, dst)

        result = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid(), rename=appending_rename)
        assert os.path.exists(root + "/usr/local/bin/dnf"), "the edited dnf was deleted"
        after = os.stat(root + "/usr/local/bin/dnf")
        assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino), "the same file is put back"
        assert _read(root, "/usr/local/bin/dnf").endswith("# operator line\n"), "the operator bytes survive"
        assert "/usr/local/bin/dnf" not in result.get("removed", []), result
        dnf = result["items"]["dnf"]
        assert dnf["status"] == "failed" and dnf["reason"] == "changed_during_undo", dnf
        assert "/usr/local/bin/dnf" in dnf["kept"], dnf
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        leftovers = [n for n in os.listdir(root + "/usr/local/bin") if n.startswith(".os-python")]
        assert not leftovers, leftovers
        record = _record_of(root)
        assert record["items"]["dnf"] == {"status": "failed", "reason": "changed_during_undo"}, record
        assert "/usr/local/bin/dnf" not in record["removed"], record
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315287 #2: a directory at a destination never stops undo")
def test_undo_directory_at_destination(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        first = os_python.owned_files("cloud-init")[0][0]
        dirs = [first, "/usr/local/bin/dnf"]
        for path in dirs:
            os.unlink(root + path)
            os.makedirs(root + path)
        expected = sorted(p for tool in os_python.TOOLS for p, _m, _c in os_python.owned_files(tool)
                          if p not in dirs and os.path.exists(root + p))
        assert "/usr/local/bin/aws" in expected, expected
        try:
            result = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid())
        except OSError as err:
            result = {"outcome": "raised", "error": repr(err), "removed": [], "items": {}}
        for path in dirs:
            assert os.path.isdir(root + path), f"{path} directory survives"
        assert sorted(result["removed"]) == expected, result
        assert _destinations(root) == [], _destinations(root)
        assert first in result["items"]["cloud-init"]["kept"], result["items"]
        assert "/usr/local/bin/dnf" in result["items"]["dnf"]["kept"], result["items"]
        assert not result["problems"], result
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315287 #3: undo keeps a pending unit check until both reload and reset succeed")
def test_undo_keeps_deferral_until_reset(opts):
    from mojo.deploy import os_python
    root = _node()
    reset_fails = ("systemctl reset-failed", (1, "", "Unit not loaded"))
    try:
        first = _repair(root, _broken_runner([reset_fails]))
        assert first["outcome"] == "failed" and first.get("deferred"), first
        assert _record_of(root)["deferred"] is True

        run = FakeRunner([reset_fails])
        second = os_python.undo(root=root, run=run, owner_uid=os.geteuid())
        resets = [c for c in run.commands if c.startswith("systemctl reset-failed")]
        assert resets and all(f"{u}.service" in resets[0] for u in MAESTRO_ARGS), run.commands
        assert second.get("deferred"), second
        assert second["outcome"] == "failed" and second["exit"] == 1, second
        assert _record_of(root)["deferred"] is True, "a failed reset keeps the check pending"

        run = FakeRunner()
        third = os_python.undo(root=root, run=run, owner_uid=os.geteuid())
        assert [c for c in run.commands if c == "systemctl daemon-reload"], run.commands
        assert [c for c in run.commands if c.startswith("systemctl reset-failed")], run.commands
        assert not third.get("deferred"), third
        assert _record_of(root)["deferred"] is False, "both commands succeeded"
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315287 #3: undo after a --no-reload repair runs both commands before clearing")
def test_undo_after_no_reload_repair(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner(), reload=False)
        assert _record_of(root)["deferred"] is True
        run = FakeRunner([("systemctl reset-failed", (1, "", "denied"))])
        result = os_python.undo(root=root, run=run, owner_uid=os.geteuid())
        assert [c for c in run.commands if c.startswith("systemctl reset-failed")], run.commands
        assert result.get("deferred") and _record_of(root)["deferred"] is True, result
    finally:
        shutil.rmtree(root)


# ── review 315338 (Lead decisions 315353): the check after the move fails ──

EIO = OSError(5, "Input/output error")


class _Faults:
    """Seams for undo: the read after the move of ``target`` raises EIO;
    ``on_rename`` runs before that move; ``link_fails`` makes putting it back
    fail. Every other call is the real one."""

    def __init__(self, os_python, target, on_rename=None, link_fails=False, after_rename=None):
        self.os_python, self.target = os_python, target
        self.on_rename, self.after_rename, self.link_fails = on_rename, after_rename, link_fails
        self.armed = False

    def rename(self, src, dst):
        if src.endswith(self.target):
            if self.on_rename:
                self.on_rename(src)
            os.rename(src, dst)
            if self.after_rename:
                self.after_rename(src)
            self.armed = True
            return
        os.rename(src, dst)

    def read(self, fd, limit):
        if self.armed:
            self.armed = False
            raise EIO
        return self.os_python._read_upto(fd, limit)

    def link(self, src, dst):
        if self.link_fails and dst.endswith(self.target):
            raise OSError(5, "Input/output error")
        os.link(src, dst, follow_symlinks=False)

    def undo(self, root, run, reload=True):
        return self.os_python.undo(root=root, run=run, reload=reload, owner_uid=os.geteuid(),
                                   rename=self.rename, read=self.read, link=self.link)


def _aside(root, directory="/usr/local/bin"):
    return sorted(n for n in os.listdir(root + directory) if n.startswith(".os-python"))


def _assert_check_failed(result, root, path, tool="dnf"):
    item = result["items"][tool]
    assert item["status"] == "failed" and item["reason"] == "undo_check_failed", item
    assert path in item["kept"] and path not in result["removed"], result
    assert result["outcome"] == "failed" and result["exit"] == 1, result
    record = _record_of(root)
    assert record["items"][tool] == {"status": "failed", "reason": "undo_check_failed"}, record
    assert record["outcome"] == "failed" and path not in record["removed"], record


@th.django_unit_test("#14764 review 315338: a read error after the move puts the file back and fails its tool")
def test_undo_read_error_after_move(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        before = os.stat(root + "/usr/local/bin/dnf")
        result = _Faults(os_python, "/usr/local/bin/dnf").undo(root, FakeRunner())
        after = os.stat(root + "/usr/local/bin/dnf")
        assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino), "the same file is back"
        assert _read(root, "/usr/local/bin/dnf") == MAESTRO_WRAPPER.format(name="dnf")
        assert _aside(root) == [], _aside(root)
        _assert_check_failed(result, root, "/usr/local/bin/dnf")
        assert "Input/output error" in json.dumps(result["problems"]), result
        assert not result.get("kept_aside"), result
        assert "/usr/local/bin/aws" in result["removed"], "undo carries on with the other tools"

        # Nothing was stranded, so a clean retry removes the restored file.
        retry = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid())
        assert retry["outcome"] == "undone" and "/usr/local/bin/dnf" in retry["removed"], retry
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315338: a read error after a same-length edit keeps the operator's bytes")
def test_undo_read_error_after_same_length_edit(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        ours = MAESTRO_WRAPPER.format(name="dnf")
        edited = ours.replace("exec", "EXEC")
        assert len(edited) == len(ours)
        before = os.stat(root + "/usr/local/bin/dnf")

        def edit(src):
            with open(src, "r+") as handle:  # same inode, same length, new bytes
                handle.write(edited)

        result = _Faults(os_python, "/usr/local/bin/dnf", on_rename=edit).undo(root, FakeRunner())
        after = os.stat(root + "/usr/local/bin/dnf")
        assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
        assert _read(root, "/usr/local/bin/dnf") == edited, "the operator's bytes are at the public name"
        assert _aside(root) == [], _aside(root)
        _assert_check_failed(result, root, "/usr/local/bin/dnf")
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315338: a read error never puts the file back over a newer one, and names where it is")
def test_undo_read_error_name_taken(opts):
    from mojo.deploy import os_python
    root = _node()
    newer = "#!/bin/sh\n# newer operator dnf\n"
    try:
        _repair(root, _broken_runner())

        def take_name(src):
            _write(root, "/usr/local/bin/dnf", newer, 0o755)

        result = _Faults(os_python, "/usr/local/bin/dnf", after_rename=take_name).undo(root, FakeRunner())
        assert _read(root, "/usr/local/bin/dnf") == newer, "the newer file survives"
        aside = _aside(root)
        assert len(aside) == 1 and _read(root, "/usr/local/bin/" + aside[0]) == MAESTRO_WRAPPER.format(name="dnf")
        private = "/usr/local/bin/" + aside[0]
        _assert_check_failed(result, root, "/usr/local/bin/dnf")
        assert private in json.dumps(result["problems"]), result["problems"]
        assert result["kept_aside"] == [private], result
        assert _record_of(root)["kept_aside"] == [private], _record_of(root)

        retry = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid())
        assert retry["outcome"] == "failed" and retry["exit"] == 1, retry
        assert retry["items"]["dnf"] == dict(retry["items"]["dnf"], status="failed",
                                             reason="stranded_from_earlier_undo"), retry["items"]
        assert private in json.dumps(retry["problems"]) and private in retry["kept_aside"], retry
        assert _aside(root) == aside, "the stranded file is never touched"
        assert _read(root, "/usr/local/bin/dnf") == newer
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 review 315338: when putting the file back fails, the recovery location is reported and a retry fails")
def test_undo_read_error_link_back_fails(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        result = _Faults(os_python, "/usr/local/bin/dnf", link_fails=True).undo(root, FakeRunner())
        assert not os.path.lexists(root + "/usr/local/bin/dnf")
        aside = _aside(root)
        assert len(aside) == 1 and _read(root, "/usr/local/bin/" + aside[0]) == MAESTRO_WRAPPER.format(name="dnf")
        private = "/usr/local/bin/" + aside[0]
        _assert_check_failed(result, root, "/usr/local/bin/dnf")
        assert private in json.dumps(result["problems"]), result["problems"]
        assert result["kept_aside"] == [private] and _record_of(root)["kept_aside"] == [private], result

        for attempt in range(2):
            retry = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid())
            assert retry["outcome"] == "failed" and retry["exit"] == 1, (attempt, retry)
            assert retry["items"]["dnf"]["reason"] == "stranded_from_earlier_undo", retry["items"]
            assert private in json.dumps(retry["problems"]), retry["problems"]
            assert _record_of(root)["items"]["dnf"]["status"] == "failed", _record_of(root)
            assert _aside(root) == aside, "never deleted or renamed"
    finally:
        shutil.rmtree(root)


def _one_dropin(os_python, root):
    """Brenda's case: only the first drop-in installed (a partial repair),
    reloaded. Returns its path."""
    real = _creator(os_python)
    calls = []

    def flaky(full, content, mode):
        calls.append(full)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        return real(full, content, mode)

    os_python.repair(root=root, run=_broken_runner(), owner_uid=os.geteuid(), write=flaky)
    path = os_python.owned_files("cloud-init")[0][0]
    assert _destinations(root) == [path], _destinations(root)
    assert _record_of(root)["deferred"] is False
    return path


@th.django_unit_test("#14764 review 315338: a drop-in left absent by a failed check reloads, or defers under --no-reload")
def test_undo_dropin_left_absent(opts):
    from mojo.deploy import os_python
    reset_fails = ("systemctl reset-failed", (1, "", "Unit not loaded"))
    for reload, rules in ((True, []), (False, []), (True, [reset_fails])):
        root = _node()
        try:
            path = _one_dropin(os_python, root)
            run = FakeRunner(rules)
            result = _Faults(os_python, path, link_fails=True).undo(root, run, reload=reload)
            assert not os.path.lexists(root + path), "the drop-in is gone from its public name"
            directory = os.path.dirname(path)
            assert len(_aside(root, directory)) == 1, _aside(root, directory)
            _assert_check_failed(result, root, path, tool="cloud-init")
            reloads = [c for c in run.commands if c == "systemctl daemon-reload"]
            resets = [c for c in run.commands if c.startswith("systemctl reset-failed")]
            if reload:
                assert reloads and resets, run.commands
            else:
                assert not reloads and not resets, run.commands
            if reload and not rules:
                assert not result.get("deferred") and _record_of(root)["deferred"] is False, result
            else:
                assert result.get("deferred") and _record_of(root)["deferred"] is True, result
        finally:
            shutil.rmtree(root)


@th.django_unit_test("#14764 review 315338: a drop-in put back by a failed check is unchanged, so nothing reloads")
def test_undo_dropin_put_back(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        path = _one_dropin(os_python, root)
        run = FakeRunner()
        result = _Faults(os_python, path).undo(root, run)
        assert _read(root, path) == MAESTRO_DROPIN.format(args=MAESTRO_ARGS["cloud-init"])
        assert _aside(root, os.path.dirname(path)) == []
        _assert_check_failed(result, root, path, tool="cloud-init")
        assert not [c for c in run.commands if "daemon-reload" in c], run.commands
        assert not result.get("deferred"), result
    finally:
        shutil.rmtree(root)


# ── Lead re-read 315542: a failed delete of a verified file never stops undo ──

def _flaky_remove(target_index=2):
    calls = []

    def flaky(full):
        calls.append(full)
        if len(calls) == target_index:
            raise OSError(30, "Read-only file system")
        os.unlink(full)
    return flaky, calls


@th.django_unit_test("#14764 315542: a failed delete puts the file back, fails its tool and undo carries on")
def test_undo_remove_failure_carries_on(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        every = [p for tool in os_python.TOOLS for p, _m, _c in os_python.owned_files(tool)]
        flaky, calls = _flaky_remove()
        run = FakeRunner()
        result = os_python.undo(root=root, run=run, owner_uid=os.geteuid(), remove=flaky)
        kept = [p for p in every if os.path.exists(root + p)]
        assert len(kept) == 1, f"only the file whose delete failed is left: {kept}"
        assert os.path.dirname(calls[1]) == os.path.dirname(root + kept[0]), (calls, kept)
        tool = next(t for t in os_python.TOOLS if kept[0] in [p for p, _m, _c in os_python.owned_files(t)])
        content = next(c for p, _m, c in os_python.owned_files(tool) if p == kept[0])
        assert _read(root, kept[0]) == content, "the verified file is back at its name"
        assert _aside(root, os.path.dirname(kept[0])) == [], "nothing left at a private name"
        item = result["items"][tool]
        assert item["status"] == "failed" and item["reason"] == "remove_failed", item
        assert kept[0] in item["kept"] and kept[0] not in result["removed"], result
        assert sorted(result["removed"]) == sorted(p for p in every if p != kept[0]), result["removed"]
        for other in ("dnf", "aws"):
            assert result["items"][other]["status"] == "undone", result["items"]
        assert "Read-only file system" in json.dumps(result["problems"]), result["problems"]
        assert kept[0] in json.dumps(result["problems"]), result["problems"]
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        record = _record_of(root)
        assert record["items"][tool] == {"status": "failed", "reason": "remove_failed"}, record
        assert record["outcome"] == "failed", record
        assert [c for c in run.commands if c == "systemctl daemon-reload"], "removed drop-ins still reload"
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 315542: a failed delete whose put-back also fails reports where the file is")
def test_undo_remove_failure_link_back_fails(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        flaky, calls = _flaky_remove(target_index=6)  # cloud-init's wrappers, then dnf: the 6th delete
        faults = _Faults(os_python, "/usr/local/bin/dnf", link_fails=True)
        result = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid(), remove=flaky,
                                link=faults.link)
        assert calls[5].startswith(root + "/usr/local/bin/.os-python-undo-dnf-"), calls
        assert not os.path.lexists(root + "/usr/local/bin/dnf")
        aside = _aside(root)
        assert len(aside) == 1 and _read(root, "/usr/local/bin/" + aside[0]) == MAESTRO_WRAPPER.format(name="dnf")
        private = "/usr/local/bin/" + aside[0]
        dnf = result["items"]["dnf"]
        assert dnf["status"] == "failed" and dnf["reason"] == "remove_failed", dnf
        assert private in json.dumps(result["problems"]) and result["kept_aside"] == [private], result
        assert _record_of(root)["kept_aside"] == [private], _record_of(root)
        assert "/usr/local/bin/aws" in result["removed"], "undo carries on after dnf"
        retry = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid())
        assert retry["exit"] == 1 and retry["items"]["dnf"]["reason"] == "stranded_from_earlier_undo", retry
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 315542: a failed move of a verified file leaves it in place and undo carries on")
def test_undo_rename_failure_carries_on(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())

        def denied(src, dst):
            if src.endswith("/usr/local/bin/cloud-id"):
                raise OSError(13, "Permission denied")
            os.rename(src, dst)

        result = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid(), rename=denied)
        assert _read(root, "/usr/local/bin/cloud-id") == MAESTRO_WRAPPER.format(name="cloud-id")
        assert _aside(root) == []
        item = result["items"]["cloud-init"]
        assert item["status"] == "failed" and item["reason"] == "remove_failed", item
        assert result["items"]["dnf"]["status"] == "undone", result["items"]
        assert result["items"]["aws"]["status"] == "undone", result["items"]
        assert _destinations(root) == ["/usr/local/bin/cloud-id"], _destinations(root)
        assert "Permission denied" in json.dumps(result["problems"]), result["problems"]
        assert result["outcome"] == "failed" and result["exit"] == 1, result
    finally:
        shutil.rmtree(root)


# ── Lead decisions 315563 (Brenda's review 315558 and the #14764 side of her #14766 review) ──

@contextlib.contextmanager
def _unlistable(directory):
    """Make ``directory`` unreadable (mode 0300: entries can still be renamed,
    but listing raises PermissionError), and restore it afterwards."""
    mode = stat.S_IMODE(os.stat(directory).st_mode)
    os.chmod(directory, 0o300)
    try:
        yield
    finally:
        os.chmod(directory, mode)


@th.django_unit_test("#14764 315563 #5: a failed listing fails every tool in that directory, touches nothing, exit 1")
def test_undo_scan_error_fails_tools(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        _Faults(os_python, "/usr/local/bin/dnf", link_fails=True).undo(root, FakeRunner())
        aside = _aside(root)
        assert len(aside) == 1, aside
        before = _destinations(root)
        with _unlistable(root + "/usr/local/bin"):
            result = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid())
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        # cloud-init's two wrappers live in /usr/local/bin too, so it fails with dnf and aws.
        for tool in ("cloud-init", "dnf", "aws"):
            item = result["items"][tool]
            assert item["status"] == "failed" and item["reason"] == "stranded_scan_failed", (tool, item)
            assert _record_of(root)["items"][tool] == {"status": "failed", "reason": "stranded_scan_failed"}
        text = json.dumps(result["problems"])
        assert "/usr/local/bin" in text and "Permission denied" in text, result["problems"]
        assert _record_of(root)["outcome"] == "failed" and _record_of(root)["exit"] == 1
        assert _aside(root) == aside, "never deleted or renamed"
        assert _destinations(root) == before, "nothing removed for a tool whose directory was not listed"
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 315563 #5: a failed listing elsewhere fails only that tool; undo carries on with the rest")
def test_undo_scan_error_carries_on(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        directory = root + "/etc/systemd/system/cloud-final.service.d"
        with _unlistable(directory):
            result = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid())
        assert result["items"]["cloud-init"]["reason"] == "stranded_scan_failed", result["items"]
        assert result["items"]["dnf"]["status"] == "undone", result["items"]
        assert result["items"]["aws"]["status"] == "undone", result["items"]
        assert result["outcome"] == "failed" and result["exit"] == 1, result
        assert "/usr/local/bin/cloud-init" in _destinations(root), "cloud-init files left in place"
        assert "/usr/local/bin/dnf" not in _destinations(root)
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 315563 #5: a destination directory that does not exist is still quiet")
def test_undo_scan_missing_directory_quiet(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        # Never repaired: no destination directory exists, so every listing is ENOENT.
        assert not os.path.lexists(root + "/usr/local/bin")
        result = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid())
        assert result["outcome"] == "undone" and result["exit"] == 0, result
        assert result["problems"] == [], result["problems"]
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 315563 #6: repair and undo record an unknown identity without writing any target")
def test_unknown_identity_is_recorded(opts):
    from mojo.deploy import os_python
    for action in ("repair", "undo"):
        root = _node()
        try:
            os.unlink(root + "/etc/os-release")
            run = _broken_runner()
            result = getattr(os_python, action)(root=root, run=run, owner_uid=os.geteuid())
            assert result["outcome"] == "unknown" and result["exit"] == 3, (action, result)
            record = _record_of(root)
            assert record["action"] == action and record["outcome"] == "unknown", record
            assert record["exit"] == 3, record
            assert _destinations(root) == [], (action, _destinations(root))
            assert [c for c in run.commands if c.startswith("systemctl")] == [], run.commands
        finally:
            shutil.rmtree(root)
    root = _node(os_id="ubuntu", version="24.04")
    try:
        result = _repair(root, _broken_runner())
        assert result["outcome"] == "not_applicable", result
        assert not os.path.lexists(root + "/var/lib/mojo/os_python.json"), "not_applicable writes nothing"
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 315563 #7: a replaced record keeps earlier records in history, newest first, at most 10")
def test_record_history(opts):
    root = _node()
    try:
        failing = _broken_runner([("/usr/local/bin/dnf --version", (1, "", "error"))])
        first = _repair(root, failing)
        assert first["outcome"] == "failed", first
        second = _repair(root, _broken_runner())
        assert second["outcome"] == "ok", second
        record = _record_of(root)
        assert record["outcome"] == "ok", record
        assert record["history"][0]["outcome"] == "failed", record
        assert record["history"][0]["exit"] == 1 and record["history"][0]["action"] == "repair", record
        assert "history" not in record["history"][0], "history is not nested"
        assert "history_dropped" not in record, record
        for _ in range(9):
            _repair(root, _broken_runner())
        record = _record_of(root)  # eleven runs: the ten earlier ones are kept
        assert len(record["history"]) == 10, len(record["history"])
        assert record["history"][-1]["outcome"] == "failed", record["history"][-1]
        _repair(root, _broken_runner())
        record = _record_of(root)
        assert len(record["history"]) == 10, len(record["history"])
        assert all(h["outcome"] == "ok" for h in record["history"]), "the oldest (the failure) fell off"
        stamps = [h["at"] for h in record["history"]]
        assert stamps == sorted(stamps, reverse=True), "newest first"
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 315563 #7: an old record that is not a JSON object is dropped and says so")
def test_record_history_dropped(opts):
    root = _node()
    try:
        for bad in ("not json at all\n", "[1, 2]\n"):
            _write(root, "/var/lib/mojo/os_python.json", bad, 0o644)
            os.chmod(root + "/var/lib/mojo", 0o700)
            result = _repair(root, _broken_runner())
            assert result["outcome"] == "repaired" or result["outcome"] == "ok", result
            record = _record_of(root)
            assert record["history_dropped"] is True and record["history"] == [], (bad, record)
    finally:
        shutil.rmtree(root)


def _verbs(run):
    return [c.split()[1] for c in run.commands if c.startswith("systemctl ")]


def _hide_identity(root):
    os.rename(root + "/etc/os-release", root + "/etc/os-release.hidden")


def _show_identity(root):
    os.rename(root + "/etc/os-release.hidden", root + "/etc/os-release")


@th.django_unit_test("#14764 315634 #8: an unknown identity under repair, then under undo, keeps a pending reload")
def test_unknown_keeps_pending_reload(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        first = _repair(root, _broken_runner(), reload=False)
        assert first["outcome"] == "repaired" and _record_of(root)["deferred"] is True, first
        for action in ("repair", "undo"):
            _hide_identity(root)
            run = _broken_runner()
            result = getattr(os_python, action)(root=root, run=run, owner_uid=os.geteuid())
            _show_identity(root)
            assert result["outcome"] == "unknown", (action, result)
            assert _verbs(run) == [], (action, run.commands)
            record = _record_of(root)
            assert record["outcome"] == "unknown", record
            assert record["deferred"] is True, f"unknown {action} cleared a pending reload: {record}"
        run = _broken_runner()
        result = _repair(root, run)
        assert "daemon-reload" in _verbs(run) and "reset-failed" in _verbs(run), run.commands
        assert result["outcome"] == "ok" and _record_of(root)["deferred"] is False, result
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 315634 #8: a failed reset, then an unknown identity, then a retry reloads and resets")
def test_failed_reset_unknown_then_retry(opts):
    root = _node()
    reset_fails = ("systemctl reset-failed", (1, "", "Unit not loaded"))
    try:
        first = _repair(root, _broken_runner([reset_fails]))
        assert first["outcome"] == "failed" and _record_of(root)["deferred"] is True, first
        _hide_identity(root)
        _repair(root, _broken_runner())
        _show_identity(root)
        assert _record_of(root)["deferred"] is True, _record_of(root)
        run = _broken_runner()
        result = _repair(root, run)
        assert "daemon-reload" in _verbs(run) and "reset-failed" in _verbs(run), run.commands
        assert result["outcome"] == "ok" and _record_of(root)["deferred"] is False, result
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 315634 #9: 100 names left aside: the record stays under 60 KiB, keeps the newest history and the deferral")
def test_record_size_bound(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        directory = root + "/usr/local/bin"
        for i in range(100):
            open(os.path.join(directory, ".os-python-undo-dnf-1234567-%012x" % i), "w").close()
        previous = None
        for n in range(12):
            run = FakeRunner()
            os_python.undo(root=root, run=run, owner_uid=os.geteuid(), reload=False)
            assert _verbs(run) == [], run.commands
            size = os.path.getsize(root + os_python.RECORD)
            assert size < 60 * 1024, f"run {n}: record is {size} bytes"
            record = _record_of(root)
            assert record["deferred"] is True, f"run {n}: deferral lost: {record.get('history_dropped')}"
            assert "history_dropped" not in record, f"run {n}: a valid record was treated as lost"
            assert len(record["kept_aside"]) == 20 and record.get("kept_aside_more") == 80, \
                "the current record caps its list too (315697 #12)"
            if previous:
                assert record["history"][0]["at"] == previous["at"], f"run {n}: newest history entry lost"
                assert record["history"][0].get("kept_aside_more") == 80, record["history"][0]
                assert len(record["history"][0]["kept_aside"]) == 20
            previous = record
        run = FakeRunner()
        os_python.undo(root=root, run=run, owner_uid=os.geteuid())
        assert "daemon-reload" in _verbs(run) and "reset-failed" in _verbs(run), run.commands
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 315634 #9: an old record that cannot be fully read or parsed counts as pending")
def test_unreadable_record_is_pending(opts):
    from mojo.deploy import os_python
    oversized = json.dumps({"schema": 1, "outcome": "ok", "deferred": False, "pad": "x" * 70000})
    for bad in ("not json at all\n", oversized + "\n"):
        root = _node()
        try:
            _repair(root, _broken_runner())
            _write(root, os_python.RECORD, bad, 0o644)
            os.chmod(root + "/var/lib/mojo", 0o700)
            run = _broken_runner()
            _repair(root, run, reload=False)
            assert _verbs(run) == ["cat", "list-units"], run.commands
            assert _record_of(root)["deferred"] is True, ("--no-reload keeps it", bad[:20])
            _write(root, os_python.RECORD, bad, 0o644)
            run = _broken_runner()
            result = _repair(root, run)
            assert "daemon-reload" in _verbs(run) and "reset-failed" in _verbs(run), (bad[:20], run.commands)
            assert result["outcome"] == "ok" and _record_of(root)["deferred"] is False, result
        finally:
            shutil.rmtree(root)


@th.django_unit_test("#14764 315634 #10: a history-loss marker survives two later writes")
def test_history_loss_marker_survives(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        _write(root, os_python.RECORD, "bad json", 0o644)
        os.chmod(root + "/var/lib/mojo", 0o700)
        _repair(root, _broken_runner(), reload=False)
        marked = _record_of(root)
        assert marked["history_dropped"] is True, marked
        _repair(root, _broken_runner())
        _repair(root, _broken_runner())
        record = _record_of(root)
        assert "history_dropped" not in record, record
        assert record["history"][1].get("history_dropped") is True, record["history"]
        assert record["history"][1]["at"] == marked["at"], record["history"][1]
        assert record["history"][1]["outcome"] == "repaired", record["history"][1]
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 315634 #9: a record too big for its history drops the oldest entries and counts them")
def test_record_history_truncated(opts):
    from mojo.deploy import os_python
    root = _node()
    try:
        os.makedirs(root + os_python.RECORD_DIR, mode=0o700, exist_ok=True)
        os.chmod(root + os_python.RECORD_DIR, 0o700)
        # Paths at the writer's list cap but each long, so eleven entries cannot fit.
        long_paths = ["/usr/local/bin/" + ("x" * 900) + "-%02d" % i for i in range(20)]
        stamps = []
        for n in range(12):
            result = {"schema": 1, "action": "undo", "outcome": "failed", "exit": 1,
                      "items": {}, "removed": [], "kept_aside": long_paths, "deferred": ["x"]}
            os_python._record(root, os.geteuid(), result)
            size = os.path.getsize(root + os_python.RECORD)
            assert size < 60 * 1024, (n, size)
            record = _record_of(root)
            assert record["deferred"] is True, n
            if stamps:
                assert record["history"][0]["at"] == stamps[-1], (n, "newest history entry kept")
            stamps.append(record["at"])
        assert record.get("history_truncated", 0) > 0, "dropped entries are counted"
        assert len(record["history"]) < 10, len(record["history"])
        assert "history_dropped" not in record, record.get("history_dropped")
    finally:
        shutil.rmtree(root)


@th.django_unit_test("#14764 315697 #12: 2000 names left aside: every list capped at 20 with a count and a digest, ten history entries kept")
def test_record_many_names_capped(opts):
    import hashlib
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        directory = root + "/usr/local/bin"
        for i in range(2000):
            open(os.path.join(directory, ".os-python-undo-dnf-1234567-%012x" % i), "w").close()
        for n in range(12):
            result = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid(), reload=False)
            assert len(result["kept_aside"]) == 2000, "the CLI result keeps the full list"
            assert os.path.getsize(root + os_python.RECORD) < 60 * 1024, n
        record = _record_of(root)
        assert len(record["history"]) == 10 and "history_truncated" not in record, record.get("history_truncated")
        assert len(record["kept_aside"]) == 20 and record["kept_aside_more"] == 1980, record.get("kept_aside_more")
        full = "\n".join(result["kept_aside"]).encode("utf-8")
        assert record.get("kept_aside_sha256") == hashlib.sha256(full).hexdigest(), record.get("kept_aside_sha256")
    finally:
        shutil.rmtree(root)


def _record_read_fails(path, limit):
    """The old record's reader raising after the open, as EIO from the read
    itself does (Brenda's 315692 injection, through the read_record seam)."""
    import errno
    raise OSError(errno.EIO, "record read EIO")


@th.django_unit_test("#14764 315697 #11: a read error on the old record counts as pending, under repair and undo")
def test_record_read_error_is_pending(opts):
    from mojo.deploy import os_python
    for action in ("repair", "undo"):
        for reload in (True, False):
            root = _node()
            try:
                _repair(root, _broken_runner(), reload=False)
                assert _record_of(root)["deferred"] is True
                run = _broken_runner()
                try:
                    result = getattr(os_python, action)(root=root, run=run, owner_uid=os.geteuid(),
                                                       reload=reload, read_record=_record_read_fails)
                except TypeError as err:
                    raise AssertionError(f"{action}: no read_record seam: {err}")
                except OSError as err:
                    raise AssertionError(f"{action} reload={reload}: the read error escaped: {err!r}")
                assert result["outcome"] in ("ok", "undone"), (action, reload, result)
                record = _record_of(root)
                if reload:
                    assert "daemon-reload" in _verbs(run) and "reset-failed" in _verbs(run), (action, run.commands)
                    assert record["deferred"] is False, (action, record)
                else:
                    assert "daemon-reload" not in _verbs(run), (action, run.commands)
                    assert record["deferred"] is True, (action, "--no-reload keeps it")
                assert record["history_dropped"] is True, (action, "the unread record is counted as lost")
            finally:
                shutil.rmtree(root)


@th.django_unit_test("#14764 315697 #12: a record moves into history unchanged, with the digest of its full list")
def test_history_copy_identical(opts):
    import hashlib
    from mojo.deploy import os_python
    root = _node()
    try:
        _repair(root, _broken_runner())
        directory = root + "/usr/local/bin"
        for i in range(30):
            open(os.path.join(directory, ".os-python-undo-dnf-1234567-%012x" % i), "w").close()
        result = os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid(), reload=False)
        first = _record_of(root)
        assert len(first["kept_aside"]) == 20 and first.get("kept_aside_more") == 10, first
        full = "\n".join(result["kept_aside"]).encode("utf-8")
        assert first.get("kept_aside_sha256") == hashlib.sha256(full).hexdigest(), first
        assert "kept_aside_more" in os_python.RECORD_FIELDS and "kept_aside_sha256" in os_python.RECORD_FIELDS
        os_python.undo(root=root, run=FakeRunner(), owner_uid=os.geteuid(), reload=False)
        moved = _record_of(root)["history"][0]
        expected = {key: value for key, value in first.items() if key != "history"}
        assert moved == expected, {k: (moved.get(k), expected.get(k)) for k in set(moved) | set(expected)
                                   if moved.get(k) != expected.get(k)}
    finally:
        shutil.rmtree(root)
