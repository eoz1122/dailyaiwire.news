"""Exercise the real webhook route against disposable delivery records."""

from contextlib import closing
import sqlite3

import pytest


URL = "/api/webhooks/brevo"
AUTH = {"Authorization": "Bearer offline-test-token"}
MESSAGE = "synthetic-brevo-confirmation"


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    from services import brevo_webhooks
    from services.resend_webhooks import ensure_resend_webhook_schema
    from services.subscribers import ensure_subscriber_events_schema

    def connect():
        conn = sqlite3.connect(tmp_path / "webhook.db")
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setenv("BREVO_WEBHOOK_TOKEN", "offline-test-token")
    monkeypatch.setattr(brevo_webhooks, "get_db_connection", connect)
    with closing(connect()) as conn, conn:
        ensure_resend_webhook_schema(conn)
        ensure_subscriber_events_schema(conn)
        sub = conn.execute("""INSERT INTO subscribers (email, status, confirmation_token_hash)
                              VALUES ('reader@example.invalid', 'PENDING', 'synthetic-hash')""")
        conn.execute("""INSERT INTO confirmation_deliveries
                        (subscriber_id, email_provider, provider_message_id, token_hash, status)
                        VALUES (?, 'brevo', ?, 'synthetic-hash', 'ACCEPTED')""", (sub.lastrowid, MESSAGE))
    return connect


def event(kind="delivered"):
    return {"event": kind, "message-id": MESSAGE, "ts_event": 1786000000, "id": 123}


@pytest.mark.parametrize("token,headers,status", [
    ("offline-test-token", {}, 401),
    ("offline-test-token", {"Authorization": "Bearer other-fixture-key"}, 401),
    ("offline-test-token", {"Authorization": "Bearer caf\u00e9"}, 401),
    ("", AUTH, 503),
])
def test_unauthorized_requests_leave_the_ledger_unchanged(client, ledger, monkeypatch, token, headers, status):
    monkeypatch.setenv("BREVO_WEBHOOK_TOKEN", token)
    with closing(ledger()) as conn:
        before = list(conn.iterdump())
        assert client.post(URL, json=event(), headers=headers).status_code == status
        assert list(conn.iterdump()) == before


def test_body_limit_applies_without_a_declared_length(client, ledger, monkeypatch):
    from routes import api

    monkeypatch.setattr(api, "BREVO_WEBHOOK_MAX_BYTES", 32)
    result = client.post(URL, json=event(), headers=AUTH, environ_overrides={
        "CONTENT_LENGTH": "", "wsgi.input_terminated": True,
    })
    assert result.status_code == 413
    with closing(ledger()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM newsletter_provider_events").fetchone()[0] == 0


@pytest.mark.parametrize("kind,state,audit_event", [
    ("delivered", "DELIVERED", "confirmation_delivered"),
    ("soft_bounce", "FAILED", "confirmation_delivery_failed"),
    ("deferred", "DELAYED", None),
])
def test_confirmation_event_applied_once_without_activating_or_suppressing(
    client, ledger, kind, state, audit_event
):
    for replay in (False, True):
        result = client.post(URL, json=event(kind), headers=AUTH)
        assert result.status_code == 200
        assert result.json == {"received": True, "matched": not replay, "duplicate": replay}
    with closing(ledger()) as conn:
        receipt = conn.execute("SELECT status, delivered_at, last_event_type FROM confirmation_deliveries").fetchone()
        assert receipt["status"] == state
        if kind == "delivered":
            assert receipt["delivered_at"] and receipt["last_event_type"] == "email.delivered"
        assert tuple(conn.execute("SELECT status, confirmation_token_hash FROM subscribers").fetchone()) == (
            "PENDING", "synthetic-hash"
        )
        events = conn.execute("SELECT email_provider, provider_message_id, processing_result FROM newsletter_provider_events")
        assert [tuple(row) for row in events] == [("brevo", MESSAGE, "PROCESSED")]
        audits = [r[0] for r in conn.execute("SELECT event_type FROM subscriber_events")]
        assert audits == ([audit_event] if audit_event else [])


def test_newsletter_event_tracks_the_newsletter_not_a_confirmation(client, ledger):
    with closing(ledger()) as conn, conn:
        receipt_id = conn.execute("""INSERT INTO newsletter_deliveries
            (email_provider,provider_message_id,status) VALUES ('brevo','newsletter-fixture','ACCEPTED')""").lastrowid
    payload = {**event(), "message-id": "newsletter-fixture"}
    result = client.post(URL, json=payload, headers=AUTH)
    assert result.status_code == 200 and result.json["matched"]
    with closing(ledger()) as conn:
        assert conn.execute("SELECT status FROM newsletter_deliveries").fetchone()[0] == "DELIVERED"
        assert conn.execute("SELECT status FROM confirmation_deliveries").fetchone()[0] == "ACCEPTED"
        row = conn.execute("SELECT matched_delivery_id, matched_confirmation_delivery_id FROM newsletter_provider_events").fetchone()
        assert tuple(row) == (receipt_id, None)


@pytest.mark.parametrize("table", ["newsletter_deliveries", "confirmation_deliveries"])
@pytest.mark.parametrize("other_provider", [None, "resend"])
def test_unmatched_event_does_not_modify_unowned_receipt(client, ledger, table, other_provider):
    with closing(ledger()) as conn, conn:
        conn.execute("DELETE FROM confirmation_deliveries")
        if table == "newsletter_deliveries":
            conn.execute("""INSERT INTO newsletter_deliveries
                            (email_provider,provider_message_id,status) VALUES (?,?,'ACCEPTED')""",
                         (other_provider, MESSAGE))
        else:
            conn.execute("""INSERT INTO confirmation_deliveries
                            (subscriber_id,email_provider,provider_message_id,status)
                            SELECT id,?,?,'ACCEPTED' FROM subscribers""", (other_provider, MESSAGE))
    result = client.post(URL, json=event(), headers=AUTH)
    assert result.status_code == 200
    assert result.json == {"received": True, "matched": False, "duplicate": False}
    with closing(ledger()) as conn:
        assert conn.execute(f"SELECT status FROM {table}").fetchone()[0] == "ACCEPTED"
        assert conn.execute("SELECT processing_result FROM newsletter_provider_events").fetchone()[0] == "UNMATCHED"
