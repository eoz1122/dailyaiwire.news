"""Normalize Brevo transactional events into DailyAIWire delivery state."""

from datetime import datetime, timezone
import hashlib
import logging
import sqlite3
from typing import Any, Mapping

from db import get_db_connection
from services.resend_webhooks import ensure_resend_webhook_schema
from services.subscribers import record_subscriber_event


logger = logging.getLogger("brevo_webhooks")

BREVO_EVENT_MAP = {
    "request": "email.sent",
    "sent": "email.sent",
    "delivered": "email.delivered",
    "opened": "email.opened",
    "unique_opened": "email.opened",
    "click": "email.clicked",
    "soft_bounce": "email.failed",
    "deferred": "email.delivery_delayed",
    "hard_bounce": "email.bounced",
    "invalid": "email.bounced",
    "blocked": "email.suppressed",
    "spam": "email.complained",
    "error": "email.failed",
    "unsubscribed": "email.suppressed",
}

EVENT_STATE = {
    "email.sent": ("SENT", "sent_at"),
    "email.delivery_delayed": ("DELAYED", "delayed_at"),
    "email.delivered": ("DELIVERED", "delivered_at"),
    "email.bounced": ("BOUNCED", "bounced_at"),
    "email.complained": ("COMPLAINED", "complained_at"),
    "email.failed": ("FAILED", "failed_at"),
    "email.suppressed": ("SUPPRESSED", "suppressed_at"),
}
STATUS_RANK = {
    "ACCEPTED": 10,
    "SENT": 20,
    "DELAYED": 25,
    "DELIVERED": 30,
    "FAILED": 40,
    "SUPPRESSED": 50,
    "BOUNCED": 60,
    "COMPLAINED": 70,
}


def brevo_event_id(payload: Mapping[str, Any]) -> str:
    """Build a stable id when Brevo retries an event delivery."""
    message_id = str(payload.get("message-id") or payload.get("messageId") or "")
    event = str(payload.get("event") or "")
    timestamp = str(payload.get("ts_event") or payload.get("ts") or "")
    webhook_id = str(payload.get("id") or "")
    source = f"{message_id}|{event}|{timestamp}|{webhook_id}".encode()
    return "brevo-" + hashlib.sha256(source).hexdigest()[:64]


def _event_time(payload: Mapping[str, Any]) -> str | None:
    timestamp = payload.get("ts_event") or payload.get("ts")
    try:
        if timestamp is not None:
            return datetime.fromtimestamp(
                float(timestamp), tz=timezone.utc
            ).isoformat()
    except (TypeError, ValueError, OverflowError):
        pass
    value = payload.get("date")
    return str(value)[:64] if value else None


def _message_id(payload: Mapping[str, Any]) -> str:
    return str(payload.get("message-id") or payload.get("messageId") or "")[:255]


def _record_suppression(
    conn: sqlite3.Connection,
    *,
    email: str,
    status: str,
    reason: str,
    placement: str,
    subscriber_id: int | None = None,
) -> None:
    if subscriber_id is None:
        result = conn.execute(
            """
            UPDATE subscribers
            SET status = ?, confirmation_token_hash = NULL
            WHERE lower(email) = lower(?) AND status = 'ACTIVE'
            """,
            (status, email),
        )
    else:
        result = conn.execute(
            """
            UPDATE subscribers
            SET status = ?, confirmation_token_hash = NULL
            WHERE id = ? AND status IN ('PENDING', 'ACTIVE')
            """,
            (status, subscriber_id),
        )
    if result.rowcount:
        record_subscriber_event(
            conn,
            email=email,
            event_type="provider_suppressed",
            reason=reason,
            ip_hash=None,
            user_agent="brevo-webhook",
            referrer="",
            source_path="/api/webhooks/brevo",
            placement=placement or "unknown",
        )


def _update_delivery(
    conn: sqlite3.Connection,
    *,
    table: str,
    delivery_id: int,
    current_status: str,
    event_type: str,
    event_time: str | None,
    bounce_type: str | None,
) -> None:
    if event_type == "email.opened":
        conn.execute(
            f"""
            UPDATE {table}
            SET opened_at = COALESCE(opened_at, ?),
                last_event_at = ?, last_event_type = ?
            WHERE id = ?
            """,
            (event_time, event_time, event_type, delivery_id),
        )
        return
    if event_type == "email.clicked":
        conn.execute(
            f"""
            UPDATE {table}
            SET clicked_at = COALESCE(clicked_at, ?),
                last_event_at = ?, last_event_type = ?
            WHERE id = ?
            """,
            (event_time, event_time, event_type, delivery_id),
        )
        return

    new_status, timestamp_column = EVENT_STATE.get(
        event_type, (current_status, "last_event_at")
    )
    status_to_store = current_status
    if STATUS_RANK.get(new_status, 0) >= STATUS_RANK.get(current_status, 0):
        status_to_store = new_status
    delivered_at = event_time if event_type == "email.delivered" else None
    conn.execute(
        f"""
        UPDATE {table}
        SET status = ?,
            {timestamp_column} = COALESCE({timestamp_column}, ?),
            delivered_at = COALESCE(delivered_at, ?),
            last_event_at = ?, last_event_type = ?,
            bounce_type = COALESCE(?, bounce_type)
        WHERE id = ?
        """,
        (
            status_to_store,
            event_time,
            delivered_at,
            event_time,
            event_type,
            bounce_type,
            delivery_id,
        ),
    )


def process_brevo_event(event_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Persist one Brevo event and apply it at most once."""
    raw_event = str(payload.get("event") or "").strip().lower()
    event_type = BREVO_EVENT_MAP.get(raw_event)
    message_id = _message_id(payload)
    if not event_id or not event_type or not message_id:
        raise ValueError("Invalid Brevo webhook event")

    event_time = _event_time(payload)
    recipient_email = str(payload.get("email") or "")[:320]
    bounce_type = "Permanent" if raw_event in {"hard_bounce", "invalid"} else None
    conn = get_db_connection()
    try:
        ensure_resend_webhook_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        inserted = conn.execute(
            """
            INSERT OR IGNORE INTO newsletter_provider_events (
                event_id, event_type, email_provider, provider_message_id,
                processing_result, event_created_at
            ) VALUES (?, ?, 'brevo', ?, 'RECEIVED', ?)
            """,
            (event_id[:255], event_type, message_id, event_time),
        )
        if inserted.rowcount == 0:
            conn.rollback()
            return {"duplicate": True, "matched": False}

        delivery = conn.execute(
            """
            SELECT id, newsletter_id, recipient_email, status
            FROM newsletter_deliveries
            WHERE provider_message_id = ? AND email_provider = 'brevo'
            LIMIT 1
            """,
            (message_id,),
        ).fetchone()
        confirmation = None
        if not delivery:
            confirmation = conn.execute(
                """
                SELECT c.id, c.subscriber_id, c.status, c.placement, s.id AS live_subscriber_id, s.email
                    AS recipient_email
                FROM confirmation_deliveries c
                LEFT JOIN subscribers s ON s.id = c.subscriber_id
                WHERE c.provider_message_id = ?
                  AND c.email_provider = 'brevo'
                LIMIT 1
                """,
                (message_id,),
            ).fetchone()

        if not delivery and not confirmation:
            conn.execute(
                """
                UPDATE newsletter_provider_events
                SET processing_result = 'UNMATCHED'
                WHERE event_id = ?
                """,
                (event_id[:255],),
            )
            conn.commit()
            logger.warning("Unmatched Brevo event %s", event_type)
            return {"duplicate": False, "matched": False}

        target = confirmation or delivery
        target_table = "confirmation_deliveries" if confirmation else "newsletter_deliveries"
        _update_delivery(
            conn,
            table=target_table,
            delivery_id=target["id"],
            current_status=target["status"] or "ACCEPTED",
            event_type=event_type,
            event_time=event_time,
            bounce_type=bounce_type,
        )

        suppress = event_type in {
            "email.complained",
            "email.suppressed",
            "email.bounced",
        }
        # Orphan receipts remain measurable, but must never affect a new signup
        # via the callback's email address or create fresh subscriber activity.
        live_confirmation = confirmation is not None and confirmation["live_subscriber_id"] is not None
        if suppress and (delivery is not None or live_confirmation):
            status = "COMPLAINED" if event_type == "email.complained" else (
                "BOUNCED" if event_type == "email.bounced" else "SUPPRESSED"
            )
            _record_suppression(
                conn,
                email=target["recipient_email"] or recipient_email,
                status=status,
                reason=f"brevo_{raw_event}",
                placement=target["placement"] if confirmation else "provider",
                subscriber_id=target["subscriber_id"] if confirmation else None,
            )
        if live_confirmation and event_type in {"email.delivered", "email.failed"}:
            record_subscriber_event(
                conn,
                email=target["recipient_email"],
                event_type=(
                    "confirmation_delivered"
                    if event_type == "email.delivered"
                    else "confirmation_delivery_failed"
                ),
                reason=f"brevo_{raw_event}",
                ip_hash=None,
                user_agent="brevo-webhook",
                referrer="",
                source_path="/api/webhooks/brevo",
                placement=target["placement"] or "unknown",
            )

        conn.execute(
            """
            UPDATE newsletter_provider_events
            SET matched_delivery_id = ?,
                matched_confirmation_delivery_id = ?,
                processing_result = 'PROCESSED'
            WHERE event_id = ?
            """,
            (
                target["id"] if delivery else None,
                target["id"] if confirmation else None,
                event_id[:255],
            ),
        )
        conn.commit()
        return {"duplicate": False, "matched": True}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
