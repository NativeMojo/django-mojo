#!/bin/bash
# Harness for the packaged mojo/deploy/provision/scripts/stage1.sh (maestro item 2170).
#
# WHAT THIS IS ACTUALLY GUARDING: the ORDER of stage 1's steps. Every one of
# them "works" in isolation and three of them are silently wrong in the wrong
# order —
#
#   * the version pin must run AFTER ec2_bootstrap.sh, or bootstrap's unpinned
#     `pip install django-mojo` overwrites it and the node runs a different
#     framework release than the CLI that provisioned it;
#   * var/profile must be written AFTER ec2_deploy.sh's ownership sweep and
#     BEFORE config_sync, whose CONFIG_SYNC_RESTART restart would otherwise
#     bring the app up on settings.local — where it serves happily and ignores
#     every endpoint that was just provisioned;
#   * the CloudWatch agent must be configured before that same restart, or the
#     first minutes of the app's life go unlogged.
#
# None of that is visible in a diff, so it is asserted here.
#
# The REAL packaged script runs, substituted through the CLI's own
# `storage.stage1_script()` — so the placeholder contract is exercised rather
# than reimplemented with sed. Every external command is stubbed onto PATH and
# logs to $CALLLOG; the tarball is a real gzip tarball unpacked by real tar,
# so "untar before bootstrap" is proven by ec2_bootstrap.sh existing to be run.
set -u

REPO="$(cd "$(dirname "$0")/../../.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

STUB="$TMP/stubs"
PAYLOAD="$TMP/payload"
PROJ="$TMP/proj"
CWETC="$TMP/cwetc"
OUT="$TMP/stage1.log"
export CALLLOG="$TMP/calls.log"

VERSION="9.9.9-test"

PY3="$REPO/.venv/bin/python3"
[ -x "$PY3" ] || PY3="$(command -v python3)"
export FRAMEWORK_REPO="$REPO"
export FRAMEWORK_PY3="$PY3"

PASS=0
FAIL=0

ok()   { PASS=$((PASS+1)); echo "  ok: $1"; }
fail() { FAIL=$((FAIL+1)); echo "  FAIL: $1"; }

assert_eq() { # actual expected label
    if [ "$1" = "$2" ]; then ok "$3"; else fail "$3 (got: '$1', want: '$2')"; fi
}
assert_has() { # file pattern label
    if grep -qF -- "$2" "$1" 2>/dev/null; then ok "$3"; else fail "$3 (no '$2' in $(basename "$1"))"; fi
}
assert_lacks() { # file pattern label
    if grep -qF -- "$2" "$1" 2>/dev/null; then fail "$3 ('$2' present in $(basename "$1"))"; else ok "$3"; fi
}
line_of() { grep -nF -- "$1" "$CALLLOG" 2>/dev/null | head -1 | cut -d: -f1; }
assert_before() { # earlier later label
    local a b
    a="$(line_of "$1")"; b="$(line_of "$2")"
    if [ -z "$a" ]; then fail "$3 ('$1' never ran)"; return; fi
    if [ -z "$b" ]; then fail "$3 ('$2' never ran)"; return; fi
    if [ "$a" -lt "$b" ]; then ok "$3"; else fail "$3 ('$1' at line $a, '$2' at line $b)"; fi
}

# ── the substituted script, and the names it must carry ──────────────────────

runpy() { env -u DJANGO_SETTINGS_MODULE PYTHONPATH="$REPO" "$PY3" "$@"; }

runpy - "$VERSION" > "$TMP/stage1.sh" <<'PY'
import sys
from mojo.deploy.provision import storage
sys.stdout.write(storage.stage1_script(sys.argv[1]))
PY
SHIPPED="$TMP/stage1.sh"

if [ ! -s "$SHIPPED" ]; then
    echo "FATAL: storage.stage1_script() produced nothing"
    exit 1
fi

# #14765: stage1 calls some tools by absolute path (the system Python, 3.9,
# dnf) and writes its pin marker under /run. A PATH stub never reaches those,
# so the harness runs a disposable copy with each one rewritten onto the stubs
# or a temp dir — after proving the shipped script names every one of them, so
# the rewrite is known to hit.
RUNDIR="$TMP/run/mojo-stage1"
export RUNDIR
for path in /usr/bin/python3.9 "/usr/bin/python3 " /usr/bin/dnf /run/mojo-stage1; do
    if ! grep -qF -- "$path" "$SHIPPED"; then
        echo "FATAL: the shipped stage1.sh no longer names $path; the harness rewrite would miss"
        exit 1
    fi
done
STAGE1="$TMP/stage1.run.sh"
sed -e "s|/usr/bin/python3\.9|$STUB/python3.9|g" \
    -e "s|/usr/bin/python3 |$STUB/python3 |g" \
    -e "s|/usr/bin/dnf|$STUB/dnf|g" \
    -e "s|/run/mojo-stage1|$RUNDIR|g" "$SHIPPED" > "$STAGE1"
for path in /usr/bin/python3 /usr/bin/dnf /run/mojo-stage1; do
    # The temp dir itself ends in /run/mojo-stage1; only other mentions count.
    if grep -F -- "$path" "$STAGE1" | grep -qvF -- "$RUNDIR"; then
        echo "FATAL: the harness copy still names $path"
        exit 1
    fi
done
# The packaged, unsubstituted script, with the same rewrites: step 0 runs
# before its version check, so it must never reach the real /run.
RAW="$TMP/stage1.raw.sh"
sed -e "s|/usr/bin/python3\.9|$STUB/python3.9|g" \
    -e "s|/usr/bin/python3 |$STUB/python3 |g" \
    -e "s|/usr/bin/dnf|$STUB/dnf|g" \
    -e "s|/run/mojo-stage1|$RUNDIR|g" "$REPO/mojo/deploy/provision/scripts/stage1.sh" > "$RAW"
if grep -F -- /run/mojo-stage1 "$RAW" | grep -qvF -- "$RUNDIR"; then
    echo "FATAL: the harness's unsubstituted copy still names /run/mojo-stage1"
    exit 1
fi
REAL_MV="$(command -v mv)"
REAL_CHMOD="$(command -v chmod)"
REAL_RM="$(command -v rm)"
export REAL_MV REAL_CHMOD REAL_RM

# The agent config the CLI would publish, plus the three log-group names it
# must carry — both derived from spec.names(), the same source
# observability.py creates the groups from and identity.py scopes the grant to.
mkdir -p "$PAYLOAD"
runpy - "$PAYLOAD" > "$TMP/names.env" <<'PY'
import os
import sys
from mojo.deploy.provision import spec as spec_module
from mojo.deploy.provision import storage

target = sys.argv[1]
topology = spec_module.build("demo", "prod", "us-west-2", preset="micro")
with open(os.path.join(target, "cloudwatch-agent.json"), "w") as handle:
    handle.write(storage.cloudwatch_agent_config(topology))

groups = spec_module.names(topology)["log_groups"]
print("NGINX_GROUP=%s" % groups["nginx"])
print("APP_GROUP=%s" % groups["app"])
print("INIT_GROUP=%s" % groups["cloud-init"])
PY
# shellcheck disable=SC1090
. "$TMP/names.env"

# ── the fake project tree, as a real tarball ─────────────────────────────────

setup_tree() {
    rm -rf "$TMP/fixture" "$PROJ" "$CWETC"
    [ -d "$TMP/run" ] && "$(command -v chmod)" -R u+w "$TMP/run"
    rm -rf "$TMP/run"
    mkdir -p "$TMP/fixture/aws" "$PROJ/var" "$CWETC"

    cat > "$TMP/fixture/aws/ec2_bootstrap.sh" <<'EOF'
#!/bin/bash
echo "CMD ec2_bootstrap.sh" >> "$CALLLOG"
echo "PROFILE_AT_BOOTSTRAP $(cat "$PROJ_PATH/var/profile" 2>/dev/null || echo none)" >> "$CALLLOG"
# What a converge polling mid-bootstrap would find under /run (315231 #1).
rm -rf "$CALLLOG.at_bootstrap"; mkdir -p "$CALLLOG.at_bootstrap"
for f in pinned run; do [ -f "$RUNDIR/$f" ] && cp "$RUNDIR/$f" "$CALLLOG.at_bootstrap/$f"; done
exit 0
EOF
    cat > "$TMP/fixture/aws/ec2_deploy.sh" <<'EOF'
#!/bin/bash
echo "CMD ec2_deploy.sh" >> "$CALLLOG"
echo "PROFILE_AT_EC2_DEPLOY $(cat "$PROJ_PATH/var/profile" 2>/dev/null || echo none)" >> "$CALLLOG"
EOF
    chmod +x "$TMP/fixture/aws/"*.sh
    tar -czf "$PAYLOAD/app.tar.gz" -C "$TMP/fixture" .

    cat > "$PROJ/var/bootstrap.conf" <<'EOF'
AWS_REGION=us-west-2
AWS_CONFIG_BUCKET=demo-prod-config
AWS_CONFIG_PREFIX=config/demo/prod
CONFIG_SYNC_OWNER=ec2-user:www
CONFIG_SYNC_RESTART=true
EOF
}

setup_stubs() {
    rm -rf "$STUB"
    mkdir -p "$STUB"
    : > "$CALLLOG"
    rm -f "$CALLLOG".fail_* "$CALLLOG.repair_rc" "$CALLLOG.framework_fail" "$CALLLOG.install_n"
    rm -rf "$CALLLOG.at_bootstrap" "$CALLLOG.snap" "$CALLLOG.snap_on"

    # The /run/mojo-stage1 directory (#14765): records its flags, and makes
    # the directory without a real chown. Its first call in a run is for the
    # run nonce, its second for the pin marker. $CALLLOG.fail_dir and
    # fail_write fail the marker's call (fail_write leaves the directory
    # unwritable, so the marker's temp file cannot be created);
    # $CALLLOG.fail_nonce_dir fails the nonce's call.
    # $CALLLOG.snap_on: copy what a poll would see under /run at each point
    # inside step 0 into $CALLLOG.snap/<n>-<point> (315327 tests).
    cat > "$STUB/snap" <<'EOF'
#!/bin/bash
[ -f "$CALLLOG.snap_on" ] || exit 0
n=$(( $(ls "$CALLLOG.snap" 2>/dev/null | wc -l) + 1 ))
d="$CALLLOG.snap/$(printf '%02d' "$n")-$1"
mkdir -p "$d"
for f in pinned run; do [ -f "$RUNDIR/$f" ] && cp "$RUNDIR/$f" "$d/$f"; done
exit 0
EOF
    cat > "$STUB/install" <<'EOF'
#!/bin/bash
"$(dirname "$0")/snap" before_install
echo "CMD install $*" >> "$CALLLOG"
n=$(( $(cat "$CALLLOG.install_n" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$CALLLOG.install_n"
if [ "$n" = 1 ]; then which=nonce_; else which=; fi
[ -f "$CALLLOG.fail_${which}dir" ] && exit 1
dir="${@: -1}"
mkdir -p "$dir" || exit 1
if [ -z "$which" ] && [ -f "$CALLLOG.fail_write" ]; then "$REAL_CHMOD" 0555 "$dir"; else "$REAL_CHMOD" 0755 "$dir"; fi
EOF
    # chmod and mv pass through, except for the marker (fail_chmod, fail_mv)
    # or the nonce (fail_nonce_chmod, fail_nonce_mv) when told to fail.
    cat > "$STUB/chmod" <<'EOF'
#!/bin/bash
case "$*" in
    *mojo-stage1/.pinned.*) [ -f "$CALLLOG.fail_chmod" ] && exit 1 ;;
    *mojo-stage1/.run.*) [ -f "$CALLLOG.fail_nonce_chmod" ] && exit 1 ;;
esac
exec "$REAL_CHMOD" "$@"
EOF
    cat > "$STUB/mv" <<'EOF'
#!/bin/bash
case "$*" in
    *mojo-stage1/pinned) echo "CMD mv $*" >> "$CALLLOG"; [ -f "$CALLLOG.fail_mv" ] && exit 1 ;;
    *mojo-stage1/run)
        echo "CMD mv $*" >> "$CALLLOG"
        "$(dirname "$0")/snap" before_run_rename
        [ -f "$CALLLOG.fail_nonce_mv" ] && exit 1
        "$REAL_MV" "$@"; rc=$?
        "$(dirname "$0")/snap" after_run_rename
        exit $rc ;;
esac
exec "$REAL_MV" "$@"
EOF
    # rm passes through; removing the published marker itself is logged, and
    # fails (leaving it in place) when told to (315158 #1).
    cat > "$STUB/rm" <<'EOF'
#!/bin/bash
case "$*" in *mojo-stage1/pinned)
    echo "CMD rm $*" >> "$CALLLOG"
    "$(dirname "$0")/snap" before_rm
    if [ -f "$CALLLOG.fail_rm" ]; then "$(dirname "$0")/snap" after_failed_rm; exit 1; fi
    "$REAL_RM" "$@"; rc=$?
    "$(dirname "$0")/snap" after_rm
    exit $rc ;;
esac
exec "$REAL_RM" "$@"
EOF
    # /usr/bin/python3.9, rewritten: runs the dnf it is handed.
    cat > "$STUB/python3.9" <<'EOF'
#!/bin/bash
echo "CMD python3.9 $*" >> "$CALLLOG"
case "${1:-}" in */dnf) script="$1"; shift; exec "$script" "$@" ;; esac
EOF

    # `aws s3 cp [--region R] <uri> <dest>` — serves whatever the CLI would
    # have published, by object name.
    cat > "$STUB/aws" <<EOF
#!/bin/bash
echo "CMD aws \$*" >> "\$CALLLOG"
dst="\${@: -1}"
src="\${@: -2:1}"
cp "$PAYLOAD/\$(basename "\$src")" "\$dst"
EOF

    cat > "$STUB/pip" <<'EOF'
#!/bin/bash
echo "CMD pip $*" >> "$CALLLOG"
case "$*" in
    *django-mojo==*)
        # $CALLLOG.framework_fail: the next N pin resolutions fail the way a
        # stale Simple index does; counts down per invocation.
        remaining="$(cat "$CALLLOG.framework_fail" 2>/dev/null || echo 0)"
        if [ "$remaining" -gt 0 ] 2>/dev/null; then
            echo "$((remaining - 1))" > "$CALLLOG.framework_fail"
            echo "ERROR: No matching distribution found for django-mojo" >&2
            exit 1
        fi
        ;;
esac
EOF

    # A successful install is what makes amazon-cloudwatch-agent-ctl appear —
    # which is exactly what the second run must then find and skip over.
    cat > "$STUB/dnf" <<EOF
#!/bin/bash
echo "CMD dnf \$*" >> "\$CALLLOG"
cat > "$STUB/amazon-cloudwatch-agent-ctl" <<'CTL'
#!/bin/bash
echo "CMD amazon-cloudwatch-agent-ctl \$*" >> "\$CALLLOG"
CTL
chmod +x "$STUB/amazon-cloudwatch-agent-ctl"
EOF

    cat > "$STUB/systemctl" <<'EOF'
#!/bin/bash
echo "CMD systemctl $*" >> "$CALLLOG"
EOF

    # config_sync must not actually run: it would want boto3, a bucket and a
    # network. Its INVOCATION, and where it falls in the order, is the subject.
    cat > "$STUB/python3" <<'EOF'
#!/bin/bash
echo "CMD python3 $*" >> "$CALLLOG"
case "$*" in
    -m\ mojo.deploy\ render\ *)
        env -u DJANGO_SETTINGS_MODULE PYTHONPATH="$FRAMEWORK_REPO" \
            "$FRAMEWORK_PY3" "$@"
        ;;
    *mojo.deploy.os_python\ repair*)
        exit "$(cat "$CALLLOG.repair_rc" 2>/dev/null || echo 0)"
        ;;
esac
EOF

    # chown to ec2-user:www cannot work in a temp dir as a normal user, and the
    # call itself is what the contract is about.
    cat > "$STUB/chown" <<'EOF'
#!/bin/bash
echo "CMD chown $*" >> "$CALLLOG"
EOF

    chmod +x "$STUB"/*
}

run_stage1() {
    ( env -u DJANGO_SETTINGS_MODULE \
        PATH="$STUB:$PATH" \
        PROJ_PATH="$PROJ" \
        BOOTSTRAP_CONF="$PROJ/var/bootstrap.conf" \
        STAGE1_LOG="$OUT" \
        CW_AGENT_ETC="$CWETC" \
        CALLLOG="$CALLLOG" \
        bash "$STAGE1" )
    return $?
}

# ── Group A: the script itself ───────────────────────────────────────────────

echo "stage1.sh: shape"
assert_has "$STAGE1" "set -euo pipefail" "runs under set -euo pipefail"
assert_lacks "$STAGE1" "@DJANGO_MOJO_VERSION@" "the version placeholder is substituted"
assert_has "$STAGE1" "DJANGO_MOJO_VERSION=\"${VERSION}\"" "the pin names the CLI's own version"

echo "stage1.sh: an unsubstituted copy refuses to run"
setup_tree
setup_stubs
( env -u DJANGO_SETTINGS_MODULE PATH="$STUB:$PATH" PROJ_PATH="$PROJ" \
    BOOTSTRAP_CONF="$PROJ/var/bootstrap.conf" STAGE1_LOG="$TMP/raw.log" \
    CW_AGENT_ETC="$CWETC" CALLLOG="$CALLLOG" \
    bash "$RAW" ); rc=$?
if [ "$rc" -ne 0 ]; then ok "the packaged (unsubstituted) script exits non-zero"; else fail "the packaged script ran with an unsubstituted version pin"; fi
assert_has "$TMP/raw.log" "never substituted" "and says why"
assert_lacks "$CALLLOG" "CMD pip" "nothing was installed on that path"

# ── Group B: the first run ───────────────────────────────────────────────────

echo "stage1.sh: first run"
setup_tree
setup_stubs
run_stage1; rc=$?
assert_eq "$rc" 0 "a clean first run exits 0"

assert_has "$CALLLOG" "app.tar.gz" "the application tarball is fetched"
if [ -f "$PROJ/aws/ec2_bootstrap.sh" ]; then ok "the tree is unpacked into PROJ_PATH"; else fail "the tree is unpacked into PROJ_PATH"; fi
assert_before "app.tar.gz" "CMD ec2_bootstrap.sh" "the tarball is unpacked BEFORE ec2_bootstrap.sh runs (it lives inside it)"
assert_before "CMD ec2_bootstrap.sh" "CMD pip install --upgrade django-mojo==${VERSION}" \
    "the version pin runs AFTER ec2_bootstrap.sh, so it overwrites the unpinned install"
RENDER_CALL="CMD python3 -m mojo.deploy render --dest $PROJ/var/deploy --project-path $PROJ --app-user ec2-user --web-user www --workers 4"
assert_before "CMD pip install --upgrade django-mojo==${VERSION}" "$RENDER_CALL" \
    "the JUST-PINNED framework renders its installed templates"
assert_before "$RENDER_CALL" "CMD ec2_deploy.sh" \
    "the rendered node contract exists before the project deploy converges systemd"
assert_has "$CALLLOG" "CMD pip install --upgrade django-mojo==${VERSION}" \
    "the provisioning pin targets the exact resolved version"
assert_has "$CALLLOG" "$RENDER_CALL" \
    "stage 1 materializes the installed framework templates into var/deploy"
assert_has "$PROJ/var/deploy/systemd/mojo-asgi.service" "User=www" \
    "the fresh node has a rendered ASGI unit"
assert_has "$PROJ/var/deploy/systemd/config-sync.service" "mojo.deploy.config_sync" \
    "the fresh node has a rendered config-sync unit"
assert_lacks "$PROJ/var/deploy/systemd/mojo-asgi.service" "@PROJ_PATH@" \
    "no template placeholder survives first-boot materialization"

echo "stage1.sh: a stale catalog is retried through the caches, then converges"
setup_tree
setup_stubs
echo 1 > "$CALLLOG.framework_fail"
( env -u DJANGO_SETTINGS_MODULE \
    PATH="$STUB:$PATH" \
    PROJ_PATH="$PROJ" \
    BOOTSTRAP_CONF="$PROJ/var/bootstrap.conf" \
    STAGE1_LOG="$OUT" \
    CW_AGENT_ETC="$CWETC" \
    CALLLOG="$CALLLOG" \
    DJANGO_MOJO_RETRY_DELAY=0 \
    bash "$STAGE1" ); rc=$?
assert_eq "$rc" 0 "a stale-then-fresh catalog still provisions"
assert_has "$CALLLOG" "CMD pip install --no-cache-dir --upgrade django-mojo==${VERSION}" \
    "the retry bypasses every pip cache"

echo "stage1.sh: var/profile"
assert_eq "$(cat "$PROJ/var/profile" 2>/dev/null)" "prod" "var/profile contains exactly 'prod'"
# GNU stat first: on Linux `stat -f` is filesystem status and exits 0, so the
# BSD form must be the fallback, not the first try.
assert_eq "$(stat -c '%a' "$PROJ/var/profile" 2>/dev/null || stat -f '%Lp' "$PROJ/var/profile" 2>/dev/null)" \
    "640" "var/profile is mode 640"
assert_has "$CALLLOG" "CMD chown ec2-user:www $PROJ/var/profile" "var/profile is chowned ec2-user:www"
assert_before "CMD ec2_deploy.sh" "CMD chown ec2-user:www $PROJ/var/profile" \
    "the profile is written AFTER ec2_deploy.sh (whose var sweep would otherwise be the last word)"
# #9315: ec2_deploy.sh starts the config-sync timer and installs the jobs cron,
# so the profile must already read prod while it runs, not only after it.
assert_has "$CALLLOG" "PROFILE_AT_EC2_DEPLOY prod" \
    "var/profile already reads prod while ec2_deploy.sh runs (#9315)"
# ec2_bootstrap.sh enables crond with a per-minute bin/cron.py, which imports
# settings: the profile must be down before bootstrap, right after the untar.
assert_has "$CALLLOG" "PROFILE_AT_BOOTSTRAP prod" \
    "var/profile already reads prod while ec2_bootstrap.sh runs (#9315 Part A)"
assert_before "CMD chown ec2-user:www $PROJ/var/profile" "CMD python3 -m mojo.deploy.config_sync" \
    "the profile exists BEFORE config_sync, whose restart would otherwise boot settings.local"

echo "stage1.sh: the CloudWatch agent"
assert_has "$CALLLOG" "CMD dnf install -y amazon-cloudwatch-agent" "the agent is installed when absent"
assert_has "$CWETC/amazon-cloudwatch-agent.json" "$NGINX_GROUP" "the agent config names the nginx log group"
assert_has "$CWETC/amazon-cloudwatch-agent.json" "$APP_GROUP" "the agent config names the app log group"
assert_has "$CWETC/amazon-cloudwatch-agent.json" "$INIT_GROUP" "the agent config names the cloud-init log group"
assert_has "$CWETC/amazon-cloudwatch-agent.json" "/opt/api/var/logs/" "the agent collects the app's logit output directory"
assert_has "$CWETC/amazon-cloudwatch-agent.json" "/var/log/cloud-init-output.log" "the agent collects cloud-init's output"
assert_lacks "$CWETC/amazon-cloudwatch-agent.json" "@LOG_GROUP" "no placeholder survives into the node's copy"
assert_before "CMD systemctl enable --now amazon-cloudwatch-agent" "CMD python3 -m mojo.deploy.config_sync" \
    "the agent is enabled BEFORE the config_sync restart, so the app's first minutes are logged"

echo "stage1.sh: config_sync is last"
assert_has "$CALLLOG" "CMD python3 -m mojo.deploy.config_sync --config $PROJ/var/bootstrap.conf" \
    "config_sync runs against the bootstrap config stage 0 wrote"
if tail -n 1 "$CALLLOG" | grep -qF "CMD python3 -m mojo.deploy.config_sync"; then
    ok "config_sync is the LAST command stage 1 runs"
else
    fail "config_sync is the LAST command stage 1 runs (last was: $(tail -n 1 "$CALLLOG"))"
fi

# ── Group C: the re-run ──────────────────────────────────────────────────────

echo "stage1.sh: re-run is idempotent"
: > "$CALLLOG"
run_stage1; rc=$?
assert_eq "$rc" 0 "a second run over a converged node exits 0"
assert_lacks "$CALLLOG" "CMD dnf install" "an already-installed CloudWatch agent is not re-installed"
assert_has "$CALLLOG" "CMD systemctl enable --now amazon-cloudwatch-agent" "but it is still converged and enabled"
assert_eq "$(cat "$PROJ/var/profile" 2>/dev/null)" "prod" "var/profile still reads prod"
assert_has "$CALLLOG" "CMD python3 -m mojo.deploy.config_sync" "config_sync runs again"

echo "stage1.sh: a missing bootstrap.conf is fatal, not silent"
setup_stubs
rm -f "$PROJ/var/bootstrap.conf"
run_stage1; rc=$?
if [ "$rc" -ne 0 ]; then ok "no bootstrap.conf exits non-zero"; else fail "no bootstrap.conf was tolerated"; fi
assert_lacks "$CALLLOG" "CMD pip" "and nothing was installed"

echo "stage1.sh: a failing config_sync does not fail first boot"
# On a fresh account the node always boots before `configure` has published
# django.conf, so config_sync 404s. That must be a warning, never a cloud-init
# failure — the live MojoLand run proved every first boot dies here otherwise.
setup_tree
setup_stubs
cat > "$STUB/python3" <<'EOF'
#!/bin/bash
echo "CMD python3 $*" >> "$CALLLOG"
case "$*" in
    -m\ mojo.deploy\ render\ *)
        env -u DJANGO_SETTINGS_MODULE PYTHONPATH="$FRAMEWORK_REPO" \
            "$FRAMEWORK_PY3" "$@"
        ;;
    *config_sync*) exit 1 ;;
esac
EOF
chmod +x "$STUB/python3"
run_stage1; rc=$?
assert_eq "$rc" 0 "an unpublished django.conf must not fail stage 1"
assert_has "$CALLLOG" "CMD python3 -m mojo.deploy.config_sync" "config_sync was still attempted"
assert_has "$OUT" "not published yet" "and the log says why it went on without it"

# ── Group D: the OS Python repair and the boot pin marker (#14765) ───────────

REPAIR_CALL="CMD python3 -E -P -s -m mojo.deploy.os_python repair --no-reload --json"
CLEAR_CALL="CMD rm -f $RUNDIR/pinned"
CLEAR_WARN="could not remove the previous boot pin marker"
OLD_PIN="1.40.2"
OLD_NONCE="0123456789abcdef0123456789abcdef"
# The previous run's marker and nonce, as a run of this stage1 leaves them.
seed_old_marker() {
    mkdir -p "$RUNDIR" && printf '%s\n%s\n' "$OLD_PIN" "$OLD_NONCE" > "$RUNDIR/pinned" \
        && echo "$OLD_NONCE" > "$RUNDIR/run"
}
MARKER_WARN="could not publish the boot pin marker"
NONCE_WARN="could not write this run's nonce"
INSTALL_CALL="CMD install -d -m 0755 -o root -g root $RUNDIR"
MARKER_MV="CMD mv -f $RUNDIR/.pinned."
NONCE_MV="CMD mv -f $RUNDIR/.run."
marker_version() { sed -n 1p "$RUNDIR/pinned" 2>/dev/null; }
marker_nonce() { sed -n 2p "$RUNDIR/pinned" 2>/dev/null; }
run_nonce() { cat "$RUNDIR/run" 2>/dev/null; }

# remote.wait_for_cloud_init against the /run files in $1, as a converge would
# see them over SSH, with $2 (default: the previous release, $OLD_PIN) installed and
# cloud-init failing with the known error. Prints the number of repairs.
remote_repairs() {
    runpy - "$1" "${2:-$OLD_PIN}" <<'PY'
import os
import sys
from mojo.deploy.provision import remote

snap, installed = sys.argv[1], sys.argv[2]
SIG = (1, "", "importlib.metadata.PackageNotFoundError: "
              "No package metadata was found for cloud-init")
calls = []
now = [0.0]


def local(path):
    return os.path.join(snap, os.path.basename(path))


def run(cmd, timeout=900):
    calls.append(cmd)
    now[0] += 1
    if cmd == "cloud-init status --wait":
        return SIG
    if cmd.startswith("sudo test -O "):
        paths = [w for w in cmd.split() if w.startswith("/run/")]
        return (0, "", "") if all(os.path.isfile(local(p)) for p in paths) else (1, "", "")
    if cmd.startswith("sudo cat "):
        out, rc = "", 0
        for path in cmd.split()[2:]:
            if os.path.isfile(local(path)):
                out += open(local(path)).read()
            else:
                rc = 1
        return rc, out, ""
    if " -c " in cmd and "importlib.metadata" in cmd:
        return 0, installed, ""
    if "os_python repair" in cmd:
        return 0, '{"outcome": "repaired"}', ""
    return 0, "", ""


def sleeper(seconds):
    now[0] += seconds


remote.wait_for_cloud_init(run, "node-1", [], sleeper=sleeper, clock=lambda: now[0])
print(sum(1 for c in calls if "os_python repair" in c))
PY
}

echo "stage1.sh: the shipped script"
assert_has "$SHIPPED" "/usr/bin/python3 -E -P -s -m mojo.deploy.os_python repair --no-reload --json || warn" \
    "the repair is warn-only and never reloads systemd mid-boot"
assert_has "$SHIPPED" "publish_pin_marker || warn" "the marker publication is guarded as one call"

echo "stage1.sh: first boot publishes this boot's pin, then repairs, then renders"
setup_tree
setup_stubs
run_stage1; rc=$?
assert_eq "$rc" 0 "a clean first run exits 0"
assert_has "$CALLLOG" "$INSTALL_CALL" "the marker directory is root-owned, mode 0755"
assert_eq "$(marker_version)" "$VERSION" "the marker holds apply's stamped pin"
if [[ "$(run_nonce)" =~ ^[0-9a-f]{32}$ ]]; then ok "this run's nonce is 32 hex digits"; else fail "bad run nonce: '$(run_nonce)'"; fi
assert_eq "$(marker_nonce)" "$(run_nonce)" "the marker carries this run's nonce"
assert_eq "$(wc -l < "$RUNDIR/pinned" | tr -d ' ')" "2" "the marker is exactly version and nonce"
assert_eq "$(stat -c '%a' "$RUNDIR/pinned" 2>/dev/null || stat -f '%Lp' "$RUNDIR/pinned" 2>/dev/null)" \
    "644" "the marker is mode 0644"
assert_eq "$(stat -c '%a' "$RUNDIR/run" 2>/dev/null || stat -f '%Lp' "$RUNDIR/run" 2>/dev/null)" \
    "644" "the nonce file is mode 0644"
assert_eq "$(ls -A "$RUNDIR" | tr '\n' ' ')" "pinned run " "no temporary file is left beside them"
assert_before "$NONCE_MV" "CMD aws " "the nonce is written before anything is fetched"
assert_before "$NONCE_MV" "$CLEAR_CALL" "the nonce is written before the old marker is removed (315327 #2)"
assert_before "$NONCE_MV" "CMD ec2_bootstrap.sh" "and before bootstrap"
assert_eq "$(ls -A "$CALLLOG.at_bootstrap" | tr '\n' ' ')" "run " "during bootstrap there is a nonce and no marker"
assert_eq "$(remote_repairs "$CALLLOG.at_bootstrap")" "0" "a converge during bootstrap is not ready"
assert_eq "$(remote_repairs "$RUNDIR" "$VERSION")" "1" "after publication, with the pin installed, it is ready for exactly one repair (control)"
first_nonce="$(run_nonce)"
assert_before "CMD pip install --upgrade django-mojo==${VERSION}" "$MARKER_MV" \
    "the marker is written only after the pin succeeded"
assert_before "$MARKER_MV" "$REPAIR_CALL" "the repair runs after the marker step"
assert_before "$REPAIR_CALL" "$RENDER_CALL" "and before the contract render"
assert_before "CMD ec2_bootstrap.sh" "$REPAIR_CALL" "and never before bootstrap"
assert_lacks "$OUT" "$MARKER_WARN" "no marker warning on a clean run"

echo "stage1.sh: an existing marker is replaced"
echo "0.0.1-old" > "$RUNDIR/pinned"
setup_stubs
run_stage1; rc=$?
assert_eq "$rc" 0 "a re-run exits 0"
assert_eq "$(marker_version)" "$VERSION" "the old marker is replaced"
if [ "$(run_nonce)" != "$first_nonce" ]; then ok "each run writes a fresh nonce"; else fail "the nonce was reused: $first_nonce"; fi
assert_eq "$(marker_nonce)" "$(run_nonce)" "and the marker carries the new one"

echo "stage1.sh: a rerun clears the previous marker before bootstrap (315158 #1)"
setup_tree
setup_stubs
seed_old_marker
run_stage1; rc=$?
assert_eq "$rc" 0 "a re-run exits 0"
assert_before "$CLEAR_CALL" "CMD ec2_bootstrap.sh" "the old marker is removed before bootstrap"
assert_before "$CLEAR_CALL" "CMD pip install --upgrade django-mojo==${VERSION}" "and before the pin"
assert_eq "$(marker_version)" "$VERSION" "then this run's pin is published"

echo "stage1.sh: a marker that cannot be removed is never refreshed (315158 #1)"
setup_tree
setup_stubs
seed_old_marker
: > "$OUT"
touch "$CALLLOG.fail_rm"
run_stage1; rc=$?
assert_eq "$rc" 0 "a failed removal never fails stage 1"
assert_eq "$(grep -cF -- "$CLEAR_WARN" "$OUT")" "1" "it warns once"
assert_lacks "$CALLLOG" "$MARKER_MV" "no new marker is published this run"
assert_eq "$(marker_version)" "$OLD_PIN" "the old marker is still there"
if [ "$(run_nonce)" != "$OLD_NONCE" ] && [ -n "$(run_nonce)" ]; then ok "but this run's nonce replaced the old one"; else fail "the old nonce survived: $(run_nonce)"; fi
assert_eq "$(remote_repairs "$CALLLOG.at_bootstrap")" "0" \
    "Brenda's overlap: a converge during bootstrap does not repair from the old marker (315231 #1)"
assert_eq "$(remote_repairs "$RUNDIR")" "0" "nor after stage 1 finishes"
assert_has "$OUT" "remote cloud-init recovery stays off" "and says remote recovery is off"
assert_has "$CALLLOG" "$REPAIR_CALL" "the repair is still reached"
assert_has "$CALLLOG" "$RENDER_CALL" "the render is still reached"

echo "stage1.sh: a failed pin is still fatal and publishes nothing"
setup_tree
setup_stubs
seed_old_marker
echo 99 > "$CALLLOG.framework_fail"
( env -u DJANGO_SETTINGS_MODULE PATH="$STUB:$PATH" PROJ_PATH="$PROJ" \
    BOOTSTRAP_CONF="$PROJ/var/bootstrap.conf" STAGE1_LOG="$OUT" \
    CW_AGENT_ETC="$CWETC" CALLLOG="$CALLLOG" \
    DJANGO_MOJO_RETRIES=1 DJANGO_MOJO_RETRY_DELAY=0 bash "$STAGE1" ); rc=$?
if [ "$rc" -ne 0 ]; then ok "a pin that never resolves exits non-zero"; else fail "a failed pin was tolerated"; fi
if [ -e "$RUNDIR/pinned" ]; then fail "a marker survived a failed pin: $(cat "$RUNDIR/pinned")"; else ok "no marker after a failed pin, not even the previous run's"; fi
assert_lacks "$CALLLOG" "$MARKER_MV" "the marker step never started"
assert_eq "$(remote_repairs "$RUNDIR")" "0" "a converge after the failed pin is not ready"
assert_lacks "$CALLLOG" "mojo.deploy.os_python" "and no repair ran"

for step in dir write chmod mv; do
    echo "stage1.sh: a failing marker step ($step) warns once and boot goes on"
    setup_tree
    setup_stubs
    seed_old_marker
    : > "$OUT"
    touch "$CALLLOG.fail_$step"
    run_stage1; rc=$?
    assert_eq "$rc" 0 "$step: the marker step never fails stage 1"
    assert_eq "$(grep -cF -- "$MARKER_WARN" "$OUT")" "1" "$step: exactly one warning"
    if [ -e "$RUNDIR/pinned" ]; then fail "$step: a marker remains: $(cat "$RUNDIR/pinned")"; else ok "$step: no marker, not even the previous run's"; fi
    leftovers="$(ls -A "$RUNDIR" 2>/dev/null | grep -vx run | tr '\n' ' ')"
    assert_eq "$leftovers" "" "$step: no partial or temporary marker left"
    assert_has "$CALLLOG" "$REPAIR_CALL" "$step: the repair is still reached"
    assert_has "$CALLLOG" "$RENDER_CALL" "$step: the render is still reached"
done

for step in nonce_dir nonce_chmod nonce_mv; do
    echo "stage1.sh: a failing nonce step ($step) publishes no marker and boot goes on (315237 #1)"
    setup_tree
    setup_stubs
    seed_old_marker
    : > "$OUT"
    touch "$CALLLOG.fail_$step"
    run_stage1; rc=$?
    assert_eq "$rc" 0 "$step: the nonce step never fails stage 1"
    assert_eq "$(grep -cF -- "$NONCE_WARN" "$OUT")" "1" "$step: exactly one warning"
    assert_lacks "$CALLLOG" "$MARKER_MV" "$step: no marker is published"
    if [ -e "$RUNDIR/pinned" ]; then fail "$step: a marker remains: $(cat "$RUNDIR/pinned")"; else ok "$step: the old marker was removed and none replaced it"; fi
    leftovers="$(ls -A "$RUNDIR" 2>/dev/null | grep -vx run | tr '\n' ' ')"
    assert_eq "$leftovers" "" "$step: no temporary file left"
    assert_eq "$(remote_repairs "$CALLLOG.at_bootstrap")" "0" "$step: not ready during bootstrap"
    assert_eq "$(remote_repairs "$RUNDIR")" "0" "$step: not ready after stage 1"
    assert_has "$CALLLOG" "$REPAIR_CALL" "$step: the local repair is still reached"
    assert_has "$CALLLOG" "$RENDER_CALL" "$step: the render is still reached"
done

echo "stage1.sh: an early exit after the nonce leaves the old marker unmatched (315237 #1)"
setup_tree
setup_stubs
seed_old_marker
touch "$CALLLOG.fail_rm"
rm -f "$PAYLOAD/app.tar.gz"
run_stage1; rc=$?
if [ "$rc" -ne 0 ]; then ok "a missing archive exits non-zero"; else fail "a missing archive was tolerated"; fi
assert_lacks "$CALLLOG" "CMD ec2_bootstrap.sh" "it exited before bootstrap"
assert_eq "$(marker_version)" "$OLD_PIN" "the old marker is still there"
if [ -n "$(run_nonce)" ] && [ "$(run_nonce)" != "$(marker_nonce)" ]; then ok "the nonce already changed"; else fail "the nonce still matches the old marker"; fi
assert_eq "$(remote_repairs "$RUNDIR")" "0" "a converge after the early exit is not ready"

echo "stage1.sh: the accepted double fault (removal and nonce write both fail)"
setup_tree
setup_stubs
seed_old_marker
touch "$CALLLOG.fail_rm" "$CALLLOG.fail_nonce_mv"
run_stage1; rc=$?
assert_eq "$rc" 0 "stage 1 still finishes"
assert_eq "$(run_nonce)" "$OLD_NONCE" "both old files remain, so the old pin still matches (documented gap)"
assert_has "$SHIPPED" "double fault" "the gap is documented in stage1.sh"

# converge_node against the /run files in $1 with $2 installed (default the
# previous release) and cloud-init failing with the known error; the second
# wait exits $3 (default 0). Like build_runner, it strips stdout. Prints
# "<repairs> <syncs>".
remote_converge() {
    runpy - "$1" "${2:-$OLD_PIN}" "${3:-0}" <<'PY'
import os
import sys
from mojo.deploy.provision import remote

snap, installed, second_rc = sys.argv[1], sys.argv[2], int(sys.argv[3])
calls = []
now = [0.0]


def local(path):
    return os.path.join(snap, os.path.basename(path))


def run(cmd, timeout=900):
    calls.append(cmd)
    now[0] += 1
    if cmd == "cloud-init status --wait":
        return 1, "", ("importlib.metadata.PackageNotFoundError: "
                       "No package metadata was found for cloud-init")
    if cmd == "/usr/local/bin/cloud-init status --wait":
        return second_rc, "", ""
    if cmd.startswith("sudo test -O "):
        paths = [w for w in cmd.split() if w.startswith("/run/")]
        return (0, "", "") if all(os.path.isfile(local(p)) for p in paths) else (1, "", "")
    if cmd.startswith("sudo cat "):
        out, rc = "", 0
        for path in cmd.split()[2:]:
            if os.path.isfile(local(path)):
                out += open(local(path)).read()
            else:
                rc = 1
        return rc, out.strip(), ""
    if " -c " in cmd and "importlib.metadata" in cmd:
        return 0, installed, ""
    if "os_python repair" in cmd:
        return 0, '{"outcome": "repaired"}', ""
    return 0, "", ""


def sleeper(seconds):
    now[0] += seconds


remote.converge_node("node-1", runner=run, sleeper=sleeper, clock=lambda: now[0])
print(sum(1 for c in calls if "os_python repair" in c), sum(1 for c in calls if "config_sync" in c))
PY
}

echo "stage1.sh: nothing runs before step 0 (315327 #1)"
s0_line() { grep -nF -- "$1" "$SHIPPED" | head -1 | cut -d: -f1; }
SET_LINE="$(s0_line "set -euo pipefail")"
S0_LINE="$(s0_line "# ── 0. ")"
END_LINE="$(s0_line "# ── end of step 0")"
if [ -n "$SET_LINE" ] && [ -n "$S0_LINE" ] && [ -n "$END_LINE" ]; then
    between="$(sed -n "$((SET_LINE + 1)),$((S0_LINE - 1))p" "$SHIPPED" | grep -v '^[[:space:]]*$' | grep -v '^[[:space:]]*#')"
    assert_eq "$between" "" "only blank lines and comments sit between set -euo pipefail and step 0"
    NONCE_LINE="$(s0_line "write_run_nonce || step0_warn")"
    RM_LINE="$(s0_line "clear_pin_marker || {")"
    if [ -n "$NONCE_LINE" ] && [ -n "$RM_LINE" ] && [ "$NONCE_LINE" -lt "$RM_LINE" ]; then
        ok "step 0 writes the nonce before it removes the marker"
    else
        fail "step 0 does not write the nonce before it removes the marker"
    fi
    for later in 'PROJ_PATH="${PROJ_PATH' 'exec >> "$STAGE1_LOG"' "trap 'die" 'case "$DJANGO_MOJO_VERSION"' 'DJANGO_MOJO_VERSION="'; do
        l="$(s0_line "$later")"
        if [ -n "$l" ] && [ "$END_LINE" -lt "$l" ]; then ok "step 0 ends before: $later"; else fail "step 0 does not come before: $later"; fi
    done
    body="$(sed -n "$((S0_LINE + 1)),$((END_LINE - 1))p" "$SHIPPED" | grep -v '^[[:space:]]*#')"
    if grep -qE '(^|[^_[:alnum:]])(log|warn|die) ' <<< "$body"; then fail "step 0 calls the log helpers"; else ok "step 0 never calls log, warn or die"; fi
else
    fail "step 0 is not delimited (set: '$SET_LINE', start: '$S0_LINE', end: '$END_LINE')"
fi

for case_name in log_dir log_dir_failed_rm unsubstituted; do
    echo "stage1.sh: an exit before the log is open leaves no old pin trusted ($case_name, 315313 #1)"
    setup_tree
    setup_stubs
    seed_old_marker
    log_target="$OUT"; script="$STAGE1"
    case "$case_name" in
        log_dir) mkdir -p "$TMP/logdir"; log_target="$TMP/logdir" ;;
        log_dir_failed_rm) mkdir -p "$TMP/logdir"; log_target="$TMP/logdir"; touch "$CALLLOG.fail_rm" ;;
        unsubstituted) script="$RAW"; log_target="$TMP/raw.log" ;;
    esac
    ( env -u DJANGO_SETTINGS_MODULE PATH="$STUB:$PATH" PROJ_PATH="$PROJ" \
        BOOTSTRAP_CONF="$PROJ/var/bootstrap.conf" STAGE1_LOG="$log_target" \
        CW_AGENT_ETC="$CWETC" CALLLOG="$CALLLOG" bash "$script" ) 2>/dev/null; rc=$?
    if [ "$rc" -ne 0 ]; then ok "$case_name: stage 1 exits non-zero"; else fail "$case_name: stage 1 exited 0"; fi
    assert_lacks "$CALLLOG" "CMD pip" "$case_name: it exited before any install"
    assert_lacks "$CALLLOG" "CMD aws " "$case_name: and before any fetch"
    if [ -n "$(run_nonce)" ] && [ "$(run_nonce)" != "$OLD_NONCE" ]; then ok "$case_name: the nonce was already replaced"; else fail "$case_name: the old nonce survived: $(run_nonce)"; fi
    assert_eq "$(remote_converge "$RUNDIR" "$OLD_PIN" 0)" "0 0" "$case_name: zero repairs and zero syncs when the retry would pass"
    assert_eq "$(remote_converge "$RUNDIR" "$OLD_PIN" 1)" "0 0" "$case_name: zero repairs and zero syncs when the retry would fail"
done

echo "stage1.sh: a failed removal is never ready at any point inside step 0 (315327 #2)"
setup_tree
setup_stubs
seed_old_marker
touch "$CALLLOG.fail_rm" "$CALLLOG.snap_on"
run_stage1 2>/dev/null; rc=$?
rm -f "$CALLLOG.snap_on"
assert_eq "$rc" 0 "a failed removal never fails stage 1"
points="$(ls "$CALLLOG.snap" 2>/dev/null | sed 's/^[0-9]*-//' | tr '\n' ' ')"
case "$points" in
    *before_run_rename\ after_run_rename*after_failed_rm*) ok "snapshots straddle the run-file rename and the failed removal: $points" ;;
    *) fail "snapshots do not straddle the rename and the removal: '$points'" ;;
esac
seen_after=0
for snap in "$CALLLOG.snap"/*; do
    [ -d "$snap" ] || continue
    point="${snap##*/}"; point="${point#[0-9][0-9]-}"
    case "$point" in
        before_install|before_run_rename)
            # The accepted window: nothing has changed yet, so this is exactly
            # what a poll just before stage1 started would see.
            if [ "$seen_after" = 0 ] && [ "$(cat "$snap/pinned" 2>/dev/null)" = "$(printf '%s\n%s' "$OLD_PIN" "$OLD_NONCE")" ] \
                    && [ "$(cat "$snap/run" 2>/dev/null)" = "$OLD_NONCE" ]; then
                ok "$point: unchanged from before the run (the documented window)"
            else
                fail "$point: something changed before the rename"
            fi ;;
        *)
            seen_after=1
            assert_eq "$(remote_converge "$snap" "$OLD_PIN" 0)" "0 0" "$point: zero repairs and zero syncs" ;;
    esac
done
# A poll that read pinned before the rename and run after it (remote.py reads
# pinned first): never ready.
mixed="$TMP/mixed"; rm -rf "$mixed"; mkdir -p "$mixed"
before="$(ls -d "$CALLLOG.snap"/*-before_run_rename 2>/dev/null | head -1)"
after="$(ls -d "$CALLLOG.snap"/*-after_run_rename 2>/dev/null | head -1)"
if [ -n "$before" ] && [ -n "$after" ]; then
    cp "$before/pinned" "$mixed/pinned"; cp "$after/run" "$mixed/run"
    assert_eq "$(remote_converge "$mixed" "$OLD_PIN" 0)" "0 0" "pinned read before the rename, run after it: zero repairs, zero syncs"
else
    fail "no snapshots around the run-file rename"
fi
assert_has "$SHIPPED" "the window before this step's rename lands" "the remaining window is documented in stage1.sh"

echo "stage1.sh: a failed repair warns and boot goes on"
setup_tree
setup_stubs
: > "$OUT"
echo 3 > "$CALLLOG.repair_rc"
run_stage1; rc=$?
assert_eq "$rc" 0 "a refused repair never fails stage 1"
assert_has "$OUT" "OS Python repair did not complete" "the log says so"
assert_has "$OUT" "python3 -E -P -s -m mojo.deploy.os_python check" "and names the documented check command"
assert_has "$CALLLOG" "$RENDER_CALL" "the render still runs"

echo "stage1.sh: dnf runs under Python 3.9 when it is present"
setup_tree
setup_stubs
run_stage1; rc=$?
assert_has "$CALLLOG" "CMD python3.9 $STUB/dnf install -y amazon-cloudwatch-agent" \
    "the CloudWatch install calls dnf through /usr/bin/python3.9"
setup_tree
setup_stubs
rm -f "$STUB/python3.9"
run_stage1; rc=$?
assert_eq "$rc" 0 "without Python 3.9 stage 1 still runs"
assert_lacks "$CALLLOG" "CMD python3.9" "and dnf is called directly"
assert_has "$CALLLOG" "CMD dnf install -y amazon-cloudwatch-agent" "the plain dnf install still happens"

# ── result ───────────────────────────────────────────────────────────────────

echo
echo "test_stage1_sh: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
