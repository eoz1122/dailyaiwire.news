"""HTTP admission checks with disposable records and no external mail."""
import sqlite3
import time
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_broadcast_preview_stays_read_only(auth_client, pause, monkeypatch, method):
    import newsletter_sender

    monkeypatch.setattr(newsletter_sender, "get_newsletter_audience_summary", lambda i: {
        "newsletter": {"id": i, "subject": "Offline preview", "status": "DRAFT"}, "remaining_count": 1,
    })
    reserve = Mock(side_effect=AssertionError("preview must not reserve a send"))
    monkeypatch.setattr(newsletter_sender, "reserve_newsletter_send", reserve)
    assert auth_client.open("/admin/newsletter/send/123", method=method).status_code == 200
    reserve.assert_not_called()


@pytest.fixture
def pause(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    marker = tmp_path / ".dailyaiwire-mail-paused"
    marker.touch()
    return marker


@pytest.mark.parametrize("path", [
    "/subscribe", "/admin/subscribers/reconfirm-suspicious",
    "/admin/newsletter/send/39", "/admin/newsletter/test/39",
])
def test_paused_post_stops_before_db_queue_or_send(auth_client, pause, monkeypatch, path):
    import newsletter_sender
    from routes import admin_content, public

    forbidden = Mock(side_effect=AssertionError("paused request entered the mail flow"))
    for module, name in [(public, "get_db_connection"), (admin_content, "get_db_connection"),
                         (newsletter_sender, "get_newsletter_audience_summary"),
                         (newsletter_sender, "send_confirmation_email"),
                         (newsletter_sender, "send_test_newsletter")]:
        monkeypatch.setattr(module, name, forbidden)
    response = auth_client.post(path, data={"recipient_email": "reader@example.invalid"})
    assert response.status_code == 503
    assert int(response.headers["Retry-After"]) > 0
    assert "no-store" in response.headers["Cache-Control"]
    forbidden.assert_not_called()


def test_reopening_same_worker_allows_new_signup_and_private_test_send(auth_client, pause, monkeypatch):
    import newsletter_sender

    confirm = Mock(return_value={"accepted": True, "message_id": "offline-signup"})
    test_send = Mock(return_value=True)
    monkeypatch.setattr(newsletter_sender, "send_confirmation_email", confirm)
    monkeypatch.setattr(newsletter_sender, "send_test_newsletter", test_send)
    monkeypatch.setenv("CONFIRMATION_QUEUE_ENABLED", "0")
    data = {"email": "admission-test@example.invalid", "form_loaded_at": str(time.time() - 10)}
    assert auth_client.post("/subscribe", data=data).status_code == 503
    confirm.assert_not_called()
    pause.unlink()
    response = auth_client.post("/subscribe", data=data, headers={"User-Agent": "Offline test browser"})
    assert "status=pending" in response.location
    confirm.assert_called_once()
    assert auth_client.post("/admin/newsletter/test/123", data={"recipient_email": data["email"]}).status_code == 302
    test_send.assert_called_once_with(123, data["email"])
    pause.touch()
    activation = auth_client.get(urlsplit(confirm.call_args.args[1]).path)
    assert "status=confirmed" in activation.location


def test_reading_unsubscribing_and_receiving_webhooks_while_paused(client, pause, monkeypatch):
    import db
    from services.resend_webhooks import ensure_resend_webhook_schema
    from services.subscribers import ensure_subscribers_schema

    with sqlite3.connect(db.DB_PATH) as conn:
        ensure_subscribers_schema(conn)
        ensure_resend_webhook_schema(conn)
        email = "unsubscribe-admission@example.invalid"
        conn.execute("INSERT INTO subscribers(email,status) VALUES (?, 'ACTIVE')", (email,))
        conn.execute("INSERT INTO newsletter_deliveries(newsletter_id,recipient_email,tracking_token)"
                     " VALUES (912,?,'0011223344556677')", (email,))
    for path in ("/subscribe", "/article/test-article-slug"):
        assert client.get(path).status_code == 200
    assert client.post("/unsubscribe/912/0011223344556677").status_code == 200
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT status FROM subscribers WHERE email=?", (email,)).fetchone() == ("UNSUBSCRIBED",)
    monkeypatch.setenv("BREVO_WEBHOOK_TOKEN", "offline-token")
    event = {"event": "delivered", "message-id": "offline-unknown", "ts_event": 1786000000, "id": 9371}
    response = client.post("/api/webhooks/brevo", json=event, headers={"Authorization": "Bearer offline-token"})
    assert response.status_code == 200 and response.json["received"]
