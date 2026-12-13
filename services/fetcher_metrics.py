"""Durable, read-only reporting metrics for fetcher cycles."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import sqlite3
from typing import Any
from uuid import uuid4

from db import get_db_connection


@dataclass
class FetcherCycleMetrics:
    cycle_id: str = field(default_factory=lambda: uuid4().hex)
    started_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    completed_at: str | None = None
    status: str = "RUNNING"
    raw_candidates: int = 0
    fresh_candidates: int = 0
    deduplicated_candidates: int = 0
    headline_selected: int = 0
    cap_selected: int = 0
    content_prepared: int = 0
    triage_kept: int = 0
    analysis_returned: int = 0
    articles_saved: int = 0
    error_text: str | None = None


def ensure_fetcher_cycle_metrics_schema(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fetcher_cycle_metrics (
            cycle_id TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            completed_at TEXT NOT NULL,
            status TEXT NOT NULL,
            raw_candidates INTEGER NOT NULL DEFAULT 0,
            fresh_candidates INTEGER NOT NULL DEFAULT 0,
            deduplicated_candidates INTEGER NOT NULL DEFAULT 0,
            headline_selected INTEGER NOT NULL DEFAULT 0,
            cap_selected INTEGER NOT NULL DEFAULT 0,
            content_prepared INTEGER NOT NULL DEFAULT 0,
            triage_kept INTEGER NOT NULL DEFAULT 0,
            analysis_returned INTEGER NOT NULL DEFAULT 0,
            articles_saved INTEGER NOT NULL DEFAULT 0,
            error_text TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_fetcher_cycle_metrics_started_at
        ON fetcher_cycle_metrics(started_at)
        """
    )
    conn.commit()


def save_fetcher_cycle(conn, metrics: FetcherCycleMetrics) -> None:
    completed_at = metrics.completed_at or datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT OR REPLACE INTO fetcher_cycle_metrics (
            cycle_id,
            started_at,
            completed_at,
            status,
            raw_candidates,
            fresh_candidates,
            deduplicated_candidates,
            headline_selected,
            cap_selected,
            content_prepared,
            triage_kept,
            analysis_returned,
            articles_saved,
            error_text
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            metrics.cycle_id,
            metrics.started_at,
            completed_at,
            metrics.status,
            metrics.raw_candidates,
            metrics.fresh_candidates,
            metrics.deduplicated_candidates,
            metrics.headline_selected,
            metrics.cap_selected,
            metrics.content_prepared,
            metrics.triage_kept,
            metrics.analysis_returned,
            metrics.articles_saved,
            metrics.error_text,
        ),
    )
    conn.commit()


def record_fetcher_cycle(metrics: FetcherCycleMetrics) -> None:
    metrics.completed_at = (
        metrics.completed_at or datetime.now(timezone.utc).isoformat()
    )
    conn = get_db_connection()
    try:
        ensure_fetcher_cycle_metrics_schema(conn)
        save_fetcher_cycle(conn, metrics)
    finally:
        conn.close()


def _rate(numerator: int, denominator: int) -> float:
    return numerator / denominator * 100 if denominator else 0.0


def build_fetcher_funnel(
    conn,
    *,
    end_at: datetime,
    days: int,
) -> dict[str, Any]:
    day_count = max(1, int(days))
    start_at = end_at - timedelta(days=day_count)
    try:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS cycles,
                SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) AS failed_cycles,
                SUM(raw_candidates) AS raw_candidates,
                SUM(fresh_candidates) AS fresh_candidates,
                SUM(deduplicated_candidates) AS deduplicated_candidates,
                SUM(headline_selected) AS headline_selected,
                SUM(cap_selected) AS cap_selected,
                SUM(content_prepared) AS content_prepared,
                SUM(triage_kept) AS triage_kept,
                SUM(analysis_returned) AS analysis_returned,
                SUM(articles_saved) AS articles_saved
            FROM fetcher_cycle_metrics
            WHERE datetime(started_at) >= datetime(?)
              AND datetime(started_at) <= datetime(?)
            """,
            (
                start_at.isoformat(sep=" "),
                end_at.isoformat(sep=" "),
            ),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None

    values = tuple(row) if row else ()
    keys = (
        "cycles",
        "failed_cycles",
        "raw_candidates",
        "fresh_candidates",
        "deduplicated_candidates",
        "headline_selected",
        "cap_selected",
        "content_prepared",
        "triage_kept",
        "analysis_returned",
        "articles_saved",
    )
    summary = {
        key: int(values[index] or 0) if index < len(values) else 0
        for index, key in enumerate(keys)
    }
    summary["source_to_saved_rate"] = _rate(
        summary["articles_saved"],
        summary["raw_candidates"],
    )
    summary["analysis_to_saved_rate"] = _rate(
        summary["articles_saved"],
        summary["analysis_returned"],
    )
    summary["triage_keep_rate"] = _rate(
        summary["triage_kept"],
        summary["content_prepared"],
    )
    return summary
