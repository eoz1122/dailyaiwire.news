"""Deletion and late receipts use disposable data and never send mail."""

from contextlib import closing
import sqlite3

import pytest
from flask import Flask
from flask_login import LoginManager, UserMixin
from flask_wtf.csrf import CSRFProtect


@pytest.fixture
def deletion_app(tmp_path, monkeypatch):
    import requests
    from routes import admin_content
    from services import brevo_webhooks
    from services.resend_webhooks import ensure_resend_webhook_schema
    from services.subscribers import ensure_subscriber_events_schema

    def no_network(*args, **kwargs):
        pytest.fail("No network or mail is allowed in deletion tests")

    monkeypatch.setattr(requests.sessions.Session, "request", no_network)

    def connect():
        conn = sqlite3.connect(tmp_path / "deletion.db", timeout=0.1)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(admin_content, "get_db_connection", connect)
    monkeypatch.setattr(brevo_webhooks, "get_db_connection", connect)
    with closing(connect()) as conn, conn:
        ensure_resend_webhook_schema(conn)
        ensure_subscriber_events_schema(conn)
        conn.execute("""INSERT INTO subscribers (id,email,status,confirmation_token_hash)
            VALUES (17,'reader@example.invalid','PENDING','synthetic-token')""")
        conn.execute("""INSERT INTO confirmation_deliveries
            (subscriber_id,email_provider,provider_message_id,status)
            VALUES (17,'brevo','synthetic-deleted-receipt','ACCEPTED')""")

    app = Flask(__name__)
    app.config.update(SECRET_KEY="offline-fixture", TESTING=True, WTF_CSRF_ENABLED=False)
    CSRFProtect(app)
    login = LoginManager(app)

    class Admin(UserMixin):
        id = "42"

    @login.user_loader
    def load_admin(identifier):
        return Admin() if identifier == "42" else None

    app.register_blueprint(admin_content.admin_content_bp)
    return app, connect


def signed_in(app):
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = "42"
        session["_fresh"] = True
    return client


def test_delete_is_audited_once_without_retaining_email_or_token(deletion_app):
    app, connect = deletion_app
    client = signed_in(app)
    assert client.post("/admin/subscribers/delete/17").status_code == 302
    assert client.post("/admin/subscribers/delete/17").status_code == 404
    with closing(connect()) as conn:
        assert conn.execute("SELECT count(*) FROM subscribers").fetchone()[0] == 0
        rows = conn.execute("SELECT * FROM subscriber_deletion_audit").fetchall()
        assert len(rows) == 1
        row = dict(rows[0])
        assert row["subscriber_id"] == 17
        assert row["admin_id"] == "42"
        assert row["prior_status"] == "PENDING"
        assert row["reason"] == "admin_delete"
        assert row["deleted_at"]
        assert "reader@example.invalid" not in str(row)
        assert "synthetic-token" not in str(row)
        assert conn.execute("SELECT count(*) FROM confirmation_deliveries").fetchone()[0] == 1


def test_audit_failure_prevents_deletion(deletion_app):
    app, connect = deletion_app
    with closing(connect()) as conn, conn:
        conn.execute("CREATE TABLE subscriber_deletion_audit (broken_schema INTEGER)")
    assert signed_in(app).post("/admin/subscribers/delete/17").status_code == 503
    with closing(connect()) as conn:
        assert conn.execute("SELECT status FROM subscribers WHERE id=17").fetchone()[0] == "PENDING"


def test_delete_failure_rolls_back_audit(deletion_app):
    app, connect = deletion_app
    with closing(connect()) as conn, conn:
        conn.execute("""CREATE TRIGGER refuse_delete BEFORE DELETE ON subscribers
            BEGIN SELECT RAISE(ABORT,'synthetic failure'); END""")
    assert signed_in(app).post("/admin/subscribers/delete/17").status_code == 503
    with closing(connect()) as conn:
        assert conn.execute("SELECT count(*) FROM subscribers").fetchone()[0] == 1
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='subscriber_deletion_audit'").fetchone()
        assert not exists or conn.execute("SELECT count(*) FROM subscriber_deletion_audit").fetchone()[0] == 0


def test_delete_requires_authentication_and_csrf(deletion_app):
    app, connect = deletion_app
    assert app.test_client().post("/admin/subscribers/delete/17").status_code == 401
    app.config["WTF_CSRF_ENABLED"] = True
    assert signed_in(app).post("/admin/subscribers/delete/17").status_code == 400
    with closing(connect()) as conn:
        assert conn.execute("SELECT count(*) FROM subscribers").fetchone()[0] == 1


@pytest.mark.parametrize("kind,status", [
    ("delivered", "DELIVERED"), ("opened", "ACCEPTED"),
    ("click", "ACCEPTED"), ("soft_bounce", "FAILED"),
    ("hard_bounce", "BOUNCED"), ("spam", "COMPLAINED"),
    ("blocked", "SUPPRESSED"), ("deferred", "DELAYED"),
])
def test_late_event_only_updates_retained_receipt(deletion_app, kind, status):
    from services.brevo_webhooks import process_brevo_event

    _, connect = deletion_app
    with closing(connect()) as conn, conn:
        conn.execute("DELETE FROM subscribers WHERE id=17")
        # A later signup with the same address must not inherit the old outcome.
        conn.execute("""INSERT INTO subscribers (id,email,status,confirmation_token_hash)
            VALUES (18,'reader@example.invalid','PENDING','new-token')""")
    payload = {"event": kind, "message-id": "synthetic-deleted-receipt",
               "email": "reader@example.invalid", "ts_event": 1786000000}
    assert process_brevo_event("synthetic-event", payload) == {"duplicate": False, "matched": True}
    assert process_brevo_event("synthetic-event", payload) == {"duplicate": True, "matched": False}
    with closing(connect()) as conn:
        receipt = conn.execute("SELECT * FROM confirmation_deliveries").fetchone()
        assert receipt["status"] == status
        if kind == "opened":
            assert receipt["opened_at"]
        if kind == "click":
            assert receipt["clicked_at"]
        assert tuple(conn.execute("SELECT id,status,confirmation_token_hash FROM subscribers").fetchone()) == (18, "PENDING", "new-token")
        assert conn.execute("SELECT count(*) FROM subscriber_events").fetchone()[0] == 0
        row = conn.execute("SELECT processing_result,matched_confirmation_delivery_id FROM newsletter_provider_events").fetchone()
        assert tuple(row) == ("PROCESSED", receipt["id"])


def test_unowned_orphan_receipt_stays_unmatched(deletion_app):
    from services.brevo_webhooks import process_brevo_event

    _, connect = deletion_app
    with closing(connect()) as conn, conn:
        conn.execute("DELETE FROM subscribers")
        conn.execute("UPDATE confirmation_deliveries SET email_provider='resend'")
    result = process_brevo_event("synthetic-event", {
        "event": "delivered", "message-id": "synthetic-deleted-receipt", "ts_event": 1786000000,
    })
    assert not result["matched"]
    with closing(connect()) as conn:
        assert conn.execute("SELECT status FROM confirmation_deliveries").fetchone()[0] == "ACCEPTED"
