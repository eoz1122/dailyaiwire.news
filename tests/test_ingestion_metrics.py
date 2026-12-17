"""Exercise the actual ingestion boundaries with local, synthetic data only."""
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import db
import fetcher
from fetcher import ai_processor, sources
from services import lead_extractor


@pytest.fixture
def cycle(monkeypatch, tmp_path):
    path = str(tmp_path / "synthetic.db")
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(sources, "DB_PATH", path)
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE sources(name TEXT, url TEXT, is_active INTEGER);
            INSERT INTO sources VALUES ('Papers with Code', 'https://example.invalid/', 1);
            CREATE TABLE articles(source_url TEXT);
            CREATE TABLE processing_attempts(url TEXT, attempted_at TEXT);
            INSERT INTO processing_attempts VALUES ('https://example.invalid/7', CURRENT_TIMESTAMP);
        """)
        monkeypatch.setattr(sources, "get_last_scan_timestamp", lambda: datetime(2026, 1, 1))
        monkeypatch.setattr(sources, "get_recent_published_titles", lambda hours: [])
        published = datetime.now(timezone.utc).isoformat()
        monkeypatch.setattr(sources, "_fetch_huggingface_papers", lambda: [
            {"title": f"Synthetic paper {i}", "link": f"https://example.invalid/{i}",
             "source": "Hugging Face Papers", "published": published,
             "pre_extracted_content": "tiny" if i == 0 else "Synthetic document. " * 10}
            for i in range(8)
        ])
        monkeypatch.setattr(sources, "filter_high_signal_headlines", lambda rows, recent: rows[:6])
        monkeypatch.setenv("FETCHER_MAX_ARTICLES", "4")
        monkeypatch.setenv("FETCHER_BATCH_SIZE", "2")
        monkeypatch.setenv("FETCHER_MAX_ANALYZED_ARTICLES_PER_DAY", "0")
        monkeypatch.setattr(fetcher, "init_db", lambda: None)
        monkeypatch.setattr(fetcher, "update_last_scan_timestamp", lambda stamp: None)
        monkeypatch.setattr(fetcher, "time", SimpleNamespace(sleep=lambda seconds: None))
        monkeypatch.setattr(fetcher, "remove_duplicates", lambda **kwargs: None)
        monkeypatch.setattr(fetcher, "run_due_publication_checks", lambda: None)
        monkeypatch.setattr(fetcher, "promote_next_article", lambda: None)
        monkeypatch.setattr(fetcher, "SocialDistributor", object)
        monkeypatch.setitem(sys.modules, "generate_missing_audio", SimpleNamespace(
            generate_audio_for_recent_articles=lambda limit: None))
        monkeypatch.setattr(fetcher, "save_to_db", lambda processed, batch, *args, **kwargs:
                            SimpleNamespace(articles_saved=int(batch[0]["link"].endswith("/0")), posts_count=0))
        monkeypatch.setenv("GEMINI_API_KEY", "synthetic")
        monkeypatch.setattr(lead_extractor, "LeadExtractor", object)
        monkeypatch.setattr(ai_processor, "is_spam_source", lambda *args: False)
        monkeypatch.setattr(ai_processor, "log_processing_attempt", lambda *args, **kw: None)
        monkeypatch.setattr(ai_processor.ai_config, "ARTICLE_RESEARCH_ENABLED", False)
        monkeypatch.setattr(ai_processor, "_triage_batch", lambda rows: rows[:1])
        monkeypatch.setattr(ai_processor.budget, "can_make_request", lambda estimate, **kwargs: True)
        article = SimpleNamespace(batch_id=0, model_dump=lambda: {"batch_id": 0, "status": "SUCCESS"})
        gateway = SimpleNamespace(generate_structured=lambda *args, **kw: ([article], None))
        monkeypatch.setattr(ai_processor, "AIGateway", lambda **kw: gateway)
        yield conn


def test_real_stages_accumulate_once_and_empty_cycle_resets(cycle, monkeypatch):
    fetcher.main()
    monkeypatch.setattr(sources, "_fetch_huggingface_papers", lambda: [])
    fetcher.main()
    rows = cycle.execute("""
        SELECT status, raw_candidates, fresh_candidates, deduplicated_candidates,
               headline_selected, cap_selected, content_prepared, triage_kept,
               analysis_returned, articles_saved
        FROM fetcher_cycle_metrics ORDER BY rowid
    """).fetchall()
    assert [tuple(row) for row in rows] == [
        ("COMPLETED", 8, 8, 7, 6, 4, 3, 2, 2, 1),
        ("COMPLETED", 0, 0, 0, 0, 0, 0, 0, 0, 0),
    ]


def test_feed_dates_obey_scan_and_freshness(cycle, monkeypatch):
    cycle.execute("UPDATE sources SET name = 'Synthetic news'")
    cycle.commit()
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    last_scan = now - timedelta(days=5)
    recent = now - timedelta(hours=1)
    stale = now - timedelta(days=4)
    entries = [
        SimpleNamespace(title="Undated report", link="https://example.invalid/missing"),
        SimpleNamespace(title="Malformed", published_parsed=(2026, 13, 1, 0, 0, 0)),
        SimpleNamespace(title="Already scanned", published_parsed=last_scan.timetuple()),
        SimpleNamespace(title="Original date wins", link="https://example.invalid/original",
                        published_parsed=stale.timetuple(), updated_parsed=recent.timetuple()),
        SimpleNamespace(title="Future", link="https://example.invalid/future",
                        published_parsed=(now + timedelta(days=1)).timetuple()),
        SimpleNamespace(title="Update only", link="https://example.invalid/update",
                        updated_parsed=recent.timetuple()),
    ]
    response = SimpleNamespace(headers={"content-type": "application/rss+xml"}, content=b"")
    monkeypatch.setattr(sources, "_fetch_feed_response", lambda *args: response)
    monkeypatch.setattr(sources.feedparser, "parse", lambda data: SimpleNamespace(entries=entries))
    monkeypatch.setattr(sources, "get_last_scan_timestamp", lambda: last_scan)
    monkeypatch.setattr(sources, "time", SimpleNamespace(sleep=lambda seconds: None))
    monkeypatch.setattr(sources, "_fetch_huggingface_papers", lambda: [])
    metrics = fetcher.FetcherCycleMetrics()
    result = sources.fetch_all_sources(metrics=metrics)
    assert [(r["title"], r["published"]) for r in result] == [("Update only", recent.isoformat())]
    assert (metrics.raw_candidates, metrics.fresh_candidates, metrics.headline_selected) == (3, 1, 1)


def test_recent_title_filter_keeps_followups_and_uses_72_real_hours(cycle, monkeypatch):
    from fetcher import db_init

    monkeypatch.setattr(db_init, "DB_PATH", sources.DB_PATH)
    monkeypatch.setattr(sources, "get_recent_published_titles", db_init.get_recent_published_titles)
    cycle.execute("ALTER TABLE articles ADD COLUMN title TEXT")
    cycle.execute("ALTER TABLE articles ADD COLUMN published_at TEXT")
    cycle.execute("ALTER TABLE articles ADD COLUMN is_published INTEGER DEFAULT 1")
    incident = "Meta Muse AI Agent Leaks User Address"
    old = "OpenAI Releases Reasoning Model for Healthcare"
    withdrawn = "NVIDIA Announces Inference Chip for Data Centers"
    cycle.executemany(
        "INSERT INTO articles(title, published_at, is_published) VALUES (?, datetime('now', ?), ?)",
        [(incident, "-71 hours", 1), (old, "-73 hours", 1), (withdrawn, "-12 hours", 0)],
    )
    cycle.commit()
    titles = [incident, f"Regulators Investigate {incident}", old, withdrawn]
    monkeypatch.setattr(sources, "_fetch_huggingface_papers", lambda: [
        {"title": title, "link": f"https://example.invalid/story/{i}",
         "source": "Synthetic", "published": datetime.now(timezone.utc).isoformat()}
        for i, title in enumerate(titles)
    ])
    results = sources.fetch_all_sources()
    assert [row["title"] for row in results] == titles[1:]


def test_stale_papers_do_not_consume_cap_or_trigger_headline_filter(cycle, monkeypatch):
    papers = [{"title": f"Synthetic paper {i}", "link": f"https://example.invalid/paper/{i}",
               "source": "Hugging Face Papers", "published": "2000-01-01"} for i in range(100)]
    monkeypatch.setattr(sources, "_fetch_huggingface_papers", lambda: papers)
    seen = []
    def capture_headlines(rows, recent):
        seen.append(rows)
        return []

    monkeypatch.setattr(sources, "filter_high_signal_headlines", capture_headlines)
    fetcher.main()
    assert seen == []
    row, = cycle.execute("SELECT raw_candidates, fresh_candidates, cap_selected FROM fetcher_cycle_metrics")
    assert tuple(row) == (100, 0, 0)
    fresh = {"title": "Latest paper", "link": "https://example.invalid/latest",
             "source": "Hugging Face Papers", "published": datetime.now(timezone.utc).isoformat()}
    papers.append(fresh)
    sources.fetch_all_sources()
    assert seen == [[fresh]]


def test_triage_rejection_does_not_count_as_analysis(cycle, monkeypatch):
    monkeypatch.setattr(ai_processor, "_triage_batch", lambda rows: [])
    monkeypatch.setattr(ai_processor, "AIGateway", lambda **kw: pytest.fail("unexpected analysis"))
    fetcher.main()
    row = cycle.execute("SELECT * FROM fetcher_cycle_metrics").fetchone()
    assert (row["content_prepared"], row["triage_kept"], row["analysis_returned"]) == (3, 0, 0)
    assert row["articles_saved"] == 0


def test_failed_cycle_keeps_partial_counts_without_sensitive_error_text(cycle, monkeypatch):
    def fail_save(*args, **kwargs):
        raise RuntimeError("synthetic-contact@example.invalid")

    monkeypatch.setattr(fetcher, "save_to_db", fail_save)
    with pytest.raises(RuntimeError, match="synthetic-contact"):
        fetcher.main()
    row, = cycle.execute("SELECT * FROM fetcher_cycle_metrics")
    assert (row["status"], row["error_text"]) == ("FAILED", "RuntimeError")
    assert (row["analysis_returned"], row["articles_saved"]) == (1, 0)


def test_metrics_storage_failure_cannot_mask_ingestion_result(cycle, monkeypatch, caplog):
    def unavailable(metrics):
        raise sqlite3.OperationalError("sensitive database detail")

    monkeypatch.setattr(fetcher, "record_fetcher_cycle", unavailable)
    fetcher.main()
    assert "OperationalError" in caplog.text
    assert "sensitive database detail" not in caplog.text
    def fail_startup():
        raise RuntimeError("startup failure")

    monkeypatch.setattr(fetcher, "init_db", fail_startup)
    with pytest.raises(RuntimeError, match="startup failure"):
        fetcher.main()
