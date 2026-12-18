"""Serialize local USD budget admission without holding a DB lock during generation."""
from contextlib import closing
from datetime import datetime, timezone
import math
import os
import sqlite3

import db
from services.ai_costs import MODEL_PRICING, estimate_gemini_cost, estimate_logged_ai_cost


class BudgetExhausted(RuntimeError):
    pass


def projected_thinking_tokens(thinking_budget):
    """Reserve the full allowance for dynamic or unspecified thinking."""
    return 65_536 if thinking_budget is None or thinking_budget < 0 else thinking_budget


def _projection(model, prompt, config):
    # This gateway accounts for text generation, not grounding, media, or cached contexts.
    name = model.removeprefix("models/")
    if (name not in MODEL_PRICING or config.tools or config.cached_content
            or any(mode != "TEXT" for mode in config.response_modalities or ())):
        raise RuntimeError("AI budget: no supported price for this model or request type")
    # A byte per input token is conservative for text. For unspecified output
    # use the supported models' 65,536-token limit instead of predicting a short reply.
    inputs = len(prompt.encode()) + len(config.model_dump_json(exclude_none=True).encode()) + 64
    output = config.max_output_tokens or 65_536
    thinking = config.thinking_config.thinking_budget if config.thinking_config else None
    thoughts = projected_thinking_tokens(thinking)
    candidates = config.candidate_count or 1
    if output < 1 or candidates < 1:
        raise ValueError("AI budget: invalid generation limit")
    return estimate_gemini_cost(name, prompt_tokens=inputs, output_tokens=output * candidates,
                                thoughts_tokens=thoughts * candidates)


def reserve(model, prompt, config):
    projected = _projection(model, prompt, config)
    try:
        daily = float(os.getenv("DAILY_BUDGET_USD", "1.50"))
        monthly = float(os.getenv("MONTHLY_BUDGET_USD", "10.0"))
        if not all(math.isfinite(cap) and cap >= 0 for cap in (daily, monthly)):
            raise ValueError("invalid cap")
        with closing(db.get_db_connection(timeout=10)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            today = datetime.now(timezone.utc).date().isoformat()
            conn.execute("""
                CREATE TABLE IF NOT EXISTS ai_spend_reservations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, usd REAL NOT NULL,
                    model TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    closed_day TEXT
                )
            """)
            for period, cap in ((today, daily), (today[:7], monthly)):
                spent, _ = estimate_logged_ai_cost(
                    conn, timestamp_prefix=period, fallback_model="gemini-2.5-flash"
                )
                held = conn.execute(
                    "SELECT COALESCE(SUM(usd), 0) FROM ai_spend_reservations "
                    "WHERE closed_day IS NULL OR closed_day LIKE ?",
                    (period + "%",),
                ).fetchone()[0]
                if spent + held + projected > cap:
                    raise BudgetExhausted(f"AI budget: insufficient allowance for {period}")
            return conn.execute(
                "INSERT INTO ai_spend_reservations (day, usd, model) VALUES (?, ?, ?)",
                (today, projected, model),
            ).lastrowid
    except (sqlite3.Error, ValueError, OSError) as exc:
        raise RuntimeError("AI budget unavailable; generation was not dispatched") from exc
