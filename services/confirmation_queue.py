"""Durable, single-recipient Brevo confirmation outbox with bounded retries."""

import json
import logging
import os
import sqlite3
import time
import uuid

import requests

from services.confirmation_receipts import ensure_generation_scope
from services.email_provider import DEFAULT_PROVIDER, send_email
from services.subscribers import record_subscriber_event

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 4
# Stay below Brevo's documented 15-minute idempotency TTL, including HTTP time.
RETRY_WINDOW = 600
LEASE_SECONDS = 120
HTTP_TIMEOUT = (5, 30)
TERMINAL = {"accepted", "failed", "uncertain", "cancelled"}


def ensure_queue_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS confirmation_outbox (
            id TEXT PRIMARY KEY,
            subscriber_id INTEGER NOT NULL,
            token_hash TEXT NOT NULL,
            payload TEXT,
            placement TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            next_attempt_at REAL NOT NULL,
            first_attempt_at REAL,
            lease_until REAL,
            provider_message_id TEXT,
            last_error TEXT,
            UNIQUE(subscriber_id, token_hash)
        )
    """)


def _event(conn, row, email, event_type, reason):
    record_subscriber_event(
        conn, email=email, event_type=event_type, reason=reason,
        ip_hash=None, user_agent="confirmation-worker", referrer="",
        source_path="/subscribe", placement=row["placement"],
    )


def _signup_result(state):
    status = "pending" if state == "accepted" else (
        "delivery_issue" if state in TERMINAL else "queued"
    )
    return {"accepted": state == "accepted", "message_id": None,
            "signup_status": status}


def enqueue_confirmation(conn, *, payload, subscriber_id, placement, expected_token_hash):
    """Commit one immutable send per subscriber/token, without network calls."""
    return _reserve_confirmation(conn, payload=payload, subscriber_id=subscriber_id, placement=placement,
                                 expected_token_hash=expected_token_hash, inline_id=None)


def _reserve_confirmation(conn, *, payload, subscriber_id, placement, expected_token_hash, inline_id):
    """Return a signup result, or None if this caller owns the inline attempt."""
    ensure_queue_schema(conn)
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        has_receipts = ensure_generation_scope(conn)
        subscriber = conn.execute(
            "SELECT email,status,confirmation_token_hash FROM subscribers WHERE id=?",
            (subscriber_id,),
        ).fetchone()
        if not subscriber or subscriber[1] != "PENDING" or not subscriber[2]:
            raise ValueError("Confirmation requires a pending subscriber")
        if subscriber[2] != expected_token_hash:
            raise ValueError("Confirmation token changed before queueing")
        if payload.get("to") != [subscriber[0]] or "cc" in payload or "bcc" in payload:
            raise ValueError("Confirmation requires exactly one matching recipient")
        existing = conn.execute(
            "SELECT state,last_error FROM confirmation_outbox WHERE subscriber_id=? AND token_hash=?",
            (subscriber_id, subscriber[2]),
        ).fetchone()
        if existing and tuple(existing) == ("failed", "inline_rejected"):
            conn.execute("DELETE FROM confirmation_outbox WHERE subscriber_id=? AND token_hash=?",
                         (subscriber_id, expected_token_hash))
        elif existing:
            conn.commit()
            if tuple(existing) == ("sending", "inline_unconfirmed"):
                return _signup_result("uncertain")
            return _signup_result(existing[0])
        if has_receipts:
            previous = conn.execute(
                """SELECT status FROM confirmation_deliveries WHERE subscriber_id=? AND token_hash=?
                   ORDER BY id DESC LIMIT 1""", (subscriber_id, expected_token_hash),
            ).fetchone()
            if previous:
                conn.commit()
                return _signup_result("accepted" if previous[0] in {
                    "ACCEPTED", "SENT", "DELIVERED", "DELAYED", "OPENED", "CLICKED"
                } else "failed")
            if conn.execute(
                "SELECT 1 FROM confirmation_deliveries WHERE subscriber_id=? AND legacy_hold_hash=? LIMIT 1",
                (subscriber_id, expected_token_hash),
            ).fetchone():
                conn.commit()
                return _signup_result("uncertain")
        now = time.time()
        if inline_id:
            # No payload or lease: the timer must never replay an inline claim.
            conn.execute("""
                INSERT INTO confirmation_outbox
                    (id,subscriber_id,token_hash,placement,state,attempts,last_error,
                     first_attempt_at,created_at,next_attempt_at)
                VALUES (?,?,?,?,'sending',1,'inline_unconfirmed',?,?,?)
            """, (inline_id, subscriber_id, expected_token_hash, placement, now, now, now))
            conn.commit()
            return None
        conn.execute(
            """INSERT INTO confirmation_outbox
               (id,subscriber_id,token_hash,payload,placement,created_at,next_attempt_at)
               VALUES (?,?,?,?,?,?,?)""",
            (str(uuid.uuid4()), subscriber_id, subscriber[2], json.dumps(payload),
             placement, now, now),
        )
        _event(conn, {"placement": placement}, subscriber[0], "confirmation_queued", "durable_queue")
        conn.commit()
        return _signup_result("queued")
    except Exception:
        conn.rollback()
        raise


def _finish(conn, row, state, reason, message_id=None, *, email=None):
    """Keep receipts atomic; an inline rejection must survive audit failure."""
    updated = conn.execute(
        """UPDATE confirmation_outbox SET state=?,last_error=?,provider_message_id=?,
           lease_until=NULL,next_attempt_at=?,payload=CASE WHEN ? THEN NULL ELSE payload END
           WHERE id=? AND attempts=? AND state IN ('queued','retry','sending')""",
        (state, reason, message_id, time.time() + min(30 * 2 ** (row["attempts"] - 1), 120),
         state in TERMINAL, row["id"], row["attempts"]),
    )
    if not updated.rowcount:
        conn.rollback()
        return "stale"
    if email is None:
        email = json.loads(row["payload"])["to"][0]
    if state == "accepted":
        from services.resend_webhooks import record_confirmation_delivery
        record_confirmation_delivery(conn, subscriber_id=row["subscriber_id"],
                                     provider_message_id=message_id,
                                     email_provider="brevo", placement=row["placement"],
                                     token_hash=row["token_hash"], ensure_schema=False)
        _event(conn, row, email, "confirmation_sent", reason)
    elif (state, reason) == ("failed", "inline_rejected"):
        # A known rejection is safe to retry even if the secondary audit fails.
        conn.commit()
        try:
            with conn:
                _event(conn, row, email, "confirmation_failed", reason)
        except sqlite3.Error:
            logger.warning("Inline confirmation rejection saved; audit event not recorded")
    elif state in {"failed", "uncertain"}:
        _event(conn, row, email, "confirmation_failed", reason)
    elif state == "retry":
        _event(conn, row, email, "confirmation_retry", reason)
    conn.commit()
    logger.info("Confirmation queue outcome=%s reason=%s attempt=%s", state, reason, row["attempts"])
    return state


def send_inline_confirmation(conn, *, payload, subscriber_id, placement, expected_token_hash, post_private):
    from services.resend_webhooks import ensure_resend_webhook_schema

    ensure_resend_webhook_schema(conn)
    key = str(uuid.uuid4())
    existing = _reserve_confirmation(conn, payload=payload, subscriber_id=subscriber_id, placement=placement,
                                     expected_token_hash=expected_token_hash, inline_id=key)
    if existing is not None:
        return existing
    email = payload["to"][0]
    row = dict(id=key, subscriber_id=subscriber_id, token_hash=expected_token_hash,
               placement=placement, attempts=1)
    message_id = None
    try:
        response = post_private(payload, email, idempotency_key=key)
    except requests.RequestException:
        state, reason = "uncertain", "provider_network_error"
    else:
        if response.status_code in (200, 201):
            state, reason = "accepted", "provider_accepted"
            try:
                data = response.json()
            except ValueError:
                data = None
            if isinstance(data, dict) and data.get("messageId"):
                message_id = str(data["messageId"])[:255]
        elif response.status_code in (401, 403, 422, 429):
            state, reason = "failed", "inline_rejected"
        else:
            state, reason = "uncertain", f"provider_http_{response.status_code}"
    with conn:
        outcome = _finish(conn, row, state, reason, message_id, email=email)
    return _signup_result("uncertain" if outcome == "stale" else outcome)


def run_once(db_path):
    """Claim one due send, release SQLite before HTTP, then commit the outcome."""
    if os.getenv("DAILYAIWIRE_EMAIL_PROVIDER", DEFAULT_PROVIDER).strip().lower() != "brevo" or not os.getenv("BREVO_API_KEY"):
        return "disabled"
    conn = sqlite3.connect(db_path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        ensure_queue_schema(conn)
        conn.commit()
        # The legacy schema helper commits internally. Run it before claiming,
        # never between persisting acceptance and its delivery/event records.
        from services.resend_webhooks import ensure_resend_webhook_schema
        ensure_resend_webhook_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()
        row = conn.execute(
            """SELECT * FROM confirmation_outbox
               WHERE (state IN ('queued','retry') AND next_attempt_at<=?)
                  OR (state='sending' AND lease_until<=?)
               ORDER BY next_attempt_at LIMIT 1""", (now, now),
        ).fetchone()
        if not row:
            conn.commit()
            return "idle"
        row = dict(row)
        subscriber = conn.execute(
            "SELECT email,status,confirmation_token_hash FROM subscribers WHERE id=?",
            (row["subscriber_id"],),
        ).fetchone()
        payload = json.loads(row["payload"])
        if (not subscriber or subscriber["status"] != "PENDING"
                or subscriber["confirmation_token_hash"] != row["token_hash"]
                or payload.get("to") != [subscriber["email"]]):
            return _finish(conn, row, "cancelled", "subscriber_no_longer_eligible")
        if (row["attempts"] >= MAX_ATTEMPTS or
                (row["first_attempt_at"] is not None and now - row["first_attempt_at"] >= RETRY_WINDOW)):
            return _finish(conn, row, "uncertain", "retry_window_exhausted")
        row["attempts"] += 1
        conn.execute(
            """UPDATE confirmation_outbox SET state='sending', attempts=?, lease_until=?,
               first_attempt_at=COALESCE(first_attempt_at,?) WHERE id=?""",
            (row["attempts"], now + LEASE_SECONDS, now, row["id"]),
        )
        conn.commit()
        try:
            response = send_email(payload, provider="brevo", expected_email=subscriber["email"],
                                  idempotency_key=row["id"], brevo_api_key=os.environ["BREVO_API_KEY"],
                                  timeout=HTTP_TIMEOUT)
        except requests.RequestException:
            state = "retry" if row["attempts"] < MAX_ATTEMPTS else "uncertain"
            return _finish(conn, row, state, "provider_network_error")
        try:
            data = response.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if response.status_code in (200, 201):
            message_id = data.get("messageId")
            return _finish(conn, row, "accepted", "provider_accepted",
                           str(message_id)[:255] if message_id else None)
        if (response.status_code == 400 and data.get("code") == "duplicate_parameter"
                and data.get("message") == "Email for the idempotency key has already been processed"):
            return _finish(conn, row, "accepted", "provider_duplicate_confirmed")
        if response.status_code == 429 or response.status_code >= 500:
            state = "retry" if row["attempts"] < MAX_ATTEMPTS else "uncertain"
        else:
            state = "failed"
        return _finish(conn, row, state, f"provider_http_{response.status_code}")
    finally:
        conn.close()
