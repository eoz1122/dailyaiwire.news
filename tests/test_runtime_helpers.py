import sqlite3
from contextlib import closing
from datetime import datetime, timezone


def test_legacy_leads_without_email_column():
    from services.lead_schema import ensure_lead_classification_schema, normalize_lead_classification

    with closing(sqlite3.connect(":memory:")) as conn:
        ensure_lead_classification_schema(conn)
        assert not conn.execute("SELECT name FROM sqlite_master").fetchall()
        conn.execute("CREATE TABLE leads (opportunity_reason TEXT)")
        conn.execute("INSERT INTO leads VALUES ('Manually Killed Signal: synthetic')")
        ensure_lead_classification_schema(conn)
        assert conn.execute("SELECT lead_origin, commercial_signal FROM leads").fetchone() == (
            "MANUAL_KILL", "MANUAL_REVIEW"
        )
    assert normalize_lead_classification(" compass_review ", "bogus") == ("COMPASS_REVIEW", "UNKNOWN")


def test_cycle_writer_and_read_only_funnel(tmp_path, monkeypatch):
    import db
    from services.fetcher_metrics import FetcherCycleMetrics, build_fetcher_funnel, record_fetcher_cycle

    path = tmp_path / "synthetic.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    end = datetime(2026, 12, 3, tzinfo=timezone.utc)
    sample = FetcherCycleMetrics(
        cycle_id="one", started_at="2026-12-02T10:00:00+00:00", status="COMPLETED",
        raw_candidates=8, content_prepared=4, triage_kept=2, analysis_returned=2, articles_saved=1,
    )
    record_fetcher_cycle(sample)
    record_fetcher_cycle(sample)
    for key, stamp in [("failed", "2026-12-02"), ("too-old", "2026-12-01")]:
        record_fetcher_cycle(FetcherCycleMetrics(cycle_id=key, started_at=stamp, status="FAILED"))
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as reader:
        funnel = build_fetcher_funnel(reader, end_at=end, days=1)
        assert (funnel["cycles"], funnel["failed_cycles"], funnel["articles_saved"]) == (2, 1, 1)
        assert funnel["source_to_saved_rate"] == 12.5
        assert funnel["analysis_to_saved_rate"] == funnel["triage_keep_rate"] == 50
        assert reader.execute("SELECT count(*) FROM fetcher_cycle_metrics").fetchone() == (3,)


def test_funnel_before_first_cycle_does_not_create_schema():
    from services.fetcher_metrics import build_fetcher_funnel

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("PRAGMA query_only=ON")
        summary = build_fetcher_funnel(conn, end_at=datetime.now(timezone.utc), days=7)
        assert summary["cycles"] == summary["source_to_saved_rate"] == 0
        assert not conn.execute("SELECT name FROM sqlite_master").fetchall()
