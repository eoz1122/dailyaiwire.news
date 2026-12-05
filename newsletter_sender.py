import sqlite3
import json
import os
import hmac
import hashlib
import logging
import re
import requests
import time
from datetime import datetime
from dotenv import load_dotenv
from markupsafe import escape
from db import DB_PATH
from services import newsletter_attempts
from services.newsletter_schema import ensure_newsletter_tables
from services.email_provider import DEFAULT_PROVIDER, provider_is_configured, send_email

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(PROJECT_ROOT, '.env'))

logger = logging.getLogger('newsletter')

RESEND_API_KEY = os.getenv("RESEND_API_KEY")
BREVO_API_KEY = os.getenv("BREVO_API_KEY")
EMAIL_PROVIDER = os.getenv("DAILYAIWIRE_EMAIL_PROVIDER", DEFAULT_PROVIDER).strip().lower()
SENDER_EMAIL = "briefing@dailyaiwire.news"  # Verified Domain Sender
RESEND_API_URL = "https://api.resend.com/emails"
RESEND_TIMEOUT_SECONDS = 10
NEWSLETTER_LOCK_TIMEOUT_HOURS = 2
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _tracking_token(newsletter_id, email):
    """Generate a one-way HMAC token for newsletter open tracking (F-03).
    Replaces raw PII (email) in tracking URLs with an opaque token."""
    secret = os.getenv('SECRET_KEY')
    if not secret:
        raise RuntimeError("SECRET_KEY is required for newsletter tracking tokens.")
    msg = f"{newsletter_id}:{email}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()[:16]


def _newsletter_issue_context(newsletter_row):
    """Build display-friendly issue/date labels for the weekly briefing masthead."""
    raw_date = (
        newsletter_row["scheduled_date"]
        or newsletter_row["created_at"]
        or ""
    )
    try:
        parsed = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
    except Exception:
        parsed = datetime.utcnow()

    iso_week = parsed.isocalendar().week
    return {
        "newsletter_date_display": parsed.strftime("%d %b %Y").upper(),
        "newsletter_issue_label": f"W{iso_week:02d} · {parsed.year}",
    }


def ensure_newsletter_delivery_safety_schema(conn):
    """Add broadcast locking, audit fields, and recipient idempotency."""
    ensure_newsletter_tables(conn)
    newsletter_columns = {
        row["name"] if hasattr(row, "keys") else row[1]
        for row in conn.execute("PRAGMA table_info(newsletters)").fetchall()
    }
    newsletter_migrations = {
        "broadcast_generation": "ALTER TABLE newsletters ADD COLUMN broadcast_generation INTEGER NOT NULL DEFAULT 0",
        "broadcast_started_at": "ALTER TABLE newsletters ADD COLUMN broadcast_started_at TIMESTAMP",
        "broadcast_finished_at": "ALTER TABLE newsletters ADD COLUMN broadcast_finished_at TIMESTAMP",
        "last_send_error": "ALTER TABLE newsletters ADD COLUMN last_send_error TEXT",
    }
    for column, ddl in newsletter_migrations.items():
        if column not in newsletter_columns:
            logger.info("MIGRATION: Adding newsletters.%s...", column)
            conn.execute(ddl)

    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_newsletter_delivery_recipient
        ON newsletter_deliveries (newsletter_id, recipient_email COLLATE NOCASE)
        """
    )
    newsletter_attempts.ensure_schema(conn)
    from services.resend_webhooks import ensure_resend_webhook_schema
    ensure_resend_webhook_schema(conn)
    conn.commit()


def _ensure_tracking_columns(conn):
    """Compatibility wrapper for callers that need delivery audit columns."""
    ensure_newsletter_delivery_safety_schema(conn)


def reserve_newsletter_send(newsletter_id):
    """Atomically reserve one newsletter for one broadcast worker."""
    conn = sqlite3.connect(DB_PATH, timeout=RESEND_TIMEOUT_SECONDS)
    try:
        ensure_newsletter_delivery_safety_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        result = conn.execute(
            f"""
            UPDATE newsletters
            SET status = 'SENDING',
                broadcast_generation = broadcast_generation + 1,
                broadcast_started_at = CURRENT_TIMESTAMP,
                broadcast_finished_at = NULL,
                last_send_error = NULL
            WHERE id = ?
              AND (
                    status IN ('DRAFT', 'SCHEDULED')
                    OR (status = 'PARTIAL' AND broadcast_generation > 0)
                    OR (
                        status = 'SENDING' AND broadcast_generation > 0
                        AND datetime(broadcast_started_at) <= datetime('now', '-{NEWSLETTER_LOCK_TIMEOUT_HOURS} hours')
                    )
                  )
            """,
            (newsletter_id,),
        )
        conn.commit()
        return result.rowcount == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def finalize_newsletter_send(newsletter_id, status, error=None):
    """Release a broadcast reservation with an auditable terminal status."""
    conn = sqlite3.connect(DB_PATH, timeout=RESEND_TIMEOUT_SECONDS)
    try:
        ensure_newsletter_delivery_safety_schema(conn)
        conn.execute(
            """
            UPDATE newsletters
            SET status = ?, broadcast_finished_at = CURRENT_TIMESTAMP, last_send_error = ?
            WHERE id = ? AND status = 'SENDING'
            """,
            (status, (error or "")[:2000] or None, newsletter_id),
        )
        conn.commit()
    finally:
        conn.close()


def get_newsletter_audience_summary(newsletter_id):
    conn = sqlite3.connect(DB_PATH, timeout=RESEND_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    try:
        ensure_newsletter_delivery_safety_schema(conn)
        newsletter = conn.execute(
            """SELECT *, (status = 'SENDING' AND broadcast_generation > 0 AND
                   datetime(broadcast_started_at) <= datetime('now', ?)) AS stale_send
               FROM newsletters WHERE id = ?""",
            (f"-{NEWSLETTER_LOCK_TIMEOUT_HOURS} hours", newsletter_id),
        ).fetchone()
        if not newsletter:
            return None

        active_count = conn.execute(
            "SELECT COUNT(DISTINCT email COLLATE NOCASE) FROM subscribers WHERE status = 'ACTIVE'"
        ).fetchone()[0]
        delivered_count = conn.execute(
            """
            SELECT COUNT(DISTINCT s.email COLLATE NOCASE)
            FROM subscribers s
            WHERE s.status = 'ACTIVE'
              AND EXISTS (
                    SELECT 1
                    FROM newsletter_deliveries d
                    WHERE d.newsletter_id = ?
                      AND d.recipient_email = s.email COLLATE NOCASE
              )
            """,
            (newsletter_id,),
        ).fetchone()[0]
        return {
            "newsletter": dict(newsletter),
            "active_count": active_count,
            "delivered_count": delivered_count,
            "remaining_count": len(newsletter_attempts.untouched(conn, newsletter_id)),
            "held_count": newsletter_attempts.held_count(conn, newsletter_id),
            "held_recipients": newsletter_attempts.review_sample(conn, newsletter_id),
            "stale_send": bool(newsletter["stale_send"]),
            "legacy_interrupted": (newsletter["status"] in ("PARTIAL", "SENDING")
                                   and not newsletter["broadcast_generation"]),
        }
    finally:
        conn.close()


def _unsubscribe_url(newsletter_id, email):
    token = _tracking_token(newsletter_id, email)
    return f"https://dailyaiwire.news/unsubscribe/{newsletter_id}/{token}"


def _provider_message_id(response):
    try:
        payload = response.json()
    except Exception:
        try:
            payload = json.loads(response.text or "{}")
        except Exception:
            payload = {}
    if isinstance(payload, dict):
        return payload.get("id") or payload.get("message_id") or payload.get("messageId")
    return None


def _assert_recipient_isolation(payload, expected_email):
    recipients = payload.get("to")
    has_copy_fields = "cc" in payload or "bcc" in payload
    if has_copy_fields or recipients != [expected_email]:
        raise ValueError(
            "CRITICAL PRIVACY ERROR: Newsletter payload must contain exactly "
            "one matching recipient and no cc or bcc fields."
        )


def _post_private_email(payload, expected_email, idempotency_key=None):
    """Send only after enforcing the subscriber-recipient privacy invariant."""
    _assert_recipient_isolation(payload, expected_email)
    return send_email(
        payload,
        provider=EMAIL_PROVIDER,
        expected_email=expected_email,
        idempotency_key=idempotency_key,
        resend_api_key=RESEND_API_KEY,
        brevo_api_key=BREVO_API_KEY,
    )


def _email_provider_configured():
    return provider_is_configured(
        EMAIL_PROVIDER,
        resend_api_key=RESEND_API_KEY,
        brevo_api_key=BREVO_API_KEY,
    )

def send_welcome_email(recipient_email):
    """Sends a transactional welcome email to a new subscriber."""
    if not _email_provider_configured():
        logger.error("Email provider %s is not configured.", EMAIL_PROVIDER)
        return False
        
    logger.info("🚀 Sending welcome email to %s...", recipient_email)
    
    # Simple HTML for the welcome email (inline for reliability if file read fails, or read from file)
    # Ideally reuse template logic, but keep it robust here.
    try:
        from flask import render_template
        from app import app
        with app.app_context():
            html_content = render_template('email/welcome.html')
    except Exception as e:
        logger.warning("⚠️ Template render failed (%s), using fallback HTML.", e)
        html_content = "<h1>Welcome to the Wire.</h1><p>You are subscribed.</p>"

    payload = {
        "from": f"DailyAIWire <{SENDER_EMAIL}>",
        "to": [recipient_email],
        "subject": "Connection Established // DailyAIWire",
        "html": html_content
    }

    try:
        response = _post_private_email(payload, recipient_email)
        if response.status_code in [200, 201]:
            logger.info("✅ Welcome email sent successfully.")
            return True
        else:
            logger.error("❌ Welcome email failed: %s - %s", response.status_code, response.text)
            return False
    except Exception as e:
        logger.error("❌ Network error sending email: %s", e)
        return False


def send_confirmation_email(recipient_email, confirmation_url, *, include_result=False, queue_context=None):
    """Send a double opt-in confirmation email before activating a subscriber."""
    def result(accepted, message_id=None):
        if include_result:
            return {"accepted": accepted, "message_id": message_id}
        return accepted

    if not _email_provider_configured():
        logger.error("Email provider %s is not configured.", EMAIL_PROVIDER)
        return result(False)

    try:
        from flask import render_template
        from app import app
        with app.app_context():
            html_content = render_template(
                'email/confirmation.html',
                confirmation_url=confirmation_url,
            )
    except Exception as e:
        logger.warning("⚠️ Confirmation template render failed (%s), using fallback HTML.", e)
        safe_url = escape(confirmation_url)
        html_content = f"""
        <h1>Confirm your DailyAIWire subscription</h1>
        <p>Click the link below to confirm that you requested DailyAIWire updates.</p>
        <p><a href="{safe_url}">Confirm subscription</a></p>
        <p>If you did not request this, ignore this email and you will not be added to the active newsletter list.</p>
        """

    payload = {
        "from": f"DailyAIWire <{SENDER_EMAIL}>",
        "to": [recipient_email],
        "subject": "Confirm your DailyAIWire subscription",
        "html": html_content,
    }
    if queue_context is not None:
        if EMAIL_PROVIDER != "brevo" or not include_result:
            raise ValueError("Tracked signup confirmations require Brevo and structured results")
        from services.confirmation_queue import enqueue_confirmation, send_inline_confirmation
        conn, subscriber_id, placement, expected_token_hash = queue_context
        options = dict(payload=payload, subscriber_id=subscriber_id, placement=placement,
                       expected_token_hash=expected_token_hash)
        if os.getenv("CONFIRMATION_QUEUE_ENABLED") == "1":
            return enqueue_confirmation(conn, **options)
        return send_inline_confirmation(conn, post_private=_post_private_email, **options)
    try:
        response = _post_private_email(payload, recipient_email)
        if response.status_code in [200, 201]:
            logger.info("✅ Confirmation email sent successfully.")
            return result(True, _provider_message_id(response))
        logger.error("❌ Confirmation email failed: %s - %s", response.status_code, response.text)
        return result(False)
    except Exception as e:
        logger.error("❌ Network error sending confirmation email: %s", e)
        return result(False)

def get_active_subscribers():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT email FROM subscribers WHERE status = 'ACTIVE'")
    subs = [row[0] for row in cursor.fetchall()]
    conn.close()
    return subs

def build_email_html(newsletter_id, template='email/briefing.html', recipient_email=None):
    from flask import render_template
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    # Get newsletter
    cursor.execute("SELECT * FROM newsletters WHERE id = ?", (newsletter_id,))
    nl = cursor.fetchone()
    
    if not nl:
        conn.close()
        return None
        
    article_ids = json.loads(nl['article_ids'])
    articles = []
    if article_ids:
        placeholders = ', '.join(['?'] * len(article_ids))
        cursor.execute(f"SELECT * FROM articles WHERE id IN ({placeholders})", article_ids)
        articles = [dict(row) for row in cursor.fetchall()]
        
    try:
        article_metadata = json.loads(nl['article_metadata']) if nl['article_metadata'] else {}
    except Exception:
        article_metadata = {}
    
    conn.close()

    issue_context = _newsletter_issue_context(nl)
    
    tracking_url = ""
    unsubscribe_url = "https://dailyaiwire.news/unsubscribe"
    if recipient_email:
        token = _tracking_token(newsletter_id, recipient_email)
        tracking_url = f"https://dailyaiwire.news/t/nl/{newsletter_id}/{token}"
        unsubscribe_url = _unsubscribe_url(newsletter_id, recipient_email)
    
    # Render using the requested Jinja2 template
    from app import app
    with app.app_context():
        return render_template(template, 
                               subject=nl['subject'], 
                               intro_text=nl['intro_text'].replace('\n', '<br>'), 
                               articles=articles,
                               article_metadata=article_metadata,
                               newsletter_date_display=issue_context['newsletter_date_display'],
                               newsletter_issue_label=issue_context['newsletter_issue_label'],
                               tracking_pixel_url=tracking_url,
                               unsubscribe_url=unsubscribe_url)

def send_test_newsletter(newsletter_id, recipient_email):
    """Send a private preview without changing broadcast or delivery state."""
    recipient_email = (recipient_email or "").strip().lower()
    if not _email_provider_configured() or not EMAIL_PATTERN.fullmatch(recipient_email):
        return False

    conn = sqlite3.connect(DB_PATH, timeout=RESEND_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    try:
        newsletter = conn.execute(
            "SELECT subject FROM newsletters WHERE id = ?",
            (newsletter_id,),
        ).fetchone()
    finally:
        conn.close()
    if not newsletter:
        return False

    html_content = build_email_html(newsletter_id)
    if not html_content:
        return False
    payload = {
        "from": f"DailyAIWire <{SENDER_EMAIL}>",
        "to": [recipient_email],
        "subject": f"[TEST] {newsletter['subject']}",
        "html": html_content,
    }
    try:
        response = _post_private_email(payload, recipient_email)
        return response.status_code in (200, 201)
    except Exception as exc:
        logger.error("Test newsletter send failed: %s", exc)
        return False


def send_newsletter(
    newsletter_id,
    is_apology=False,
    reservation_held=False,
    expected_recipient_count=None,
):
    if not _email_provider_configured():
        logger.error("Email provider %s is not configured.", EMAIL_PROVIDER)
        if reservation_held:
            finalize_newsletter_send(
                newsletter_id,
                "PARTIAL",
                f"{EMAIL_PROVIDER} email provider is not configured",
            )
        return False

    if not reservation_held and not reserve_newsletter_send(newsletter_id):
        logger.warning("Newsletter %d is already sending or is not eligible.", newsletter_id)
        return False

    generation = None
    conn = sqlite3.connect(DB_PATH, timeout=RESEND_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    try:
        ensure_newsletter_delivery_safety_schema(conn)
        newsletter = conn.execute(
            "SELECT * FROM newsletters WHERE id = ? AND status = 'SENDING'",
            (newsletter_id,),
        ).fetchone()
        if not newsletter:
            logger.warning("Newsletter %d has no active send reservation.", newsletter_id)
            return False

        generation = newsletter["broadcast_generation"]
        if not generation:
            return False
        pending_subscribers = newsletter_attempts.untouched(conn, newsletter_id)
        template = 'email/apology_briefing.html' if is_apology else 'email/briefing.html'
        success_count = 0

        if (
            expected_recipient_count is not None
            and len(pending_subscribers) != expected_recipient_count
        ):
            error = (
                "Audience changed after reservation: expected "
                f"{expected_recipient_count}, found {len(pending_subscribers)}"
            )
            conn.execute(
                """
                UPDATE newsletters
                SET status = 'PARTIAL', broadcast_finished_at = CURRENT_TIMESTAMP,
                    last_send_error = ?
                WHERE id = ? AND status = 'SENDING' AND broadcast_generation = ?
                """,
                (error, newsletter_id, generation),
            )
            conn.commit()
            logger.warning("Newsletter %d %s", newsletter_id, error)
            return False

        fail_count = 0
        errors = []

        for sub_email in pending_subscribers:
            try:
                html_content = build_email_html(
                    newsletter_id,
                    template=template,
                    recipient_email=sub_email,
                )
                unsubscribe_url = _unsubscribe_url(newsletter_id, sub_email)
                payload = {
                    "from": f"DailyAIWire <{SENDER_EMAIL}>",
                    "to": [sub_email],
                    "subject": newsletter["subject"],
                    "html": html_content,
                    "headers": {
                        "List-Unsubscribe": f"<{unsubscribe_url}>",
                        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
                    },
                }
                key = f"newsletter-{newsletter_id}-{_tracking_token(newsletter_id, sub_email)}"
                if not newsletter_attempts.claim(conn, newsletter_id, sub_email, key, generation):
                    continue
                response = _post_private_email(payload, sub_email, idempotency_key=key)
                if response.status_code not in (200, 201):
                    raise RuntimeError(
                        f"{EMAIL_PROVIDER} returned HTTP {response.status_code}"
                    )

                conn.execute(
                    """
                    INSERT INTO newsletter_deliveries (
                        newsletter_id, recipient_email, status, tracking_token,
                        resend_message_id, email_provider, provider_message_id,
                        provider_response
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        newsletter_id,
                        sub_email,
                        "ACCEPTED",
                        _tracking_token(newsletter_id, sub_email),
                        _provider_message_id(response) if EMAIL_PROVIDER == "resend" else None,
                        EMAIL_PROVIDER,
                        _provider_message_id(response),
                        (response.text or "")[:2000],
                    ),
                )
                newsletter_attempts.settle(conn, newsletter_id, sub_email)
                conn.commit()
                success_count += 1
            except Exception as exc:
                conn.rollback()
                logger.error("Newsletter %d recipient attempt failed (%s)", newsletter_id, type(exc).__name__)
                errors.append(type(exc).__name__)
                fail_count += 1

            time.sleep(2.0)

        conn.execute("BEGIN IMMEDIATE")
        held = newsletter_attempts.held_count(conn, newsletter_id)
        if held:
            errors.insert(0, f"{held} recipient attempt(s) held for review; do not resend.")
        if not held and not success_count and not conn.execute(
            "SELECT 1 FROM newsletter_deliveries WHERE newsletter_id=? LIMIT 1", (newsletter_id,)
        ).fetchone():
            errors.append("No active recipients")
        final_status = "PARTIAL" if errors else "SENT"
        error_summary = "; ".join(errors[:5])[:2000] if errors else None
        finished = conn.execute(
            """
            UPDATE newsletters
            SET status = ?, broadcast_finished_at = CURRENT_TIMESTAMP, last_send_error = ?
            WHERE id = ? AND status = 'SENDING' AND broadcast_generation = ?
            """,
            (final_status, error_summary, newsletter_id, generation),
        )
        conn.commit()
        logger.info(
            "Broadcast complete. Accepted: %d | Held: %d | Failed: %d | Status: %s",
            success_count,
            held,
            fail_count,
            final_status,
        )
        return finished.rowcount == 1 and final_status == "SENT"
    except Exception as exc:
        conn.rollback()
        logger.exception("Fatal newsletter broadcast error for id=%s", newsletter_id)
        try:
            conn.execute(
                """
                UPDATE newsletters
                SET status = 'PARTIAL', broadcast_finished_at = CURRENT_TIMESTAMP,
                    last_send_error = ?
                WHERE id = ? AND status = 'SENDING' AND broadcast_generation = ?
                """,
                (type(exc).__name__, newsletter_id, generation),
            )
            conn.commit()
        except Exception:
            logger.exception("Could not release newsletter reservation for id=%s", newsletter_id)
        return False
    finally:
        conn.close()
