"""mojo.deploy.check_node — the node audit, pure-python.

The section functions all take an injected run(cmd) -> (rc, out, err), so the
audit logic is testable with a scripted fake runner and no node: grading of
the compare states, the shims matrix (shim/fork/absent x --require-shims),
collision reporting, probe-url plumbing, the node_retired.conf audit, and the
var/deploy-missing INFO path. The template-freshness diff reads the real
filesystem, so it gets a real rendered tmp tree instead.
"""

import os
import datetime
import json
import shutil
import subprocess
import sys
import tempfile

from testit import helpers as th

PROJ = "/opt/api"


class FakeRunner:
    """run() double: first matching (substring, response) rule wins; anything
    unmatched succeeds silently. Every issued command is recorded, so tests
    can assert what the audit probed as well as what it concluded."""

    def __init__(self, rules=None):
        self.rules = list(rules or [])
        self.commands = []

    def __call__(self, cmd, timeout=30, raw_stdout=False):
        self.commands.append(cmd)
        for needle, response in self.rules:
            if needle in cmd:
                return response
        return (0, "", "")


def _findings(report, section):
    return [f for f in report.findings if f["section"] == section]


def _statuses(report, section):
    return {f["name"]: f["status"] for f in _findings(report, section)}


def _find(report, section, fragment):
    for f in _findings(report, section):
        if fragment in f["name"]:
            return f
    return None


def _mojosec_systemd_show(dropins=""):
    values = {
        "User": "root", "Group": "root", "UMask": "0077",
        "WorkingDirectory": "/",
        "Environment": ("PYTHONUNBUFFERED=1 PYTHONHOME= PYTHONPATH= "
                        "PYTHONUSERBASE= PYTHONSTARTUP= PYTHONINSPECT="),
        "FragmentPath": "/etc/systemd/system/mojosec.service",
        "DropInPaths": dropins, "NoNewPrivileges": "yes", "PrivateTmp": "yes",
        "ProtectHome": "yes", "ProtectSystem": "strict",
        "ProtectKernelTunables": "yes", "ProtectKernelModules": "yes",
        "ProtectKernelLogs": "yes", "ProtectControlGroups": "yes",
        "RestrictSUIDSGID": "yes", "LockPersonality": "yes",
        "RestrictRealtime": "yes", "RestrictNamespaces": "yes",
        "RestrictAddressFamilies": "AF_UNIX AF_INET AF_INET6",
        "CapabilityBoundingSet": "cap_dac_read_search",
        "AmbientCapabilities": "",
        "ReadWritePaths": "/var/lib/mojosec /run/mojosec",
    }
    return "\n".join(f"{key}={value}" for key, value in values.items())


# ---------------------------------------------------------------------------
# compare-state grading
# ---------------------------------------------------------------------------

@th.django_unit_test()
def test_compare_set_grades_all_four_states(opts):
    from mojo.deploy import check_node as cn

    root = tempfile.mkdtemp(prefix="testit_check_node.")
    try:
        src = os.path.join(root, "contract")
        dst = os.path.join(root, "etc")
        os.makedirs(src)
        os.makedirs(dst)
        for name, in_src, in_dst in (("same.txt", "A", "A"),
                                     ("drift.txt", "A", "B"),
                                     ("missing.txt", "A", None)):
            with open(os.path.join(src, name), "w") as handle:
                handle.write(in_src)
            if in_dst is not None:
                with open(os.path.join(dst, name), "w") as handle:
                    handle.write(in_dst)

        run = cn.build_runner(None)
        report = cn.Report()
        cn.compare_set(report, "cron", run, src, dst,
                       ["same.txt", "drift.txt", "missing.txt", "ghost.txt"],
                       "run post_deploy")

        statuses = _statuses(report, "cron")
        th.assert_eq(statuses.get("same.txt"), cn.PASS,
                     f"byte-identical must PASS: {statuses}")
        th.assert_eq(statuses.get("drift.txt drifted"), cn.FAIL,
                     f"a drifted install must FAIL: {statuses}")
        th.assert_eq(statuses.get("missing.txt not installed"), cn.FAIL,
                     f"a never-installed contract file must FAIL: {statuses}")
        th.assert_eq(statuses.get("ghost.txt: contract file missing"), cn.INFO,
                     f"a vanished contract file is INFO, not a node defect: "
                     f"{statuses}")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# var/deploy-missing INFO path
# ---------------------------------------------------------------------------

@th.django_unit_test()
def test_absent_rendered_contract_is_info_never_fail(opts):
    from mojo.deploy import check_node as cn

    run = FakeRunner([
        (f"ls -1 {PROJ}/var/deploy/cron.d", (1, "", "")),
        (f"ls -1 {PROJ}/var/deploy/systemd", (1, "", "")),
        ("systemctl is-active", (0, "active", "")),
        ("systemctl", (0, "enabled", "")),
    ])
    report = cn.Report()
    cn.check_cron(report, run, PROJ)
    cn.check_systemd(report, run, PROJ)

    for section in ("cron", "systemd"):
        rows = _findings(report, section)
        th.assert_true(all(f["status"] != cn.FAIL for f in rows),
                       f"an unrendered node is behind, not broken — no FAIL "
                       f"allowed in {section}: {rows}")
        info = _find(report, section, "no rendered contract")
        th.assert_true(info is not None,
                       f"{section} must INFO the absent contract: {rows}")
        th.assert_in("post_deploy", info["detail"],
                     "the INFO must point at running post_deploy")

    th.assert_true(
        not any("grep -lE" in c for c in run.commands),
        "the stale-cron sweep must be SKIPPED with no contract — grading "
        "every installed cron stale against an empty set is noise")


@th.django_unit_test()
def test_nginx_runtime_audit_fails_closed_and_names_automated_repair(opts):
    from mojo.deploy import check_node as cn

    run = FakeRunner([
        ("mojo.deploy.nginx_runtime audit",
         (1, "", "unsafe nginx runtime metadata: /var/lib/django-mojo/nginx/client_body")),
    ])
    report = cn.Report()
    cn.check_nginx_runtime(report, run, "sudo -n ", "www")

    finding = _find(report, "nginx", "runtime spill contract drift")
    th.assert_true(finding is not None,
                   f"runtime drift must be a node-check failure: {report.findings}")
    th.assert_in("automated deployment", finding["fix"],
                 "node-check remediation must direct operators to convergence")
    th.assert_true(any("--web-user www" in command for command in run.commands),
                   f"audit must use the configured worker identity: {run.commands}")


@th.django_unit_test()
def test_mojosec_audit_reads_public_status_but_never_secret_content(opts):
    from mojo.deploy import check_node as cn

    metadata = "root root 600"
    now = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    status = json.dumps({
        "schema": "mojosec.status", "version": 1, "state": "running",
        "sensor_id": "i-test", "updated_at": now, "spooled_events": 3,
        "delivery_accepted": 2,
        "local_only_observed": 12, "local_only_diagnostic_delivered": 0,
        "local_only_suppressed": 12, "local_only_last_seen": now,
        "local_only_diagnostic": {"active": False, "until": "", "error": ""},
        "collectors": {"journal": {"ok": True}, "nginx": {"ok": True}},
        "delivery": {"sent": 1, "accepted": 1, "retry": 0},
        "config": {
            "source_revision": "r1", "source_sha256": "a" * 64,
            "canonical_revision": "v1:r1",
            "effective_sha256": "b" * 64, "nginx_plane": "standard",
            "nginx_log_path": "/var/log/nginx/mojosec.json.log",
            "trusted_proxy_cidrs": ["10.0.0.0/8"],
            "deployment_mode": "observe", "deployment_criticality": "required",
        },
    })
    run = FakeRunner([
        ("test ! -L /opt/api/var/mojosec.json", (0, "", "")),
        ("/etc/mojosec/config.json", (0, metadata, "")),
        ("/etc/mojosec/enrollment.json", (0, metadata, "")),
        ("/etc/mojosec/credential", (0, metadata, "")),
        ("/var/lib/mojosec", (0, "root root 700", "")),
        ("/etc/systemd/system/mojosec.service", (0, "root root 644", "")),
        ("/etc/mojosec/expected_changes.json", (1, "", "")),
        ("is-active mojosec", (0, "active", "")),
        ("is-enabled mojosec", (0, "enabled", "")),
        ("systemctl show mojosec.service", (0, _mojosec_systemd_show(), "")),
        ("python3 -c", (0, status, "")),
        ("/run/mojosec/status.json", (0, "root root 640", "")),
        ("nginx -T", (0, "log_format mojosec_v1 escape=json\n"
                       "access_log /var/log/nginx/mojosec.json.log mojosec_v1;\n"
                       "set_real_ip_from 10.0.0.0/8;\n"
                       "location = /api/incident/mojosec/batch {\n"
                       "client_max_body_size 512k;\n}\n"
                       "location = /api/incident/mojosec/batch/ {\n"
                       "client_max_body_size 512k;\n}\n", "")),
        ("/var/log/nginx/mojosec.json.log", (0, "root root 640", "")),
        ("grep -F 'maxsize 50M'", (0, "", "")),
    ])
    report = cn.Report()
    cn.check_mojosec(report, run, "observe", "")

    statuses = _statuses(report, "mojosec")
    th.assert_eq(statuses.get("observe lifecycle"), cn.PASS,
                 f"active+enabled observe service must pass: {statuses}")
    th.assert_eq(statuses.get("public status"), cn.PASS,
                 f"bounded public status must be inspectable: {statuses}")
    th.assert_eq(statuses.get("retired provenance assets absent"), cn.PASS,
                 f"a converged node carries none of the retired lineage-proof assets: {statuses}")
    th.assert_true(not any("proc-identity.service" in command and "systemctl show" in command
                           for command in run.commands),
                   "check_node must not audit the retired resolver's sandbox any more")
    th.assert_eq(statuses.get("security log archives"), cn.PASS,
                 f"root-only rotated evidence must pass: {statuses}")
    th.assert_true(any("mojosec.json.log[-.]*" in command for command in run.commands),
                   "check_node must audit every bounded security-log archive")
    secret_commands = [command for command in run.commands
                       if ("cat /etc/mojosec/credential" in command or
                           "open('/etc/mojosec/credential" in command)]
    th.assert_eq(secret_commands, [],
                 f"check_node must never open or print the credential: {secret_commands}")


def _run_archive_check(directory, names, mode=0o600):
    """Execute the node's archive one-liner against a scratch directory,
    owned by this test's user, so the real glob and bounds are what run."""
    from mojo.deploy import check_node as cn
    for name in names:
        path = os.path.join(directory, name)
        with open(path, "w") as handle:
            handle.write("{}\n")
        os.chmod(path, mode)
    script = cn._mojosec_archive_check(directory, uid=os.getuid(), gid=os.getgid())
    return subprocess.run([sys.executable, "-c", script], capture_output=True).returncode


@th.django_unit_test()
def test_mojosec_archive_check_counts_dateext_archives(opts):
    """maestro #8881: dateext archives are mojosec.json.log-YYYYMMDDHHMMSS[.gz];
    the old mojosec.json.log.* glob matched none of them, so the bound and the
    owner/mode rule never applied and the check always passed."""
    with tempfile.TemporaryDirectory() as scratch:
        th.assert_eq(_run_archive_check(scratch, ["mojosec.json.log-2026102900.gz",
                                                  "mojosec.json.log-2026102901"]), 0,
                     "root-only dateext archives within the bound must pass")
    with tempfile.TemporaryDirectory() as scratch:
        th.assert_eq(_run_archive_check(scratch, ["mojosec.json.log-2026102900.gz"],
                                        mode=0o644), 1,
                     "a world-readable dateext archive must fail: it is evidence")
    with tempfile.TemporaryDirectory() as scratch:
        names = [f"mojosec.json.log-20261029{hour:02d}.gz" for hour in range(24)]
        names += [f"mojosec.json.log-20261030{hour:02d}.gz" for hour in range(9)]
        th.assert_eq(_run_archive_check(scratch, names), 1,
                     "33 dateext archives exceed the 32-archive bound and must fail")
    with tempfile.TemporaryDirectory() as scratch:
        th.assert_eq(_run_archive_check(scratch, ["mojosec.json.log.1", "mojosec.json.log.2.gz"],
                                        mode=0o640), 1,
                     "numbered archives are still checked for owner and mode")


def _df(percent):
    return ("Filesystem     1024-blocks    Used Available Capacity Mounted on\n"
            f"/dev/nvme0n1p1     8376300 6000000   2376300      {percent}% /")


def _system_logs(rules):
    from mojo.deploy import check_node as cn
    report = cn.Report()
    run = FakeRunner(rules)
    cn.check_system_logs(report, run, "sudo -n ")
    return report, run


@th.django_unit_test()
def test_system_logs_root_filesystem_thresholds(opts):
    """maestro #8881: PASS below 75%, WARN from 75%, FAIL from 85% (the
    health monitor's HEALTH_DISK_CRIT default)."""
    from mojo.deploy import check_node as cn
    th.assert_in("system_logs", cn.SECTIONS, "--section system_logs must be accepted")
    for percent, expected in ((74, cn.PASS), (75, cn.WARN), (84, cn.WARN), (85, cn.FAIL)):
        report, run = _system_logs([("df -P /", (0, _df(percent), ""))])
        finding = _find(report, "system_logs", "root filesystem")
        th.assert_true(finding is not None, f"no root filesystem finding: {report.findings}")
        th.assert_eq(finding["status"], expected,
                     f"root at {percent}% must grade {expected}: {finding}")
        th.assert_in(f"{percent}%", finding["detail"],
                     f"the finding must show the measured use: {finding}")
        if expected != cn.PASS:
            th.assert_true(finding["fix"], f"a disk warning must name its remedy: {finding}")


@th.django_unit_test()
def test_system_logs_logrotate_health(opts):
    """maestro #8881: a duplicate log entry in the logrotate dry run, or a
    failed logrotate.service, means rotation is broken: FAIL."""
    from mojo.deploy import check_node as cn
    duplicate = ("error: /etc/logrotate.d/mojosec:1 duplicate log entry for "
                 "/var/log/nginx/mojosec.json.log")
    report, run = _system_logs([("logrotate -d", (1, duplicate, ""))])
    finding = _find(report, "system_logs", "logrotate")
    th.assert_eq(finding and finding["status"], cn.FAIL,
                 f"a duplicate log entry must fail: {report.findings}")
    th.assert_in("/var/log/nginx/access.log /var/log/nginx/error.log", finding["fix"] or "",
                 f"the finding must name the nginx stanza fix: {finding}")
    th.assert_true(any("logrotate -d /etc/logrotate.conf" in c and c.startswith("sudo -n ")
                       for c in run.commands),
                   f"the dry run must read the whole config as root: {run.commands}")

    report, _ = _system_logs([("is-failed", (0, "failed", ""))])
    finding = _find(report, "system_logs", "logrotate")
    th.assert_eq(finding and finding["status"], cn.FAIL,
                 f"a failed logrotate.service must fail: {report.findings}")

    report, _ = _system_logs([("is-failed", (1, "inactive", ""))])
    finding = _find(report, "system_logs", "logrotate")
    th.assert_eq(finding and finding["status"], cn.PASS,
                 f"a clean dry run and an unfailed service must pass: {report.findings}")


@th.django_unit_test()
def test_system_logs_logrotate_errors_and_unreadable_probes(opts):
    """maestro #8881 review 176908: any logrotate error, not only a duplicate,
    means a stanza is skipped: FAIL. A dry run or service probe that could not
    run (timeout, ssh, sudo) is unverified, never a clean PASS."""
    from mojo.deploy import check_node as cn
    # Real logrotate 3.21.0 -d output for "rotate garbage" (Brenda's probe).
    bad = ("warning: logrotate in debug mode does nothing except printing debug messages!\n"
           "reading config file /etc/logrotate.d/mojosec\n"
           "error: /etc/logrotate.d/mojosec:2 bad rotation count 'garbage'\n"
           "error: found error in /var/log/nginx/mojosec.json.log , skipping\n"
           "Handling 0 logs")
    report, _ = _system_logs([("logrotate -d", (1, bad, "")),
                              ("is-failed", (1, "inactive", ""))])
    finding = _find(report, "system_logs", "logrotate")
    th.assert_eq(finding and finding["status"], cn.FAIL,
                 f"a logrotate configuration error must fail: {report.findings}")
    th.assert_in("bad rotation count", finding["detail"],
                 f"the finding must show logrotate's error: {finding}")

    for label, response in (("timeout", (124, "", "timed out after 60s")),
                            ("ssh failure", (255, "", "ssh: connect to host: refused")),
                            ("sudo refusal", (1, "sudo: a password is required", ""))):
        report, _ = _system_logs([("logrotate -d", response),
                                  ("is-failed", (1, "inactive", ""))])
        finding = _find(report, "system_logs", "logrotate")
        th.assert_eq(finding and finding["status"], cn.WARN,
                     f"a dry run lost to {label} is unverified, not clean: {report.findings}")
        th.assert_in("unverified", finding["name"], f"{label}: {finding}")

    report, _ = _system_logs([("is-failed", (124, "", "timed out after 30s"))])
    finding = _find(report, "system_logs", "logrotate")
    th.assert_eq(finding and finding["status"], cn.WARN,
                 f"an unreadable logrotate.service state is unverified: {report.findings}")


@th.django_unit_test()
def test_system_logs_messages_archive_size(opts):
    """maestro #8881: /var/log/messages* above 2 GiB is a WARN that names the
    rsyslog audit drop; at or below it passes."""
    from mojo.deploy import check_node as cn
    gib = 1024 ** 3
    report, _ = _system_logs([("du -cb", (0, f"{2 * gib + 1}\ttotal", ""))])
    finding = _find(report, "system_logs", "messages")
    th.assert_eq(finding and finding["status"], cn.WARN,
                 f"more than 2 GiB of /var/log/messages* must warn: {report.findings}")
    th.assert_in("rsyslog", finding["fix"] or "", f"the warning must name the remedy: {finding}")

    report, _ = _system_logs([("du -cb", (0, f"{2 * gib}\ttotal", ""))])
    finding = _find(report, "system_logs", "messages")
    th.assert_eq(finding and finding["status"], cn.PASS,
                 f"2 GiB or less must pass: {report.findings}")

    report, _ = _system_logs([("du -cb", (0, "0", ""))])
    finding = _find(report, "system_logs", "messages")
    th.assert_eq(finding and finding["status"], cn.PASS,
                 f"no messages files at all is a measured zero: {report.findings}")

    # maestro #8881 review 176908: a failed measurement is not a small total.
    for label, response in (("timeout", (124, "", "timed out after 30s")),
                            ("permission", (1, "", "du: cannot read directory "
                                                   "'/var/log/messages.d': Permission denied")),
                            ("no output", (0, "", ""))):
        report, _ = _system_logs([("du -cb", response)])
        finding = _find(report, "system_logs", "messages")
        th.assert_eq(finding and finding["status"], cn.WARN,
                     f"a {label} size probe must be unverified, not PASS: {report.findings}")
        th.assert_in("unverified", finding["name"], f"{label}: {finding}")


@th.django_unit_test()
def test_system_logs_is_read_only(opts):
    """maestro #8881: the section only reads; nothing it issues rotates,
    deletes or restarts anything."""
    _, run = _system_logs([("df -P /", (0, _df(50), ""))])
    for command in run.commands:
        for forbidden in ("logrotate -f", "logrotate /etc", " rm ", "truncate", "restart",
                          "reset-failed", "vacuum"):
            th.assert_true(forbidden not in command,
                           f"system_logs must stay read-only, issued {command!r}")


@th.django_unit_test()
def test_mojosec_node_check_grades_system_python_readiness(opts):
    from mojo.deploy import check_node as cn

    common = [
        ("/etc/mojosec/config.json", (0, "root root 600", "")),
        ("is-active mojosec", (0, "active", "")),
        ("is-enabled mojosec", (0, "enabled", "")),
    ]
    command = "-m mojo.mojosec --config /etc/mojosec/config.json check"
    report = cn.Report()
    healthy_run = FakeRunner([(command, (0, '{"ok":true}', ""))] + common)
    cn.check_mojosec(report, healthy_run, "observe", "sudo -n ")
    passed = _find(report, "mojosec", "system-Python integrity capability")
    th.assert_true(passed is not None and passed["status"] == cn.PASS,
                   f"in-process system-Python discovery must pass node readiness: "
                   f"{_findings(report, 'mojosec')}")
    th.assert_true("in-process approved-root discovery" in passed["detail"],
                   f"readiness detail must describe the root contract: {passed}")

    report = cn.Report()
    failed_run = FakeRunner([(
        command, (2, "", "mojosec: system Python root discovery failed"))] + common)
    cn.check_mojosec(report, failed_run, "observe", "sudo -n ")
    failed = _find(
        report, "mojosec", "system-Python integrity capability unavailable")
    th.assert_true(failed is not None and failed["status"] == cn.FAIL,
                   f"unavailable system-Python roots must fail deployment readiness: "
                   f"{_findings(report, 'mojosec')}")
    th.assert_true("configured system Python" in failed["fix"],
                   f"remediation must name the configured interpreter: {failed}")
    th.assert_true(any(command in issued for issued in failed_run.commands),
                   "check_node must run the same bounded MojoSec check capability probe")


@th.django_unit_test()
def test_mojosec_local_only_status_shape_is_fail_closed(opts):
    from mojo.deploy import check_node as cn

    valid = {
        "local_only_observed": 3, "local_only_diagnostic_delivered": 1,
        "local_only_suppressed": 2, "local_only_last_seen": "2026-08-11T12:00:00Z",
        "local_only_diagnostic": {"active": False, "until": "", "error": ""},
    }
    th.assert_true(cn._valid_local_only_status(valid),
                   "fixed informational counters and override state must validate")
    for field, value in (
            ("local_only_observed", -1),
            ("local_only_diagnostic_delivered", True),
            ("local_only_suppressed", "2"),
            ("local_only_last_seen", 1234),
            ("local_only_diagnostic", {"active": False, "error": ""})):
        changed = dict(valid, **{field: value})
        th.assert_true(not cn._valid_local_only_status(changed),
                       f"malformed local-only status field {field} must fail node checks")

    malformed = json.dumps({
        "schema": "mojosec.status", "version": 1, "state": "running",
        "sensor_id": "i-test", "updated_at": "2026-08-11T12:00:00Z",
        "spooled_events": 0, "delivery_accepted": 0,
        "collectors": {"journal": {"ok": True}, "nginx": {"ok": True}},
        "delivery": {}, "config": {},
        **dict(valid, local_only_observed=True),
    })
    run = FakeRunner([
        ("/run/mojosec/status.json", (0, "root root 640", "")),
        ("python3 -c", (0, malformed, "")),
    ])
    report = cn.Report()
    cn.check_mojosec(report, run, "observe", "")
    finding = _find(report, "mojosec", "public status malformed")
    th.assert_true(
        finding is not None and finding["status"] == cn.FAIL,
        f"check_mojosec must fail a malformed local-only status projection: "
        f"{report.findings}")


@th.django_unit_test()
def test_mojosec_retired_provenance_assets_are_graded_in_every_mode(opts):
    from mojo.deploy import check_node as cn

    for mode in ("observe", "off"):
        report = cn.Report()
        cn._audit_retired_provenance_assets(report, FakeRunner())
        th.assert_eq(_statuses(report, "mojosec").get("retired provenance assets absent"),
                     cn.PASS, f"a clean node must pass in {mode} mode")
    for needle in ("mojosec-proc-identity.socket", "mojosec-audit-health.timer",
                   "/usr/local/lib/mojosec/mojosec_audit.py",
                   "/run/mojosec/audit-health.json", "/run/mojosec-proc-identity.sock"):
        report = cn.Report()
        run = FakeRunner([(needle, (1, "", ""))])
        cn._audit_retired_provenance_assets(report, run)
        found = _find(report, "mojosec", "retired provenance assets remain")
        th.assert_true(found is not None and found["status"] == cn.FAIL,
                       f"a surviving {needle} must fail the node check")
        th.assert_true(any(needle in command for command in run.commands),
                       f"the check must probe {needle} by name")
    th.assert_true(not any("ptrace" in command for command in
                           FakeRunner().commands),
                   "the ptrace sysctl is unmanaged and must not be probed")
    th.assert_eq(cn.MOJOSEC_DEPLOY_STATE_PATH, "/etc/mojosec/deploy.json",
                 "node checks must read the shared deployment-state path")


@th.django_unit_test()
def test_mojosec_retired_units_marked_failed_warn_with_the_command(opts):
    """maestro #9813: a retired unit systemd still lists as failed is a warn
    naming the exact reset command; a clean node adds nothing, and the
    absent/remain grading is unchanged."""
    from mojo.deploy import check_node as cn

    report = cn.Report()
    run = FakeRunner([("is-failed", (0, "mojosec-audit-health.service\n", ""))])
    cn._audit_retired_provenance_assets(report, run)
    found = _find(report, "mojosec", "retired units marked failed")
    th.assert_true(found is not None and found["status"] == cn.WARN,
                   f"a retired unit still marked failed must warn: {report.findings}")
    th.assert_eq(found.get("fix"), "sudo systemctl reset-failed mojosec-audit-health.service",
                 f"the warn must name the exact manual command: {found}")
    th.assert_eq(_statuses(report, "mojosec").get("retired provenance assets absent"), cn.PASS,
                 "the absent check still passes on a node whose units are gone")
    probe = [command for command in run.commands if "is-failed" in command]
    th.assert_true(len(probe) == 1 and all(name in probe[0] for name in cn.MOJOSEC_RETIRED_UNITS),
                   f"one read-only probe covers every retired unit: {run.commands}")

    report = cn.Report()
    cn._audit_retired_provenance_assets(report, FakeRunner())
    th.assert_true(_find(report, "mojosec", "marked failed") is None,
                   f"a clean node adds no failed-mark finding: {report.findings}")


@th.django_unit_test()
def test_mojosec_auto_mode_keeps_legacy_nodes_informational(opts):
    from mojo.deploy import check_node as cn

    run = FakeRunner([
        ("is-active mojosec", (3, "inactive", "")),
        ("is-enabled mojosec", (1, "disabled", "")),
    ])
    report = cn.Report()
    cn.check_mojosec(report, run, "auto", "")

    failures = [row for row in _findings(report, "mojosec")
                if row["status"] == cn.FAIL]
    th.assert_eq(failures, [],
                 f"an upgraded legacy node with no enabled sensor must not fail: {failures}")
    th.assert_true(_find(report, "mojosec", "auto-derived mode: off") is not None,
                   "auto mode must explain that it derived the legacy node as off")
    th.assert_true(_find(report, "mojosec", "retired provenance assets absent") is not None,
                   "off mode must prove the resolver, timer, helper and sidecar are absent")


@th.django_unit_test()
def test_mojosec_unit_audit_rejects_byte_drift_and_dropins(opts):
    from mojo.deploy import check_node as cn

    run = FakeRunner([
        ("UNIT_TEXT", (1, "", "")),
        ("systemctl show mojosec.service",
         (0, _mojosec_systemd_show("/etc/systemd/system/mojosec.service.d/override.conf"), "")),
        ("systemd-analyze security", (0, "ok", "")),
    ])
    report = cn.Report()
    cn._audit_mojosec_unit(report, run, "sudo -n ")
    statuses = _statuses(report, "mojosec")
    th.assert_eq(statuses.get("service unit byte drift"), cn.FAIL,
                 f"package-owned unit drift must fail: {statuses}")
    th.assert_eq(statuses.get("effective systemd sandbox drift"), cn.FAIL,
                 f"any drop-in must fail the effective sandbox audit: {statuses}")



@th.django_unit_test()
def test_mojosec_managed_symlink_is_never_accepted_as_metadata(opts):
    from mojo.deploy import check_node as cn

    run = FakeRunner([("test ! -L /etc/mojosec/config.json", (1, "", ""))])
    th.assert_eq(
        cn._secure_metadata(run, "/etc/mojosec/config.json", "600", sudo="sudo -n "),
        None, "a managed-file symlink must fail before stat/contents are trusted")


@th.django_unit_test()
def test_mojosec_exact_nginx_asset_drift_fails(opts):
    from mojo.deploy import check_node as cn

    report = cn.Report()
    cn._audit_exact_mojosec_nginx_assets(
        report, FakeRunner([("LOGROTATE_TEXT", (1, "", ""))]),
        "sudo -n ", ["10.0.0.0/8"])
    th.assert_eq(_statuses(report, "mojosec").get("generated nginx asset drift"),
                 cn.FAIL, "extra or changed generated nginx bytes must fail")


@th.django_unit_test()
def test_mojosec_edge_log_must_be_exactly_beneath_enrolled_root(opts):
    from mojo.deploy import check_node as cn

    protected = "/var/log/nginx/mojosec.json.log"
    th.assert_true(cn._protected_mojosec_log_path(protected),
                   "both nginx planes must use the root-owned evidence path")
    for unsafe in ("/opt/api/var/edge/log/mojosec.json.log",
                   "/var/log/nginx/../mojosec.json.log",
                   "/var/log/nginx/nested/mojosec.json.log"):
        th.assert_true(not cn._protected_mojosec_log_path(unsafe),
                       f"an app-owned or non-exact evidence path was accepted: {unsafe}")


@th.django_unit_test()
def test_runner_raw_stdout_preserves_exact_audit_bytes_and_default_stripping(opts):
    from mojo.deploy.check_node import build_runner

    run = build_runner(None)
    raw = run("printf '  audit rule\\r\\n'", raw_stdout=True)
    normal = run("printf '  audit rule\\r\\n'")
    assert raw[1] == b"  audit rule\r\n", "raw mode must preserve spaces and original CR/LF bytes"
    assert normal[1] == "audit rule", "existing runner callers must retain stripped text"


@th.django_unit_test()
def test_mojosec_audit_hashes_raw_trailing_newline_and_normalizes_capabilities(opts):
    import hashlib
    from mojo.deploy import check_node as cn

    raw = b"-w /usr/bin/sudo -p x -k mojosec-sudo\n"
    expected = json.dumps({"generation": "policy", "rules": hashlib.sha256(raw).hexdigest()})
    common = [
        ("/sbin/auditctl -s", (0, "enabled 1\nfailure 1\nrate_limit 0\nbacklog_limit 8192\nlost 0", "")),
        ("audit_generation", (0, expected, "")),
        ("sha256sum /etc/audit/rules.d/70-mojosec.rules", (0, "policy path", "")),
    ]
    report = cn.Report()
    cn.check_mojosec(report, FakeRunner([("/sbin/auditctl -l", (0, raw, ""))] + common), "observe", "")
    assert _find(report, "mojosec", "active Audit provenance")["status"] == cn.PASS, "raw audit rules with trailing newline must match the authoritative digest"
    assert _find(report, "mojosec", "Audit health publisher") is None, "the retired health publisher must not be graded"
    report = cn.Report()
    cn.check_mojosec(report, FakeRunner([("/sbin/auditctl -l", (0, raw.rstrip(), ""))] + common), "observe", "")
    assert _find(report, "mojosec", "active Audit provenance")["status"] == cn.FAIL, "genuine byte drift must remain a failure"
    stale = b"-a always,exit -k mojosec-root-exec\n-a always,exit -k mojosec-app-exec\n" + raw
    stale_expected = json.dumps({"generation": "policy", "rules": hashlib.sha256(stale).hexdigest()})
    report = cn.Report()
    cn.check_mojosec(report, FakeRunner([
        ("/sbin/auditctl -l", (0, stale, "")), ("audit_generation", (0, stale_expected, ""))] + common), "observe", "")
    found = _find(report, "mojosec", "active Audit provenance")
    assert found["status"] == cn.FAIL and "post_deploy" in found.get("fix", ""), "a node still carrying the retired exec rules has not converged and must say how to"


@th.django_unit_test()
def test_runtime_diagnostics_report_version_generation_age_and_pending_evidence(opts):
    from mojo.deploy import check_node as cn

    value = {"installed": "2", "runtime": {"framework_version": "2", "proved": True,
             "identity": {"pid": 42, "boot_id": "boot", "process_start_ticks": 100,
                          "process_started_at": "2026-01-01T00:00:00+00:00"}},
             "refresh": {"outcome": "refreshed", "pending": False}}
    report = cn.Report()
    cn.check_mojosec_runtime(report, FakeRunner([("diagnostic_snapshot", (0, json.dumps(value), ""))]), "")
    assert _find(report, "mojosec", "loaded framework generation")["status"] == cn.PASS, "matching loaded and installed live generation must pass"
    assert "ticks=100" in _find(report, "mojosec", "sensor process age")["detail"], "operator diagnostics must include kernel generation and age"
    value["runtime"].update(framework_version="1", proved=False)
    value["refresh"] = {"outcome": "degraded", "pending": True, "reason": "late systemd job"}
    report = cn.Report()
    cn.check_mojosec_runtime(report, FakeRunner([("diagnostic_snapshot", (0, json.dumps(value), ""))]), "")
    assert _find(report, "mojosec", "loaded framework generation drift")["status"] == cn.FAIL, "installed-versus-loaded drift must be loud"
    assert _find(report, "mojosec", "runtime refresh degraded")["status"] == cn.FAIL, "pending refresh jobs must remain visible"


@th.django_unit_test()
def test_rendered_contract_present_runs_the_stale_sweep(opts):
    from mojo.deploy import check_node as cn

    run = FakeRunner([
        (f"ls -1 {PROJ}/var/deploy/cron.d", (0, "1_certbot", "")),
        ("if [ ! -f ", (0, "SAME", "")),
        ("grep -lE", (0, "/etc/cron.d/1_certbot\n/etc/cron.d/1mojocron", "")),
    ])
    report = cn.Report()
    cn.check_cron(report, run, PROJ)

    stale = _find(report, "cron", "stale project cron: 1mojocron")
    th.assert_true(stale is not None and stale["status"] == cn.FAIL,
                   f"a project-referencing cron the contract no longer ships "
                   f"must FAIL: {_findings(report, 'cron')}")
    th.assert_true(_find(report, "cron", "stale project cron: 1_certbot") is None,
                   "a shipped name is never graded stale")


# ---------------------------------------------------------------------------
# roles
# ---------------------------------------------------------------------------

REPO = "/repo"

ROLE_MANIFEST = (
    "# which converged files each role owns\n"
    "api      conf.d/api.conf\n"
    "api      cron.d/5_api_reports\n"
    "worker   conf.d/worker.conf\n"
    "worker   systemd/worker-drain.timer\n"
)


def _role_payload(role="api", source="sealed", sealed="api", env="",
                  bootstrap=""):
    return {"role": role, "source": source, "sealed": sealed, "env": env,
            "bootstrap": bootstrap}


def _role_runner(manifest=ROLE_MANIFEST, payload=None, extra=None):
    """A node with `manifest` in the repo and `payload` as its role probe.

    The trailing catch-alls matter: FakeRunner answers anything unmatched with
    rc 0, which would make every `test -f` report the file as installed.
    """
    rules = list(extra or [])
    rules.append((f"cat {REPO}/aws/node_roles.conf",
                  (1, "", "") if manifest is None else (0, manifest, "")))
    if payload is not None:
        rules.append(("node_role resolve",
                      (0, json.dumps(payload), "")))
    rules.append(("test -f", (1, "", "")))
    rules.append(("ls -1", (1, "", "")))
    return FakeRunner(rules)


def _roles_report(run, proj=PROJ, repo=REPO):
    from mojo.deploy import check_node as cn

    report = cn.Report()
    state = cn.read_role_state(run, proj, repo)
    cn.check_roles(report, run, state, proj, repo)
    return report, state


@th.django_unit_test()
def test_roles_absent_manifest_is_info_and_reads_from_the_repo_tree(opts):
    from mojo.deploy import check_node as cn

    run = _role_runner(manifest=None)
    report, state = _roles_report(run)

    finding = _find(report, "roles", "no role manifest")
    th.assert_true(finding is not None and finding["status"] == cn.INFO,
                   f"a single-role project is the normal shape, not a defect: "
                   f"{_findings(report, 'roles')}")
    th.assert_true(any(f"{REPO}/aws/node_roles.conf" in c for c in run.commands),
                   f"the manifest must be read from the REPO tree, the same "
                   f"place the nginx contract comes from: {run.commands}")
    th.assert_true(not any(f"{PROJ}/aws/node_roles.conf" in c
                           for c in run.commands),
                   f"the project tree is NOT where the manifest lives: "
                   f"{run.commands}")
    th.assert_eq(state["foreign"]["conf.d"], [],
                 "with no manifest nothing is foreign, so no other section "
                 "changes behavior")


@th.django_unit_test()
def test_roles_unparseable_manifest_fails_with_the_line(opts):
    from mojo.deploy import check_node as cn

    report, _ = _roles_report(_role_runner(manifest="api logrotate.d/mojo\n"))

    finding = _find(report, "roles", "not parseable")
    th.assert_true(finding is not None and finding["status"] == cn.FAIL,
                   f"post_deploy dies on this file, so the audit must FAIL: "
                   f"{_findings(report, 'roles')}")
    th.assert_in("line 1", finding["detail"],
                 f"the failure must name the offending line: {finding}")


@th.django_unit_test()
def test_roles_reports_the_role_and_the_authority_that_declared_it(opts):
    from mojo.deploy import check_node as cn

    report, state = _roles_report(_role_runner(payload=_role_payload()))
    statuses = _statuses(report, "roles")

    finding = _find(report, "roles", "node role: api")
    th.assert_true(finding is not None and finding["status"] == cn.INFO,
                   f"the resolved role is context: {_findings(report, 'roles')}")
    th.assert_in("sealed", finding["detail"],
                 "the finding must name WHICH authority placed the node — "
                 "that is the difference between a fact and a guess")
    th.assert_eq(statuses.get("api is declared in the manifest"), cn.PASS,
                 f"a role the manifest knows must PASS: {statuses}")
    th.assert_eq(statuses.get("no foreign files installed"), cn.PASS,
                 f"a correctly converged role node must PASS: {statuses}")
    th.assert_eq(state["foreign"]["conf.d"], ["worker.conf"],
                 f"the foreign set is computed once for every other section: "
                 f"{state['foreign']}")

    for source in ("env", "bootstrap"):
        report, _ = _roles_report(_role_runner(
            payload=_role_payload(source=source, sealed="")))
        finding = _find(report, "roles", "not sealed yet")
        th.assert_true(finding is not None and finding["status"] == cn.WARN,
                       f"an app-influenceable declaration must WARN until it "
                       f"is sealed ({source}): {_findings(report, 'roles')}")
        th.assert_in("post_deploy", finding["fix"],
                     "the fix must say the next deploy seals it by itself")

    report, _ = _roles_report(_role_runner(
        payload=_role_payload(sealed="api", bootstrap="worker")))
    finding = _find(report, "roles", "bootstrap.conf disagrees")
    th.assert_true(finding is not None and finding["status"] == cn.WARN,
                   f"an edit that only changed bootstrap.conf has NOT taken "
                   f"effect, and the operator must hear it: "
                   f"{_findings(report, 'roles')}")

    report, _ = _roles_report(_role_runner(
        payload=_role_payload(sealed="api", env="worker")))
    finding = _find(report, "roles", "NODE_ROLE export disagrees")
    th.assert_true(finding is not None and finding["status"] == cn.WARN,
                   f"a node sealed one role whose shim exports another must "
                   f"never audit clean: {_findings(report, 'roles')}")
    th.assert_in("worker", finding["detail"],
                 f"the finding must name the value the shim exports: {finding}")

    report, _ = _roles_report(_role_runner(
        payload=_role_payload(sealed="api", env="api", bootstrap="api")))
    th.assert_true(_find(report, "roles", "disagrees") is None,
                   f"three authorities that agree are not a disagreement: "
                   f"{_findings(report, 'roles')}")


@th.django_unit_test()
def test_roles_unlabeled_node_fails_naming_all_three_declaration_sites(opts):
    from mojo.deploy import check_node as cn

    report, _ = _roles_report(_role_runner(
        payload=_role_payload(role="", source="none", sealed="")))

    finding = _find(report, "roles", "not declared anywhere")
    th.assert_true(finding is not None and finding["status"] == cn.FAIL,
                   f"post_deploy refuses this node, so the audit must FAIL: "
                   f"{_findings(report, 'roles')}")
    for site in ("deploy-role.conf", "NODE_ROLE", "bootstrap.conf"):
        th.assert_in(site, finding["fix"],
                     f"the fix must name every place the node can be labeled "
                     f"— missing {site} sends an operator hunting")


@th.django_unit_test()
def test_roles_undeclared_role_and_installed_foreign_files_fail(opts):
    from mojo.deploy import check_node as cn

    report, _ = _roles_report(_role_runner(
        payload=_role_payload(role="ghost", sealed="ghost")))
    finding = _find(report, "roles", "role ghost is not declared")
    th.assert_true(finding is not None and finding["status"] == cn.FAIL,
                   f"a node claiming a role the manifest never names cannot be "
                   f"converged at all: {_findings(report, 'roles')}")

    run = _role_runner(payload=_role_payload(), extra=[
        ("test -f /etc/nginx/conf.d/worker.conf", (0, "", "")),
        ("test -f /etc/systemd/system/worker-drain.timer", (0, "", "")),
        ("systemctl is-enabled", (0, "enabled", "")),
    ])
    report, _ = _roles_report(run)
    vhost = _find(report, "roles", "foreign conf.d/worker.conf installed")
    th.assert_true(vhost is not None and vhost["status"] == cn.FAIL,
                   f"another role's vhost installed here claims a server_name "
                   f"that is not this node's job: {_findings(report, 'roles')}")
    unit = _find(report, "roles", "foreign systemd/worker-drain.timer installed")
    th.assert_true(unit is not None and unit["status"] == cn.FAIL,
                   f"another role's unit must FAIL: {_findings(report, 'roles')}")
    th.assert_in("enabled", unit["detail"],
                 f"an ENABLED foreign unit is actively firing — say so: {unit}")


@th.django_unit_test()
def test_roles_warns_about_a_declared_name_nothing_ships(opts):
    from mojo.deploy import check_node as cn

    shipped = (f"test -f {REPO}/aws/nginx/conf.d/api.conf", (0, "", ""))
    run = _role_runner(payload=_role_payload(), extra=[
        shipped,
        (f"ls -1 {PROJ}/var/deploy/cron.d", (0, "1_certbot", "")),
        (f"ls -1 {PROJ}/var/deploy/systemd", (0, "mojo-asgi.service", "")),
    ])
    report, _ = _roles_report(run)

    finding = _find(report, "roles", "cron.d/5_api_reports is declared but not")
    th.assert_true(finding is not None and finding["status"] == cn.WARN,
                   f"a manifest typo silently gives a name to a role that has "
                   f"no such file — the audit is where that surfaces: "
                   f"{_findings(report, 'roles')}")
    th.assert_true(_find(report, "roles", "conf.d/api.conf is declared") is None,
                   f"a name the repo really ships is not a finding: "
                   f"{_findings(report, 'roles')}")

    run = _role_runner(payload=_role_payload(), extra=[shipped])
    report, _ = _roles_report(run)
    th.assert_true(_find(report, "roles", "declared but not shipped") is None,
                   "on a node that has never rendered, the cron/systemd typo "
                   "probe must stay silent — the cron section already reports "
                   f"the missing contract: {_findings(report, 'roles')}")


@th.django_unit_test()
def test_a_role_node_is_not_graded_against_another_role_s_files(opts):
    """The two false positives a naive role filter would produce on every
    correctly converged multi-role node."""
    from mojo.deploy import check_node as cn

    run = FakeRunner([
        ("curl -fsS", (0, '{"status": true}', "")),
        ("nginx -t", (0, "syntax ok", "")),
        (f"ls -1 {REPO}/aws/nginx/conf.d", (0, "api.conf\nworker.conf", "")),
        ("if [ ! -f ", (0, "SAME", "")),
        ("test -f", (1, "", "")),
    ])
    report = cn.Report()
    cn.check_nginx(report, run, REPO, "", "http://127.0.0.1/api/version", [],
                   "www", ["worker.conf"])
    names = _statuses(report, "nginx")
    th.assert_true(not any("worker.conf" in name for name in names),
                   f"a vhost another role owns is deliberately absent — "
                   f"grading it 'not installed' turns a correct convergence "
                   f"into a page of FAILs: {names}")
    th.assert_eq(names.get("conf.d/api.conf"), cn.PASS,
                 f"this role's own vhost is still audited: {names}")

    run = FakeRunner([
        (f"ls -1 {PROJ}/var/deploy/systemd",
         (0, "mojo-asgi.service\nworker-drain.timer", "")),
        ("if [ ! -f ", (0, "SAME", "")),
        ("systemctl is-active mojo-asgi", (0, "active", "")),
        ("systemctl", (1, "disabled", "")),
    ])
    report = cn.Report()
    cn.check_systemd(report, run, PROJ, ["worker-drain.timer"])
    names = _statuses(report, "systemd")
    th.assert_true(not any("worker-drain.timer" in name for name in names),
                   f"a unit this node correctly shed must not be graded "
                   f"disabled — the roles section is what reports it: {names}")


@th.django_unit_test()
def test_template_freshness_skips_a_framework_template_another_role_owns(opts):
    from mojo.deploy import check_node as cn

    root = tempfile.mkdtemp(prefix="testit_check_node.")
    try:
        proj = os.path.join(root, "proj")
        os.makedirs(proj)
        _render_into(proj)
        os.unlink(os.path.join(proj, "var", "deploy", "cron.d", "1_certbot"))

        report = cn.Report()
        cn.check_template_freshness(report, proj, "ec2-user", "www", "4")
        moved = _find(report, "shims", "framework templates moved")
        th.assert_true(moved is not None,
                       "a template missing from var/deploy normally reads as "
                       f"drift: {_findings(report, 'shims')}")

        report = cn.Report()
        cn.check_template_freshness(report, proj, "ec2-user", "www", "4",
                                    {"cron.d": ["1_certbot"]})
        th.assert_true(_find(report, "shims", "framework templates moved") is None,
                       "a framework template another role owns is legitimately "
                       "absent — without this skip every role node carries a "
                       "permanent false 'framework templates moved': "
                       f"{_findings(report, 'shims')}")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# shims grading matrix
# ---------------------------------------------------------------------------

@th.django_unit_test()
def test_project_scripts_are_advisory_and_settings_free(opts):
    from mojo.deploy import check_node as cn

    rules = []
    for rel in ("aws/update.sh", "aws/post_deploy.sh"):
        path = f"{PROJ}/{rel}"
        rules.extend([
            (f"test -f {path}", (0, "", "")),
            (f"stat -Lc '%U %G %a' {path}", (0, "root root 755", "")),
            (f"bash -n {path}", (0, "", "")),
            (f"grep -qF -- 'mojo.deploy locate' {path}", (1, "", "")),
        ])
    for rel in ("aws/certbot_sync.py", "aws/check_node.py"):
        rules.append((f"test -f {PROJ}/{rel}", (1, "", "")))

    report = cn.Report()
    cn.check_shims(report, FakeRunner(rules), PROJ, True)
    statuses = _statuses(report, "shims")
    for rel in ("aws/update.sh", "aws/post_deploy.sh"):
        th.assert_eq(statuses.get(f"{rel} is executable"), cn.PASS,
                     f"{rel} mode must be advisory and visible: {statuses}")
        th.assert_eq(statuses.get(f"{rel} parses"), cn.PASS,
                     f"{rel} must be checked with bash -n: {statuses}")
    th.assert_true(not any(value == cn.FAIL for value in statuses.values()),
                   f"project script health is advisory, never a deploy gate: {statuses}")


@th.django_unit_test()
def test_typed_diagnostics_do_not_assume_every_node_is_an_api(opts):
    from mojo.deploy import check_node as cn

    code = cn.Report()
    cn.check_deployment_type(code, FakeRunner([]), PROJ, "code")
    th.assert_true(_find(code, "deployment", "node type: code") is not None,
                   "code-only lifecycle must be reported as intentional")

    profile = f"{PROJ}/aws/deploy/sites.sh"
    sites = cn.Report()
    cn.check_deployment_type(sites, FakeRunner([
        (f"test -f {profile}", (0, "", "")),
        (f"bash -n {profile}", (0, "", "")),
    ]), PROJ, "sites")
    finding = _find(sites, "deployment", "node type: sites")
    th.assert_true(finding is not None and finding["status"] == cn.PASS,
                   f"a parseable custom lifecycle was not recognized: {finding}")



# ---------------------------------------------------------------------------
# collision reporting
# ---------------------------------------------------------------------------

@th.django_unit_test()
def test_collision_reporting(opts):
    from mojo.deploy import check_node as cn

    def runner():
        return FakeRunner([
            (f"cat {PROJ}/aws/node_overrides.conf",
             (0, "# deliberate fork\n1_certbot\n", "")),
            (f"ls -1 {PROJ}/aws/cron.d",
             (0, "1_certbot\n3_mojo_jobs\n9_extra", "")),
            (f"ls -1 {PROJ}/aws/nginx/systemd", (1, "", "")),
        ])

    for require, undeclared_status in ((False, cn.WARN), (True, cn.FAIL)):
        report = cn.Report()
        cn.check_collisions(report, runner(), PROJ, require)
        statuses = _statuses(report, "shims")
        th.assert_eq(statuses.get("declared override: aws/cron.d/1_certbot"),
                     cn.PASS,
                     f"a declared override is a PASS: {statuses}")
        th.assert_eq(statuses.get("undeclared collision: aws/cron.d/3_mojo_jobs"),
                     undeclared_status,
                     f"an undeclared collision must grade "
                     f"{undeclared_status} under require_shims={require}: "
                     f"{statuses}")
        th.assert_true(not any("9_extra" in name for name in statuses),
                       f"a non-colliding extra is not a finding: {statuses}")


# ---------------------------------------------------------------------------
# probe-url plumbing + retired conf.d audit
# ---------------------------------------------------------------------------

@th.django_unit_test()
def test_nginx_probes_the_configured_url_and_flags_retired_vhosts(opts):
    from mojo.deploy import check_node as cn

    url = "http://127.0.0.1:9999/api/version"
    run = FakeRunner([
        ("curl -fsS", (0, '{"status": true, "data": {"version": "1"}}', "")),
        ("nginx -t", (0, "syntax ok", "")),
        ("test -f /etc/nginx/conf.d/old.conf", (0, "", "")),
    ])
    report = cn.Report()
    cn.check_nginx(report, run, PROJ, "", url, ["old.conf"])

    th.assert_true(any(url in c for c in run.commands if "curl" in c),
                   f"the audit must probe the CONFIGURED url, not a "
                   f"hardcoded one: {[c for c in run.commands if 'curl' in c]}")
    probe = _find(report, "nginx", "probe URL")
    th.assert_true(probe is not None and probe["status"] == cn.PASS,
                   f"an envelope answer passes: {_findings(report, 'nginx')}")
    retired = _find(report, "nginx", "retired conf.d file present: old.conf")
    th.assert_true(retired is not None and retired["status"] == cn.WARN,
                   "a node_retired.conf-declared vhost still installed must "
                   f"WARN: {_findings(report, 'nginx')}")


@th.django_unit_test()
def test_nginx_probe_failure_names_the_url(opts):
    from mojo.deploy import check_node as cn

    url = "http://127.0.0.1:9999/api/version"
    run = FakeRunner([
        ("curl -fsS", (7, "", "connection refused")),
        ("nginx -t", (0, "syntax ok", "")),
    ])
    report = cn.Report()
    cn.check_nginx(report, run, PROJ, "", url, [])

    probe = _find(report, "nginx", "probe URL not answering")
    th.assert_true(probe is not None and probe["status"] == cn.FAIL,
                   f"an unanswered probe must FAIL: {_findings(report, 'nginx')}")
    th.assert_in(url, probe["detail"],
                 "the failure must name the exact URL the gates use")


# ---------------------------------------------------------------------------
# node_retired.conf audit
# ---------------------------------------------------------------------------

@th.django_unit_test()
def test_read_retired_parses_prefixes_and_comments(opts):
    from mojo.deploy import check_node as cn

    run = FakeRunner([
        (f"cat {PROJ}/aws/node_retired.conf",
         (0, "# retired names\ncron.d/2certbot  # legacy\nconf.d/old.conf\n"
             "\nnot_a_prefix\n", "")),
    ])
    cron, confd = cn.read_retired(run, PROJ)
    th.assert_eq(cron, ["2certbot"],
                 f"cron.d/ lines must parse to bare names: {cron}")
    th.assert_eq(confd, ["old.conf"],
                 f"conf.d/ lines must parse to bare names: {confd}")

    cron, confd = cn.read_retired(FakeRunner([("cat ", (1, "", ""))]), PROJ)
    th.assert_eq((cron, confd), ([], []),
                 "a missing node_retired.conf is empty, not an error — the "
                 "file is optional")


@th.django_unit_test()
def test_legacy_grades_declared_retired_crons(opts):
    from mojo.deploy import check_node as cn

    run = FakeRunner([
        ("test -f ", (1, "", "")),          # no allow_migrate, no update_prod
        ("ls -1 /etc/cron.d", (0, "2certbot\n0hourly", "")),
    ])
    report = cn.Report()
    cn.check_legacy(report, run, PROJ, PROJ, ["2certbot", "gone_already"])

    retired = _find(report, "legacy", "retired cron /etc/cron.d/2certbot")
    th.assert_true(retired is not None and retired["status"] == cn.FAIL,
                   f"a declared-retired cron still installed must FAIL: "
                   f"{_findings(report, 'legacy')}")
    th.assert_true(_find(report, "legacy", "gone_already") is None,
                   "an already-removed retired name is not a finding")

    report = cn.Report()
    cn.check_legacy(report, FakeRunner([("test -f ", (1, "", ""))]),
                    PROJ, PROJ, [])
    empty = _find(report, "legacy", "no declared retired crons")
    th.assert_true(empty is not None and empty["status"] == cn.INFO,
                   f"no declarations is INFO context: "
                   f"{_findings(report, 'legacy')}")


# ---------------------------------------------------------------------------
# template freshness (real filesystem — the one non-runner check)
# ---------------------------------------------------------------------------

def _render_into(proj):
    env = dict(os.environ)
    env.pop("DJANGO_SETTINGS_MODULE", None)
    import mojo
    env["PYTHONPATH"] = os.path.dirname(
        os.path.dirname(os.path.abspath(mojo.__file__)))
    done = subprocess.run(
        [sys.executable, "-m", "mojo.deploy", "render",
         "--dest", os.path.join(proj, "var", "deploy"),
         "--project-path", proj],
        env=env, capture_output=True, text=True, timeout=120)
    th.assert_eq(done.returncode, 0,
                 f"fixture render must succeed: {done.stderr}")


@th.django_unit_test()
def test_template_freshness_current_then_moved(opts):
    from mojo.deploy import check_node as cn

    root = tempfile.mkdtemp(prefix="testit_check_node.")
    try:
        proj = os.path.join(root, "proj")
        os.makedirs(proj)
        _render_into(proj)

        report = cn.Report()
        cn.check_template_freshness(report, proj, "ec2-user", "www", "4")
        current = _find(report, "shims", "framework templates current")
        th.assert_true(current is not None and current["status"] == cn.PASS,
                       f"a fresh render must read current: "
                       f"{_findings(report, 'shims')}")

        target = os.path.join(proj, "var", "deploy", "cron.d", "1_certbot")
        with open(target, "a") as handle:
            handle.write("# framework moved on\n")
        report = cn.Report()
        cn.check_template_freshness(report, proj, "ec2-user", "www", "4")
        moved = _find(report, "shims", "framework templates moved")
        th.assert_true(moved is not None and moved["status"] == cn.INFO,
                       f"a diverged template is INFO (run post_deploy), "
                       f"never FAIL: {_findings(report, 'shims')}")
        th.assert_in("cron.d/1_certbot", moved["detail"],
                     "the INFO must name which template moved")
    finally:
        shutil.rmtree(root, ignore_errors=True)


@th.django_unit_test()
def test_template_freshness_skips_declared_overrides_and_absent_var_deploy(opts):
    from mojo.deploy import check_node as cn

    root = tempfile.mkdtemp(prefix="testit_check_node.")
    try:
        proj = os.path.join(root, "proj")
        os.makedirs(os.path.join(proj, "aws"))
        _render_into(proj)
        with open(os.path.join(proj, "aws", "node_overrides.conf"), "w") as handle:
            handle.write("1_certbot\n")
        target = os.path.join(proj, "var", "deploy", "cron.d", "1_certbot")
        with open(target, "w") as handle:
            handle.write("# the project's own copy, by declaration\n")

        report = cn.Report()
        cn.check_template_freshness(report, proj, "ec2-user", "www", "4")
        th.assert_true(_find(report, "shims", "framework templates moved") is None,
                       "a declared override's var/deploy copy is legitimately "
                       "the project's — it must not read as framework drift: "
                       f"{_findings(report, 'shims')}")

        report = cn.Report()
        cn.check_template_freshness(
            report, os.path.join(root, "never-rendered"),
            "ec2-user", "www", "4")
        th.assert_eq(_findings(report, "shims"), [],
                     "with var/deploy absent the freshness check stays silent "
                     "— the cron/systemd sections already report the missing "
                     "contract")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# profile (#9315 Part A)

PROFILE = f"{PROJ}/var/profile"
CONF = f"{PROJ}/var/django.conf"


def _profile_report(rules, **kwargs):
    from mojo.deploy import check_node
    run = FakeRunner(rules)
    report = check_node.Report()
    check_node.check_profile(report, run, PROJ, "ec2-user", "www", **kwargs)
    return report, run


def _profile_rules(marker=None, stat="ec2-user www 640", key_line=""):
    rules = [("MOJO_REQUIRED_PROFILE", (0 if key_line else 1, key_line, ""))]
    if marker is None:
        rules.append((f"test -f {PROFILE}", (1, "", "")))
    else:
        rules.append((f"cat {PROFILE}", (0, marker, "")))
        rules.append((f"stat -Lc '%U %G %a' {PROFILE}", (0, stat, "")))
    return rules


@th.django_unit_test()
def test_profile_section_grades_the_marker(opts):
    report, _ = _profile_report(_profile_rules(marker=None))
    assert _statuses(report, "profile").get("var/profile missing") == "FAIL", \
        f"a missing marker must FAIL: {_findings(report, 'profile')}"

    report, _ = _profile_report(_profile_rules(marker="local"))
    hit = _find(report, "profile", "var/profile reads")
    assert hit and hit["status"] == "FAIL", f"a local marker must FAIL: {_findings(report, 'profile')}"

    report, _ = _profile_report(_profile_rules(marker=""))
    assert _statuses(report, "profile").get("var/profile empty") == "FAIL", \
        f"an empty marker must FAIL: {_findings(report, 'profile')}"

    report, _ = _profile_report(_profile_rules(marker="prod"))
    statuses = _statuses(report, "profile")
    assert statuses.get("var/profile") == "PASS", f"prod, 640, ec2-user:www must PASS: {statuses}"
    assert "FAIL" not in statuses.values() and "WARN" not in statuses.values(), \
        f"a converged marker must raise nothing: {statuses}"

    report, _ = _profile_report(_profile_rules(marker="prod", stat="ec2-user www 600"))
    hit = _find(report, "profile", "mode 600")
    assert hit and hit["status"] == "WARN", f"mode 600 must WARN: {_findings(report, 'profile')}"

    report, _ = _profile_report(_profile_rules(marker="prod", stat="root root 640"))
    hit = _find(report, "profile", "owner root:root")
    assert hit and hit["status"] == "WARN", f"a root-owned marker must WARN: {_findings(report, 'profile')}"


@th.django_unit_test()
def test_profile_section_honours_the_conf_key_and_never_reads_the_conf(opts):
    report, run = _profile_report(_profile_rules(
        marker="prod", key_line="MOJO_REQUIRED_PROFILE = staging"))
    hit = _find(report, "profile", "var/profile reads")
    assert hit and hit["status"] == "FAIL", \
        f"key staging + marker prod must FAIL: {_findings(report, 'profile')}"
    assert any(f["status"] == "INFO" and "staging" in f["name"]
               for f in _findings(report, "profile")), \
        f"the key's state must be reported: {_findings(report, 'profile')}"

    report, _ = _profile_report(_profile_rules(marker="prod"), expect="staging")
    hit = _find(report, "profile", "var/profile reads")
    assert hit and hit["status"] == "FAIL", f"--expect-profile staging must FAIL on prod: {_findings(report, 'profile')}"

    report, _ = _profile_report(_profile_rules(
        marker="prod", key_line='MOJO_REQUIRED_PROFILE = f"{SECRET}"'))
    assert _statuses(report, "profile").get("var/profile") == "PASS", \
        f"a malformed key is dormant; the default expectation applies: {_findings(report, 'profile')}"
    assert not any("SECRET" in (f["detail"] or "") + f["name"] for f in report.findings), \
        f"a malformed key value must never be printed: {report.findings}"

    conf_probes = [cmd for cmd in run.commands if CONF in cmd]
    assert conf_probes, "the audit must look for the key in django.conf"
    for cmd in conf_probes:
        assert cmd.startswith("grep ") and "MOJO_REQUIRED_PROFILE" in cmd and "cat " not in cmd, \
            f"the only django.conf probe is the one-key grep, never a read of the file: {cmd}"


@th.django_unit_test()
def test_profile_is_a_section(opts):
    from mojo.deploy import check_node
    assert "profile" in check_node.SECTIONS, f"profile must be a selectable section: {check_node.SECTIONS}"


# ---------------------------------------------------------------------------
# os_tools — the AL2023 OS Python mismatch (#14764)
# ---------------------------------------------------------------------------

AL2023 = 'NAME="Amazon Linux"\nID="amzn"\nVERSION_ID="2023"'
CLOUD_INIT_BROKEN = ("Traceback (most recent call last):\nimportlib.metadata.PackageNotFoundError: "
                     "No package metadata was found for cloud-init")


def _os_tools(rules):
    from mojo.deploy import check_node as cn
    report = cn.Report()
    run = FakeRunner(list(rules) + [("cat /etc/os-release", (0, AL2023, ""))])
    cn.check_os_tools(report, run, PROJ)
    return report, run


def _no_fail_no_repair(report, run, label):
    from mojo.deploy import check_node as cn
    th.assert_true(all(f["status"] != cn.FAIL for f in report.findings),
                   f"{label}: os_tools never FAILs: {report.findings}")
    for cmd in run.commands:
        th.assert_true("os_python repair" not in cmd and "tee " not in cmd and "systemctl daemon" not in cmd
                       and "reset-failed" not in cmd,
                       f"{label}: os_tools is read-only, issued {cmd}")


@th.django_unit_test()
def test_os_tools_section_registered(opts):
    """#14764: the section exists and --section os_tools is accepted."""
    from mojo.deploy import check_node as cn
    th.assert_in("os_tools", cn.SECTIONS,
                 "os_tools must be a section, so --section os_tools is accepted")
    import inspect
    th.assert_in('"os_tools" in wanted', inspect.getsource(cn.main),
                 "main must run the os_tools section when it is wanted")


@th.django_unit_test()
def test_os_tools_healthy(opts):
    from mojo.deploy import check_node as cn
    report, run = _os_tools([("cloud-init --version", (0, "/usr/bin/cloud-init 22.2.2", "")),
                             ("dnf --version", (0, "4.14.0", "")),
                             ("list-units --failed", (0, "", ""))])
    statuses = _statuses(report, "os_tools")
    th.assert_eq(statuses.get("cloud-init"), cn.PASS, f"{report.findings}")
    th.assert_eq(statuses.get("dnf"), cn.PASS, f"{report.findings}")
    th.assert_eq(statuses.get("cloud-* units"), cn.PASS, f"{report.findings}")
    _no_fail_no_repair(report, run, "healthy")


@th.django_unit_test()
def test_os_tools_cloud_init_broken_names_cause_and_fix(opts):
    from mojo.deploy import check_node as cn
    report, run = _os_tools([("cloud-init --version", (1, CLOUD_INIT_BROKEN, "")),
                             ("test -x /usr/bin/python3.9", (0, "", "")),
                             ("/usr/bin/python3 --version", (0, "Python 3.12.3", ""))])
    finding = _find(report, "os_tools", "cloud-init broken")
    th.assert_true(finding is not None, f"{report.findings}")
    th.assert_eq(finding["status"], cn.WARN, f"{finding}")
    th.assert_in("Python 3.12.3", finding["detail"], "the cause names python3 and its version")
    th.assert_in("python3.9", finding["detail"], "the cause names 3.9")
    th.assert_in("sudo /usr/bin/python3 -E -P -s -m mojo.deploy.os_python repair", finding["fix"],
                 "fix names the module in its documented form (review 315071 #2)")
    _no_fail_no_repair(report, run, "cloud-init broken")

    report, run = _os_tools([("cloud-init --version", (1, CLOUD_INIT_BROKEN, "")),
                             ("test -x /usr/bin/python3.9", (1, "", ""))])
    finding = _find(report, "os_tools", "cloud-init broken")
    th.assert_true("python3.9" not in finding["detail"], f"no cause line without 3.9: {finding}")


@th.django_unit_test()
def test_os_tools_failed_units_dnf_and_timeouts(opts):
    from mojo.deploy import check_node as cn
    report, run = _os_tools([("list-units --failed", (0, "cloud-final.service loaded failed failed Execute cloud user/final scripts", ""))])
    finding = _find(report, "os_tools", "failed cloud-init units")
    th.assert_true(finding and "cloud-final.service" in finding["detail"], f"{report.findings}")
    th.assert_eq(finding["status"], cn.WARN, f"{finding}")

    report, _ = _os_tools([("dnf --version", (1, "ModuleNotFoundError: No module named 'dnf'", ""))])
    th.assert_eq(_statuses(report, "os_tools").get("dnf broken"), cn.WARN, f"{report.findings}")
    report, _ = _os_tools([("dnf --version", (1, "Error: This command has to be run with superuser privileges (under the root user on most systems).", ""))])
    th.assert_eq(_statuses(report, "os_tools").get("dnf needs root"), cn.INFO, f"{report.findings}")

    report, run = _os_tools([("list-units --failed", (124, "", "timed out"))])
    th.assert_eq(_statuses(report, "os_tools").get("cloud-* units unread"), cn.INFO, f"{report.findings}")
    _no_fail_no_repair(report, run, "timeout")


@th.django_unit_test()
def test_os_tools_other_os_absent_cloud_init_and_direct_callers(opts):
    from mojo.deploy import check_node as cn
    report = cn.Report()
    run = FakeRunner([("cat /etc/os-release", (0, 'ID=ubuntu\nVERSION_ID="24.04"', ""))])
    cn.check_os_tools(report, run, PROJ)
    findings = _findings(report, "os_tools")
    th.assert_eq(len(findings), 1, f"Ubuntu gets one INFO: {findings}")
    th.assert_eq(findings[0]["status"], cn.INFO, f"{findings}")
    th.assert_eq(len(run.commands), 1, f"no probe after os-release: {run.commands}")

    report, _ = _os_tools([("command -v cloud-init", (1, "", ""))])
    th.assert_eq(_statuses(report, "os_tools").get("cloud-init absent"), cn.INFO, f"{report.findings}")

    report, run = _os_tools([("grep -rlI /usr/bin/dnf", (0, "/etc/cron.d/security-updates", ""))])
    finding = _find(report, "os_tools", "absolute path")
    th.assert_true(finding and finding["status"] == cn.WARN and "security-updates" in finding["detail"],
                   f"{report.findings}")
    _no_fail_no_repair(report, run, "direct callers")

    report, _ = _os_tools([("os_python.json", (0, json.dumps({"action": "repair", "outcome": "refused", "at": "x"}), ""))])
    finding = _find(report, "os_tools", "last os_python outcome")
    th.assert_true(finding and finding["status"] == cn.WARN, f"a refused last outcome warns: {report.findings}")


@th.django_unit_test()
def test_os_tools_record_not_an_object(opts):
    """#14764 review 315140 #8: a record that is valid JSON but not an object is
    the "record unreadable" INFO, never a crash."""
    from mojo.deploy import check_node as cn
    for body in ("null", "[]", "3", '"x"'):
        report, run = _os_tools([("os_python.json", (0, body, ""))])
        finding = _find(report, "os_tools", "last os_python outcome")
        th.assert_true(finding and finding["status"] == cn.INFO and "unreadable" in finding["detail"],
                       f"{body}: {report.findings}")
        _no_fail_no_repair(report, run, f"record {body}")
