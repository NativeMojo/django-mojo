"""#13060: the shipped hosted client must hand back an MFA challenge without
storing a login, complete it through the TOTP verify/recover endpoints, and
never adopt tokens for an abandoned attempt.

Runs the real mojo-auth.js in a Node VM with fake transport and storage (the
hosted_group_payload pattern). Every response is synthetic; no network,
provider or real credential is used.
"""
import json
from pathlib import Path
import shutil
import subprocess

from testit import helpers as th

TESTIT_TIER = "bug"
ROOT = Path(__file__).resolve().parents[2]
OLD = {"access_token": "old-access", "refresh_token": "old-refresh", "token_type": "bearer"}
DEVICE = {"bouncer_token": "test-bouncer", "duid": "test-device"}


def _run(scenario):
    node = shutil.which("node")
    assert node, "Node.js is required for the hosted MFA client regression"
    result = subprocess.run(
        [node, str(Path(__file__).with_suffix(".js")),
         str(ROOT / "mojo/apps/account/static/account/mojo-auth.js"), scenario],
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _untouched(out, label):
    assert out["writes"] == [], f"{label}: a challenge must not write storage: {out['writes']}"
    assert out["stored"] == OLD, f"{label}: the earlier session must stay as it was: {out['stored']}"


@th.django_unit_test("#13060: OAuth MFA challenge is returned unsaved for every provider")
def test_oauth_challenge_all_providers(opts):
    for provider in ("google", "apple", "github", "microsoft"):
        out = _run(f"oauth-{provider}")
        assert out["error"] is None, f"{provider}: challenge must not be treated as a missing token: {out['error']}"
        assert out["result"]["mfa_required"] is True and out["result"]["mfa_token"] == "synthetic-mfa", out["result"]
        assert out["result"]["mfa_methods"] == ["totp"], out["result"]
        assert len(out["calls"]) == 1 and out["calls"][0]["url"].endswith(f"/api/auth/oauth/{provider}/complete"), out["calls"]
        _untouched(out, provider)


@th.django_unit_test("#13060: a bare (unwrapped) OAuth MFA challenge is returned unsaved")
def test_oauth_challenge_bare(opts):
    out = _run("oauth-bare")
    assert out["error"] is None and out["result"]["mfa_token"] == "synthetic-mfa", out
    _untouched(out, "bare")


@th.django_unit_test("#13060: password login MFA challenge is returned unsaved")
def test_password_challenge(opts):
    out = _run("login")
    assert out["error"] is None and out["result"]["mfa_required"] is True, out
    _untouched(out, "login")


@th.django_unit_test("#13060: failed envelopes are refused and store nothing")
def test_failed_envelopes(opts):
    for scenario in ("oauth-failed", "login-failed-envelope", "verify-failed-envelope", "verify-malformed", "verify-wrong",
                     "verify-object-token", "verify-blank-token", "verify-object-refresh", "verify-blank-refresh"):
        out = _run(scenario)
        assert out["error"], f"{scenario}: must reject, got {out['result']}"
        assert out["result"] is None, scenario
        _untouched(out, scenario)


@th.django_unit_test("#13060: an MFA challenge without TOTP is refused, not substituted")
def test_unsupported_method(opts):
    out = _run("oauth-unsupported")
    # The library hands the challenge back unchanged; the hosted page decides.
    assert out["error"] is None and out["result"]["mfa_methods"] == ["sms"], out
    _untouched(out, "unsupported")


@th.django_unit_test("#13060: OAuth email proof and normal sessions behave as before")
def test_oauth_unchanged_paths(opts):
    out = _run("oauth-email")
    assert out["error"] is None and out["result"]["email_verification_required"] is True, out
    _untouched(out, "email proof")
    out = _run("oauth-session")
    assert out["error"] is None, out
    assert out["stored"]["access_token"] == "new-access" and out["stored"]["refresh_token"] == "new-refresh", out


@th.django_unit_test("#13060: verifyTotp posts the challenge, code, group and device, then stores the login")
def test_verify_payload(opts):
    out = _run("verify")
    assert out["error"] is None, out
    assert len(out["calls"]) == 1, out["calls"]
    call = out["calls"][0]
    assert call["url"] == "https://auth.example.test/api/auth/totp/verify", call
    assert call["body"] == {"mfa_token": "synthetic-mfa", "code": "123456",
                            "group_uuid": "test-brand-13060", **DEVICE}, call
    assert out["stored"]["access_token"] == "new-access", out["stored"]
    assert out["stored"]["refresh_token"] == "new-refresh", out["stored"]
    out = _run("verify-plain")
    assert out["calls"][0]["body"] == {"mfa_token": "synthetic-mfa", "code": "123456", **DEVICE}, out["calls"]


@th.django_unit_test("#13060: recoverTotp posts the recovery code with the same challenge")
def test_recover_payload(opts):
    out = _run("recover")
    assert out["error"] is None, out
    call = out["calls"][0]
    assert call["url"] == "https://auth.example.test/api/auth/totp/recover", call
    assert call["body"] == {"mfa_token": "synthetic-mfa", "recovery_code": "abcd-efgh",
                            "group_uuid": "test-brand-13060", **DEVICE}, call
    assert out["stored"]["access_token"] == "new-access", out["stored"]


@th.django_unit_test("#13060: endpoint overrides apply to verify and recover")
def test_endpoint_overrides(opts):
    out = _run("verify-override")
    assert out["error"] is None, out
    assert [c["url"] for c in out["calls"]] == [
        "https://auth.example.test/custom/verify", "https://auth.example.test/custom/recover"], out["calls"]


@th.django_unit_test("#13060: a forced password change after MFA stays tokenless")
def test_verify_then_forced(opts):
    out = _run("verify-forced")
    assert out["error"] is None, out
    assert out["result"]["requires_password_change"] is True, out["result"]
    assert out["result"]["forced_password_token"] == "tp:synthetic", out["result"]
    _untouched(out, "forced")


@th.django_unit_test("#13060: an attempt aborted before sending makes no request")
def test_aborted_before_send(opts):
    out = _run("verify-aborted-before")
    assert out["error"], out
    assert out["calls"] == [], out["calls"]
    _untouched(out, "aborted")


@th.django_unit_test("#13060: a late answer for an abandoned attempt is never adopted")
def test_late_answers_not_adopted(opts):
    for kind in ("verify", "recover", "forced", "login", "oauth", "refresh"):
        out = _run(f"{kind}-held")
        assert len(out["calls"]) == 1, (kind, out["calls"])
        assert out["calls"][0]["signal"], f"{kind}: the signal must reach fetch"
        assert out["error"], f"{kind}: an abandoned attempt must reject, got {out['result']}"
        _untouched(out, kind)


@th.django_unit_test("#13060: a refresh answered with a challenge changes no stored session")
def test_refresh_challenge_unsaved(opts):
    for scenario, flag in (("refresh-mfa", "mfa_required"), ("refresh-forced", "requires_password_change")):
        out = _run(scenario)
        assert out["error"] is None and out["result"][flag] is True, out
        assert "access_token" not in out["result"], f"{scenario}: a challenge is not a session"
        _untouched(out, scenario)


@th.django_unit_test("#13060: an OAuth begin abandoned while in flight never navigates")
def test_begin_abort_never_navigates(opts):
    live = _run("begin-live")
    assert live["error"] is None and live["result"]["navigated"] == "https://provider.example.test/authorize", live
    assert live["result"]["provider"] == "google", f"the navigating begin stores its provider: {live}"
    out = _run("begin-aborted")
    assert out["error"], f"an aborted begin must reject: {out}"
    # Review 314884: an abandoned begin neither navigates nor claims the
    # stored provider the callback will complete with.
    assert out["calls"][-1] == {"navigated": "", "provider": None}, \
        f"an aborted begin must not navigate or store its provider: {out['calls']}"
    _untouched(out, "begin-aborted")
