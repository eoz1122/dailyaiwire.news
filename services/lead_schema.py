"""Schema and classification helpers for the Admin Leads inventory."""

import sqlite3


LEAD_ORIGINS = {
    "LEAD_EXTRACTOR",
    "TRIAGE_REDIRECT",
    "COMPASS_REVIEW",
    "MANUAL_KILL",
    "UNKNOWN",
}

COMMERCIAL_SIGNALS = {
    "SPONSORSHIP_SIGNAL",
    "ADVERTORIAL_REVIEW",
    "MANUAL_REVIEW",
    "UNKNOWN",
}


def ensure_lead_classification_schema(conn: sqlite3.Connection) -> None:
    """Add classification fields and backfill rows created before this feature."""
    table_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'leads'"
    ).fetchone()
    if not table_exists:
        return

    existing = {
        row[1] for row in conn.execute("PRAGMA table_info(leads)").fetchall()
    }
    for column, column_type in (
        ("lead_origin", "TEXT DEFAULT 'UNKNOWN'"),
        ("commercial_signal", "TEXT DEFAULT 'UNKNOWN'"),
    ):
        if column not in existing:
            conn.execute(f"ALTER TABLE leads ADD COLUMN {column} {column_type}")

    if "detected_email" in existing:
        conn.execute(
            """
            UPDATE leads
            SET lead_origin = CASE
                    WHEN opportunity_reason LIKE 'Manually Killed Signal%'
                        THEN 'MANUAL_KILL'
                    WHEN TRIM(COALESCE(detected_email, '')) != ''
                        THEN 'LEAD_EXTRACTOR'
                    ELSE 'UNKNOWN'
                END,
                commercial_signal = CASE
                    WHEN opportunity_reason LIKE 'Manually Killed Signal%'
                        THEN 'MANUAL_REVIEW'
                    WHEN TRIM(COALESCE(detected_email, '')) != ''
                        THEN 'SPONSORSHIP_SIGNAL'
                    ELSE 'UNKNOWN'
                END
            WHERE (
                    COALESCE(lead_origin, '') IN ('', 'UNKNOWN')
                    OR COALESCE(commercial_signal, '') IN ('', 'UNKNOWN')
                )
              AND (
                    COALESCE(lead_origin, 'UNKNOWN') != CASE
                        WHEN opportunity_reason LIKE 'Manually Killed Signal%'
                            THEN 'MANUAL_KILL'
                        WHEN TRIM(COALESCE(detected_email, '')) != ''
                            THEN 'LEAD_EXTRACTOR'
                        ELSE 'UNKNOWN'
                    END
                    OR COALESCE(commercial_signal, 'UNKNOWN') != CASE
                        WHEN opportunity_reason LIKE 'Manually Killed Signal%'
                            THEN 'MANUAL_REVIEW'
                        WHEN TRIM(COALESCE(detected_email, '')) != ''
                            THEN 'SPONSORSHIP_SIGNAL'
                        ELSE 'UNKNOWN'
                    END
                )
            """
        )
    else:
        conn.execute(
            """
            UPDATE leads
            SET lead_origin = CASE
                    WHEN opportunity_reason LIKE 'Manually Killed Signal%'
                        THEN 'MANUAL_KILL'
                    ELSE 'UNKNOWN'
                END,
                commercial_signal = CASE
                    WHEN opportunity_reason LIKE 'Manually Killed Signal%'
                        THEN 'MANUAL_REVIEW'
                    ELSE 'UNKNOWN'
                END
            WHERE (
                    COALESCE(lead_origin, '') IN ('', 'UNKNOWN')
                    OR COALESCE(commercial_signal, '') IN ('', 'UNKNOWN')
                )
              AND (
                    COALESCE(lead_origin, 'UNKNOWN') != CASE
                        WHEN opportunity_reason LIKE 'Manually Killed Signal%'
                            THEN 'MANUAL_KILL'
                        ELSE 'UNKNOWN'
                    END
                    OR COALESCE(commercial_signal, 'UNKNOWN') != CASE
                        WHEN opportunity_reason LIKE 'Manually Killed Signal%'
                            THEN 'MANUAL_REVIEW'
                        ELSE 'UNKNOWN'
                    END
                )
            """
        )


def normalize_lead_classification(origin: str, commercial_signal: str) -> tuple[str, str]:
    """Return safe display values for writes from the lead pipelines."""
    normalized_origin = str(origin or "UNKNOWN").strip().upper()
    normalized_signal = str(commercial_signal or "UNKNOWN").strip().upper()
    if normalized_origin not in LEAD_ORIGINS:
        normalized_origin = "UNKNOWN"
    if normalized_signal not in COMMERCIAL_SIGNALS:
        normalized_signal = "UNKNOWN"
    return normalized_origin, normalized_signal
