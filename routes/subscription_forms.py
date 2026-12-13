"""Session-bound signup form refresh and recoverable validation errors."""

import logging
import math
import sqlite3
import time
from contextlib import closing

from flask import Blueprint, current_app, g, jsonify, make_response, render_template, request
from flask_wtf.csrf import CSRFError, generate_csrf
from flask_limiter.errors import RateLimitExceeded

from db import get_db_connection
from extensions import csrf, limiter
from routes.public import SUBSCRIBE_MIN_SECONDS
from services.subscribers import normalize_subscribe_placement, record_subscriber_event
from services.subscription_turnstile import turnstile_public_context


subscription_forms_bp = Blueprint("subscription_forms", __name__)
logger = logging.getLogger(__name__)
CSRF_REASONS = {
    "The CSRF token is missing.": "csrf_missing",
    "The CSRF session token is missing.": "csrf_session_missing",
    "The CSRF token has expired.": "csrf_expired",
    "The CSRF token is invalid.": "csrf_invalid",
    "The CSRF tokens do not match.": "csrf_mismatch",
}


def _retry_loaded_at():
    loaded_at = time.time()
    try:
        original = float(request.form.get("form_loaded_at", ""))
        if math.isfinite(original) and 0 < original <= loaded_at:
            return original
    except (TypeError, ValueError):
        pass
    return loaded_at


def _retry_attribution():
    return {
        "subscribe_source_path": (request.form.get("subscribe_source_path") or request.path)[:500],
        "subscribe_referrer": (request.form.get("subscribe_referrer") or request.referrer or "")[:500],
    }


def subscription_busy_response():
    return _subscription_retry_response(
        503, "Signup is temporarily busy. Please try again in a few seconds. Your email stays in the form below.", 10,
    )


def subscription_timing_response():
    return _subscription_retry_response(
        400, "The form was submitted very quickly. Please wait a few seconds and try again. Your email stays in the form below.", SUBSCRIBE_MIN_SECONDS,
    )


def subscription_verification_response(status):
    message = (
        'Signup verification is temporarily unavailable. Please try again shortly. No signup email was sent.'
        if status == 503 else
        'Please complete the security check and try again. No signup email was sent.'
    )
    return _subscription_retry_response(status, message, 10 if status == 503 else 1)


@subscription_forms_bp.app_context_processor
def signup_verification_context():
    return turnstile_public_context()


def _subscription_retry_response(status, message, retry_after):
    # Bypass DB-backed context processors while storage is unavailable.
    template = current_app.jinja_env.get_template("subscribe_retry.html")
    response = make_response(template.render(
        signup_email=(request.form.get("email") or "")[:254],
        subscribe_placement=normalize_subscribe_placement(request.form.get("subscribe_placement", "")),
        subscribe_form_loaded_at=_retry_loaded_at(),
        csrf_value=generate_csrf(),
        signup_error=message,
        **turnstile_public_context(),
        **_retry_attribution(),
    ), status)
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    response.headers["Retry-After"] = str(retry_after)
    response.headers["X-Robots-Tag"] = "noindex, follow"
    return response


@subscription_forms_bp.post("/api/subscribe-stage")
@csrf.exempt
@limiter.limit("30 per minute")
def count_signup_stage():
    # This counter must also work when CSRF refresh fails. No session is needed.
    if request.headers.get("Origin") != request.host_url.rstrip("/"):
        return "", 403
    if request.mimetype != "text/plain" or not 0 < (request.content_length or 0) <= 32:
        return "", 400
    stage = request.get_data(cache=False)
    if stage not in (b"submit_attempted", b"verification_failed"):
        return "", 400
    try:
        with closing(get_db_connection(timeout=0)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS signup_stage_counts (
                day_utc TEXT NOT NULL, stage TEXT NOT NULL, total INTEGER NOT NULL,
                PRIMARY KEY(day_utc, stage))""")
            conn.execute("""INSERT INTO signup_stage_counts VALUES(date('now'), ?, 1)
                ON CONFLICT(day_utc, stage) DO UPDATE SET total=total+1""", (stage.decode("ascii"),))
    except sqlite3.Error:
        return "", 503
    return "", 204


@subscription_forms_bp.route("/api/subscribe-token", methods=["GET"])
@limiter.limit("30 per minute")
def subscribe_token():
    response = jsonify(csrf_token=generate_csrf(), server_time=time.time(), minimum_seconds=SUBSCRIBE_MIN_SECONDS)
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    response.vary.add("Cookie")
    return response


@subscription_forms_bp.app_errorhandler(CSRFError)
def recover_subscription_form(error):
    if request.endpoint != "public.subscribe" or request.method != "POST":
        return error.get_response()

    # CSRF aborts before the decorated view can enforce its normal limit.
    try:
        limiter.check()
    except RateLimitExceeded as limited:
        return current_app.handle_user_exception(limited)

    reason = CSRF_REASONS.get(error.description, "csrf_rejected")
    placement = normalize_subscribe_placement(request.form.get("subscribe_placement", ""))
    logger.warning("Subscription form validation rejected: %s", reason)
    conn = None
    try:
        conn = get_db_connection(timeout=0.25)
        record_subscriber_event(
            conn, email="", event_type="validation_failed", reason=reason,
            ip_hash=None, user_agent="", referrer="", source_path="", placement=placement,
        )
        conn.commit()
    except Exception:
        logger.exception("Subscription validation audit unavailable")
    finally:
        if conn is not None:
            conn.close()

    response = make_response(render_template(
        "subscribe.html",
        signup_error="Your signup form needs a fresh security check. Please submit the form again. No signup email was sent.",
        signup_email=(request.form.get("email") or "")[:254],
        signup_placement=placement,
        subscribe_form_loaded_at=_retry_loaded_at(),
        **_retry_attribution(),
    ), 400)
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    response.headers["X-Robots-Tag"] = "noindex, follow"
    return response


@subscription_forms_bp.after_app_request
def protect_session_bound_form_cache(response):
    token_field = current_app.config.get("WTF_CSRF_FIELD_NAME", "csrf_token")
    if response.mimetype == "text/html" and g.get(token_field):
        response.headers["Cache-Control"] = "private, no-store, max-age=0"
        response.vary.add("Cookie")
    return response
