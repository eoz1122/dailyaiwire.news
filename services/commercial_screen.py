"""Flag commercial offers in rejected stories for manual review only."""

import re
from contextlib import closing
from urllib.parse import urlsplit

import db


_PRODUCT = re.compile(
    r"\b(?:apis?|sdk|saas|b2b|sql|database|developer tools?|for (?:teams|developers|agents)|"
    r"cloud infrastructure|application backend|agent hosting|llm gateway|automation|"
    r"customer support|compliance|crm|invoicing|marketing|seo|ai visibility|"
    r"site audit|index pages|company (?:checks|monitoring)|product screenshots)\b", re.I
)
_COMMENTARY = re.compile(
    r"\b(?:review|roundup|top \d+|pricing trends|price comparison|vs|raises|funding round)\b", re.I
)
_PRICE = re.compile(
    r"[$\u20ac\u00a3]\s*(\d{1,6}(?:\.\d{1,6})?)\s*"
    r"(?:/|(?:a|per)\s+)(?:mo|month|yr|year|seat|user|request|call|lookup|"
    r"(?:1[mk]|1,000)(?:\s+queries)?)\b", re.I
)
_BILLING = re.compile(
    r"\b(?:pay[- ]as[- ]you[- ]go|pay per (?:request|call|delivery)|"
    r"flat monthly price|monthly plan|buy (?:a )?licen[cs]e)\b", re.I
)
_SALES = re.compile(r"\b(?:(?:book|request) a demo|contact sales|start (?:a )?free trial)\b", re.I)
_NOT_OFFER = re.compile(r"\b(?:no|without|spent|spending|paid|paying|saved|cost me|cost us)\s+$", re.I)


def commercial_signal(title: str, excerpt: str) -> str | None:
    """Require a product cue and a specific offer, not just a money figure."""
    title = title[:300]
    text = f"{title} {excerpt[:2000]}"
    if _COMMENTARY.search(title) or not _PRODUCT.search(text):
        return None
    for pattern in (_PRICE, _BILLING, _SALES):
        for match in pattern.finditer(text):
            if pattern is _PRICE and float(match[1]) == 0:
                continue
            if _NOT_OFFER.search(text[:match.start()]):
                continue
            return "SALES_INVITE" if pattern is _SALES else "PAID_OFFER"
    return None


def screen_rejection(url: str, title: str, excerpt: str) -> None:
    signal = commercial_signal(title, excerpt)
    if not signal:
        return

    source = urlsplit(url)
    host = source.hostname
    if source.scheme not in ("http", "https") or not host or source.username is not None:
        return
    if not re.fullmatch(r"[a-z0-9.-]{1,253}", host):
        return
    label = " ".join(title.split())[:300]
    if not label or "@" in label or "://" in label:
        return

    # Keep unverified prospects separate from contacts and outreach workflows.
    with closing(db.get_db_connection(timeout=0.25)) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS commercial_candidates (
                source_host TEXT NOT NULL,
                title TEXT NOT NULL COLLATE NOCASE,
                signal TEXT NOT NULL,
                first_seen TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (source_host, title)
            )
        """)
        conn.execute("""
            INSERT INTO commercial_candidates (source_host, title, signal)
            VALUES (?, ?, ?) ON CONFLICT(source_host, title) DO NOTHING
        """, (host, label, signal))
