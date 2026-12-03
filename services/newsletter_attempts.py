"""Unsettled broadcast attempts, separate from accepted delivery receipts."""


def ensure_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS newsletter_send_attempts (
            newsletter_id INTEGER NOT NULL,
            recipient_email TEXT NOT NULL COLLATE NOCASE,
            idempotency_key TEXT NOT NULL,
            attempted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (newsletter_id, recipient_email)
        )
    """)


_ELIGIBLE = """
    s.status = 'ACTIVE' AND NOT EXISTS (
        SELECT 1 FROM newsletter_deliveries d WHERE d.newsletter_id = :issue
          AND d.recipient_email = s.email COLLATE NOCASE
    ) AND NOT EXISTS (
        SELECT 1 FROM newsletter_send_attempts a WHERE a.newsletter_id = :issue
          AND a.recipient_email = s.email COLLATE NOCASE
    )
"""


def untouched(conn, issue):
    return [r[0] for r in conn.execute(
        f"SELECT s.email FROM subscribers s WHERE {_ELIGIBLE} "
        "GROUP BY s.email COLLATE NOCASE ORDER BY MIN(s.id)", {"issue": issue})]


def claim(conn, issue, email, key, generation):
    # Recheck eligibility in the write, not just in the earlier audience snapshot.
    with conn:
        return conn.execute(f"""
            INSERT INTO newsletter_send_attempts(newsletter_id, recipient_email, idempotency_key)
            SELECT :issue, :email, :key WHERE EXISTS (
                SELECT 1 FROM subscribers s WHERE s.email = :email COLLATE NOCASE AND {_ELIGIBLE}
            ) AND EXISTS (
                SELECT 1 FROM newsletters WHERE id = :issue AND status = 'SENDING'
                    AND broadcast_generation = :generation
            )
            ON CONFLICT (newsletter_id, recipient_email) DO NOTHING
        """, {"issue": issue, "email": email, "key": key, "generation": generation}).rowcount == 1


def settle(conn, issue, email):
    # The caller commits this deletion and the provider receipt together.
    result = conn.execute(
        "DELETE FROM newsletter_send_attempts WHERE newsletter_id=? AND recipient_email=?",
        (issue, email))
    if result.rowcount != 1:
        raise RuntimeError("Broadcast attempt missing while saving its receipt")


def held_count(conn, issue):
    return conn.execute("SELECT COUNT(*) FROM newsletter_send_attempts WHERE newsletter_id=?",
                        (issue,)).fetchone()[0]


def review_sample(conn, issue):
    return conn.execute("""
        SELECT recipient_email, attempted_at FROM newsletter_send_attempts WHERE newsletter_id=?
        ORDER BY attempted_at, recipient_email LIMIT 50
    """, (issue,)).fetchall()
