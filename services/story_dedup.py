"""Deterministic recent-story duplicate detection for ingestion guardrails."""

import difflib
import re
from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse


_TOKEN_RE = re.compile(r"[a-z0-9]+")
_MODERN_ARXIV_ID_RE = re.compile(r"^(\d{4}\.\d{4,5})(?:v\d+)?(?:\.pdf)?/?$")
_STOPWORDS = {
    "a", "an", "and", "as", "at", "by", "for", "from", "in", "into",
    "is", "of", "on", "the", "to", "with",
}
_NEWS_FRAMING = {"s", "agent", "agents", "allegedly", "reportedly"}
_EVENT_ALIASES = {
    "disclose": "leak", "discloses": "leak", "disclosed": "leak",
    "disclosing": "leak", "leaks": "leak", "leaked": "leak",
    "leaking": "leak", "breached": "breach", "breaches": "breach",
    "evals": "evaluation", "evaluations": "evaluation",
    "murder": "homicide", "fabricated": "false", "fake": "false",
    "bans": "ban", "banning": "ban", "banned": "ban",
}
_INTERNET_ACTIONS = {
    "disable", "disables", "disabled", "restrict", "restricts", "restricted",
    "cut", "cuts", "halt", "halts", "halted", "suspend", "suspends", "suspended",
}
_ORGANIZATIONS = {"anthropic", "openai", "google", "meta", "microsoft", "apple", "amazon", "deepseek", "alibaba"}
_COMPARISON_CLAUSE_RE = re.compile(r"\b(?:while|whereas|unlike|contrasting|versus|vs)\b", re.I)
_JOINT_ANNOUNCEMENT_RE = re.compile(
    r"^([\w.-]+)\s+(?:and|&)\s+([\w.-]+)\s+(?:announce|launch|sign|form|unveil|partner)\b", re.I,
)
_FIGURE_RE = re.compile(r"\b\d+(?:[.,]\d+)*\b")
_VERSION_RE = re.compile(
    r"\b(?:gpt|gemini|claude|sonnet|opus|haiku|llama|deepseek|qwen|grok|mistral|model|version|v)"
    r"[-\s]*v?(\d+(?:\.\d+)*[a-z]?)\b", re.I,
)
_YEAR = r"(?:19|20)\d{2}"
# Long names need an explicit "annual" marker. Stop at a new year or report
# rather than attaching a publication label to a later edition.
_REPORT_WORD = rf"(?!(?:{_YEAR}|annual|report)\b)[\w&'-]+,?\s+"
_REPORT_EDITIONS = (
    re.compile(rf"\breport\s+(?:for\s+)?\(?({_YEAR})\b", re.I),
    re.compile(rf"\b({_YEAR})\s+(?:(?!{_YEAR}\b)[\w-]+\s+){{0,3}}report\b", re.I),
    re.compile(rf"\b({_YEAR})\s+(?:{_REPORT_WORD})*annual\s+(?:{_REPORT_WORD})*report\b", re.I),
)
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
          r"aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_CALENDAR_LABEL_RE = re.compile(
    r"(?<!\S)(?P<prefix>(?:in|on)\s+)?\(?(?:"
    rf"{_YEAR}[-/]\d{{1,2}}[-/]\d{{1,2}}|(?P<year>{_YEAR})"
    rf"|(?:{_MONTH}\s+\d{{1,2}}|\d{{1,2}}\s+{_MONTH})(?:,?\s+\d{{4}})?"
    r")\)?[,:.!]?(?=\s|$)", re.I,
)
_EVENT_ANCHORS = {"leak", "breach", "internet_stop", "homicide"}
_RETAILERS = r"walmart|amazon|shopify|ebay|etsy|target"
_RETAIL_SUBJECT_RE = re.compile(rf"^({_RETAILERS})\b", re.IGNORECASE)
_RETAIL_NAME_RE = re.compile(rf"\b(?:{_RETAILERS})\b", re.IGNORECASE)
_RETAIL_COMPARISON_RE = re.compile(
    rf",\s*(?:contrasting|unlike)\b|\b(?:as|while|whereas|but)\s+"
    rf"(?:(?:its|rival|competitor)\s+){{0,2}}(?:{_RETAILERS})\b",
    re.IGNORECASE,
)
_AGENT_ADOPTION_RE = re.compile(
    r"\b(?:welcomes?|embraces?|enables?|integrates?|integrating|adopts?|rolls? out)\b",
    re.IGNORECASE,
)
_COMMERCE_SCOPE = {"warehouse", "inventory", "refund", "refunds", "return", "returns",
                   "payment", "payments", "checkout", "advertising", "delivery"}
_INCIDENT_OBJECTS = {"address", "phone", "password", "credential", "email", "revenue", "payment", "medical"}
_NEGATION_RE = re.compile(r"\b(?:doesn|didn|isn|wasn|won|can|hasn|haven)['\u2019]t\b", re.IGNORECASE)
_DEVELOPMENTS = (
    {"fix", "fixes", "fixed", "fixing", "patch", "patches", "patched", "patching"},
    {"deny", "denies", "denied", "denying", "refute", "refutes", "refuted"},
    {"investigate", "investigates", "investigated", "investigating", "investigation"},
    {"sue", "sues", "sued", "suing", "lawsuit", "lawsuits"},
    {"not", "never"},
    {"restore", "restores", "restored", "reopen", "reopens", "resume", "resumes", "reverse", "reverses"},
    {"false", "fabricated", "fake", "bogus"},
    {"propose", "proposes", "proposed", "proposal", "consider", "considers", "considering"},
    {"block", "blocks", "blocked", "blocking", "reject", "rejects", "rejected"},
)


def _development_signature(text: str) -> set[int]:
    tokens = set(_TOKEN_RE.findall(text.lower()))
    if _NEGATION_RE.search(text):
        tokens.add("not")
    return {index for index, words in enumerate(_DEVELOPMENTS) if tokens & words}


def _event_tokens(text: str) -> set[str]:
    tokens = _TOKEN_RE.findall((text or "").lower())
    events = {
        _stem_token("internet_stop" if "internet" in tokens and token in _INTERNET_ACTIONS
                    else _EVENT_ALIASES.get(token, token))
        for token in tokens
        if token not in _STOPWORDS and token not in _NEWS_FRAMING
    }
    if {"ai", "ban", "cruel"}.issubset(events):
        events.add("cruel_ai_ban")
    return events


def canonical_research_paper_id(source_url: str) -> str | None:
    """Return one stable identifier for the same paper across supported sources."""
    try:
        parsed = urlparse((source_url or "").strip())
    except (TypeError, ValueError):
        return None

    host = (parsed.hostname or "").lower()
    path = parsed.path.strip("/")
    candidate = ""

    if host in {"arxiv.org", "www.arxiv.org", "export.arxiv.org"}:
        if path.startswith("abs/") or path.startswith("pdf/"):
            candidate = path.split("/", 1)[1]
    elif host in {"huggingface.co", "www.huggingface.co"} and path.startswith("papers/"):
        candidate = path.split("/", 1)[1]

    match = _MODERN_ARXIV_ID_RE.fullmatch(candidate)
    if not match:
        return None
    return f"arxiv:{match.group(1)}"


def _stem_token(token: str) -> str:
    if len(token) > 5 and token.endswith("ing"):
        return token[:-3]
    if len(token) > 4 and token.endswith("ed"):
        return token[:-2]
    if len(token) > 4 and token.endswith("s"):
        return token[:-1]
    return token


def _story_tokens(text: str) -> set[str]:
    return {
        _stem_token(token)
        for token in _TOKEN_RE.findall((text or "").lower())
        if token not in _STOPWORDS
    }


def _report_editions(title: str):
    for pattern in _REPORT_EDITIONS:
        yield from pattern.finditer(title)


def _comparison_title(title: str) -> str:
    """Ignore calendar labels without changing the displayed or stored headline."""
    title = title or ""
    if not _CALENDAR_LABEL_RE.search(title):
        return " ".join(title.lower().split())

    # Match positions, not values: the same year can also occur in a date label.
    editions = {m.start(1) for m in _VERSION_RE.finditer(title)}
    editions.update(m.start(1) for m in _report_editions(title))

    def strip_label(match: re.Match) -> str:
        if not match["prefix"] and match.start("year") in editions:
            return match.group()
        return ""

    return " ".join(_CALENDAR_LABEL_RE.sub(strip_label, title).lower().split())


def _primary_organizations(title: str) -> set[str]:
    # A company mentioned in a comparison is not another partner in the announcement.
    primary = _COMPARISON_CLAUSE_RE.split(title, maxsplit=1)[0]
    joint = _JOINT_ANNOUNCEMENT_RE.match(primary)
    if joint:
        return set(joint.groups())
    return _ORGANIZATIONS.intersection(_TOKEN_RE.findall(primary))


def _retail_agent_adoption(title: str) -> str | None:
    """Recognize a retailer opening shopping-agent access, not every AI initiative."""
    subject = _RETAIL_SUBJECT_RE.match(title)
    if not subject:
        return None
    clause = _RETAIL_COMPARISON_RE.split(title, maxsplit=1)[0].strip()
    tokens = set(_TOKEN_RE.findall(clause.lower()))
    if tokens & _COMMERCE_SCOPE:
        return None
    if not {"agent", "agents"} & tokens:
        return None
    generic_access = re.fullmatch(
        rf"(?:{_RETAILERS})\s+(?:welcomes?|embraces?|enables?|adopts?)\s+AI agents?",
        clause, re.IGNORECASE,
    )
    if not ({"shopping", "commerce", "retail", "gateway"} & tokens or generic_access):
        return None
    return subject[1].lower() if _AGENT_ADOPTION_RE.search(clause) else None


def _overlap(left: set[str], right: set[str]) -> tuple[int, float]:
    if not left or not right:
        return 0, 0.0
    shared = len(left & right)
    return shared, shared / min(len(left), len(right))


def has_distinct_development(candidate_title: str, published_title: str) -> bool:
    """Veto topic similarity when headlines explicitly describe different facts."""
    return _distinct_development(_comparison_title(candidate_title), _comparison_title(published_title))


def _distinct_development(candidate_title: str, published_title: str) -> bool:
    if not candidate_title or not published_title or candidate_title == published_title:
        return False
    candidate_action, published_action = candidate_title, published_title
    if _RETAIL_SUBJECT_RE.match(candidate_title) and _RETAIL_SUBJECT_RE.match(published_title):
        # Keep rival policy context out of the primary actor's action signature.
        candidate_action = _RETAIL_COMPARISON_RE.split(candidate_title, maxsplit=1)[0]
        published_action = _RETAIL_COMPARISON_RE.split(published_title, maxsplit=1)[0]
        candidate_actors = set(_RETAIL_NAME_RE.findall(re.split(r"\bAI\b", candidate_action,
                                                              maxsplit=1, flags=re.I)[0].lower()))
        published_actors = set(_RETAIL_NAME_RE.findall(re.split(r"\bAI\b", published_action,
                                                              maxsplit=1, flags=re.I)[0].lower()))
        if candidate_actors != published_actors:
            return True
        candidate_tokens = set(_TOKEN_RE.findall(candidate_action.lower()))
        published_tokens = set(_TOKEN_RE.findall(published_action.lower()))
        if candidate_tokens & _COMMERCE_SCOPE != published_tokens & _COMMERCE_SCOPE:
            return True
        for status in ({"no"}, {"plan", "plans", "planned", "planning"}, {"may", "might", "could"}):
            if bool(candidate_tokens & status) != bool(published_tokens & status):
                return True
    candidate_versions = set(_VERSION_RE.findall(candidate_action))
    published_versions = set(_VERSION_RE.findall(published_action))
    if candidate_versions and published_versions and candidate_versions != published_versions:
        return True
    candidate_years = {m[1] for m in _report_editions(candidate_action)}
    published_years = {m[1] for m in _report_editions(published_action)}
    if candidate_years and published_years and candidate_years != published_years:
        return True
    # Keep numbered reports and changed amounts when only the figures differ.
    if (candidate_action != published_action
            and _FIGURE_RE.sub("#", candidate_action) == _FIGURE_RE.sub("#", published_action)):
        return True
    if _development_signature(candidate_action) != _development_signature(published_action):
        return True
    candidate_orgs = _primary_organizations(candidate_action)
    published_orgs = _primary_organizations(published_action)
    if candidate_orgs and published_orgs and candidate_orgs != published_orgs:
        return True
    candidate_events = _event_tokens(candidate_title)
    published_events = _event_tokens(published_title)
    if "internet_stop" in candidate_events & published_events:
        candidate_scope = candidate_events & {"internal", "external"}
        published_scope = published_events & {"internal", "external"}
        if candidate_scope and published_scope and candidate_scope != published_scope:
            return True
        if ("partial" in candidate_events or "partially" in candidate_events) != (
            "partial" in published_events or "partially" in published_events
        ):
            return True
    candidate_objects = {word for word in _INCIDENT_OBJECTS if _stem_token(word) in candidate_events}
    published_objects = {word for word in _INCIDENT_OBJECTS if _stem_token(word) in published_events}
    return bool(
        candidate_events & published_events & _EVENT_ANCHORS
        and candidate_objects and published_objects
        and candidate_objects.isdisjoint(published_objects)
    )


def likely_same_story(
    candidate_title: str,
    published_title: str,
    candidate_gist: str = "",
    published_gist: str = "",
) -> bool:
    """Return True for strong same-event matches without an LLM or vector store."""
    candidate_title = _comparison_title(candidate_title)
    published_title = _comparison_title(published_title)
    if not candidate_title or not published_title:
        return False

    # A response to an incident is not another report of the original incident.
    if _distinct_development(candidate_title, published_title):
        return False

    retail_event = _retail_agent_adoption(candidate_title)
    if retail_event and retail_event == _retail_agent_adoption(published_title):
        return True

    candidate_events = _event_tokens(candidate_title)
    published_events = _event_tokens(published_title)
    event_shared, event_containment = _overlap(candidate_events, published_events)
    if (
        "cruel_ai_ban" in candidate_events & published_events
        and candidate_events & published_events & _ORGANIZATIONS
    ):
        return True
    if (
        candidate_events & published_events & _EVENT_ANCHORS
        and event_shared >= 5
        and event_containment >= 0.70
    ):
        return True

    title_ratio = difflib.SequenceMatcher(
        None,
        candidate_title.lower(),
        published_title.lower(),
    ).ratio()
    if title_ratio >= 0.85:
        return True

    candidate_tokens = _story_tokens(candidate_title)
    published_tokens = _story_tokens(published_title)
    title_shared, title_containment = _overlap(candidate_tokens, published_tokens)
    if title_shared >= 5 and title_containment >= 0.70:
        return True

    candidate_gist_tokens = _story_tokens(candidate_gist)
    published_gist_tokens = _story_tokens(published_gist)
    gist_shared, gist_containment = _overlap(candidate_gist_tokens, published_gist_tokens)
    return (
        title_shared >= 3
        and gist_shared >= 5
        and gist_containment >= 0.72
    )


def _story_date(article):
    date = datetime.fromisoformat(str(article["published_at"]).replace("Z", "+00:00"))
    return date.replace(tzinfo=timezone.utc) if date.tzinfo is None else date.astimezone(timezone.utc)


def distinct_recent_stories(articles, hours=72, reference_articles=None):
    """Keep the earliest same-event article, preserving the caller's feed order."""
    dated = []
    for article in articles if reference_articles is None else reference_articles:
        try:
            date = _story_date(article)
        except (TypeError, ValueError):
            # Bad timestamps must not cause unrelated articles to disappear.
            continue
        dated.append((date, article))

    dated.sort(key=lambda item: (item[0], item[1]["id"]))
    keys = [(date, article["id"]) for date, article in dated]
    duplicate_ids = set()
    for article in articles:
        try:
            date = _story_date(article)
        except (TypeError, ValueError):
            continue
        start = bisect_left(keys, (date - timedelta(hours=hours), -1))
        end = bisect_left(keys, (date, article["id"]))
        if any(
            likely_same_story(article["title"], earlier["title"],
                                  article.get("gist") or "", earlier.get("gist") or "")
            for _, earlier in dated[start:end]
        ):
            duplicate_ids.add(article["id"])
    return [article for article in articles if article["id"] not in duplicate_ids]
