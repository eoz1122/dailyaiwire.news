"""
Fetcher — Database Initialization & Metadata Helpers
Schema creation, lazy migrations, and scan tracking.
"""
import hashlib
import os
import sqlite3
import logging
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import List

from db import DB_PATH
from services.ai_gateway import ensure_ai_logs_schema

logger = logging.getLogger('fetcher.db')


def init_db():
    """Create all required tables and run lazy column migrations."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT UNIQUE,
            title TEXT,
            image TEXT,
            social_image TEXT,
            category TEXT,
            gist TEXT,
            why_it_matters TEXT,
            bull_case TEXT,
            bear_case TEXT,
            key_details TEXT, -- Stored as JSON string
            eli5 TEXT,
            deep_analysis TEXT,
            source TEXT,
            source_url TEXT UNIQUE,
            full_json TEXT,
            published_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            source_published_at TIMESTAMP,
            audio_male TEXT, -- Path to generated male audio
            audio_female TEXT, -- Path to generated female audio
            narration_script TEXT, -- AI-generated script for 1-minute read
            thought_provoking_question TEXT,
            importance_score INTEGER DEFAULT 50,
            original_author TEXT,
            hashtags TEXT, -- Stored as JSON string
            shared_on_x BOOLEAN DEFAULT 0,
            shared_on_ig BOOLEAN DEFAULT 0,
            shared_on_fb BOOLEAN DEFAULT 0,
            shared_at TIMESTAMP
        )
    ''')
    # The fetcher may start before the web process migrates publication flags.
    article_columns = {row[1] for row in cursor.execute("PRAGMA table_info(articles)")}
    if "is_published" not in article_columns:
        cursor.execute("ALTER TABLE articles ADD COLUMN is_published INTEGER DEFAULT 1")
    if "source_published_at" not in article_columns:
        cursor.execute("ALTER TABLE articles ADD COLUMN source_published_at TIMESTAMP")
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS pending_publication_checks (
            article_id INTEGER PRIMARY KEY REFERENCES articles(id) ON DELETE CASCADE
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS blog_posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT UNIQUE,
            title TEXT,
            subtitle TEXT,
            content TEXT,
            image TEXT,
            author_name TEXT,
            author_title TEXT,
            author_image TEXT,
            author_linkedin TEXT,
            meta_description TEXT,
            published_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    # Lazy migration: add is_published to blog_posts
    try:
        cursor.execute("SELECT is_published FROM blog_posts LIMIT 1")
    except sqlite3.OperationalError:
        cursor.execute("ALTER TABLE blog_posts ADD COLUMN is_published BOOLEAN DEFAULT 0")

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS social_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT,
            headline TEXT,
            status TEXT DEFAULT 'PENDING', -- PENDING, SENT, FAILED
            scheduled_time TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_source_url ON articles(source_url)')

    # Add original_author if it doesn't exist
    try:
        cursor.execute("ALTER TABLE articles ADD COLUMN original_author TEXT")
    except sqlite3.OperationalError:
        pass  # Already exists

    # Add narration_script if it doesn't exist
    try:
        cursor.execute("ALTER TABLE articles ADD COLUMN narration_script TEXT")
    except sqlite3.OperationalError:
        pass  # Already exists

    # Add thought_provoking_question if it doesn't exist
    try:
        cursor.execute("ALTER TABLE articles ADD COLUMN thought_provoking_question TEXT")
    except sqlite3.OperationalError:
        pass  # Already exists

    try:
        cursor.execute("ALTER TABLE articles ADD COLUMN social_image TEXT")
    except sqlite3.OperationalError:
        pass  # Already exists

    # Add importance_score if it doesn't exist
    try:
        cursor.execute("ALTER TABLE articles ADD COLUMN importance_score INTEGER DEFAULT 50")
    except sqlite3.OperationalError:
        pass  # Already exists

    # Blocked Sources (Adversarial Defense)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS blocked_sources (
            domain TEXT PRIMARY KEY,
            reason TEXT,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Add design_tokens columns (GenUI)
    try:
        cursor.execute("ALTER TABLE articles ADD COLUMN design_tokens TEXT")
    except sqlite3.OperationalError:
        pass  # Already exists

    # Authors Table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS authors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE,
            title TEXT,
            bio TEXT,
            image TEXT,
            linkedin TEXT
        )
    ''')

    # Editorials Table (Opinion/Human Content)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS editorials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT UNIQUE,
            title TEXT,
            subtitle TEXT,
            content TEXT,
            author TEXT DEFAULT 'Emre Ozen',
            image TEXT,
            published_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_published BOOLEAN DEFAULT 0
        )
    ''')

    # AI Logs Table (Audit Trail)
    ensure_ai_logs_schema(cursor)

    # Metadata Table for scan tracking
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    ''')

    # Processing Attempts Log (The "Crash Loop" Circuit Breaker)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS processing_attempts (
            url TEXT PRIMARY KEY,
            attempted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            status TEXT
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS repo_quality_cache (
            repo_key TEXT PRIMARY KEY,
            stars INTEGER NOT NULL,
            checked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_repo_quality_cache_checked_at
        ON repo_quality_cache(checked_at)
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS duplicate_review_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            keep_article_id INTEGER NOT NULL,
            keep_title TEXT,
            duplicate_article_id INTEGER NOT NULL,
            duplicate_title TEXT,
            detection_method TEXT NOT NULL,
            confidence_score REAL,
            reason TEXT,
            status TEXT DEFAULT 'PENDING_REVIEW',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            reviewed_at TIMESTAMP
        )
    ''')
    cursor.execute('''
        CREATE UNIQUE INDEX IF NOT EXISTS idx_duplicate_review_pair
        ON duplicate_review_queue (keep_article_id, duplicate_article_id, detection_method)
    ''')

    from services.indexing_audit import ensure_indexing_notifications_table
    ensure_indexing_notifications_table(conn)

    from services.indexing_promotions import ensure_google_index_promotions_table
    ensure_google_index_promotions_table(conn)

    from services.article_redirects import ensure_article_redirects_table
    ensure_article_redirects_table(conn)

    from services.x_browser_queue import ensure_schema as ensure_x_browser_post_audit
    ensure_x_browser_post_audit(conn)

    # Lazy migration: Add compass_score column if missing
    try:
        cursor.execute("SELECT compass_score FROM articles LIMIT 1")
    except sqlite3.OperationalError:
        cursor.execute("ALTER TABLE articles ADD COLUMN compass_score REAL DEFAULT 0.7")
        logger.info("📐 Added compass_score column to articles table.")

    # Lazy migration: Add provenance columns if missing
    try:
        cursor.execute("SELECT source_content_hash FROM articles LIMIT 1")
    except sqlite3.OperationalError:
        cursor.execute("ALTER TABLE articles ADD COLUMN source_content_hash TEXT")
        logger.info("🔗 Added source_content_hash column to articles table.")

    try:
        cursor.execute("SELECT ai_model_used FROM articles LIMIT 1")
    except sqlite3.OperationalError:
        cursor.execute("ALTER TABLE articles ADD COLUMN ai_model_used TEXT")
        logger.info("🤖 Added ai_model_used column to articles table.")

    # Lazy migration: Add shared_on_ig column if missing
    try:
        cursor.execute("SELECT shared_on_ig FROM articles LIMIT 1")
    except sqlite3.OperationalError:
        cursor.execute("ALTER TABLE articles ADD COLUMN shared_on_ig BOOLEAN DEFAULT 0")
        logger.info("📸 Added shared_on_ig column to articles table.")

    # Lazy migration: Add shared_on_fb column if missing
    try:
        cursor.execute("SELECT shared_on_fb FROM articles LIMIT 1")
    except sqlite3.OperationalError:
        cursor.execute("ALTER TABLE articles ADD COLUMN shared_on_fb BOOLEAN DEFAULT 0")
        logger.info("📘 Added shared_on_fb column to articles table.")

    conn.commit()
    conn.close()


def _scan_timestamp(value, *, now: datetime, default: datetime, scope: str) -> datetime:
    """Read a checkpoint as naive UTC without logging untrusted metadata."""
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
        if stamp <= now:
            return stamp
    except (TypeError, ValueError, OverflowError):
        pass
    logger.warning("Invalid RSS checkpoint (%s); using bounded recovery.", scope)
    return default


def get_last_scan_timestamp() -> datetime:
    """Retrieves the last successful scan timestamp from metadata."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM metadata WHERE key = 'last_scan_timestamp'")
    row = cursor.fetchone()
    conn.close()
    now = datetime.utcnow()
    default = now - timedelta(hours=24)
    return _scan_timestamp(row[0], now=now, default=default, scope="global") if row else default


@dataclass
class FeedScan:
    """Keep pending UTC checkpoints local to one ingestion attempt."""

    started_at: datetime = field(default_factory=datetime.utcnow)
    checkpoints: dict[str, datetime] = field(default_factory=dict)

    def record_cooldown(self, key: str) -> None:
        """Persist the rate limit even if article processing later fails."""
        with closing(sqlite3.connect(DB_PATH)) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
                (key, self.started_at.isoformat()),
            )

    def cooling_down(self, conn, key: str, duration: timedelta) -> bool:
        row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
        if not row:
            return False
        cutoff = self.started_at - duration
        return _scan_timestamp(row[0], now=self.started_at, default=cutoff, scope="cooldown") > cutoff

    def begin(self, conn, url: str, fallback: datetime) -> tuple[str, datetime]:
        # Feed URLs may include credentials. Never persist them in metadata.
        key = "rss_scan:" + hashlib.sha256(url.encode()).hexdigest()
        row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
        # A corrupt feed may have missed entries before the latest global scan.
        earliest = self.started_at - timedelta(hours=48)
        cutoff = _scan_timestamp(
            row[0] if row else fallback, now=self.started_at, default=earliest, scope="feed"
        )
        # Pin the initial fallback even on failure, before the global clock advances.
        self.checkpoints.setdefault(key, cutoff)
        return key, max(cutoff, earliest)


def update_last_scan_timestamp(ts: datetime, checkpoints: dict[str, datetime] | None = None):
    """Commit feed progress and the legacy fallback in the same transaction."""
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.executemany(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
            [(key, stamp.isoformat()) for key, stamp in (checkpoints or {}).items()],
        )
        conn.execute("INSERT OR REPLACE INTO metadata (key, value) VALUES ('last_scan_timestamp', ?)", (ts.isoformat(),))
        conn.execute('''
            CREATE TABLE IF NOT EXISTS blocked_sources (
                domain TEXT PRIMARY KEY,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')


def get_recent_published_titles(hours=72) -> List[str]:
    """Include scheduled stories to avoid reingesting them before their release."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """SELECT title FROM articles
           WHERE is_published = 1 AND title IS NOT NULL AND trim(title) != ''
             AND datetime(published_at) >= datetime('now', ?)
           ORDER BY datetime(published_at) DESC""",
        (f"-{int(hours)} hours",),
    )
    titles = [row[0] for row in cursor.fetchall()]
    conn.close()
    return titles


def log_processing_attempt(url: str, status="PROCESSING"):
    """Logs that we are about to try processing this URL."""
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("INSERT OR REPLACE INTO processing_attempts (url, status, attempted_at) VALUES (?, ?, ?)",
                   (url, status, datetime.utcnow().isoformat()))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning("⚠️ Failed to log attempt: %s", e)
