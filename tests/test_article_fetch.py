"""Articles use one guarded download; RSS recovery never retries the URL."""

import socket
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services import public_fetch


URL = "https://news.example.invalid/story"


@pytest.fixture
def guarded(monkeypatch):
    import trafilatura

    fetch = Mock(return_value=None)
    monkeypatch.setattr(public_fetch, "fetch_public_html", fetch)
    monkeypatch.setattr(socket, "getaddrinfo", Mock(side_effect=socket.gaierror("offline")))

    def forbidden(*args, **kwargs):
        pytest.fail("Article extraction tried a second downloader")

    monkeypatch.setattr(trafilatura, "fetch_url", forbidden)
    monkeypatch.setitem(sys.modules, "scrapling", SimpleNamespace(Fetcher=forbidden))
    return fetch


def test_refused_article_returns_three_empty_fields(guarded):
    from fetcher.content import extract_content

    assert extract_content(URL) == ("", "", "")
    guarded.assert_called_once_with(URL)


def test_article_parses_only_guarded_html(guarded):
    from fetcher.content import extract_content

    body = "The research team published the measurements and explained their limitations."
    guarded.return_value = f"""
        <html><head><meta name="author" content="Robin Smith">
        <meta property="og:image" content="/photo.jpg"></head>
        <body><article><h1>Measurement report</h1><p>{body}</p></article></body></html>
    """
    text, image, author = extract_content(URL)
    assert body in text
    assert image == "https://news.example.invalid/photo.jpg"
    assert author == "Robin Smith"
    guarded.assert_called_once_with(URL)


@pytest.mark.parametrize("usable", [True, False], ids=["rss-used", "rss-too-short"])
def test_batch_after_guard_refusal(guarded, monkeypatch, usable):
    from fetcher import ai_processor
    from services import lead_extractor

    monkeypatch.setenv("GEMINI_API_KEY", "offline-fixture")
    monkeypatch.setattr(lead_extractor, "LeadExtractor", Mock())
    monkeypatch.setattr(ai_processor, "is_spam_source", lambda *args: False)
    monkeypatch.setattr(ai_processor.ai_config, "ARTICLE_RESEARCH_ENABLED", False)
    triage = Mock(return_value=[])  # Stop at prepared records, before any model call.
    log_attempt = Mock()
    monkeypatch.setattr(ai_processor, "_triage_batch", triage)
    monkeypatch.setattr(ai_processor, "log_processing_attempt", log_attempt)
    summary = (
        "The RSS feed describes the study, its methodology, and its limitations. " * 3
        if usable else "Too short."
    )
    item = {"link": URL, "title": "Measurement report", "rss_summary": summary}

    assert ai_processor.process_batch([item]) == []
    guarded.assert_called_once_with(URL)
    if usable:
        triage.assert_called_once()
        record, = triage.call_args.args[0]
        assert record["analysis_context"] == summary
        assert summary in record["triage_input"]
        assert item["scraped_image"] == item["original_author"] == ""
        log_attempt.assert_not_called()
    else:
        triage.assert_not_called()
        log_attempt.assert_called_once_with(URL, status="SKIPPED_LOW_CONTENT")
