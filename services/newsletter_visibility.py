"""Public views of sent newsletters, without changing the saved editions."""

import json
import logging
import sqlite3

logger = logging.getLogger(__name__)


def _story_ids(raw):
    """Return unique IDs and whether the complete reference list was readable."""
    try:
        values = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return [], False
    if not isinstance(values, list):
        return [], False

    ids = []
    valid = True
    for value in values:
        if isinstance(value, str) and len(value) <= 19 and value.isascii() and value.isdecimal():
            value = int(value)
        if type(value) is int and 0 < value < 2**63:
            ids.append(value)
        else:
            valid = False
    return list(dict.fromkeys(ids)), valid


def public_editions(conn, rows, *, include_articles=False):
    """Resolve the whole archive page in one lookup, fetching story content only for detail."""
    editions = [dict(row) for row in rows]
    references = [_story_ids(edition.get("article_ids")) for edition in editions]
    ids = {story_id for story_ids, _ in references for story_id in story_ids}
    published = {}
    if ids:
        columns = "id"
        if include_articles:
            columns += ", slug, title, gist, category, importance_score, source, published_at"
        placeholders = ", ".join("?" for _ in ids)
        try:
            stories = conn.execute(
                f"SELECT {columns} FROM articles WHERE is_published = 1 AND id IN ({placeholders})",
                tuple(ids),
            )
            published = {story["id"]: story for story in stories}
        except sqlite3.Error:
            logger.warning("Cannot verify newsletter story visibility", exc_info=True)

    for edition, (story_ids, valid) in zip(editions, references):
        visible = [published[i] for i in story_ids if i in published]
        edition["article_count"] = len(visible)
        # Free-form introductions cannot be safely redacted one story at a time.
        complete = valid and len(visible) == len(story_ids)
        edition["intro_text"] = (edition.get("intro_text") or "") if complete else ""
        if include_articles:
            edition["articles"] = [dict(story) for story in visible]
    return editions
