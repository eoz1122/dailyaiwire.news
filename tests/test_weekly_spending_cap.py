import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import db
import weekly_curator
from budget_tracker import BudgetTracker
from services import ai_gateway


@pytest.mark.parametrize("dry_run", [False, True], ids=["normal", "dry-run"])
@pytest.mark.parametrize(
    "daily_cap,monthly_cap,expected_calls",
    [("1", "10", 0), ("10", "1", 0), ("10", "10", 1)],
    ids=["daily-exhausted", "monthly-exhausted", "under-budget"],
)
def test_weekly_curation_respects_budget_at_provider_boundary(
    tmp_path, monkeypatch, daily_cap, monthly_cap, expected_calls, dry_run
):
    path = str(tmp_path / "news.db")
    monkeypatch.chdir(tmp_path)  # Isolate the fallback JSON ledger too.
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(weekly_curator, "DB_PATH", path)
    monkeypatch.setenv("DAILY_BUDGET_USD", daily_cap)
    monkeypatch.setenv("MONTHLY_BUDGET_USD", monthly_cap)
    monkeypatch.setenv("GEMINI_API_KEY", "test-only")
    with closing(sqlite3.connect(path)) as conn, conn:
        ai_gateway.ensure_ai_logs_schema(conn.cursor())
        conn.execute(
            "INSERT INTO ai_logs (model, output_tokens) VALUES (?, ?)",
            ("gemini-2.5-flash", 1_000_000),
        )
        conn.execute(
            "CREATE TABLE newsletters (subject, intro_text, article_ids, "
            "article_metadata, status, scheduled_date)"
        )
    assert BudgetTracker().can_make_request() is bool(expected_calls)

    article = {"id": 41, "title": "A synthetic benchmark", "category": "Tools"}
    monkeypatch.setattr(weekly_curator, "get_top_articles", lambda **kwargs: [article])
    draft = {
        "subject": "AI Weekly Wrap: Testing Model Reliability",
        "intro_text": " ".join(["signal"] * 90),
        "article_blurbs": {"41": " ".join(["benchmark"] * 25)},
    }
    generate = Mock(return_value=SimpleNamespace(text=json.dumps(draft)))
    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate))
    monkeypatch.setattr(ai_gateway.genai, "Client", lambda **kwargs: client)

    weekly_curator.generate_newsletter_draft(dry_run=dry_run)

    assert generate.call_count == expected_calls
    with closing(sqlite3.connect(path)) as conn:
        saved = conn.execute("SELECT COUNT(*) FROM newsletters").fetchone()[0]
    assert saved == (0 if dry_run else expected_calls)


def test_weekly_repair_rechecks_spend_after_first_attempt(tmp_path, monkeypatch):
    path = str(tmp_path / "repair.db")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(weekly_curator, "DB_PATH", path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-only")
    monkeypatch.setenv("GEMINI_ARTICLE_MODEL", "gemini-2.5-flash")
    monkeypatch.setattr(weekly_curator.ai_config, "DEFAULT_MODEL", "gemini-2.5-flash")
    monkeypatch.setenv("DAILY_BUDGET_USD", "1")
    monkeypatch.setenv("MONTHLY_BUDGET_USD", "10")
    with closing(sqlite3.connect(path)) as conn, conn:
        ai_gateway.ensure_ai_logs_schema(conn.cursor())
    monkeypatch.setattr(weekly_curator, "get_top_articles", lambda **kw: [
        {"id": 41, "title": "A synthetic benchmark", "category": "Tools"}
    ])
    def consume_remaining_allowance(**kwargs):
        # Another job posts usage while the first draft is being generated.
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("INSERT INTO ai_logs (model, output_tokens) VALUES (?, ?)",
                         ("gemini-2.5-flash", 1_000_000))
        return SimpleNamespace(text="{}", usage_metadata=SimpleNamespace(
            candidates_token_count=1, prompt_token_count=20))

    generate = Mock(side_effect=consume_remaining_allowance)
    monkeypatch.setattr(ai_gateway.genai, "Client", lambda **kw:
                        SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
    try:
        result = weekly_curator.generate_newsletter_draft(dry_run=True)
    finally:
        assert generate.call_count == 1
    assert result is None
