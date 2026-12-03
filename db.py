"""
Shared Database Layer — DailyAIWire.news
Single source of truth for DB path and connection factory.
"""
import os
import sqlite3

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "news.db")
DEFAULT_DB_TIMEOUT_SECONDS = 10.0


def is_database_busy(error: sqlite3.Error) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(error).lower() in {
        "database is locked", "database table is locked", "database schema is locked",
    }


def configure_journal_mode(mode: str = "WAL") -> str:
    """Operator-only mode switch; never run this for each request/connection."""
    mode = mode.upper()
    if mode not in {"WAL", "DELETE"}:
        raise ValueError("Journal mode must be WAL or DELETE")
    conn = sqlite3.connect(DB_PATH, timeout=DEFAULT_DB_TIMEOUT_SECONDS)
    try:
        actual = conn.execute(f"PRAGMA journal_mode={mode}").fetchone()[0]
        if actual.lower() != mode.lower():
            raise RuntimeError("SQLite did not apply the requested journal mode")
        return actual.lower()
    finally:
        conn.close()


def get_db_connection(*, timeout: float = DEFAULT_DB_TIMEOUT_SECONDS):
    """Returns a sqlite3 connection with Row factory enabled."""
    conn = sqlite3.connect(DB_PATH, timeout=timeout)
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(max(timeout, 0) * 1000)}")
        conn.row_factory = sqlite3.Row
        return conn
    except Exception:
        conn.close()
        raise
