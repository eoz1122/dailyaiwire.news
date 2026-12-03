"""Exercise signup with real CSRF protection and no external email calls."""

import sqlite3
import time

from bs4 import BeautifulSoup
from itsdangerous.timed import TimestampSigner
import pytest

import db


@pytest.fixture(autouse=True)
def utc_runtime(monkeypatch):
    # Match the VPS timezone rather than accidentally bypassing the timing guard.
    try:
        with monkeypatch.context() as env:
            env.setenv("TZ", "UTC")
            time.tzset()
            yield
    finally:
        time.tzset()


@pytest.fixture
def protected_client(client, monkeypatch):
    from app import app
    import newsletter_sender
    from services.subscribers import ensure_subscriber_events_schema, ensure_subscribers_schema

    conn = sqlite3.connect(db.DB_PATH)
    ensure_subscribers_schema(conn)
    ensure_subscriber_events_schema(conn)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='confirmation_deliveries'").fetchone():
        conn.execute("DELETE FROM confirmation_deliveries")
    conn.execute("DELETE FROM subscribers")
    conn.execute("DELETE FROM subscriber_events")
    conn.commit()
    conn.close()
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    monkeypatch.setattr(newsletter_sender, "send_confirmation_email", lambda *a, **k: {
        "accepted": True, "message_id": "local-signup-test",
    })
    return client


def fields(response):
    form = BeautifulSoup(response.data, "html.parser").select_one('main form[action="/subscribe"]')
    assert form is not None
    return {item["name"]: item.get("value", "") for item in form.select("input[name]")}


def post(client, payload):
    return client.post("/subscribe", base_url="https://localhost", data=payload,
                       headers={"Referer": "https://localhost/subscribe"})


def test_fresh_token_endpoint_recovers_an_expired_form(protected_client, monkeypatch):
    with monkeypatch.context() as old_clock:
        old_clock.setattr(TimestampSigner, "get_timestamp", lambda self: int(time.time()) - 7200)
        payload = fields(protected_client.get("/subscribe", base_url="https://localhost"))
    payload.update(email="csrf-refresh@example.com", form_loaded_at=str(time.time() - 10))
    expired = post(protected_client, payload)
    assert expired.status_code == 400

    token_response = protected_client.get("/api/subscribe-token", base_url="https://localhost")
    assert token_response.status_code == 200
    assert "no-store" in token_response.headers["Cache-Control"]
    payload["csrf_token"] = token_response.json["csrf_token"]
    accepted = post(protected_client, payload)
    assert accepted.status_code == 302
    assert "status=pending" in accepted.headers["Location"]


def test_csrf_rejection_has_safe_retry_and_anonymous_audit(protected_client):
    payload = {"email": 'retry+"<tag>@example.com', "csrf_token": "invalid",
               "subscribe_placement": "article_sidebar", "form_loaded_at": str(time.time() - 10),
               "subscribe_source_path": "/article/first?utm_source=google",
               "subscribe_referrer": "https://www.google.com/"}
    response = post(protected_client, payload)
    assert response.status_code == 400
    assert b"Please submit the form again" in response.data
    assert "no-store" in response.headers["Cache-Control"]
    recovered = fields(response)
    assert recovered["email"] == payload["email"]
    assert recovered["subscribe_placement"] == "article_sidebar"
    assert recovered["subscribe_source_path"] == payload["subscribe_source_path"]
    assert recovered["subscribe_referrer"] == payload["subscribe_referrer"]
    assert recovered["csrf_token"] != "invalid"
    assert b'<tag>' not in response.data
    conn = sqlite3.connect(db.DB_PATH)
    row = conn.execute("SELECT event_type,reason,email_hash,source_path FROM subscriber_events ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert row == ("validation_failed", "csrf_session_missing", None, "")


@pytest.mark.parametrize("path", ["/", "/subscribe", "/article/test-article-slug"])
def test_session_bound_form_pages_cannot_be_shared_or_cached(protected_client, path):
    response = protected_client.get(path, base_url="https://localhost")
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    assert "private" in response.headers["Cache-Control"]


def test_signup_token_is_session_bound_and_does_not_exempt_other_posts(protected_client):
    from app import app
    token = protected_client.get("/api/subscribe-token", base_url="https://localhost").json
    assert token is not None
    with app.test_client() as stranger:
        response = post(stranger, {"email": "other-session@example.com", "csrf_token": token["csrf_token"]})
    assert response.status_code == 400
    login = protected_client.post("/login", base_url="https://localhost", data={})
    assert login.status_code == 400
    assert b"Please submit the form again" not in login.data


def test_signup_refresh_script_is_included(protected_client):
    response = protected_client.get("/subscribe", base_url="https://localhost")
    assert b'/static/subscribe-form.js?v=3' in response.data


def test_retry_page_can_complete_signup_without_javascript(protected_client):
    rejected = post(protected_client, {"email": "no-js-retry@example.com",
                                      "form_loaded_at": str(time.time() - 7200)})
    payload = fields(rejected)
    accepted = post(protected_client, payload)
    assert accepted.status_code == 302
    assert "status=pending" in accepted.headers["Location"]


@pytest.mark.parametrize("extra,reason", [
    ({"newsletter_website": "https://spam.example"}, "honeypot"),
    ({"form_loaded_at": "fresh"}, "missing_form_loaded_at"),
    ({"form_loaded_at": "future"}, "submitted_too_fast"),
])
def test_fresh_csrf_does_not_bypass_abuse_guards(protected_client, extra, reason):
    token = protected_client.get("/api/subscribe-token", base_url="https://localhost").json["csrf_token"]
    payload = {"email": "guard-test@example.com", "csrf_token": token,
               "form_loaded_at": str(time.time() - 10)}
    payload.update(extra)
    if payload["form_loaded_at"] == "future":
        payload["form_loaded_at"] = str(time.time() + 10)
    response = post(protected_client, payload)
    if reason == "submitted_too_fast":
        assert response.status_code == 400
    else:
        assert "status=review" in response.headers["Location"]
    event_type = "blocked"
    conn = sqlite3.connect(db.DB_PATH)
    assert conn.execute("SELECT reason FROM subscriber_events WHERE event_type=? ORDER BY id DESC LIMIT 1", (event_type,)).fetchone()[0] == reason
    conn.close()


def test_csrf_failures_are_rate_limited_before_audit_writes(protected_client, monkeypatch):
    from app import app
    from extensions import limiter

    monkeypatch.setitem(app.config, "RATELIMIT_ENABLED", True)
    limiter.reset()
    responses = [post(protected_client, {}) for _ in range(6)]
    assert [r.status_code for r in responses] == [400] * 5 + [429]
    conn = sqlite3.connect(db.DB_PATH)
    assert conn.execute("SELECT count(*) FROM subscriber_events WHERE event_type='validation_failed'").fetchone()[0] == 5
    conn.close()
    limiter.reset()


def test_busy_writer_keeps_signup_retryable_without_sending(protected_client, monkeypatch):
    from unittest.mock import Mock
    import newsletter_sender
    import routes.public

    monkeypatch.setattr(routes.public, "get_db_connection", lambda **kwargs: db.get_db_connection(timeout=0.02))
    send = Mock(return_value={"accepted": True, "message_id": "busy-retry"})
    monkeypatch.setattr(newsletter_sender, "send_confirmation_email", send)
    token = protected_client.get("/api/subscribe-token", base_url="https://localhost").json["csrf_token"]
    payload = {"email": "busy-retry@example.com", "csrf_token": token,
               "form_loaded_at": str(time.time() - 10), "subscribe_placement": "article_sidebar",
               "subscribe_source_path": "/article/busy?utm_source=google",
               "subscribe_referrer": "https://www.google.com/"}
    blocker = sqlite3.connect(db.DB_PATH)
    blocker.execute("PRAGMA journal_mode=WAL")
    blocker.execute("BEGIN IMMEDIATE")
    try:
        response = post(protected_client, payload)
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "10"
        assert "no-store" in response.headers["Cache-Control"]
        recovered = fields(response)
        assert recovered["email"] == payload["email"]
        assert recovered["subscribe_placement"] == "article_sidebar"
        assert recovered["subscribe_source_path"] == payload["subscribe_source_path"]
        assert recovered["subscribe_referrer"] == payload["subscribe_referrer"]
        send.assert_not_called()
    finally:
        blocker.rollback()
        blocker.close()
    accepted = post(protected_client, recovered)
    assert accepted.status_code == 302
    assert "status=pending" in accepted.headers["Location"]
    send.assert_called_once()
    with sqlite3.connect(db.DB_PATH) as conn:
        attribution = conn.execute("SELECT signup_source_path,signup_referrer FROM subscribers").fetchone()
    assert attribution == (payload["subscribe_source_path"], payload["subscribe_referrer"])


def test_accepted_email_is_not_reported_failed_when_audit_database_is_busy(protected_client, monkeypatch):
    import newsletter_sender
    import routes.public

    monkeypatch.setattr(routes.public, "get_db_connection", lambda **kwargs: db.get_db_connection(timeout=0.02))
    token = protected_client.get("/api/subscribe-token", base_url="https://localhost").json["csrf_token"]
    blocker = sqlite3.connect(db.DB_PATH)
    blocker.execute("PRAGMA journal_mode=WAL")
    calls = []

    def accepted_send(*args, **kwargs):
        calls.append(True)
        blocker.execute("BEGIN IMMEDIATE")
        return {"accepted": True, "message_id": "accepted-before-audit-lock"}

    monkeypatch.setattr(newsletter_sender, "send_confirmation_email", accepted_send)
    try:
        response = post(protected_client, {"email": "accepted-before-lock@example.com", "csrf_token": token,
                                           "form_loaded_at": str(time.time() - 10)})
        assert response.status_code == 302
        assert "status=pending" in response.headers["Location"]
        assert len(calls) == 1
    finally:
        blocker.rollback()
        blocker.close()


def test_busy_connection_setup_also_preserves_signup_form(protected_client, monkeypatch):
    import routes.public

    token = protected_client.get("/api/subscribe-token", base_url="https://localhost").json["csrf_token"]

    def unavailable(**kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(routes.public, "get_db_connection", unavailable)
    response = post(protected_client, {"email": 'retry+"<tag>@example.com', "csrf_token": token,
                                       "form_loaded_at": str(time.time() - 10)})
    assert response.status_code == 503
    assert fields(response)["email"] == 'retry+"<tag>@example.com'
    assert b"<tag>" not in response.data
