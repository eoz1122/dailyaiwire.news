"""Regressions for recoverable timing checks and delayed confirmation links."""

import sqlite3
import time
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
import pytest

import db


@pytest.fixture
def signup_state(client, monkeypatch):
    import newsletter_sender
    from services.subscribers import ensure_subscribers_schema, ensure_subscriber_events_schema

    with sqlite3.connect(db.DB_PATH) as conn:
        ensure_subscribers_schema(conn)
        ensure_subscriber_events_schema(conn)
        conn.execute("DELETE FROM subscribers")
        conn.execute("DELETE FROM subscriber_events")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='confirmation_deliveries'").fetchone():
            conn.execute("DELETE FROM confirmation_deliveries")
    sent = []

    def send(email, url, **kwargs):
        sent.append(url)
        return {"accepted": True, "message_id": f"safe-mocked-{len(sent)}"}

    monkeypatch.setattr(newsletter_sender, "send_confirmation_email", send)
    return client, sent


def submit(client, **changes):
    data = {"email": "recovery@example.com", "form_loaded_at": str(time.time() - 10),
            "subscribe_placement": "homepage_inline", "newsletter_website": ""}
    data.update(changes)
    return client.post("/subscribe", data=data, headers={"User-Agent": "Signup regression browser"})


def test_fast_signup_preserves_email_and_can_retry_without_hour_cooldown(signup_state):
    client, sent = signup_state
    response = submit(client, form_loaded_at=str(time.time()),
                      subscribe_source_path="/article/test?utm_source=linkedin")
    assert response.status_code == 400
    assert "no-store" in response.headers["Cache-Control"]
    form = BeautifulSoup(response.data, "html.parser").select_one('form[action="/subscribe"]')
    assert form is not None
    values = {x["name"]: x.get("value", "") for x in form.select("input[name]")}
    assert values["email"] == "recovery@example.com"
    assert values["subscribe_source_path"] == "/article/test?utm_source=linkedin"
    assert sent == []
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT event_type,reason FROM subscriber_events").fetchone() == ("blocked", "submitted_too_fast")
    values["form_loaded_at"] = str(time.time() - 5)
    retry = client.post("/subscribe", data=values, headers={"User-Agent": "Signup regression browser"})
    assert "status=pending" in retry.headers["Location"]
    assert len(sent) == 1


@pytest.mark.parametrize("timestamp", ["nan", "inf", "-inf", "0", "-1"])
def test_non_finite_or_invalid_timestamps_never_send(signup_state, timestamp):
    client, sent = signup_state
    submit(client, form_loaded_at=timestamp)
    assert sent == []
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0] == 0


@pytest.mark.parametrize("which_link", [0, 1])
def test_resend_preserves_both_original_and_retry_links(signup_state, which_link):
    client, sent = signup_state
    submit(client)
    with sqlite3.connect(db.DB_PATH) as conn:
        original_hash = conn.execute("SELECT confirmation_token_hash FROM subscribers").fetchone()[0]
    submit(client)
    assert len(sent) == 2
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT confirmation_token_hash FROM subscribers").fetchone()[0] == original_hash
    confirmed = client.get(urlsplit(sent[which_link]).path)
    assert "status=confirmed" in confirmed.headers["Location"]
    replay = client.get(urlsplit(sent[1 - which_link]).path)
    assert "status=invalid" in replay.headers["Location"]


def test_failed_resend_does_not_invalidate_delivered_link(signup_state, monkeypatch):
    import newsletter_sender
    client, sent = signup_state
    submit(client)
    monkeypatch.setattr(newsletter_sender, "send_confirmation_email", lambda *a, **k: False)
    assert "status=delivery_issue" in submit(client).headers["Location"]
    confirmed = client.get(urlsplit(sent[0]).path)
    assert "status=confirmed" in confirmed.headers["Location"]


def test_old_timing_rejection_does_not_poison_a_valid_retry(signup_state):
    from services.subscribers import record_subscriber_event, hash_value
    client, sent = signup_state
    with sqlite3.connect(db.DB_PATH) as conn:
        record_subscriber_event(conn, email="recovery@example.com", event_type="blocked",
                                reason="submitted_too_fast", ip_hash=hash_value("127.0.0.1"),
                                user_agent="Signup regression browser", referrer="", source_path="/")
    assert "status=pending" in submit(client).headers["Location"]
    assert len(sent) == 1


def test_many_fast_attempts_keep_the_existing_network_burst_protection(signup_state):
    from services.subscribers import record_subscriber_event, hash_value
    client, sent = signup_state
    with sqlite3.connect(db.DB_PATH) as conn:
        for i in range(12):
            record_subscriber_event(conn, email=f"burst-{i}@example.com", event_type="blocked",
                                    reason="submitted_too_fast", ip_hash=hash_value("127.0.0.1"),
                                    user_agent="automated cohort", referrer="", source_path="/")
    response = submit(client)
    assert "status=review" in response.headers["Location"]
    assert sent == []


@pytest.mark.parametrize("invalid", ["tampered", "expired", "hash_only"])
def test_retry_confirmation_token_cannot_be_forged_or_used_after_expiry(signup_state, monkeypatch, invalid):
    from itsdangerous.timed import TimestampSigner
    client, sent = signup_state
    submit(client)
    with monkeypatch.context() as clock:
        if invalid == "expired":
            clock.setattr(TimestampSigner, "get_timestamp", lambda self: int(time.time()) - 8 * 86400)
        submit(client)
    path = urlsplit(sent[-1]).path
    if invalid == "tampered":
        path += "x"
    elif invalid == "hash_only":
        with sqlite3.connect(db.DB_PATH) as conn:
            path = "/confirm-subscription/" + conn.execute("SELECT confirmation_token_hash FROM subscribers").fetchone()[0]
    assert "status=invalid" in client.get(path).headers["Location"]


def test_confirmation_does_not_report_success_after_concurrent_suppression(signup_state, monkeypatch):
    import routes.public
    client, sent = signup_state
    submit(client)
    connect = routes.public.get_db_connection

    class SuppressionRace:
        def __init__(self):
            self.conn = connect()

        def execute(self, query, params=()):
            if "SET status = 'ACTIVE'" in query:
                self.conn.execute("UPDATE subscribers SET status='SUPPRESSED', confirmation_token_hash=NULL")
            return self.conn.execute(query, params)

        def __getattr__(self, name):
            return getattr(self.conn, name)

    monkeypatch.setattr(routes.public, "get_db_connection", lambda **kwargs: SuppressionRace())
    response = client.get(urlsplit(sent[0]).path)
    assert "status=invalid" in response.headers["Location"]
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT COUNT(*) FROM subscriber_events WHERE event_type='confirmed'").fetchone()[0] == 0


def test_soft_bounce_is_terminal_attempt_failure_without_suppressing_subscriber(signup_state):
    from services.brevo_webhooks import process_brevo_event
    client, sent = signup_state
    submit(client)
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("UPDATE confirmation_deliveries SET email_provider='brevo'")
    process_brevo_event("soft-bounce-recovery-test", {
        "event": "soft_bounce", "message-id": "safe-mocked-1", "ts_event": 1793870000,
    })
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT status FROM confirmation_deliveries").fetchone()[0] == "FAILED"
        assert conn.execute("SELECT status FROM subscribers").fetchone()[0] == "PENDING"
        assert conn.execute("SELECT COUNT(*) FROM subscriber_events WHERE event_type='confirmation_delivery_failed'").fetchone()[0] == 1


def test_deferred_email_is_still_pending_not_a_terminal_failure(signup_state):
    from services.brevo_webhooks import process_brevo_event
    client, sent = signup_state
    submit(client)
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("UPDATE confirmation_deliveries SET email_provider='brevo'")
    process_brevo_event("deferred-recovery-test", {
        "event": "deferred", "message-id": "safe-mocked-1", "ts_event": 1793870000,
    })
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT status FROM confirmation_deliveries").fetchone()[0] == "DELAYED"
        assert conn.execute("SELECT status FROM subscribers").fetchone()[0] == "PENDING"
