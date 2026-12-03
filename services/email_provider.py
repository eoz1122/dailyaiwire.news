"""Small provider adapter for DailyAIWire email delivery.

The application keeps its existing internal payload shape.  Only the adapter
knows how that shape maps to Resend or Brevo, which keeps provider switching
and rollback configuration-only.
"""

from collections.abc import Mapping, Sequence
from email.utils import parseaddr
import os

import requests


RESEND_API_URL = "https://api.resend.com/emails"
BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"
EMAIL_TIMEOUT_SECONDS = 10
SUPPORTED_PROVIDERS = {"resend", "brevo"}
DEFAULT_PROVIDER = "brevo"


def dailyaiwire_provider() -> str:
    """Return the configured provider; never choose one based on available keys."""
    provider = os.getenv("DAILYAIWIRE_EMAIL_PROVIDER", DEFAULT_PROVIDER).strip().lower()
    if provider not in SUPPORTED_PROVIDERS:
        raise RuntimeError(
            "DAILYAIWIRE_EMAIL_PROVIDER must be one of: resend, brevo"
        )
    return provider


def provider_is_configured(
    provider: str,
    *,
    resend_api_key: str | None = None,
    brevo_api_key: str | None = None,
) -> bool:
    """Check only the key required by the selected provider."""
    if provider == "resend":
        return bool(resend_api_key)
    if provider == "brevo":
        return bool(brevo_api_key)
    return False


def _address(value: str | Mapping[str, str]) -> dict[str, str]:
    if isinstance(value, Mapping):
        email = str(value.get("email") or "").strip()
        name = str(value.get("name") or "").strip()
    else:
        name, email = parseaddr(str(value))
        email = email.strip()
        name = name.strip()
    if not email:
        raise ValueError("Email address is required")
    result = {"email": email}
    if name:
        result["name"] = name
    return result


def _addresses(values: Sequence[str | Mapping[str, str]]) -> list[dict[str, str]]:
    return [_address(value) for value in values]


def build_brevo_payload(
    payload: Mapping[str, object],
    *,
    idempotency_key: str | None = None,
) -> dict[str, object]:
    """Translate the legacy internal payload to Brevo's transactional API."""
    recipients = payload.get("to")
    if not isinstance(recipients, Sequence) or isinstance(recipients, (str, bytes)):
        raise ValueError("Email payload requires a recipient list")

    sender = _address(str(payload.get("from") or ""))
    result: dict[str, object] = {
        "sender": sender,
        "to": _addresses(recipients),
        "subject": str(payload.get("subject") or ""),
    }

    html_content = payload.get("html")
    if html_content is not None:
        result["htmlContent"] = str(html_content)
    text_content = payload.get("text")
    if text_content is not None:
        result["textContent"] = str(text_content)

    for source_key, target_key in (("cc", "cc"), ("bcc", "bcc")):
        values = payload.get(source_key)
        if values:
            if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
                raise ValueError(f"{source_key} must be a recipient list")
            result[target_key] = _addresses(values)

    reply_to = payload.get("reply_to") or payload.get("replyTo")
    if reply_to:
        result["replyTo"] = _address(str(reply_to))

    # Brevo adds its own compliant List-Unsubscribe header. The per-recipient
    # unsubscribe URL remains in the rendered HTML. Other custom headers are
    # retained for tracing and provider-side diagnostics.
    custom_headers = payload.get("headers")
    if isinstance(custom_headers, Mapping):
        headers = {
            str(key): str(value)
            for key, value in custom_headers.items()
            if str(key).lower() not in {"list-unsubscribe", "list-unsubscribe-post"}
        }
    else:
        headers = {}
    if idempotency_key:
        headers["idempotencyKey"] = idempotency_key
    if headers:
        result["headers"] = headers
    return result


def send_email(
    payload: Mapping[str, object],
    *,
    provider: str,
    expected_email: str | None = None,
    idempotency_key: str | None = None,
    resend_api_key: str | None = None,
    brevo_api_key: str | None = None,
    timeout=EMAIL_TIMEOUT_SECONDS,
):
    """Send through the selected provider without exposing provider details."""
    recipients = payload.get("to")
    if expected_email is not None:
        if recipients != [expected_email] or payload.get("cc") or payload.get("bcc"):
            raise ValueError(
                "CRITICAL PRIVACY ERROR: private email payload must contain "
                "exactly one matching recipient and no cc or bcc fields."
            )

    if provider == "resend":
        if not resend_api_key:
            raise RuntimeError("RESEND_API_KEY is required")
        headers = {
            "Authorization": f"Bearer {resend_api_key}",
            "Content-Type": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return requests.post(
            RESEND_API_URL,
            headers=headers,
            json=dict(payload),
            timeout=timeout,
        )

    if provider == "brevo":
        if not brevo_api_key:
            raise RuntimeError("BREVO_API_KEY is required")
        return requests.post(
            BREVO_API_URL,
            headers={
                "accept": "application/json",
                "api-key": brevo_api_key,
                "content-type": "application/json",
            },
            json=build_brevo_payload(payload, idempotency_key=idempotency_key),
            timeout=timeout,
        )

    raise RuntimeError("Unsupported email provider")
