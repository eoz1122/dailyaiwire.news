"""Repeat a synchronous signup after the app dies before recording acceptance."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest


EMAIL = "fallback-crash@example.invalid"
CRASH_EXIT = 86


def _submit(phase):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import db
    import requests

    db.DB_PATH = str(Path.cwd() / "signup.db")

    def fake_post(url, *, headers, json, timeout):
        assert url == "https://api.brevo.com/v3/smtp/email"
        assert headers["api-key"] == "synthetic-only"
        assert json["to"] == [{"email": EMAIL}]
        assert "/confirm-subscription/" in json["htmlContent"]
        with Path("calls").open("a") as log:
            log.write(f"{phase}\n")
        assert json["headers"]["idempotencyKey"]
        if phase == "timeout":
            raise requests.ReadTimeout("synthetic lost response")
        if phase in ("reject", "reject-audit-error"):
            return SimpleNamespace(status_code=401, text="", json=lambda: {"code": "unauthorized"})
        if phase == "server-error":
            return SimpleNamespace(status_code=503, text="", json=lambda: {})
        return SimpleNamespace(status_code=201, json=lambda: {"messageId": f"fake-{phase}"})

    def forbid_network(*args, **kwargs):
        raise AssertionError("Unexpected network request")

    requests.sessions.Session.request = forbid_network
    requests.post = fake_post
    from app import app
    from services import resend_webhooks

    if phase == "crash":
        def crash_before_receipt(conn, **kwargs):
            assert kwargs["provider_message_id"] == "fake-crash"
            os._exit(CRASH_EXIT)

        resend_webhooks.record_confirmation_delivery = crash_before_receipt

    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, RATELIMIT_ENABLED=False)
    with app.test_client() as client:
        response = client.post("/subscribe", data={
            "email": EMAIL, "form_loaded_at": str(time.time() - 10),
            "subscribe_placement": "homepage_inline", "newsletter_website": "",
        }, headers={"User-Agent": "Synthetic signup browser"})
        assert response.status_code == 302
        assert "status=pending" in response.location or "status=delivery_issue" in response.location


@pytest.mark.parametrize("first,repeat_queue,expected_calls", [
    ("crash", "0", ["crash"]),
    ("crash", "1", ["crash"]),
    ("timeout", "0", ["timeout"]),
    ("server-error", "0", ["server-error"]),
    ("reject", "0", ["reject", "repeat"]),
    ("reject-audit-error", "0", ["reject-audit-error", "repeat"]),
    ("success", "0", ["success"]),
])
def test_fallback_restart_does_not_send_a_second_confirmation(tmp_path, first, repeat_queue, expected_calls):
    from services.resend_webhooks import ensure_resend_webhook_schema

    path = tmp_path / "signup.db"
    with closing(sqlite3.connect(path)) as conn:
        ensure_resend_webhook_schema(conn)
        if first == "reject-audit-error":
            from services.subscribers import ensure_subscriber_events_schema

            ensure_subscriber_events_schema(conn)
            conn.execute("""CREATE TRIGGER fail_rejection_audit BEFORE INSERT ON subscriber_events
                            WHEN NEW.reason='inline_rejected'
                            BEGIN SELECT RAISE(ROLLBACK, 'synthetic audit write failure'); END""")
            conn.commit()
    env = {"HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": os.defpath,
           "PYTHON_DOTENV_DISABLED": "1", "SECRET_KEY": "synthetic-test-secret",
           "CONFIRMATION_QUEUE_ENABLED": "0", "DAILYAIWIRE_EMAIL_PROVIDER": "brevo",
           "BREVO_API_KEY": "synthetic-only"}
    for phase, expected_exit in ((first, CRASH_EXIT if first == "crash" else 0), ("repeat", 0)):
        if phase == "repeat":
            env["CONFIRMATION_QUEUE_ENABLED"] = repeat_queue
        run = subprocess.run([sys.executable, "-B", __file__, phase], env=env, cwd=tmp_path,
                             capture_output=True, text=True, timeout=30)
        assert run.returncode == expected_exit, run.stderr
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("SELECT email,status FROM subscribers").fetchall() == [(EMAIL, "PENDING")]
            if phase in ("crash", "timeout", "reject", "reject-audit-error", "server-error"):
                assert conn.execute("SELECT COUNT(*) FROM confirmation_deliveries").fetchone() == (0,)
            if phase == "reject-audit-error":
                assert conn.execute("SELECT state,last_error FROM confirmation_outbox").fetchall() == [
                    ("failed", "inline_rejected")]
                assert conn.execute("SELECT COUNT(*) FROM subscriber_events WHERE reason='inline_rejected'").fetchone() == (0,)
            if phase == "repeat" and first in ("success", "reject", "reject-audit-error"):
                assert conn.execute("SELECT COUNT(*) FROM confirmation_deliveries WHERE status='ACCEPTED'").fetchone() == (1,)
        calls = (tmp_path / "calls").read_text().splitlines()
        assert calls == ([first] if phase == first else expected_calls)
    if repeat_queue == "1":
        from unittest.mock import patch
        from services.confirmation_queue import run_once

        with patch.dict(os.environ, env), patch("services.confirmation_queue.send_email") as send:
            assert run_once(path) == "idle"
            send.assert_not_called()


if __name__ == "__main__":
    _submit(sys.argv[1])
