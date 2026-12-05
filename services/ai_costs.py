"""Model-aware Gemini token cost estimation and reporting."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any


# Standard paid-tier text rates in USD per 1M tokens, verified 2026-07-27.
MODEL_PRICING = {
    "gemini-2.5-flash-lite": {
        "input": 0.10,
        "output": 0.40,
        "cached_input": 0.01,
    },
    "gemini-2.5-flash": {
        "input": 0.30,
        "output": 2.50,
        "cached_input": 0.03,
    },
}


def _pricing_for_model(model_name: str) -> dict[str, float] | None:
    normalized = (model_name or "").strip().lower()
    if normalized.startswith("models/"):
        normalized = normalized[len("models/"):]

    for model_prefix in sorted(MODEL_PRICING, key=len, reverse=True):
        if normalized == model_prefix or normalized.startswith(f"{model_prefix}-"):
            return MODEL_PRICING[model_prefix]
    return None


def estimate_gemini_cost(
    model_name: str,
    *,
    prompt_tokens: int = 0,
    output_tokens: int = 0,
    thoughts_tokens: int = 0,
    cached_input_tokens: int = 0,
) -> float | None:
    """Estimate standard-tier token cost; return None for unknown models."""
    pricing = _pricing_for_model(model_name)
    if pricing is None:
        return None

    prompt_tokens = max(0, int(prompt_tokens or 0))
    cached_input_tokens = min(
        prompt_tokens,
        max(0, int(cached_input_tokens or 0)),
    )
    uncached_input_tokens = prompt_tokens - cached_input_tokens
    billed_output_tokens = max(0, int(output_tokens or 0)) + max(
        0,
        int(thoughts_tokens or 0),
    )

    return (
        uncached_input_tokens * pricing["input"]
        + cached_input_tokens * pricing["cached_input"]
        + billed_output_tokens * pricing["output"]
    ) / 1_000_000


def estimate_logged_ai_cost(
    conn,
    *,
    timestamp_prefix: str,
    fallback_model: str | None = None,
) -> tuple[float, int]:
    """Estimate logged token cost for a month or day prefix."""
    rows = conn.execute(
        """
        SELECT
            COALESCE(model, 'unknown') AS model,
            COUNT(*) AS requests,
            SUM(COALESCE(prompt_tokens, 0)) AS prompt_tokens,
            SUM(COALESCE(output_tokens, 0)) AS output_tokens,
            SUM(COALESCE(thoughts_tokens, 0)) AS thoughts_tokens,
            SUM(COALESCE(cached_input_tokens, 0)) AS cached_input_tokens
        FROM ai_logs
        WHERE SUBSTR(timestamp, 1, ?) = ?
        GROUP BY model
        """,
        (len(timestamp_prefix), timestamp_prefix),
    ).fetchall()

    total_cost = 0.0
    unpriced_requests = 0
    for row in rows:
        (
            model,
            requests,
            prompt_tokens,
            output_tokens,
            thoughts_tokens,
            cached_input_tokens,
        ) = tuple(row)
        cost = estimate_gemini_cost(
            model,
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            thoughts_tokens=thoughts_tokens,
            cached_input_tokens=cached_input_tokens,
        )
        if cost is None and fallback_model:
            cost = estimate_gemini_cost(
                fallback_model,
                prompt_tokens=prompt_tokens,
                output_tokens=output_tokens,
                thoughts_tokens=thoughts_tokens,
                cached_input_tokens=cached_input_tokens,
            )
        if cost is None:
            unpriced_requests += requests
            continue
        total_cost += cost

    return total_cost, unpriced_requests
