import sqlite3


def test_lead_classification_backfill_is_idempotent():
    from services.lead_schema import ensure_lead_classification_schema

    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE leads (
            id INTEGER PRIMARY KEY,
            detected_email TEXT,
            opportunity_reason TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO leads (detected_email, opportunity_reason) VALUES (?, ?)",
        ("team@example.com", "Detected commercial contact"),
    )
    conn.execute(
        "INSERT INTO leads (detected_email, opportunity_reason) VALUES (?, ?)",
        ("", "No contact information"),
    )

    ensure_lead_classification_schema(conn)
    changes_after_backfill = conn.total_changes
    ensure_lead_classification_schema(conn)
    changes_after_second_call = conn.total_changes

    rows = conn.execute(
        "SELECT lead_origin, commercial_signal FROM leads ORDER BY id"
    ).fetchall()
    conn.close()

    assert rows == [
        ("LEAD_EXTRACTOR", "SPONSORSHIP_SIGNAL"),
        ("UNKNOWN", "UNKNOWN"),
    ]
    assert changes_after_backfill >= 1
    assert changes_after_second_call == changes_after_backfill
