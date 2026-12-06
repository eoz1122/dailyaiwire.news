"""R10: a captured contact belongs in the lead record, not in diagnostics."""
from contextlib import closing
import json
import logging
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize("secondary_only", [False, True], ids=["original-page", "contact-page"])
def test_contact_not_copied_to_diagnostics(tmp_path, monkeypatch, caplog, secondary_only):
    monkeypatch.chdir(tmp_path)
    from services import ai_gateway, lead_extractor

    address = "r10-contact@example.invalid"
    url = "https://r10.example.invalid/story?by=editor@example.invalid"
    page = "Contact us for a media kit."
    pages = {url: page, "https://r10.example.invalid/contact": address}
    if not secondary_only:
        pages[url] += " " + address
    monkeypatch.setattr(lead_extractor, "fetch_public_html", pages.__getitem__)
    monkeypatch.setattr(lead_extractor.trafilatura, "extract", lambda text: text)
    monkeypatch.setattr(lead_extractor.budget, "can_make_request", lambda **kwargs: True)
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-offline-key")
    provider_call = Mock(return_value=SimpleNamespace(text=json.dumps({
        "company_name": "Fixture sales@example.invalid", "email": None if secondary_only else address,
        "confidence": 90, "product_value": "MID_VALUE", "reason": "Synthetic fixture",
    })))
    monkeypatch.setattr(ai_gateway.genai, "Client", lambda **kwargs: SimpleNamespace(
        models=SimpleNamespace(generate_content=provider_call),
    ))
    path = tmp_path / "r10.sqlite"
    monkeypatch.setattr(lead_extractor.db, "DB_PATH", str(path))
    monkeypatch.setenv("AI_LOG_FALLBACK_PATH", str(tmp_path / "logs" / "fallback.jsonl"))
    with closing(sqlite3.connect(path)) as conn:
        ai_gateway.ensure_ai_logs_schema(conn.cursor())
        conn.commit()
        conn.execute("""CREATE TABLE leads (
            domain TEXT, source_url TEXT, title TEXT, detected_email TEXT,
            confidence_score INTEGER, product_value TEXT, opportunity_reason TEXT
        )""")
        with caplog.at_level(logging.DEBUG, logger="lead_extractor"):
            lead_extractor.LeadExtractor().extract_and_log(url, "Synthetic lead")

        provider_call.assert_called_once()
        assert conn.execute("SELECT detected_email FROM leads").fetchall() == [(address,)]
        [(prompt, response, status, prompt_chars, response_chars)] = conn.execute(
            "SELECT prompt_text, response_text, request_status, prompt_char_count, response_char_count FROM ai_logs "
            "WHERE prompt_type = 'lead_extraction'"
        ).fetchall()
        assert status == "SUCCESS"
        assert prompt_chars == len(provider_call.call_args.kwargs["contents"])
        assert response_chars == len(provider_call.return_value.text)

    diagnostics = {
        "application log": caplog.text,
        "ai_logs.prompt_text": prompt,
        "ai_logs.response_text": response,
    }
    retained = [name for name, text in diagnostics.items() if address in (text or "")]
    assert not retained, f"Contact retained in: {', '.join(retained)}"
    assert prompt is None and response is None
    assert "editor@example.invalid" not in caplog.text
    assert "sales@example.invalid" not in caplog.text


def test_failed_lead_request_has_no_content_in_logs(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    from services import ai_gateway, lead_extractor

    address = "r10-failure@example.invalid"
    path = tmp_path / "failed.sqlite"
    monkeypatch.setattr(ai_gateway.db, "DB_PATH", str(path))
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-offline-key")
    with closing(sqlite3.connect(path)) as conn:
        ai_gateway.ensure_ai_logs_schema(conn.cursor())
        conn.commit()
    call = Mock(side_effect=ValueError(f"provider diagnostic: {address}"))
    monkeypatch.setattr(ai_gateway.genai, "Client", lambda **kw: SimpleNamespace(
        models=SimpleNamespace(generate_content=call),
    ))
    monkeypatch.setattr(lead_extractor.budget, "can_make_request", lambda **kw: True)
    monkeypatch.setattr(lead_extractor, "fetch_public_html", lambda url: f"Contact us: {address}")
    monkeypatch.setattr(lead_extractor.trafilatura, "extract", lambda page: page)
    lead_extractor.LeadExtractor().extract_and_log("https://r10.example.invalid/", "fixture")
    call.assert_called_once()
    assert any(r.levelno == logging.ERROR and r.name == "lead_extractor" for r in caplog.records)
    assert address not in caplog.text
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT request_status, prompt_text, response_text FROM ai_logs").fetchall() == [
            ("ERROR", None, None)
        ]


def test_lead_db_failure_fallback_keeps_only_metadata(tmp_path, monkeypatch, caplog):
    from services import ai_gateway

    address = "r10-fallback@example.invalid"
    fallback = tmp_path / "fallback.jsonl"
    monkeypatch.setenv("AI_LOG_FALLBACK_PATH", str(fallback))
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-offline-key")
    monkeypatch.setattr(ai_gateway.genai, "Client", Mock())
    monkeypatch.setattr(ai_gateway.db, "get_db_connection", Mock(side_effect=sqlite3.OperationalError(address)))
    gateway = ai_gateway.AIGateway("test-model")
    gateway._log_interaction("lead_extraction", address, address,
                             SimpleNamespace(usage_metadata=SimpleNamespace(total_token_count=11)),
                             error_text=None, reservation=1)
    record = json.loads(fallback.read_text())
    assert record["request_status"] == "SUCCESS" and record["total_tokens"] == 11
    assert record["prompt_char_count"] == record["response_char_count"] == len(address)
    assert address not in fallback.read_text() and address not in caplog.text


@pytest.mark.parametrize("entry", ["spam", "low_compass"])
def test_fetcher_lead_handoff_omits_free_text(entry, monkeypatch, caplog, _patch_db):
    from fetcher import ai_processor, persistence
    from services import lead_extractor

    address = "r10-handoff@example.invalid"
    extract = Mock(side_effect=RuntimeError(address))
    monkeypatch.setattr(lead_extractor, "LeadExtractor", lambda: SimpleNamespace(extract_and_log=extract))
    item = {"link": "https://r10.example.invalid/story", "title": f"Contact {address}"}
    with caplog.at_level(logging.INFO):
        if entry == "spam":
            monkeypatch.setenv("GEMINI_API_KEY", "synthetic-offline-key")
            monkeypatch.setattr(ai_processor, "is_spam_source", lambda *args: True)
            monkeypatch.setattr(ai_processor, "log_processing_attempt", Mock())
            ai_processor.process_batch([item])
        else:
            monkeypatch.setattr(persistence, "DB_PATH", _patch_db)
            monkeypatch.setitem(sys.modules, "embedding_service", SimpleNamespace(
                score_ad_likelihood=lambda *args: 0, find_duplicates=lambda *args: None,
                score_article=lambda *args: (0.1, []), index_article=Mock(),
            ))
            persistence.save_to_db([{"batch_id": 0, "importance_score": 70,
                                     "headline": item["title"]}], [item])
    extract.assert_called_once_with(item["link"], item["title"])
    assert any(r.levelno == logging.WARNING and "lead" in r.getMessage().lower() for r in caplog.records)
    assert address not in caplog.text
