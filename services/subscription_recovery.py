"""Bounded, signed resend links that preserve the original opt-in link."""

import re

from itsdangerous import BadData, URLSafeTimedSerializer

from services.subscribers import confirmation_token_hash


RETRY_PREFIX = "retry."
RETRY_MAX_AGE_SECONDS = 7 * 86400
TOKEN_HASH_PATTERN = re.compile(r"[0-9a-f]{64}")


def _serializer(secret_key):
    if not secret_key:
        raise RuntimeError("A signing key is required for confirmation retries")
    return URLSafeTimedSerializer(secret_key, salt="dailyaiwire-confirmation-retry-v1")


def create_retry_confirmation_token(token_hash: str, secret_key) -> str:
    if not TOKEN_HASH_PATTERN.fullmatch(token_hash or ""):
        raise ValueError("Invalid stored confirmation digest")
    return RETRY_PREFIX + _serializer(secret_key).dumps(token_hash)


def resolve_confirmation_hash(token: str, secret_key) -> str | None:
    if len(token) > 512:
        return None
    if not token.startswith(RETRY_PREFIX):
        return confirmation_token_hash(token)
    try:
        digest = _serializer(secret_key).loads(
            token[len(RETRY_PREFIX):], max_age=RETRY_MAX_AGE_SECONDS,
        )
    except BadData:
        return None
    return digest if isinstance(digest, str) and TOKEN_HASH_PATTERN.fullmatch(digest) else None
