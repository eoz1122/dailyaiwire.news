"""Bounded title searches for the configured Hacker News AI feed."""
import logging
import re
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import requests


HN_FEED = "https://hnrss.org/newest?q=AI+OR+LLM"
_ENDPOINT = "https://hn.algolia.com/api/v1/search_by_date"
_PAGE_SIZE = 50
logger = logging.getLogger(__name__)


def transient_failure(error):
    status = getattr(getattr(error, "response", None), "status_code", None)
    return isinstance(error, (requests.Timeout, requests.ConnectionError)) or (
        status is not None and 500 <= status < 600
    )


def _article_link(url):
    if not isinstance(url, str) or not url or any(c.isspace() for c in url):
        return False
    try:
        parts = urlsplit(url)
        return (parts.scheme in ("https", "http") and bool(parts.hostname)
                and parts.username is None and parts.hostname != "news.ycombinator.com")
    except ValueError:
        return False


def algolia_entries(since: datetime, until: datetime):
    """Return RSS-compatible entries and whether both queries covered the window."""
    lo = int(since.replace(tzinfo=timezone.utc).timestamp())
    hi = int(until.replace(tzinfo=timezone.utc).timestamp())
    entries = []
    complete = True
    try:
        for term in ("AI", "LLM"):
            response = requests.get(
                _ENDPOINT, timeout=8, allow_redirects=False,
                headers={"User-Agent": "DailyAIWireBot/1.0 (+https://dailyaiwire.news)"},
                params={
                    "query": term, "tags": "story", "restrictSearchableAttributes": "title",
                    "numericFilters": f"created_at_i>{lo},created_at_i<={hi}",
                    "hitsPerPage": _PAGE_SIZE,
                },
            )
            if response.status_code != 200:
                logger.warning("HN Algolia returned HTTP %s; retaining progress.", response.status_code)
                return [], False
            data = response.json()
            hits = data["hits"]
            if not isinstance(hits, list) or len(hits) > _PAGE_SIZE:
                raise ValueError("Invalid Algolia page")
            if data["nbPages"] not in (0, 1) or data["nbHits"] != len(hits):
                complete = False
            for hit in hits:
                stamp, title = hit["created_at_i"], hit["title"]
                if type(stamp) is not int or not isinstance(title, str):
                    raise ValueError("Invalid Algolia story")
                url = hit.get("url")  # Text submissions need not have an external link.
                if not lo < stamp <= hi or not _article_link(url):
                    continue
                if not re.search(r"\b(?:AI|LLMs?)\b", title, re.IGNORECASE):
                    continue
                entries.append(SimpleNamespace(
                    title=title.strip(), link=url,
                    published_parsed=datetime.fromtimestamp(stamp, timezone.utc).utctimetuple(),
                ))
    except (requests.RequestException, ValueError, KeyError, TypeError) as error:
        logger.warning("HN Algolia failed (%s); retaining progress.", type(error).__name__)
        return [], False

    if not complete:
        logger.warning("HN Algolia results truncated; retaining progress.")
    return sorted(entries, key=lambda entry: entry.published_parsed, reverse=True), complete
