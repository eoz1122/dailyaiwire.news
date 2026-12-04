"""Base newsletter tables shared by database setup, broadcasts and callbacks."""


def ensure_delivery_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS newsletter_deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            newsletter_id INTEGER,
            recipient_email TEXT,
            sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            status TEXT,
            tracking_token TEXT,
            opened_at TIMESTAMP,
            resend_message_id TEXT,
            provider_response TEXT
        )
    """)
    # The original delivery table predates open tracking and provider receipts.
    additions = {
        "tracking_token": "TEXT", "opened_at": "TIMESTAMP",
        "resend_message_id": "TEXT", "provider_response": "TEXT",
    }
    existing = {row[1] for row in conn.execute("PRAGMA table_info(newsletter_deliveries)")}
    if additions.keys() <= existing:
        return
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
        existing = {row[1] for row in conn.execute("PRAGMA table_info(newsletter_deliveries)")}
    for column, kind in additions.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE newsletter_deliveries ADD COLUMN {column} {kind}")


def ensure_newsletter_tables(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS newsletters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject TEXT,
            intro_text TEXT,
            article_ids TEXT,
            article_metadata TEXT,
            scheduled_date TEXT,
            status TEXT DEFAULT 'DRAFT',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    ensure_delivery_table(conn)
