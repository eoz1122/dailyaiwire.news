"""Source timestamps are distinct from DailyAIWire release times."""
from datetime import datetime, timezone


def parse_source_published_at(value) -> datetime | None:
    """Return aware UTC, treating feedparser's timezone-free timestamps as UTC."""
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if not isinstance(value, datetime):
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
