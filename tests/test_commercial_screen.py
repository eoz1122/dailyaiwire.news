"""Synthetic rejections only. No external access, contacts or real model calls."""

import sqlite3
from unittest.mock import Mock, call

import pytest

import db
from fetcher import ai_processor
from services.ai_schemas import ArticleTriageDecision


@pytest.mark.parametrize(("title", "excerpt", "expected"), [
    ("QueryKit: SQL for teams", "Pro plan: \u20ac29/user/month", "PAID_OFFER"),
    ("Show HN: Search API for agents", "Get results at $0.30 per 1k queries.", "PAID_OFFER"),
    ("BuildKit", "AI application backend. Plans from $39/mo.", "PAID_OFFER"),
    ("DeployKit", "Hosted cloud infrastructure. Pay per request.", "PAID_OFFER"),
    ("HelpKit", "Customer support automation. Book a demo.", "SALES_INVITE"),
    ("Agent API", "Contact sales. Plans from $5 a month.", "PAID_OFFER"),
    ("Acme API", "Contact our sales team", "SALES_INVITE"),
    ("Acme SaaS", "Schedule a demo with our team", "SALES_INVITE"),
    ("Acme API", "Talk to sales", "SALES_INVITE"),
    ("Acme API", "Choose our annual plan", "PAID_OFFER"),
    ("Acme API", "Paid plans include more seats", "PAID_OFFER"),
    ("Acme API", "From $1,299.50/year", "PAID_OFFER"),
    ("Acme API", "From EUR 1.299,50 per year", "PAID_OFFER"),
    ("Acme API", "Only 19,90 \u20ac per month", "PAID_OFFER"),
    ("Acme API", "Plans from 9 euros a month", "PAID_OFFER"),
    ("Acme API", "Starting at 10 GBP per seat", "PAID_OFFER"),
    ("Acme API", "Only \u20ac0,03 per call", "PAID_OFFER"),
    ("Acme API", "15 CHF/month", "PAID_OFFER"),
    ("Acme API", "CHF 1'299.50 per year", "PAID_OFFER"),
    ("Acme API", "1\u2019299 CHF/year", "PAID_OFFER"),
    ("Acme API", "JPY 1,299/month", "PAID_OFFER"),
    ("Acme API", "1,299 JPY per seat", "PAID_OFFER"),
    ("Acme API", "\u00a51,299/month", "PAID_OFFER"),
    ("Acme API", "\uffe51,299/month", "PAID_OFFER"),
    ("Acme API", "1,299\u5186/month", "PAID_OFFER"),
    ("Acme API", "Free at CHF 0.00/month", None),
    ("Acme API", "Free at \u00a50/month", None),
    ("Acme API", "I spent 1\u2019299 CHF/month.", None),
    ("Acme API", "Total funding reached JPY 1,299,000.", None),
    ("Acme API", "I paid JPY 1,299/month.", None),
    ("Puzzle game", "15 CHF/month", None),
    ("Acme API", "Free at 0,00 EUR per year", None),
    ("Acme API", "No annual plan", None),
    ("Acme API", "No need to contact our sales team", None),
    ("Acme API", "Without a paid plan", None),
    ("Acme API", "I paid $1,299/month for unused credits.", None),
    ("Acme API", "Funding of $1,000,000 announced", None),
    ("Puzzle game", "Schedule a demo with our team", None),
    ("CloudKit: search API", "Free tier $0.00/month. Pro $7/month.", "PAID_OFFER"),
    ("SandKit", "Cloud infrastructure for developers on one monthly plan.", "PAID_OFFER"),
    ("IndexKit", "Index pages on autopilot. From $5 a month.", "PAID_OFFER"),
    ("My API bills", "I spent $200/month on model subscriptions.", None),
    ("Free API", "No monthly plan. No credit card needed.", None),
    ("Developer tools", "Start at $0.00/month", None),
    ("Startup raises $45 million", "Enterprise AI is growing.", None),
    ("AI API pricing trends", "Our team spent $200/month on tokens.", None),
    ("Show HN: Tools for teams", "Free open source. No paid plans.", None),
    ("Review: Best AI APIs", "Our top 10 tools for teams start at $7/mo.", None),
    ("Agent API", "Free tier, $0/month, no subscription.", None),
    ("Agent API", "Pricing discussion and contact us for support.", None),
    ("Word puzzle", "Premium membership $9/mo.", None),
])
def test_commercial_signal(title, excerpt, expected):
    from services.commercial_screen import commercial_signal

    assert commercial_signal(title, excerpt) == expected


@pytest.fixture
def triage(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "synthetic.db"))
    monkeypatch.setattr(ai_processor.ai_config, "ARTICLE_TRIAGE_ENABLED", True)
    monkeypatch.setattr(ai_processor.ai_config, "ARTICLE_RESEARCH_ENABLED", False)
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic")
    monkeypatch.setattr(ai_processor.budget, "can_make_request", lambda *args, **kwargs: True)
    monkeypatch.setattr(ai_processor, "is_spam_source", lambda *args: False)
    monkeypatch.setattr(ai_processor, "log_processing_attempt", Mock())
    gateway = Mock()
    monkeypatch.setattr(ai_processor, "AIGateway", Mock(return_value=gateway))
    extractor = Mock()
    monkeypatch.setattr("services.lead_extractor.LeadExtractor", Mock(return_value=extractor))
    yield gateway
    extractor.extract_and_log.assert_not_called()
    assert all(c.kwargs["prompt_type"] == "article_triage"
               for c in gateway.generate_structured.call_args_list)


def decisions(*pairs):
    return [ArticleTriageDecision(batch_id=i, decision=d, reason="Thin PR")
            for i, d in pairs], None


def test_all_blocked_records_only_commercial_candidate_once(triage):
    triage.generate_structured.return_value = decisions((1, "BLOCK"), (0, "BLOCK"))
    batch = [
        {"title": "Show HN: QueryKit API", "link": "https://QueryKit.example/?key=private",
         "pre_extracted_content": "QueryKit offers a Pro plan for $12/mo. Email private@example.org."},
        {"title": "Market news", "link": "https://news.example/story",
         "pre_extracted_content": "Enterprise software funding reached $12 million last quarter."},
    ]
    for _ in range(2):
        assert ai_processor.process_batch(batch) == []
    assert triage.generate_structured.call_count == 2
    assert ai_processor.log_processing_attempt.call_args_list == [
        call(item["link"], status="TRIAGE_BLOCKED") for item in batch
    ] * 2
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT source_host, title, signal FROM commercial_candidates").fetchall() == [
            ("querykit.example", "Show HN: QueryKit API", "PAID_OFFER")
        ]
        assert "private" not in str(conn.execute("SELECT * FROM commercial_candidates").fetchall())
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='leads'").fetchall()


def test_only_validated_blocks_screened_and_errors_do_not_change_keep(triage, monkeypatch, caplog):
    records = [
        {"batch_id": i, "triage_input": "synthetic", "source_excerpt": "Plans from $15/mo",
         "item": {"title": "Search API", "link": f"https://product{i}.example"}}
        for i in (3, 5)
    ]
    screen = Mock(side_effect=sqlite3.OperationalError("private database error"))
    monkeypatch.setattr(ai_processor, "screen_rejection", screen)
    triage.generate_structured.return_value = decisions((3, "BLOCK"), (3, "BLOCK"))
    assert ai_processor._triage_batch(records) == records
    screen.assert_not_called()
    triage.generate_structured.return_value = decisions((5, "BLOCK"), (3, "KEEP"))
    assert ai_processor._triage_batch(records) == records[:1]
    screen.assert_called_once_with("https://product5.example", "Search API", "Plans from $15/mo")
    assert "Commercial screening failed" in caplog.text
    assert "private database error" not in caplog.text


def test_equivalent_source_hosts_share_one_candidate(monkeypatch, tmp_path):
    from services.commercial_screen import screen_rejection

    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "hosts.db"))
    for host in ("QueryKit.example", "querykit.example.", "B\u00dcCHER.example.",
                 "xn--bcher-kva.example", "b\u00fccher.example"):
        screen_rejection(f"https://{host}/offer", "Acme API v2.1: $1,299/year", "For teams")
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT source_host FROM commercial_candidates ORDER BY source_host").fetchall() == [
            ("querykit.example",), ("xn--bcher-kva.example",),
        ]


@pytest.mark.parametrize("title", [
    "Acme API - call +49 170 1234567 token=sk_live_abc",
    "Acme API - phone (415) 555-0123",
    "Acme API - phone 415/555/0123",
    "Acme API +41 44/555 01 23",
    "Acme API docs at example.com",
    "Acme API (docs.example.co.uk).",
    "Acme API docs at example&#46;org",
    "Acme API docs at example.xn--p1ai",
    "Acme API docs at \u4f8b\u3048\u3002\u30c6\u30b9\u30c8",
    "Acme API 01701234567",
    "Acme API token=synthetic",
    "Acme API key: synthetic",
    "Acme API Authorization: Bearer synthetic",
    "Acme API password=synthetic",
    "Acme API api_token=synthetic",
    "Acme API apiKey=synthetic",
    "Acme API accessToken=synthetic",
    "Acme API tools.example/pricing?key=synthetic",
    "Acme API client_secret: synthetic",
    "Acme API person&#64;example.org",
    "Acme API person%2540example.org",
    "Acme API sk_live_synthetic",
    "Acme API www.example.org/private",
    "Acme API person%40example.org",
    "Acme API person\uff20example.org",
    "Acme API " + "x" * 285 + " synthetic@example.org",
])
def test_sensitive_title_rejected_before_storage(title, monkeypatch):
    from services.commercial_screen import screen_rejection

    connect = Mock()
    monkeypatch.setattr(db, "get_db_connection", connect)
    screen_rejection("https://tools.example", title, "Plans from $15/mo")
    connect.assert_not_called()


def test_skip_sensitive_or_unusable_candidates(monkeypatch):
    from services.commercial_screen import screen_rejection

    connect = Mock()
    monkeypatch.setattr(db, "get_db_connection", connect)
    for link, title in [
        ("file:///tmp/test", "API"),
        ("https://user:pass@tools.example", "API"),
        ("https://tools..example", "API"),
        ("https://tools.example..", "API"),
        ("https://tools.example", "API by person@example.org"),
        ("https://tools.example", "API https://example.org/?token=private"),
        ("https://tools.example", "API market news"),
    ]:
        screen_rejection(link, title, "Plans from $15/mo" if "news" not in title else "Revenue grew.")
    connect.assert_not_called()
