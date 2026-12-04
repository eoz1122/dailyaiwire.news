"""Atomic administrator deletion with a minimal, non-contact audit record."""


def delete_subscriber_with_audit(conn, subscriber_id: int, admin_id: str) -> bool:
    if not admin_id:
        raise ValueError("An authenticated administrator is required")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS subscriber_deletion_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subscriber_id INTEGER NOT NULL,
                admin_id TEXT NOT NULL,
                prior_status TEXT NOT NULL,
                reason TEXT NOT NULL,
                deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        row = conn.execute(
            "SELECT status FROM subscribers WHERE id = ?", (subscriber_id,),
        ).fetchone()
        if row is None:
            conn.rollback()
            return False
        conn.execute("""
            INSERT INTO subscriber_deletion_audit
                (subscriber_id, admin_id, prior_status, reason)
            VALUES (?, ?, ?, 'admin_delete')
        """, (subscriber_id, str(admin_id), row[0] or "UNKNOWN"))
        # Older installations may never have enabled queued confirmations.
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='confirmation_outbox'"
        ).fetchone():
            conn.execute("""
                UPDATE confirmation_outbox
                SET payload=NULL, lease_until=NULL,
                    state=CASE WHEN state='queued' AND attempts=0 THEN 'cancelled'
                               WHEN state IN ('queued','sending','retry') THEN 'uncertain'
                               ELSE state END
                WHERE subscriber_id=?
            """, (subscriber_id,))
        conn.execute("DELETE FROM subscribers WHERE id = ?", (subscriber_id,))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
