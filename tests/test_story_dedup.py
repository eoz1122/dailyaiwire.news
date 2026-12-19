import sqlite3

import pytest

from services.story_dedup import has_distinct_development, likely_same_story


ORIGINAL = "Meta's Muse AI Agent Allegedly Leaks User Address, Undermines Sales"
COPY = "Meta's Muse AI Leaks User Address and Negotiates Unauthorized Deals on Facebook Marketplace"

INTERNET_ORIGINAL = "Anthropic Disables Live Internet for AI Agent Evals After Exploits"
INTERNET_COPY = "Anthropic Restricts AI Agent Internet Access for Internal Evaluations"
TIP_ORIGINAL = "Anthropic AI Sent False Homicide Tip, Raising Autonomous Agent Concerns"
TIP_COPY = "Anthropic AI Agent Sent Fabricated Murder Tip to Police"
COMMERCE_ORIGINAL = "Walmart Embraces AI Agents with Agent Gateway, Contrasting Amazon's Stance"
COMMERCE_COPY = "Walmart to Integrate AI Agents for Personalized Shopping Experience"


def test_retail_agent_adoption_is_one_story_despite_different_headlines():
    original_gist = "Walmart welcomes AI agents, Amazon blocks them."
    copy_gist = "Walmart enables AI agents for personalized shopping."
    assert likely_same_story(COMMERCE_COPY, COMMERCE_ORIGINAL, copy_gist, original_gist)
    assert likely_same_story(COMMERCE_ORIGINAL, COMMERCE_COPY, original_gist, copy_gist)


def test_rival_blocking_context_does_not_change_retailers_adoption_event():
    title = "Walmart Welcomes AI Agents as Amazon Blocks Them"
    gist = "Walmart opens shopping access through its Agent Gateway."
    assert likely_same_story(title, COMMERCE_ORIGINAL, gist)
    assert likely_same_story(COMMERCE_ORIGINAL, title, "", gist)


def test_qualified_rival_planning_context_is_not_the_primary_actors_plan():
    title = "Walmart Embraces AI Agents with Agent Gateway as rival Amazon plans a separate rollout"
    assert likely_same_story(title, COMMERCE_ORIGINAL)
    assert likely_same_story(COMMERCE_ORIGINAL, title)


@pytest.mark.parametrize("title", [
    "Walmart Has No Plans to Integrate AI Agents for Personalized Shopping",
    "Walmart Plans to Integrate AI Agents for Personalized Shopping",
    "Walmart May Integrate AI Agents for Personalized Shopping",
    "Walmart and Amazon Integrate AI Agents for Personalized Shopping",
    "Walmart Integrates AI Agents for Shopping, Automating Warehouse Inventory",
])
def test_review_regressions_keep_planning_joint_actors_and_comma_scope(title):
    assert not likely_same_story(title, COMMERCE_ORIGINAL)
    assert not likely_same_story(COMMERCE_ORIGINAL, title)


@pytest.mark.parametrize("followup", [
    "Walmart Blocks AI Agents for Personalized Shopping Experience",
    "Walmart Denies Plans to Integrate AI Agents for Personalized Shopping",
    "Walmart Proposes Integrating AI Agents for Personalized Shopping",
    "Walmart Reverses AI Shopping Agent Integration",
    "Amazon to Integrate AI Agents for Personalized Shopping Experience",
    "Walmart Integrates AI Agents for Warehouse Inventory Management",
    "Walmart Enables AI Agents to Process Shopping Refunds",
    "Walmart Integrates AI Agents for Shopping Checkout Payments",
])
def test_retail_agent_adoption_preserves_different_actors_actions_and_scope(followup):
    assert not likely_same_story(followup, COMMERCE_ORIGINAL)
    assert not likely_same_story(COMMERCE_ORIGINAL, followup)


def test_feed_removes_cross_source_commerce_copy_but_keeps_followup():
    from services.story_dedup import distinct_recent_stories

    rows = [
        {"id": 1, "title": COMMERCE_ORIGINAL, "gist": "Walmart welcomes AI agents, Amazon blocks them.",
         "published_at": "2026-10-21T20:15:39+00:00"},
        {"id": 2, "title": COMMERCE_COPY, "gist": "Walmart enables AI agents for personalized shopping.",
         "published_at": "2026-10-21T20:16:23+00:00"},
        {"id": 3, "title": "Walmart Blocks AI Agents for Personalized Shopping Experience",
         "gist": "Walmart reverses its shopping agent access policy.",
         "published_at": "2026-10-22T12:00:00+00:00"},
    ]
    assert distinct_recent_stories(rows) == [rows[0], rows[2]]


@pytest.mark.parametrize("original,copy", [
    (INTERNET_ORIGINAL, INTERNET_COPY),
    (TIP_ORIGINAL, TIP_COPY),
])
def test_equivalent_incident_wording_is_duplicate(original, copy):
    assert likely_same_story(original, copy)
    assert likely_same_story(copy, original)


def test_same_ai_conduct_policy_is_duplicate_across_publications():
    original = "Anthropic Implements Policy Banning 'Cruel' User Behavior Towards AI"
    copy = "Anthropic Bans 'Cruel' AI Interaction Amid 'AI Torture Chamber' Debate"
    assert likely_same_story(copy, original)
    assert not likely_same_story("Anthropic Proposes Ban on Cruel AI Interaction", original)
    assert not likely_same_story("Anthropic Reverses Ban on Cruel AI Interaction", original)


@pytest.mark.parametrize("candidate", [
    "Anthropic Restores AI Agent Internet Access for Internal Evaluations",
    "Anthropic Restricts AI Agent Internet Access for External Evaluations",
    "OpenAI Restricts AI Agent Internet Access for Internal Evaluations",
    "Anthropic Partially Restricts AI Agent Internet Access for Internal Evaluations",
])
def test_internet_event_keeps_different_company_scope_and_followup(candidate):
    assert not likely_same_story(candidate, INTERNET_COPY)
    assert not likely_same_story(INTERNET_COPY, candidate)


def test_feed_deduplicates_incident_after_36_hours():
    from services.story_dedup import distinct_recent_stories

    articles = [
        {"id": 2, "title": TIP_COPY, "published_at": "2026-10-11T04:31:09Z"},
        {"id": 1, "title": TIP_ORIGINAL, "published_at": "2026-10-09T19:50:07Z"},
    ]
    assert distinct_recent_stories(articles) == [articles[1]]


def test_persistence_deduplication_window_is_72_hours():
    from fetcher.persistence import _find_recent_story_duplicate

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE articles (id INTEGER, title TEXT, gist TEXT, is_published INTEGER, published_at TEXT)")
        conn.execute("INSERT INTO articles VALUES (1, ?, '', 1, datetime('now', '-40 hours'))", (TIP_ORIGINAL,))
        assert _find_recent_story_duplicate(conn.cursor(), TIP_COPY, "")["id"] == 1
    finally:
        conn.close()


@pytest.mark.parametrize("candidate", [
    COPY,
    "Meta's Muse AI Agent Reportedly Discloses a User's Home Address",
])
def test_cross_publication_same_event(candidate):
    assert likely_same_story(candidate, ORIGINAL)
    assert likely_same_story(ORIGINAL, candidate)


@pytest.mark.parametrize("candidate", [
    "Meta's Muse AI Agent Fixes User Address Leak, Restores Sales Controls",
    "Meta Denies Muse AI Agent Leaks User Address, Undermines Sales",
    "Regulators Investigate Meta's Muse AI Agent Leaks of User Address",
    "Meta's Muse AI Agent Launches New Marketplace Sales Features",
    "Meta's Muse AI Agent Accused of Profiling Vulnerable Groups",
    "Meta's Muse AI Agent Does Not Leak User Address",
    "Meta's Muse AI Agent Leaks Company Revenue Forecast",
    "Meta's Muse AI Agent Leaks User Phone Numbers, Undermines Sales",
    "Meta's Muse AI Agent Doesn't Leak User Address",
])
def test_related_development_is_not_duplicate(candidate):
    assert not likely_same_story(candidate, ORIGINAL)
    assert not likely_same_story(ORIGINAL, candidate)


def test_numeric_versions_remain_distinct():
    assert not likely_same_story("OpenAI launches GPT 6", "OpenAI launches GPT 5")


@pytest.mark.parametrize("other", [
    "OpenAI and Google announce data center partnership",
    "OpenAI and Microsoft and Google announce data center partnership",
    "Google and Microsoft announce data center partnership",
])
def test_changed_partners_are_not_the_same_announcement(other):
    original = "OpenAI and Microsoft announce data center partnership"
    for left, right in [(original, other), (other, original)]:
        assert has_distinct_development(left, right)
        assert not likely_same_story(left, right)


def test_joint_announcements_can_include_new_partners_outside_the_known_list():
    original = "OpenAI and Northwind announce data center partnership"
    other = "OpenAI and Contoso announce data center partnership"
    assert has_distinct_development(original, other)
    assert not likely_same_story(original, other)
    assert likely_same_story(original, "Northwind and OpenAI announce data center partnership")


@pytest.mark.parametrize("other", [
    "Microsoft and OpenAI announce data center partnership",
    "OpenAI and Microsoft announce data center partnership while Google expands",
])
def test_partner_order_and_rival_context_do_not_change_partnership(other):
    original = "OpenAI and Microsoft announce data center partnership"
    assert not has_distinct_development(original, other)
    assert likely_same_story(original, other)
    assert likely_same_story(other, original)


@pytest.mark.parametrize("suffix", [
    " in 2026", " (2026)", " on 2026-12-17", " on December 17, 2026", " on 17 Dec 2026",
])
def test_calendar_metadata_does_not_change_model_release(suffix):
    original = "OpenAI launches GPT 5"
    dated = original + suffix
    for left, right in [(original, dated), (dated, original)]:
        assert not has_distinct_development(left, right)
        assert likely_same_story(left, right)


@pytest.mark.parametrize("label", ["2026-12-17: ", "December 17, 2026: ", "In 2026, "])
def test_dated_prefix_keeps_same_release(label):
    original = "OpenAI launches GPT 5"
    assert likely_same_story(original, label + original)
    assert likely_same_story(label + original, original)


@pytest.mark.parametrize("model, successor", [
    ("GPT-5.1", "GPT-5.2"), ("Gemini 2.5", "Gemini 2.6"),
    ("Llama 3.1", "Llama 3.11"), ("SDK v2", "SDK v3"),
    ("GPT-5.1", "GPT-1.5"),
])
def test_release_versions_stay_distinct_even_with_same_year(model, successor):
    left = f"New {model} release arrives in 2026"
    right = f"New {successor} release arrives in 2026"
    assert has_distinct_development(left, right)
    assert not likely_same_story(left, right)


@pytest.mark.parametrize("original, updated", [
    ("OpenAI raises $5 billion for new data centers", "OpenAI raises $6 billion for new data centers"),
    ("Research bulletin 12", "Research bulletin 13"),
])
def test_changed_figures_in_identical_headlines_remain_distinct(original, updated):
    assert has_distinct_development(original, updated)
    assert not likely_same_story(original, updated)


@pytest.mark.parametrize("title", [
    "OpenAI launches GPT {}",
    "OpenAI launches GPT {}: new reasoning capabilities",
    "New Gemini {} release arrives in 2026",
    "Stanford publishes AI Index annual report {}",
    "Stanford publishes AI Index annual report ({})",
    "Stanford publishes its {} annual report",
    "Stanford publishes {} AI safety and governance annual report",
    "Stanford publishes its {} AI safety, governance & responsible innovation annual report",
    "Stanford publishes its {} annual AI safety and governance report",
    "Stanford publishes {} AI Index Report",
    "Stanford publishes annual report for {} on May 12, 2026",
])
def test_year_identifies_the_model_or_report_edition(title):
    from fetcher import sources

    older, newer = title.format(2024), title.format(2025)
    for left, right in [(older, newer), (newer, older)]:
        assert has_distinct_development(left, right)
        assert not likely_same_story(left, right)
        assert not sources._is_duplicate_of_recent_title(left, right)
    rows = [{"title": older}, {"title": newer}]
    assert sources._apply_deterministic_candidate_quality_gate(rows) == rows


def test_different_annual_editions_survive_rewording():
    old = "Stanford publishes AI Index annual report 2024"
    new = "Stanford releases AI Index annual report 2025"
    assert has_distinct_development(new, old)
    assert not likely_same_story(new, old)


def test_long_annual_report_retains_edition_when_headline_changes():
    old = "Stanford publishes 2024 AI safety and governance annual report"
    new = "Stanford releases 2025 AI safety and governance annual report"
    assert has_distinct_development(new, old)
    assert not likely_same_story(new, old)


@pytest.mark.parametrize("title", [
    "OpenAI launches GPT 2024",
    "Stanford publishes its 2024 annual report",
    "Stanford publishes its 2024 AI safety and governance annual report",
])
def test_same_edition_with_changed_publication_labels_is_a_duplicate(title):
    left = f"December 17, 2025: {title}"
    right = f"{title} in 2026"
    assert not has_distinct_development(left, right)
    assert likely_same_story(left, right)


@pytest.mark.parametrize("title", [
    "Researchers report new AI safety findings ({})",
    "{} Researchers, clinicians report new AI safety findings",
    "Stanford publishes its 2024 annual report on {}-12-17",
    "In {}, Stanford publishes its 2024 annual report",
    "{}: Stanford publishes 2024 AI safety and governance annual report",
    "Stanford publishes in {} its 2024 AI safety and governance annual report",
    "On May 12, {} Stanford publishes its 2024 AI safety and governance annual report",
])
def test_report_coverage_dates_are_not_edition_years(title):
    left, right = title.format(2025), title.format(2026)
    assert not has_distinct_development(left, right)
    assert likely_same_story(left, right)


def test_change_of_calendar_label_is_not_a_change_of_figures():
    original = "OpenAI launches GPT 5 in 2026"
    updated = "OpenAI launches GPT 5 in 2027"
    assert not has_distinct_development(original, updated)
    assert likely_same_story(original, updated)


def test_different_dates_inside_same_headline_are_not_release_versions():
    left = "OpenAI launches GPT 5 on Dec 17 in Europe"
    right = "OpenAI launches GPT 5 on Dec 18 in Europe"
    assert not has_distinct_development(left, right)
    assert likely_same_story(left, right)


def test_partner_and_date_rules_reach_both_headline_filters():
    from fetcher import sources

    original = "OpenAI and Microsoft announce data center partnership"
    partner = "OpenAI and Google announce data center partnership"
    release = "OpenAI launches GPT 5"
    dated = release + " in 2026"
    rows = [{"title": title} for title in (original, partner, release, dated)]
    assert sources._apply_deterministic_candidate_quality_gate(rows) == rows[:3]
    assert not sources._is_duplicate_of_recent_title(partner, original)
    assert sources._is_duplicate_of_recent_title(dated, release)


def test_same_cycle_raw_headline_gate_blocks_cross_source_copy(monkeypatch):
    from fetcher import sources

    monkeypatch.setattr(sources, "_headline_signal_score", lambda article: 1)
    articles = [{"title": ORIGINAL}, {"title": COPY},
                {"title": "Meta's Muse AI Agent Accused of Profiling Vulnerable Groups"}]
    assert sources._apply_deterministic_candidate_quality_gate(articles) == [articles[0], articles[2]]


def test_feed_retains_same_topic_outside_recency_window():
    from services.story_dedup import distinct_recent_stories

    articles = [
        {"id": 2, "title": COPY, "published_at": "2026-09-30T12:00:00+00:00"},
        {"id": 1, "title": ORIGINAL, "published_at": "2026-09-20T12:00:00Z"},
    ]
    assert distinct_recent_stories(articles) == articles


def test_persistence_blocks_confirmed_copy_before_expensive_generation():
    from fetcher.persistence import _find_recent_story_duplicate

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE articles (id INTEGER, title TEXT, gist TEXT, is_published INTEGER, published_at TEXT)")
        conn.execute("INSERT INTO articles VALUES (1, ?, ?, 1, datetime('now', '-17 hours'))",
                     (ORIGINAL, "Meta's Muse AI agent reportedly disclosed a user's home address."))
        match = _find_recent_story_duplicate(conn.cursor(), COPY, "Meta's Muse AI exposed user data and mismanaged sales.")
        assert match and match["id"] == 1
    finally:
        conn.close()


@pytest.mark.parametrize("duplicate_followup", [False, True])
def test_semantic_search_filters_developments_before_top_match(tmp_path, monkeypatch, duplicate_followup):
    from types import SimpleNamespace
    import embedding_service

    path = tmp_path / "semantic.db"
    title = "Meta's Muse AI Agent Fixes User Address Leak, Restores Sales Controls"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE articles (id INTEGER, title TEXT, is_published INTEGER, published_at TEXT)")
    conn.execute("INSERT INTO articles VALUES (1, ?, 1, datetime('now', '-2 hours'))", (ORIGINAL,))
    if duplicate_followup:
        conn.execute("INSERT INTO articles VALUES (2, ?, 1, datetime('now', '-1 hour'))", (title,))
    conn.commit()
    conn.close()
    searches = []

    class FakeClient:
        def search(self, **kwargs):
            searches.append(kwargs)
            ids = kwargs["query_filter"].must[0].has_id
            matches = [SimpleNamespace(id=1, score=0.98, payload={"title": ORIGINAL}),
                       SimpleNamespace(id=2, score=0.96, payload={"title": title})]
            return [match for match in matches if match.id in ids][:kwargs["limit"]]

    monkeypatch.setattr(embedding_service, "DB_PATH", str(path))
    monkeypatch.setattr(embedding_service, "get_qdrant", lambda: FakeClient())
    monkeypatch.setattr(embedding_service, "embed_texts", lambda _texts: embedding_service.np.array([[0.1] * 1024]))
    match = embedding_service.find_duplicates(title, "Follow-up gist")
    if duplicate_followup:
        assert match and match["id"] == 2
        assert searches[0]["query_filter"].must[0].has_id == [2]
    else:
        assert match is None
        assert not searches


def test_feed_checks_only_candidate_items_against_reference_pool(monkeypatch):
    from services import story_dedup

    references = [{"id": i, "title": f"Independent story {i}", "published_at": "2026-09-30T12:00:00Z"}
                  for i in range(1001)]
    calls = []
    monkeypatch.setattr(story_dedup, "likely_same_story", lambda *args: calls.append(args) or False)
    candidates = references[-2:]
    assert story_dedup.distinct_recent_stories(candidates, reference_articles=references) == candidates
    assert len(calls) <= len(candidates) * len(references)
