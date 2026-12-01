import os
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
PIN = "soupsieve==4.1.3\n"


def test_wrong_wheel_refused_before_pip(tmp_path):
    env = tmp_path / "empty-venv"
    subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", env], check=True)
    wheel = tmp_path / "soupsieve-4.1.3-py3-none-any.whl"
    wheel.write_bytes(b"synthetic damaged wheel")
    result = subprocess.run(
        [env / "bin/python", "-I", ROOT / "scripts/install_r12_wheel.py", wheel],
        capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "SHA-256 mismatch" in result.stderr


@pytest.mark.parametrize("prepared", [False, True])
def test_scoped_deploy_never_runs_full_pip(tmp_path, prepared):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q", "-b", "main")
    req = tmp_path / "requirements.txt"
    helper = tmp_path / "scripts/install_r12_wheel.py"
    helper.parent.mkdir()
    helper.write_bytes((ROOT / "scripts/install_r12_wheel.py").read_bytes())
    git("add", "scripts")
    for contents in ("soupsieve==2.8.1\n", PIN):
        req.write_text(contents)
        git("add", "requirements.txt")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "pin")
    target = git("rev-parse", "HEAD")
    git("reset", "--soft", "HEAD^")
    git("restore", "--staged", "--worktree", "requirements.txt")
    previous = git("rev-parse", "HEAD")

    bins = tmp_path / "venv/bin"
    bins.mkdir(parents=True)
    for name, body in {"python3": "cat >/dev/null\nexit " + ("0" if prepared else "1"),
                       "systemctl": "exit 0", "sudo": "exit 0", "curl": "echo OK"}.items():
        stub = bins / name
        stub.write_text("#!/bin/sh\n" + body + "\n")
        stub.chmod(0o755)
    result = subprocess.run(
        ["bash", ROOT / "deploy_to_vps.sh", "--app-dir", tmp_path, "--ref", target],
        env=dict(os.environ, REMOTE=".", SYSTEMCTL_BIN=str(bins / "systemctl"),
                 SUDO_BIN=str(bins / "sudo"), PATH=f"{bins}:{os.environ['PATH']}"),
        capture_output=True, text=True,
    )
    if prepared:
        assert result.returncode == 0, result.stderr
        assert git("rev-parse", "HEAD") == target
    else:
        assert result.returncode != 0
        assert "verified R12 wheel" in result.stderr
        assert git("rev-parse", "HEAD") == previous
    assert "pip install" not in result.stdout


@pytest.mark.parametrize("staged", [False, True], ids=["working-tree", "index"])
def test_deploy_preserves_tracked_production_edits(tmp_path, staged):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path)

    git("init", "-q", "-b", "main")
    req = tmp_path / "requirements.txt"
    req.write_bytes(b"soupsieve==2.8.1\n")
    git("add", "requirements.txt")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "production baseline")
    req.write_bytes(PIN.encode())
    if staged:
        git("add", "requirements.txt")
    head, index = git("rev-parse", "HEAD"), git("show", ":requirements.txt")

    sentinel = tmp_path / "unexpected-control-call"
    probe = tmp_path / "control"
    probe.write_text('#!/bin/sh\n: > "$SENTINEL"\nexit 1\n')
    probe.chmod(0o755)
    result = subprocess.run(
        ["bash", ROOT / "deploy_to_vps.sh", "--app-dir", tmp_path, "--with-fetcher",
         "--allow-reset", "--ref", "HEAD"],
        env=dict(os.environ, REMOTE=".", SYSTEMCTL_BIN=str(probe), SUDO_BIN=str(probe),
                 SUPERVISORCTL_BIN=str(probe), SENTINEL=str(sentinel)),
        capture_output=True, text=True,
    )
    assert result.returncode != 0 and "Tracked local changes detected" in result.stderr
    assert not sentinel.exists() and not (tmp_path / ".git/FETCH_HEAD").exists()
    assert "pip install" not in result.stdout
    assert req.read_bytes() == PIN.encode() and git("show", ":requirements.txt") == index
    assert git("rev-parse", "HEAD") == head
