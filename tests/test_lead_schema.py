import sqlite3
from contextlib import closing

import pytest


@pytest.mark.parametrize("missing", [None, "", "UNKNOWN"])
@pytest.mark.parametrize("with_email", [True, False], ids=["email", "legacy"])
def test_backfill_only_fills_missing_classification(with_email, missing):
    from services.lead_schema import ensure_lead_classification_schema

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE leads (opportunity_reason TEXT, lead_origin TEXT, commercial_signal TEXT)")
        if with_email:
            conn.execute("ALTER TABLE leads ADD COLUMN detected_email TEXT")
        reason = "Contact found" if with_email else "Manually Killed Signal: synthetic"
        origin = "LEAD_EXTRACTOR" if with_email else "MANUAL_KILL"
        signal = "SPONSORSHIP_SIGNAL" if with_email else "MANUAL_REVIEW"
        conn.executemany(
            "INSERT INTO leads (opportunity_reason, lead_origin, commercial_signal) VALUES (?, ?, ?)",
            [
                (reason, "COMPASS_REVIEW", missing),
                (reason, missing, "ADVERTORIAL_REVIEW"),
                (reason, "TRIAGE_REDIRECT", "ADVERTORIAL_REVIEW"),
                ("No evidence", "COMPASS_REVIEW", "UNKNOWN"),
            ],
        )
        if with_email:
            conn.execute("UPDATE leads SET detected_email = ? WHERE opportunity_reason = ?",
                         ("fixture@example.invalid", reason))

        before = conn.total_changes
        ensure_lead_classification_schema(conn)
        assert conn.execute("SELECT lead_origin, commercial_signal FROM leads ORDER BY rowid").fetchall() == [
            ("COMPASS_REVIEW", signal),
            (origin, "ADVERTORIAL_REVIEW"),
            ("TRIAGE_REDIRECT", "ADVERTORIAL_REVIEW"),
            ("COMPASS_REVIEW", "UNKNOWN"),
        ]
        assert conn.total_changes - before == 2
        after = conn.total_changes
        ensure_lead_classification_schema(conn)
        assert conn.total_changes == after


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
