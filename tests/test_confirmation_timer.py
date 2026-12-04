import configparser
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
NAME = "dailyaiwire-confirmation-queue"
APP = "/home/dailyai/dailyaiwire.news"


def unit(suffix):
    parser = configparser.ConfigParser(interpolation=None)
    with (ROOT / "ops/systemd" / f"{NAME}.{suffix}").open() as stream:
        parser.read_file(stream)
    return parser


def test_confirmation_timer_targets_the_one_shot_queue_worker():
    timer = unit("timer")
    assert timer["Timer"]["Unit"] == NAME + ".service"
    assert timer["Install"]["WantedBy"] == "timers.target"
    assert timer["Timer"].get("OnActiveSec") and timer["Timer"].get("OnUnitInactiveSec")
    service = unit("service")["Service"]
    assert service["Type"] == "oneshot"
    assert service["User"] == service["Group"] == "dailyai"
    assert service["WorkingDirectory"] == APP
    assert service["EnvironmentFile"] == APP + "/.env"
    assert service["ExecStart"].split() == [
        APP + "/venv/bin/python", APP + "/scripts/run_confirmation_queue.py"
    ]


def prepare_signup(release, client, monkeypatch):
    import db
    import newsletter_sender
    import requests

    for name in (
        "db.py", "scripts/run_confirmation_queue.py", "services/confirmation_queue.py",
        "services/confirmation_receipts.py", "services/email_provider.py",
        "services/subscribers.py", "services/resend_webhooks.py", "services/newsletter_schema.py",
        f"ops/systemd/{NAME}.service", f"ops/systemd/{NAME}.timer",
    ):
        dest = release / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, dest)
    monkeypatch.setattr(db, "DB_PATH", str(release / "news.db"))
    monkeypatch.setenv("CONFIRMATION_QUEUE_ENABLED", "1")
    monkeypatch.setattr(newsletter_sender, "EMAIL_PROVIDER", "brevo")
    monkeypatch.setattr(newsletter_sender, "BREVO_API_KEY", "synthetic-only")

    def no_web_send(*args, **kwargs):
        raise AssertionError("signup handler called the provider")

    monkeypatch.setattr(requests, "post", no_web_send)
    res = client.post("/subscribe", data={
        "email": "timer-reader@example.invalid", "form_loaded_at": str(time.time() - 10),
        "subscribe_placement": "homepage_inline", "newsletter_website": "",
    }, headers={"User-Agent": "Synthetic signup browser"})
    assert "status=queued" in res.headers["Location"]
    with sqlite3.connect(release / "news.db") as conn:
        assert conn.execute("SELECT state FROM confirmation_outbox").fetchall() == [("queued",)]


def exercise_timer(release):
    """Run disposable user units. Only the timer is started, never the worker."""
    ident = "dailyaiwire-test-" + uuid.uuid4().hex
    user_units = Path(os.environ["XDG_RUNTIME_DIR"]) / "systemd/user"
    user_units.mkdir(parents=True, exist_ok=True)
    fake = release / "fake"
    fake.mkdir()
    (fake / "sitecustomize.py").write_text("""
import json
import requests
from pathlib import Path

def fake_send(self, request, **kwargs):
    assert request.method == 'POST' and request.url == 'https://api.brevo.com/v3/smtp/email'
    assert request.headers['api-key'] == 'synthetic-only'
    body = json.loads(request.body)
    assert body['to'] == [{'email': 'timer-reader@example.invalid'}]
    assert '/confirm-subscription/' in body['htmlContent']
    with Path('fake-acceptance').open('x') as out:
        out.write(body['headers']['idempotencyKey'])
    result = requests.Response()
    result.status_code, result._content = 201, b'{"messageId":"timer-fixture"}'
    return result

requests.sessions.Session.send = fake_send
""")
    with (release / ".env").open("x") as f:
        f.write(f"PYTHONPATH={fake}\nCONFIRMATION_QUEUE_ENABLED=1\n"
                "BREVO_API_KEY=synthetic-only\nDAILYAIWIRE_EMAIL_PROVIDER=brevo\n")
    ctl = ["systemctl", "--user"]
    created = []
    try:
        for suffix in ("service", "timer"):
            src = (release / "ops/systemd" / f"{NAME}.{suffix}").read_text()
            # Use a private release and the current user rather than the production account.
            src = src.replace(APP, str(release)).replace(NAME, ident)
            src = src.replace("User=dailyai\n", "").replace("Group=dailyai\n", "")
            if suffix == "service":
                src += "\nRestrictAddressFamilies=AF_UNIX\n"
            path = user_units / f"{ident}.{suffix}"
            with path.open("x") as f:
                created.append(path)
                f.write(src)
        subprocess.run(ctl + ["daemon-reload"], check=True)
        subprocess.run(ctl + ["start", ident + ".timer"], check=True)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            with sqlite3.connect(release / "news.db") as conn:
                row = conn.execute("SELECT id,state,provider_message_id FROM confirmation_outbox").fetchone()
                if row[1:] == ("accepted", "timer-fixture"):
                    assert (release / "fake-acceptance").read_text() == row[0]
                    assert conn.execute("SELECT status FROM subscribers").fetchall() == [("PENDING",)]
                    return
            time.sleep(0.5)
        raise AssertionError("systemd timer did not record fake provider acceptance")
    finally:
        subprocess.run(ctl + ["stop", ident + ".timer", ident + ".service"], check=False)
        for path in created:
            path.unlink()
        subprocess.run(ctl + ["daemon-reload"], check=True)


def test_real_timer_delivers_queued_signup(client, tmp_path, monkeypatch):
    import pytest

    if not shutil.which("systemctl") or not os.environ.get("XDG_RUNTIME_DIR") or subprocess.run(
        ["systemctl", "--user", "is-active", "--quiet", "timers.target"]
    ).returncode:
        pytest.skip("requires a running local systemd user manager")
    prepare_signup(tmp_path, client, monkeypatch)
    # Keep the actual venv interpreter path so it still discovers pyvenv.cfg.
    # Replace the test unit's interpreter, not the worker script or its arguments.
    service = tmp_path / "ops/systemd" / (NAME + ".service")
    service.write_text(service.read_text().replace(APP + "/venv/bin/python", sys.executable))
    exercise_timer(tmp_path)
