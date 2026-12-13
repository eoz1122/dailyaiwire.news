"""Flag commercial offers in rejected stories for manual review only."""

import re
import unicodedata
from contextlib import closing
from html import unescape
from urllib.parse import urlsplit

import idna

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
_CURRENCY = r"(?:[$\u20ac\u00a3\u00a5\uffe5\u5186]|USD|EUR|GBP|CHF|JPY|dollars?|euros?|pounds?)"
_GROUP_SEPARATOR = r"[,.'\u2019]"
_GROUPED = r"[0-9]{1,3}(?:" + _GROUP_SEPARATOR + r"[0-9]{3}){1,2}"
_AMOUNT = r"(?:" + _GROUPED + r"|[0-9]{1,6})(?:[.,][0-9]{1,6})?"
_PRICE = re.compile(
    rf"(?:{_CURRENCY}\s*({_AMOUNT})|(?<!\d)(?<!{_GROUP_SEPARATOR})({_AMOUNT})\s*{_CURRENCY})\s*"
    r"(?:/\s*|(?:a|per)\s+)(?:mo|month|yr|year|seat|user|request|call|lookup|"
    r"(?:1[mk]|1,000)(?:\s+queries)?)\b", re.I
)
_BILLING = re.compile(
    r"\b(?:pay[- ]as[- ]you[- ]go|pay per (?:request|call|delivery)|"
    r"flat monthly price|(?:monthly|annual|yearly|paid) plans?|buy (?:a )?licen[cs]e)\b", re.I
)
_SALES = re.compile(
    r"\b(?:(?:book|request|schedule) a demo|(?:contact|talk to|speak to) (?:our )?sales"
    r"|start (?:a )?free trial)\b", re.I
)
_NOT_OFFER = re.compile(
    r"\b(?:(?:no|without)(?: need to| an?)?|spent|spending|paid|paying|saved|cost me|cost us)\s+$", re.I
)
_SENSITIVE_TITLE = re.compile(
    r"@|://|\bwww\.|\.[a-z]{2,63}[/?]|%[0-9a-f]{2}|(?:\d[\s().+/-]*){6}\d|"
    # Bare domain suffixes, including internationalized names, but not versions like v2.1.
    r"\w[.\u3002](?:xn--[a-z0-9-]{1,59}|[^\W\d_]{2,63})\b|"
    r"(?:\b|_)(?:api|access|client)?(?:token|key|password|secret|authorization)\s*[:=]|"
    r"\b(?:bearer\s+|sk[-_]|ghp_)", re.I
)


def commercial_signal(title: str, excerpt: str) -> str | None:
    """Require a product cue and a specific offer, not just a money figure."""
    title = title[:300]
    text = f"{title} {excerpt[:2000]}"
    if _COMMENTARY.search(title) or not _PRODUCT.search(text):
        return None
    for pattern in (_PRICE, _BILLING, _SALES):
        for match in pattern.finditer(text):
            # Only positivity matters; separators can denote decimals or thousands.
            if pattern is _PRICE and not re.search("[1-9]", match[1] or match[2]):
                continue
            if _NOT_OFFER.search(text[:match.start()]):
                continue
            return "SALES_INVITE" if pattern is _SALES else "PAID_OFFER"
    return None


def screen_rejection(url: str, title: str, excerpt: str) -> None:
    signal = commercial_signal(title, excerpt)
    if not signal:
        return

    try:
        source = urlsplit(url)
        if source.scheme not in ("http", "https") or not source.hostname or source.username is not None:
            return
        # IDNA validates the labels, including rejecting repeated trailing dots.
        host = idna.encode(source.hostname, uts46=True).decode("ascii").removesuffix(".")
    except (ValueError, idna.IDNAError):
        return
    # Inspect before truncation so a cut-off address cannot leave a partial secret.
    if len(title) > 4096 or _SENSITIVE_TITLE.search(unicodedata.normalize("NFKC", unescape(title))):
        return
    label = " ".join(title.split())[:300]
    if not label:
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
