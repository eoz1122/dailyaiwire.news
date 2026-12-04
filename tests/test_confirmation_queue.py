"""Confirmation retries must survive timeouts without creating a second email."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
import requests


@pytest.fixture
def queue(tmp_path, monkeypatch):
    from services import confirmation_queue as q
    from services.subscribers import ensure_subscribers_schema

    path = str(tmp_path / "queue.db")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    ensure_subscribers_schema(conn)
    conn.execute("INSERT INTO subscribers (email,status,confirmation_token_hash) VALUES (?,?,?)",
                 ("reader@example.com", "PENDING", "a" * 64))
    conn.commit()
    monkeypatch.setenv("DAILYAIWIRE_EMAIL_PROVIDER", "brevo")
    monkeypatch.setenv("BREVO_API_KEY", "test-key")
    clock = [1000.0]
    monkeypatch.setattr(q.time, "time", lambda: clock[0])
    payload = {"from": "DailyAIWire <briefing@dailyaiwire.news>",
               "to": ["reader@example.com"], "subject": "Confirm your subscription",
               "html": '<a href="https://dailyaiwire.news/confirm-subscription/original">Confirm</a>'}
    yield q, path, conn, clock, payload
    conn.close()


def enqueue(queue, **kwargs):
    q, _, conn, _, payload = queue
    return q.enqueue_confirmation(conn, payload=payload, subscriber_id=1,
                                  placement="homepage_inline", expected_token_hash="a" * 64, **kwargs)


def response(status=201, data=None):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(data or {"messageId": "safe-message-1"}).encode()
    return result


def test_signup_queues_without_network_and_reuses_original_payload(queue, monkeypatch):
    q, _, conn, _, payload = queue
    monkeypatch.setattr(q, "send_email", lambda *a, **k: pytest.fail("network in web request"))
    assert enqueue(queue)["signup_status"] == "queued"
    original = conn.execute("SELECT payload FROM confirmation_outbox").fetchone()[0]
    payload["html"] = "a newly generated retry link"
    assert enqueue(queue)["signup_status"] == "queued"
    rows = conn.execute("SELECT payload FROM confirmation_outbox").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == original
    assert conn.execute("SELECT event_type FROM subscriber_events").fetchall()[0][0] == "confirmation_queued"


def test_timeout_retries_same_key_and_payload_then_records_acceptance(queue, monkeypatch):
    q, path, conn, clock, _ = queue
    enqueue(queue)
    calls = []

    def send(payload, **kwargs):
        calls.append((payload, kwargs))
        if len(calls) == 1:
            raise requests.ReadTimeout("do not log recipient or key")
        return response()

    monkeypatch.setattr(q, "send_email", send)
    assert q.run_once(path) == "retry"
    assert q.run_once(path) == "idle"
    clock[0] += 60
    assert q.run_once(path) == "accepted"
    assert calls[0] == calls[1]
    assert calls[0][1]["timeout"] == (5, 30)
    assert calls[0][1]["idempotency_key"]
    assert enqueue(queue)["signup_status"] == "pending"
    assert q.run_once(path) == "idle"
    events = [r[0] for r in conn.execute("SELECT event_type FROM subscriber_events")]
    assert events.count("confirmation_sent") == 1
    assert "confirmation_delivered" not in events
    row = conn.execute("SELECT status,provider_message_id FROM confirmation_deliveries").fetchone()
    assert tuple(row) == ("ACCEPTED", "safe-message-1")
    assert conn.execute("SELECT payload FROM confirmation_outbox").fetchone()[0] is None


def test_exact_provider_duplicate_is_accepted_not_resent_or_marked_delivered(queue, monkeypatch):
    q, path, conn, _, _ = queue
    enqueue(queue)
    monkeypatch.setattr(q, "send_email", lambda *a, **k: response(400, {
        "code": "duplicate_parameter", "message": "Email for the idempotency key has already been processed"}))
    assert q.run_once(path) == "accepted"
    assert q.run_once(path) == "idle"
    assert conn.execute("SELECT provider_message_id FROM confirmation_deliveries").fetchone()[0] is None


def test_delete_scrubs_queued_confirmation_before_worker_runs(queue, monkeypatch):
    from services.subscriber_deletion import delete_subscriber_with_audit

    q, path, conn, _, payload = queue
    enqueue(queue)
    other = "other@example.invalid"
    conn.execute("INSERT INTO subscribers (id,email,status,confirmation_token_hash) VALUES (2,?,'PENDING',?)",
                 (other, "b" * 64))
    q.enqueue_confirmation(conn, subscriber_id=2, expected_token_hash="b" * 64,
                           placement="homepage_inline", payload={**payload, "to": [other], "html": "other link"})
    assert delete_subscriber_with_audit(conn, 1, "test-admin")
    assert tuple(conn.execute("SELECT state,payload FROM confirmation_outbox WHERE subscriber_id=1").fetchone()) == (
        "cancelled", None)
    sent = []

    def fake_send(message, **kwargs):
        sent.extend(message["to"])
        return response()

    monkeypatch.setattr(q, "send_email", fake_send)
    assert q.run_once(path) == "accepted"
    assert q.run_once(path) == "idle"
    assert sent == [other]


def test_delete_during_provider_call_cannot_restore_payload_or_retry(queue, monkeypatch):
    from services.subscriber_deletion import delete_subscriber_with_audit

    q, path, conn, _, _ = queue
    enqueue(queue)

    def in_flight(*args, **kwargs):
        assert delete_subscriber_with_audit(conn, 1, "test-admin")
        raise requests.ReadTimeout("synthetic ambiguous result")

    monkeypatch.setattr(q, "send_email", in_flight)
    assert q.run_once(path) == "stale"
    assert tuple(conn.execute("SELECT state,payload,lease_until FROM confirmation_outbox").fetchone()) == (
        "uncertain", None, None)
    assert q.run_once(path) == "idle"


def test_delete_scrubs_waiting_retry_without_claiming_it_was_never_sent(queue, monkeypatch):
    from services.subscriber_deletion import delete_subscriber_with_audit

    q, path, conn, clock, _ = queue
    enqueue(queue)
    calls = []

    def timeout(*args, **kwargs):
        calls.append(True)
        raise requests.ReadTimeout("synthetic ambiguous result")

    monkeypatch.setattr(q, "send_email", timeout)
    assert q.run_once(path) == "retry"
    assert delete_subscriber_with_audit(conn, 1, "test-admin")
    assert tuple(conn.execute("SELECT state,payload FROM confirmation_outbox").fetchone()) == ("uncertain", None)
    clock[0] += 300
    assert q.run_once(path) == "idle"
    assert len(calls) == 1


def test_failed_delete_rolls_back_confirmation_cleanup(queue):
    from services.subscriber_deletion import delete_subscriber_with_audit

    _, _, conn, _, _ = queue
    enqueue(queue)
    before = tuple(conn.execute("SELECT state,payload FROM confirmation_outbox").fetchone())
    conn.execute("""CREATE TRIGGER refuse_delete BEFORE DELETE ON subscribers
                    BEGIN SELECT RAISE(ABORT,'synthetic failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic failure"):
        delete_subscriber_with_audit(conn, 1, "test-admin")
    assert tuple(conn.execute("SELECT state,payload FROM confirmation_outbox").fetchone()) == before


def test_legacy_delivery_schema_does_not_strand_pending_signup(queue, monkeypatch):
    from unittest.mock import Mock

    q, path, conn, _, _ = queue
    # Historical shape from scripts/init_delivery_tracking.py, without its one-off data edits.
    conn.execute("""CREATE TABLE newsletter_deliveries (
        id INTEGER PRIMARY KEY AUTOINCREMENT, newsletter_id INTEGER, recipient_email TEXT,
        sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, status TEXT)""")
    conn.execute("""INSERT INTO newsletter_deliveries (newsletter_id, recipient_email, sent_at, status)
        VALUES (7, 'prior@example.invalid', '2026-01-01 12:00:00', 'ACCEPTED')""")
    conn.commit()
    send = Mock(return_value=response())
    monkeypatch.setattr(q, "send_email", send)
    assert enqueue(queue)["signup_status"] == "queued"
    assert q.run_once(path) == "accepted"
    assert q.run_once(path) == "idle"
    send.assert_called_once()
    assert conn.execute("SELECT status FROM subscribers").fetchone()[0] == "PENDING"
    assert tuple(conn.execute("SELECT status, email_provider FROM confirmation_deliveries").fetchone()) == (
        "ACCEPTED", "brevo"
    )
    assert [tuple(r) for r in conn.execute(
        "SELECT newsletter_id, recipient_email, sent_at, status, opened_at FROM newsletter_deliveries"
    )] == [(7, "prior@example.invalid", "2026-01-01 12:00:00", "ACCEPTED", None)]


@pytest.mark.parametrize("status", [400, 401, 403, 422])
def test_permanent_errors_do_not_retry_or_claim_acceptance(queue, monkeypatch, status):
    q, path, conn, clock, _ = queue
    enqueue(queue)
    monkeypatch.setattr(q, "send_email", lambda *a, **k: response(status, {"code": "duplicate_parameter", "message": "Other duplicate"}))
    assert q.run_once(path) == "failed"
    clock[0] += 60
    assert q.run_once(path) == "idle"
    assert enqueue(queue)["signup_status"] == "delivery_issue"
    assert conn.execute("SELECT COUNT(*) FROM subscriber_events WHERE event_type='confirmation_sent'").fetchone()[0] == 0


def test_worker_crash_lease_and_expired_idempotency_window_fail_closed(queue, monkeypatch):
    q, path, conn, clock, _ = queue
    enqueue(queue)
    conn.execute("UPDATE confirmation_outbox SET state='sending',first_attempt_at=?,lease_until=?,attempts=1", (clock[0], clock[0]+120))
    conn.commit()
    monkeypatch.setattr(q, "send_email", lambda *a, **k: pytest.fail("must not send"))
    assert q.run_once(path) == "idle"
    clock[0] += 601
    assert q.run_once(path) == "uncertain"
    assert enqueue(queue)["signup_status"] == "delivery_issue"
    assert q.run_once(path) == "idle"


@pytest.mark.parametrize("status", ["ACTIVE", "UNSUBSCRIBED", "BOUNCED", "SUPPRESSED"])
def test_status_changes_cancel_queued_delivery(queue, monkeypatch, status):
    q, path, conn, _, _ = queue
    enqueue(queue)
    conn.execute("UPDATE subscribers SET status=?", (status,))
    conn.commit()
    monkeypatch.setattr(q, "send_email", lambda *a, **k: pytest.fail("ineligible subscriber"))
    assert q.run_once(path) == "cancelled"


def test_receipt_migration_owns_write_lock_before_inspecting_columns(tmp_path):
    from contextlib import closing
    from services.resend_webhooks import ensure_resend_webhook_schema

    path = tmp_path / "migration.db"
    with closing(sqlite3.connect(path)) as worker, closing(sqlite3.connect(path, timeout=0)) as other:
        outcomes = []

        def probe(statement):
            if outcomes or "PRAGMA table_info" not in statement:
                return
            try:
                other.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                outcomes.append(exc.sqlite_errorcode)
            else:
                outcomes.append("second writer admitted")
                other.rollback()

        worker.set_trace_callback(probe)
        ensure_resend_webhook_schema(worker)
        assert outcomes == [sqlite3.SQLITE_BUSY]
        other.execute("BEGIN IMMEDIATE")  # Lock released before claiming or sending mail.


def test_concurrent_workers_only_one_sends_and_no_sql_lock_during_http(queue, monkeypatch):
    q, path, conn, _, _ = queue
    enqueue(queue)
    calls = []

    def send(*args, **kwargs):
        with sqlite3.connect(path, timeout=0.1) as other:
            other.execute("UPDATE subscribers SET signup_placement='homepage_inline'")
        calls.append(kwargs)
        return response()

    monkeypatch.setattr(q, "send_email", send)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: q.run_once(path), range(2)))
    assert sorted(results) == ["accepted", "idle"]
    assert len(calls) == 1


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_transient_http_errors_retry_with_bounded_attempts(queue, monkeypatch, status):
    q, path, conn, clock, _ = queue
    enqueue(queue)
    monkeypatch.setattr(q, "send_email", lambda *a, **k: response(status))
    for expected in ["retry", "retry", "retry", "uncertain"]:
        assert q.run_once(path) == expected
        clock[0] += 120
    assert q.run_once(path) == "idle"
    assert conn.execute("SELECT attempts FROM confirmation_outbox").fetchone()[0] == 4


def test_queue_rejects_copy_recipients_and_mismatched_email(queue):
    _, _, _, _, payload = queue
    payload["cc"] = []
    with pytest.raises(ValueError):
        enqueue(queue)
    del payload["cc"]
    payload["to"] = ["someoneelse@example.com"]
    with pytest.raises(ValueError):
        enqueue(queue)


def test_brevo_queue_header_matches_documented_spelling():
    from services.email_provider import build_brevo_payload
    result = build_brevo_payload({"from": "briefing@dailyaiwire.news", "to": ["reader@example.com"]},
                                 idempotency_key="safe-key")
    assert result["headers"] == {"idempotencyKey": "safe-key"}


def test_stale_worker_cannot_record_second_acceptance(queue, monkeypatch):
    q, path, conn, _, _ = queue
    enqueue(queue)

    def send(*a, **k):
        # A restarted worker has already completed this same send.
        with sqlite3.connect(path) as other:
            other.execute("UPDATE confirmation_outbox SET attempts=2,state='accepted',payload=NULL")
        return response()

    monkeypatch.setattr(q, "send_email", send)
    assert q.run_once(path) == "stale"
    assert conn.execute("SELECT COUNT(*) FROM subscriber_events WHERE event_type='confirmation_sent'").fetchone()[0] == 0


def test_public_signup_queues_brevo_without_calling_provider(client, monkeypatch):
    import re
    import db
    import newsletter_sender
    from services import confirmation_queue, email_provider
    from services.subscribers import ensure_subscribers_schema, ensure_subscriber_events_schema

    monkeypatch.setenv("CONFIRMATION_QUEUE_ENABLED", "1")
    monkeypatch.setattr(newsletter_sender, "EMAIL_PROVIDER", "brevo")
    monkeypatch.setattr(newsletter_sender, "BREVO_API_KEY", "test-key")
    monkeypatch.setattr(newsletter_sender.requests, "post", lambda *a, **k: pytest.fail("network in signup"))
    with sqlite3.connect(db.DB_PATH) as conn:
        ensure_subscribers_schema(conn)
        ensure_subscriber_events_schema(conn)
        conn.execute("DELETE FROM subscribers")
        conn.execute("DELETE FROM subscriber_events")
        for table in ["confirmation_outbox", "confirmation_deliveries"]:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                conn.execute(f"DELETE FROM {table}")
    import time
    data = {"email": "queued-reader@example.com", "form_loaded_at": str(time.time()-10),
            "subscribe_placement": "homepage_inline", "newsletter_website": ""}
    for _ in range(2):
        result = client.post("/subscribe", data=data, headers={"User-Agent": "Real browser test"})
        assert "status=queued" in result.headers["Location"]
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT COUNT(*) FROM confirmation_outbox").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM subscriber_events WHERE event_type='confirmation_sent'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM subscriber_events WHERE event_type='confirmation_failed'").fetchone()[0] == 0
    page = client.get("/thank-you?status=queued")
    assert b"saved" in page.data
    assert b"automatically" in page.data

    delivered = []

    def fake_brevo(url, *, json, **kwargs):
        assert url == email_provider.BREVO_API_URL
        assert json["to"] == [{"email": data["email"]}]
        assert json["headers"]["idempotencyKey"]
        delivered.append(json["htmlContent"])
        return response()

    monkeypatch.setenv("DAILYAIWIRE_EMAIL_PROVIDER", "brevo")
    monkeypatch.setenv("BREVO_API_KEY", "synthetic-only")
    monkeypatch.setattr(email_provider.requests, "post", fake_brevo)
    assert confirmation_queue.run_once(db.DB_PATH) == "accepted"
    assert confirmation_queue.run_once(db.DB_PATH) == "idle"
    assert len(delivered) == 1
    link = re.search(r'/confirm-subscription/[A-Za-z0-9._~-]+', delivered[0]).group()
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT status FROM subscribers WHERE email=?", (data["email"],)).fetchone() == ("PENDING",)
    assert "status=confirmed" in client.get(link).headers["Location"]
    assert "status=invalid" in client.get(link).headers["Location"]
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT status, confirmation_token_hash FROM subscribers WHERE email=?",
                            (data["email"],)).fetchone() == ("ACTIVE", None)


def test_new_generation_gets_one_replacement_after_accepted_send(queue, monkeypatch):
    q, path, conn, _, payload = queue
    calls = []

    def send(payload, **kwargs):
        calls.append((payload["html"], kwargs["idempotency_key"]))
        return response(data={"messageId": f"fake-{len(calls)}"})

    monkeypatch.setattr(q, "send_email", send)
    assert enqueue(queue)["signup_status"] == "queued"
    assert q.run_once(path) == "accepted"
    assert enqueue(queue)["signup_status"] == "pending"
    assert q.run_once(path) == "idle"
    new_hash = "b" * 64
    conn.execute("UPDATE subscribers SET confirmation_token_hash=? WHERE id=1", (new_hash,))
    replacement = dict(payload, html="Synthetic replacement link")
    for _ in range(2):
        assert q.enqueue_confirmation(conn, payload=replacement, subscriber_id=1,
                                      placement="homepage_inline", expected_token_hash=new_hash)["signup_status"] == "queued"
    assert q.run_once(path) == "accepted"
    assert q.run_once(path) == "idle"
    assert [html for html, _ in calls] == [payload["html"], replacement["html"]]
    assert len({key for _, key in calls}) == 2
    receipts = conn.execute("SELECT token_hash,provider_message_id FROM confirmation_deliveries ORDER BY id")
    assert [tuple(row) for row in receipts] == [("a" * 64, "fake-1"), (new_hash, "fake-2")]


@pytest.mark.parametrize("status,expected", [("DELIVERED", "pending"), ("FAILED", "delivery_issue")])
def test_direct_receipt_only_applies_to_its_own_generation(queue, status, expected):
    from services.resend_webhooks import record_confirmation_delivery
    q, _, conn, _, payload = queue
    record_confirmation_delivery(conn, subscriber_id=1, provider_message_id="direct",
                                 email_provider="brevo", token_hash="a" * 64)
    conn.execute("UPDATE confirmation_deliveries SET status=?", (status,))
    assert enqueue(queue)["signup_status"] == expected
    conn.execute("UPDATE subscribers SET confirmation_token_hash=?", ("b" * 64,))
    assert q.enqueue_confirmation(conn, payload=dict(payload, html="Replacement"), subscriber_id=1,
                                  placement="inline", expected_token_hash="b" * 64)["signup_status"] == "queued"


def test_legacy_receipt_holds_only_the_generation_observed_at_upgrade(queue):
    q, _, conn, _, payload = queue
    conn.execute("""CREATE TABLE confirmation_deliveries
                    (id INTEGER PRIMARY KEY, subscriber_id INTEGER, status TEXT)""")
    conn.execute("INSERT INTO confirmation_deliveries VALUES (1, 1, 'DELIVERED')")
    conn.commit()
    result = enqueue(queue)
    assert (result["signup_status"], result["accepted"]) == ("delivery_issue", False)
    assert conn.execute("SELECT COUNT(*) FROM confirmation_outbox").fetchone()[0] == 0
    conn.execute("UPDATE subscribers SET confirmation_token_hash=?", ("b" * 64,))
    assert q.enqueue_confirmation(conn, payload=dict(payload, html="Replacement"), subscriber_id=1,
                                  placement="inline", expected_token_hash="b" * 64)["signup_status"] == "queued"


def test_upgrade_recognizes_an_old_queue_receipt_for_a_provably_different_token(queue):
    q, _, conn, _, payload = queue
    enqueue(queue)
    conn.execute("""UPDATE confirmation_outbox SET state='accepted',payload=NULL,
                    provider_message_id='known-receipt'""")
    conn.execute("""CREATE TABLE confirmation_deliveries
                    (id INTEGER PRIMARY KEY, subscriber_id INTEGER, status TEXT,
                     email_provider TEXT, provider_message_id TEXT)""")
    conn.execute("INSERT INTO confirmation_deliveries VALUES (1, 1, 'DELIVERED', 'brevo', 'known-receipt')")
    conn.execute("UPDATE subscribers SET confirmation_token_hash=?", ("b" * 64,))
    result = q.enqueue_confirmation(conn, payload=dict(payload, html="Replacement"), subscriber_id=1,
                                    placement="inline", expected_token_hash="b" * 64)
    assert result["signup_status"] == "queued"
    assert conn.execute("SELECT token_hash FROM confirmation_deliveries").fetchone()[0] == "a" * 64


def test_sync_signup_then_queue_uses_sent_generation_not_latest_subscriber_token(client, monkeypatch):
    import db
    import newsletter_sender
    import time
    from services.subscribers import ensure_subscribers_schema

    addr = "r9-switch@example.invalid"
    data = {"email": addr, "form_loaded_at": str(time.time() - 10),
            "subscribe_placement": "homepage_inline", "newsletter_website": ""}
    monkeypatch.setattr(newsletter_sender, "EMAIL_PROVIDER", "brevo")
    monkeypatch.setattr(newsletter_sender, "BREVO_API_KEY", "synthetic")
    monkeypatch.setenv("CONFIRMATION_QUEUE_ENABLED", "0")
    with sqlite3.connect(db.DB_PATH) as conn:
        ensure_subscribers_schema(conn)
        def accept(*args, **kwargs):
            # A replacement is issued while the first provider call is in flight.
            old, = conn.execute("SELECT confirmation_token_hash FROM subscribers WHERE email=?", (addr,)).fetchone()
            assert old and old != "b" * 64
            conn.execute("UPDATE subscribers SET confirmation_token_hash=? WHERE email=?", ("b" * 64, addr))
            conn.commit()
            return response(data={"messageId": "immediate-r9"})

        monkeypatch.setattr(newsletter_sender, "_post_private_email", accept)
        def submit():
            return client.post("/subscribe", data=data, headers={"User-Agent": "Synthetic browser"}).headers["Location"]
        assert "status=pending" in submit()
        monkeypatch.setenv("CONFIRMATION_QUEUE_ENABLED", "1")
        monkeypatch.setattr(newsletter_sender, "_post_private_email", lambda *a, **k: pytest.fail("sync send"))
        for _ in range(2):
            assert "status=queued" in submit()
        old, = conn.execute("SELECT token_hash FROM confirmation_deliveries WHERE provider_message_id='immediate-r9'").fetchone()
        assert old and old != "b" * 64
        assert conn.execute("""SELECT COUNT(*) FROM confirmation_outbox o JOIN subscribers s
                               ON o.subscriber_id=s.id WHERE s.email=? AND o.token_hash=?""",
                            (addr, "b" * 64)).fetchone()[0] == 1


def test_database_failure_after_provider_acceptance_retries_same_identity(queue, monkeypatch):
    from services import resend_webhooks
    q, path, conn, clock, _ = queue
    enqueue(queue)
    original_record = resend_webhooks.record_confirmation_delivery
    calls = []

    def send(*args, **kwargs):
        calls.append(kwargs["idempotency_key"])
        if len(calls) == 1:
            return response()
        return response(400, {"code": "duplicate_parameter",
                              "message": "Email for the idempotency key has already been processed"})

    monkeypatch.setattr(q, "send_email", send)
    monkeypatch.setattr(resend_webhooks, "record_confirmation_delivery",
                        lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    with pytest.raises(sqlite3.OperationalError):
        q.run_once(path)
    assert conn.execute("SELECT state FROM confirmation_outbox").fetchone()[0] == "sending"
    clock[0] += 121
    monkeypatch.setattr(resend_webhooks, "record_confirmation_delivery", original_record)
    assert q.run_once(path) == "accepted"
    assert calls[0] == calls[1]
    assert conn.execute("SELECT COUNT(*) FROM confirmation_deliveries").fetchone()[0] == 1


def test_network_failures_do_not_log_sensitive_exception_text(queue, monkeypatch, caplog):
    q, path, _, _, _ = queue
    enqueue(queue)
    monkeypatch.setattr(q, "send_email", lambda *a, **k: (_ for _ in ()).throw(
        requests.ReadTimeout("secret-and-reader@example.com")))
    assert q.run_once(path) == "retry"
    assert "secret-and-reader@example.com" not in caplog.text


def test_concurrent_token_rotation_cannot_queue_stale_link(queue):
    _, _, conn, _, _ = queue
    conn.execute("UPDATE subscribers SET confirmation_token_hash=?", ("b" * 64,))
    conn.commit()
    with pytest.raises(ValueError, match="token changed"):
        enqueue(queue)
    assert conn.execute("SELECT COUNT(*) FROM confirmation_outbox").fetchone()[0] == 0


def test_acceptance_and_audit_rollback_together_when_event_recording_crashes(queue, monkeypatch):
    q, path, conn, _, _ = queue
    enqueue(queue)
    monkeypatch.setattr(q, "send_email", lambda *a, **k: response())
    monkeypatch.setattr(q, "_event", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError, match="crash"):
        q.run_once(path)
    row = conn.execute("SELECT state,payload FROM confirmation_outbox").fetchone()
    assert row[0] == "sending"
    assert row[1] is not None
    assert conn.execute("SELECT COUNT(*) FROM confirmation_deliveries").fetchone()[0] == 0
