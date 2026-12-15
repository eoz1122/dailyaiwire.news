import os
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SCRIPT = ROOT / "deploy_to_vps.sh"


def test_deploy_script_exposes_fetcher_restart_option_only():
    result = subprocess.run(
        ["bash", str(DEPLOY_SCRIPT), "--help"],
        capture_output=True,
        check=True,
        text=True,
    )

    assert "--with-fetcher" in result.stdout
    assert "--with-scheduler" not in result.stdout
    assert "tweet_scheduler" not in result.stdout


def test_deploy_script_restarts_web_service_through_systemd():
    script = DEPLOY_SCRIPT.read_text()

    assert 'SYSTEMCTL_BIN="${SYSTEMCTL_BIN:-/usr/bin/systemctl}"' in script
    assert 'WEB_SERVICE="${WEB_SERVICE:-dailyaiwire-web.service}"' in script
    assert 'run_systemctl restart "$WEB_SERVICE"' in script
    assert 'run_systemctl status "$WEB_SERVICE"' in script


def test_deploy_script_keeps_fetcher_restart_explicit():
    script = DEPLOY_SCRIPT.read_text()

    assert "FETCHER_CHANGED=0" in script
    assert 'RESTART_FETCHER" -eq 1' in script
    assert "rerun with --with-fetcher" in script


@pytest.mark.parametrize("changed", [
    "fetcher/__init__.py", "services/indexing_promotions.py", "services/indexability.py",
])
def test_promotion_deploy_requires_explicit_fetcher_on_rollout_and_rollback(tmp_path, changed):
    """Local Git only; service, wheel and health commands are all stubs."""
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q", "-b", "main")
    (tmp_path / "requirements.txt").write_text("soupsieve==4.1.3\n")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/install_r12_wheel.py").write_text("# synthetic\n")
    path = tmp_path / changed
    path.parent.mkdir()
    for version in ("before", "after"):
        path.write_text(version)
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", version)
    target, baseline = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^")
    git("branch", "-m", "candidate")
    git("switch", "-q", "-c", "main", baseline)

    bins = tmp_path / "venv/bin"
    bins.mkdir(parents=True)
    for name, body in {"python3": "cat >/dev/null", "systemctl": "exit 0",
                       "sudo": "exit 0", "supervisorctl": "exit 0", "curl": "echo OK"}.items():
        stub = bins / name
        stub.write_text("#!/bin/sh\n" + body + "\n")
        stub.chmod(0o755)
    env = dict(os.environ, REMOTE=".", SYSTEMCTL_BIN=str(bins / "systemctl"),
               SUDO_BIN=str(bins / "sudo"), SUPERVISORCTL_BIN=str(bins / "supervisorctl"),
               PATH=f"{bins}:{os.environ['PATH']}")

    def deploy(ref, *flags):
        return subprocess.run(
            ["bash", DEPLOY_SCRIPT, "--app-dir", tmp_path, "--ref", ref, *flags],
            env=env, capture_output=True, text=True,
        )

    refused = deploy(target)
    assert refused.returncode != 0 and "--with-fetcher" in refused.stderr
    assert git("rev-parse", "HEAD") == baseline and path.read_text() == "before"
    assert "restart dailyaiwire" not in refused.stdout
    approved = deploy(target, "--with-fetcher")
    assert approved.returncode == 0, approved.stderr
    assert git("rev-parse", "HEAD") == target
    assert approved.stdout.count("supervisorctl restart dailyaiwire_fetcher") == 1
    assert f"--ref {baseline} --allow-reset --with-fetcher" in approved.stdout
    rollback = deploy(baseline, "--allow-reset")
    assert rollback.returncode != 0 and "--with-fetcher" in rollback.stderr
    assert git("rev-parse", "HEAD") == target and path.read_text() == "after"
    assert "restart dailyaiwire" not in rollback.stdout
