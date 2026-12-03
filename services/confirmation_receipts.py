"""Generation-aware confirmation receipts and conservative legacy holds."""


def ensure_generation_scope(conn):
    """Migrate inside the caller's transaction; never create sends or infer acceptance."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(confirmation_deliveries)")}
    if not columns:
        return False
    if "legacy_hold_hash" in columns:
        return True
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(confirmation_deliveries)")}
        if "legacy_hold_hash" in columns:
            return True

    conn.execute("ALTER TABLE confirmation_deliveries ADD COLUMN token_hash TEXT")
    conn.execute("ALTER TABLE confirmation_deliveries ADD COLUMN legacy_hold_hash TEXT")
    if {"email_provider", "provider_message_id"} <= columns and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='confirmation_outbox'"
    ).fetchone():
        conn.execute("""
            WITH known AS (
                SELECT subscriber_id, provider_message_id, MIN(token_hash) AS token_hash
                FROM confirmation_outbox WHERE state='accepted' AND provider_message_id IS NOT NULL
                GROUP BY subscriber_id, provider_message_id HAVING COUNT(*)=1
            )
            UPDATE confirmation_deliveries AS d SET token_hash=(
                SELECT k.token_hash FROM known k WHERE k.subscriber_id=d.subscriber_id
                  AND k.provider_message_id=d.provider_message_id
            ) WHERE d.email_provider='brevo' AND d.provider_message_id IS NOT NULL
        """)
    # An unmatched receipt cannot prove which link was sent. Hold the current
    # pending generation only. Do not recalculate the hold after token rotation.
    conn.execute("""
        UPDATE confirmation_deliveries SET legacy_hold_hash=(
            SELECT confirmation_token_hash FROM subscribers
            WHERE id=confirmation_deliveries.subscriber_id AND status='PENDING'
        ) WHERE token_hash IS NULL
    """)
    conn.execute("""
        CREATE TRIGGER confirmation_hold_unscoped_insert AFTER INSERT ON confirmation_deliveries
        WHEN NEW.token_hash IS NULL
        BEGIN
            UPDATE confirmation_deliveries SET legacy_hold_hash=(
                SELECT confirmation_token_hash FROM subscribers WHERE id=NEW.subscriber_id AND status='PENDING'
            ) WHERE id=NEW.id;
        END
    """)
    return True
