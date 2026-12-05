import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import db
from services import ai_gateway


@pytest.fixture
def provider(tmp_path, monkeypatch):
    path = str(tmp_path / "spend.db")
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setenv("DAILY_BUDGET_USD", "0.02")
    monkeypatch.setenv("MONTHLY_BUDGET_USD", "20")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only")
    with closing(sqlite3.connect(path)) as conn, conn:
        ai_gateway.ensure_ai_logs_schema(conn.cursor())
    generate = Mock(return_value=SimpleNamespace(
        text="ok", usage_metadata=SimpleNamespace(prompt_token_count=10, candidates_token_count=1)
    ))
    monkeypatch.setattr(ai_gateway.genai, "Client", lambda **kw:
                        SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
    return generate


def text_request():
    gateway = ai_gateway.AIGateway("gemini-2.5-flash", thinking_budget=0)
    return gateway.generate_text("test", prompt_type="manual",
                                 generation_config={"max_output_tokens": 6000})


def test_inflight_call_reserves_headroom_and_settles_at_actual_usage(provider):
    response = provider.return_value

    def while_first_request_in_flight(**kwargs):
        with pytest.raises(RuntimeError, match="budget"):
            text_request()
        return response

    # If a second request escapes, return a response rather than recursing.
    provider.side_effect = lambda **kw: while_first_request_in_flight(**kw) if provider.call_count == 1 else response
    assert text_request()[0] == "ok"
    provider.side_effect = None
    assert text_request()[0] == "ok"
    assert provider.call_count == 2
    assert provider.call_args.kwargs["config"].http_options.retry_options.attempts == 1


def test_unreadable_ledger_blocks_text_before_dispatch(provider):
    with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
        conn.execute("DROP TABLE ai_logs")
    with pytest.raises(RuntimeError, match="budget"):
        text_request()
    provider.assert_not_called()


def test_ambiguous_timeout_keeps_reservation_for_retry(provider):
    provider.side_effect = TimeoutError("ambiguous timeout")
    with pytest.raises(TimeoutError):
        text_request()
    with pytest.raises(RuntimeError, match="budget"):
        text_request()
    assert provider.call_count == 1


def test_prior_period_inflight_request_still_holds_headroom(provider):
    def prior_period(**kwargs):
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("UPDATE ai_spend_reservations SET day='2000-01-01'")
        provider.side_effect = None
        with pytest.raises(RuntimeError, match="budget"):
            text_request()
        return provider.return_value

    provider.side_effect = prior_period
    assert text_request()[0] == "ok"
    assert provider.call_count == 1


def test_incomplete_usage_receipt_does_not_free_headroom(provider):
    provider.return_value = SimpleNamespace(text="ok", usage_metadata=SimpleNamespace(
        prompt_token_count=10))
    assert text_request()[0] == "ok"
    with pytest.raises(RuntimeError, match="budget"):
        text_request()
    assert provider.call_count == 1
