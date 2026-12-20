"""Exercise the actual ingestion boundaries with local, synthetic data only."""
import hashlib
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import pytest

import db
import fetcher
from fetcher import ai_processor, sources
from fetcher.sources import _fetch_feed_response
from services import lead_extractor


def _rss_item(slug, published, category="", link=None):
    return (
        f"<item><title>Synthetic {slug}</title><link>{link or 'https://example.invalid/' + slug}</link>"
        f"<category>{category}</category><pubDate>{format_datetime(published)}</pubDate></item>"
    )


@pytest.fixture
def rss(cycle, monkeypatch):
    from fetcher import db_init

    now = datetime.now(timezone.utc).replace(microsecond=0)
    cycle.executescript("""
        DELETE FROM sources;
        CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT);
    """)
    cycle.execute("INSERT INTO metadata VALUES ('last_scan_timestamp', ?)",
                  ((now - timedelta(hours=6)).replace(tzinfo=None).isoformat(),))
    cycle.commit()
    monkeypatch.setattr(db_init, "DB_PATH", sources.DB_PATH)
    monkeypatch.setattr(sources, "get_last_scan_timestamp", db_init.get_last_scan_timestamp)
    monkeypatch.setattr(fetcher, "update_last_scan_timestamp", db_init.update_last_scan_timestamp)
    monkeypatch.setattr(sources, "_fetch_huggingface_papers", lambda: [])
    requests, seen, responses, sleeps = [], [], {}, []
    monkeypatch.setattr(sources, "time", SimpleNamespace(sleep=sleeps.append))

    def fake_fetch(url, headers, name):
        requests.append(url)
        item = responses.get(url, "")
        if isinstance(item, Exception):
            raise item
        if isinstance(item, bytes):
            return SimpleNamespace(headers={}, content=item, text=item.decode())
        xml = f'<rss version="2.0"><channel><title>Test</title>{item}</channel></rss>'
        return SimpleNamespace(headers={"content-type": "application/rss+xml"}, content=xml.encode())

    def capture(rows, recent):
        seen.extend(rows)
        return []

    def run():
        cycle.commit()
        seen.clear()
        requests.clear()
        fetcher._ingest_cycle(fetcher.FetcherCycleMetrics())
        return [r["title"].removeprefix("Synthetic ") for r in seen]

    monkeypatch.setattr(sources, "_fetch_feed_response", fake_fetch)
    monkeypatch.setattr(sources, "filter_high_signal_headlines", capture)
    return SimpleNamespace(db=cycle, requests=requests, seen=seen, responses=responses,
                           now=now, run=run, sleeps=sleeps)


HN = "https://hnrss.org/newest?q=AI+OR+LLM"
VB = "https://venturebeat.com/category/ai/feed/"


def _http_error(status):
    response = sources.requests.Response()
    response.status_code = status
    return sources.requests.HTTPError(response=response)


def _checkpoint(rss, url):
    key = "rss_scan:" + hashlib.sha256(url.encode()).hexdigest()
    row = rss.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    return datetime.fromisoformat(row[0])


@pytest.fixture
def hn(rss, monkeypatch):
    rss.db.execute("INSERT INTO sources VALUES ('Hacker News (AI)', ?, 1)", (HN,))
    rss.responses[HN] = _http_error(502)
    calls = []

    def hit(slug, hours=1):
        return {"title": "Synthetic AI " + slug, "url": "https://example.invalid/" + slug,
                "created_at_i": int((rss.now - timedelta(hours=hours)).timestamp())}

    results = {q: {"hits": [hit("news")], "nbPages": 1, "nbHits": 1} for q in ("AI", "LLM")}

    def get(url, *, params, timeout, allow_redirects, headers):
        calls.append((url, params, timeout, allow_redirects))
        data = results[params["query"]]
        if isinstance(data, Exception):
            raise data
        return SimpleNamespace(status_code=200, json=lambda: data)

    monkeypatch.setattr(sources.requests, "get", get)
    return SimpleNamespace(calls=calls, hit=hit, results=results)


def test_hn_fallback_preserves_primary_progress_and_filters(rss, hn, monkeypatch):
    monkeypatch.setattr(sources, "_fetch_github_repo_stars_api", lambda *args: 1)
    hits = [hn.hit("news"), hn.hit("old", 8), hn.hit("future", -2),
            dict(hn.hit("repo"), url="https://github.com/synthetic/tiny"),
            dict(hn.hit("bad"), url="javascript:invalid"),
            dict(hn.hit("text"), url=None), dict(hn.hit("noise"), title="Synthetic train")]
    hn.results["AI"].update(hits=hits, nbHits=len(hits))
    assert rss.run() == ["AI news"]
    assert rss.seen[0]["source"] == "Example"
    assert rss.seen[0]["published"] == (rss.now - timedelta(hours=1)).replace(tzinfo=None).isoformat()
    assert [params["query"] for _, params, *_ in hn.calls] == ["AI", "LLM"]
    for url, params, timeout, redirects in hn.calls:
        assert url == "https://hn.algolia.com/api/v1/search_by_date"
        assert params["tags"] == "story" and params["restrictSearchableAttributes"] == "title"
        assert "created_at_i>" in params["numericFilters"] and "created_at_i<=" in params["numericFilters"]
        assert 0 < timeout <= 10 and not redirects and params["hitsPerPage"] <= 50
    assert _checkpoint(rss, HN) == rss.now.replace(tzinfo=None) - timedelta(hours=6)
    assert rss.run() == []
    rss.responses[HN] = _rss_item("Primary only", rss.now - timedelta(hours=2))
    hn.calls.clear()
    assert rss.run() == ["Primary only"]
    assert not hn.calls


@pytest.mark.parametrize("failure", [sources.requests.Timeout(), _http_error(503)])
def test_hn_fallback_transient_failures(rss, hn, failure):
    rss.responses[HN] = failure
    assert rss.run() == ["AI news"]


@pytest.mark.parametrize("bad", [
    sources.requests.Timeout(), {"hits": None}, {"hits": [], "nbHits": 1, "nbPages": 2},
    {"hits": [{"created_at_i": "bad"}], "nbHits": 1, "nbPages": 1},
])
def test_hn_fallback_incomplete_results_do_not_lose_window(rss, hn, bad):
    rss.db.execute("INSERT INTO sources VALUES ('Other','https://example.invalid/good',1)")
    rss.responses["https://example.invalid/good"] = _rss_item("Other", rss.now - timedelta(hours=1))
    hn.results["LLM"] = bad
    assert "Other" in rss.run()
    hn.results["LLM"] = hn.results["AI"]
    assert rss.run() == ["AI news"]


def test_hn_fallback_not_used_for_rate_limit_or_different_query(rss, hn):
    rss.responses[HN] = _http_error(429)
    assert rss.run() == []
    rss.db.execute("UPDATE sources SET url=?", (HN + "s",))
    rss.responses[HN + "s"] = _http_error(502)
    assert rss.run() == []
    assert not hn.calls


@pytest.mark.parametrize("retry_success", [True, False])
def test_hn_fallback_only_after_primary_retries(rss, hn, monkeypatch, retry_success):
    algolia = sources.requests.get
    order = []

    def request(url, **kwargs):
        order.append(url)
        if url != HN:
            return algolia(url, **kwargs)
        if len(order) == 1 or not retry_success:
            raise _http_error(502)
        item = _rss_item("Primary", rss.now - timedelta(hours=1))
        return SimpleNamespace(raise_for_status=lambda: None,
                               headers={"content-type": "application/rss+xml"},
                               content=f'<rss version="2.0"><channel>{item}</channel></rss>'.encode())

    monkeypatch.setattr(sources, "_fetch_feed_response", _fetch_feed_response)
    monkeypatch.setattr(sources.requests, "get", request)
    assert rss.run() == (["Primary"] if retry_success else ["AI news"])
    assert order == [HN, HN] + ([] if retry_success else ["https://hn.algolia.com/api/v1/search_by_date"] * 2)


def test_hn_interrupted_save_replays_fallback(rss, hn, monkeypatch):
    def interrupt(*args):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(fetcher, "_process_candidates", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            rss.run()
    assert rss.db.execute("SELECT COUNT(*) FROM metadata WHERE key LIKE 'rss_scan:%'").fetchone()[0] == 0
    assert rss.run() == ["AI news"]


def test_hn_text_only_submission_does_not_discard_external_links(rss, hn):
    hn.results["LLM"]["hits"][0].pop("url")
    assert rss.run() == ["AI news"]


def test_venturebeat_damaged_cooldown_does_not_block_recovery(rss):
    rss.db.execute("INSERT INTO sources VALUES ('VentureBeat', ?, 1)", (VB,))
    rss.responses[VB] = _http_error(429)
    assert rss.run() == []
    rss.db.execute("UPDATE metadata SET value='invalid' WHERE key LIKE 'rss_cooldown:%'")
    rss.responses[VB] = _rss_item("Current", rss.now - timedelta(hours=1))
    assert rss.run() == ["Current"]


def test_venturebeat_cooldown_survives_restart_without_losing_progress(rss, monkeypatch):
    from fetcher.db_init import FeedScan

    rss.db.executemany("INSERT INTO sources VALUES (?, ?, 1)",
                       [("VentureBeat", VB), ("Other", "https://example.invalid/good")])
    start = rss.now.replace(tzinfo=None)
    starts = iter(start + timedelta(hours=h) for h in (0, 23, 24, 25))
    monkeypatch.setattr(fetcher, "FeedScan", lambda: FeedScan(next(starts)))
    rss.responses[VB] = _http_error(429)
    assert rss.run() == []
    assert VB in rss.requests
    rss.responses[VB] = _rss_item("Missed", rss.now - timedelta(hours=1))
    assert rss.run() == []
    assert rss.requests == ["https://example.invalid/good"]
    assert _checkpoint(rss, VB) == start - timedelta(hours=6)
    assert rss.run() == ["Missed"]
    assert rss.run() == []
    assert VB in rss.requests


@pytest.mark.parametrize("existing", [False, True], ids=["first-scan", "existing-checkpoint"])
def test_venturebeat_429_survives_failed_processing_without_committing_progress(rss, monkeypatch, existing):
    from fetcher.db_init import FeedScan

    start = rss.now.replace(tzinfo=None) - timedelta(hours=24)
    starts = iter(start + timedelta(hours=h) for h in (0, 23, 24))
    monkeypatch.setattr(fetcher, "FeedScan", lambda: FeedScan(next(starts)))
    other = "https://example.invalid/other"
    rss.db.executemany("INSERT INTO sources VALUES (?, ?, 1)", [("Other", other), ("VentureBeat", VB)])
    fallback = start - timedelta(hours=6)
    rss.db.execute("UPDATE metadata SET value=? WHERE key='last_scan_timestamp'", (fallback.isoformat(),))
    previous = start - timedelta(hours=9) if existing else fallback
    if existing:
        key = "rss_scan:" + hashlib.sha256(VB.encode()).hexdigest()
        rss.db.execute("INSERT INTO metadata VALUES (?, ?)", (key, previous.isoformat()))
    before = dict(rss.db.execute("SELECT key, value FROM metadata"))
    rss.responses[other] = _rss_item("Pending", rss.now - timedelta(hours=25))
    rss.responses[VB] = _http_error(429)

    def interrupt(*args):
        raise RuntimeError("interrupted after 429")

    with monkeypatch.context() as patch:
        patch.setattr(fetcher, "_process_candidates", interrupt)
        with pytest.raises(RuntimeError, match="interrupted after 429"):
            rss.run()
    assert VB in rss.requests
    assert dict(rss.db.execute("SELECT key, value FROM metadata")) == {
        **before, "rss_cooldown:venturebeat_429": start.isoformat(),
    }

    rss.responses[VB] = _rss_item("Recovered", rss.now - timedelta(hours=26))
    assert rss.run() == ["Pending"]
    assert rss.requests == [other]
    assert _checkpoint(rss, VB) == previous
    assert rss.run() == ["Recovered"]
    assert VB in rss.requests
    assert _checkpoint(rss, VB) == start + timedelta(hours=24)


def test_venturebeat_only_cools_down_on_429(rss):
    rss.db.execute("INSERT INTO sources VALUES ('VentureBeat', ?, 1)", (VB,))
    rss.responses[VB] = _http_error(502)
    assert rss.run() == []
    rss.responses[VB] = _rss_item("Current", rss.now - timedelta(hours=1))
    assert rss.run() == ["Current"]


def test_arxiv_one_request_preserves_labels_and_deduplicates_cross_lists(rss):
    categories = ["cs.AI", "cs.LG", "cs.CV", "cs.CL", "cs.RO"]
    rss.db.executemany("INSERT INTO sources VALUES (?, ?, 1)", [
        ("ArXiv " + cat, "http://export.arxiv.org/rss/" + cat) for cat in categories
    ])
    rss.db.execute("INSERT INTO sources VALUES ('Inactive','https://rss.arxiv.org/rss/cs.SE',0)")
    rss.db.execute("INSERT INTO sources VALUES ('Duplicate','https://rss.arxiv.org/rss/cs.AI',1)")
    url = "https://rss.arxiv.org/rss/cs.AI+cs.CL+cs.CV+cs.LG+cs.RO"
    stamp = rss.now - timedelta(hours=1)
    rss.responses[url] = (
        _rss_item("Robotics", stamp, "cs.RO", "https://arxiv.org/abs/2612.11111") +
        _rss_item("Crosslist", stamp, "cs.LG", "https://arxiv.org/abs/2612.11111v2") +
        _rss_item("Vision", stamp, "cs.CV", "https://arxiv.org/abs/2612.11112")
    )
    titles = rss.run()
    assert rss.requests == [url]
    assert titles == ["Robotics", "Vision"]
    assert [r["source"] for r in rss.seen] == ["ArXiv cs.RO", "ArXiv cs.CV"]
    assert rss.sleeps == []
    assert rss.db.execute("SELECT COUNT(*) FROM sources WHERE url LIKE 'http://export.%'").fetchone()[0] == 5


@pytest.mark.parametrize("failure", [
    RuntimeError("HTTP 403"), b"<html>not a feed</html>", b"<rss><channel>", "",
    "<item><title>Synthetic undated</title><link>https://example.invalid/undated</link></item>",
])
def test_failed_feed_catches_up_once_while_other_feed_advances(rss, failure):
    slow = "https://example.invalid/slow?key=synthetic"
    fast = "https://example.invalid/fast"
    rss.db.executemany("INSERT INTO sources VALUES (?, ?, 1)", [("Slow", slow), ("Fast", fast)])
    stamp = rss.now - timedelta(hours=2)
    rss.responses.update({slow: failure, fast: _rss_item("Current", stamp)})
    assert rss.run() == ["Current"]
    assert rss.run() == []
    rss.responses[slow] = _rss_item("Recovered", stamp)
    assert rss.run() == ["Recovered"]
    assert rss.run() == []
    assert all("synthetic" not in row[0] for row in rss.db.execute("SELECT key FROM metadata"))


def test_truncated_response_cannot_replay_partial_results(rss):
    url = "https://example.invalid/broken"
    rss.db.execute("INSERT INTO sources VALUES ('Broken', ?, 1)", (url,))
    item = _rss_item("Partial", rss.now - timedelta(hours=1))
    rss.responses[url] = ("<rss><channel>" + item).encode()
    assert rss.run() == []
    rss.responses[url] = item
    assert rss.run() == ["Partial"]
    assert rss.run() == []


def test_feed_recovers_from_last_success_not_latest_global_scan(rss, monkeypatch):
    from fetcher.db_init import FeedScan

    url = "https://example.invalid/intermittent"
    rss.db.execute("INSERT INTO sources VALUES ('News', ?, 1)", (url,))
    starts = iter(rss.now.replace(tzinfo=None) - timedelta(hours=h) for h in (5, 3, 1, 0))
    monkeypatch.setattr(fetcher, "FeedScan", lambda: FeedScan(next(starts)))
    first = _rss_item("First", rss.now - timedelta(hours=5, minutes=30))
    rss.responses[url] = first
    assert rss.run() == ["First"]
    rss.responses[url] = RuntimeError("HTTP 429")
    assert rss.run() == []
    rss.responses[url] = first + _rss_item("Missed", rss.now - timedelta(hours=4))
    assert rss.run() == ["Missed"]
    assert rss.run() == []


@pytest.mark.parametrize("bad_stamp", [
    "not-a-timestamp", None, b"not-text", "0001-01-01T00:00:00+01:00",
    "9999-12-31T23:59:59-01:00", "9999-01-01T00:00:00",
])
def test_invalid_feed_checkpoint_is_isolated_and_repaired(rss, caplog, bad_stamp):
    damaged = "https://example.invalid/a?key=private-value"
    healthy = "https://example.invalid/b"
    rss.db.executemany("INSERT INTO sources VALUES (?, ?, 1)", [("A", damaged), ("B", healthy)])
    key = "rss_scan:" + hashlib.sha256(damaged.encode()).hexdigest()
    rss.db.execute("INSERT INTO metadata VALUES (?, ?)", (key, bad_stamp))
    rss.responses[damaged] = (
        _rss_item("Stale", rss.now - timedelta(hours=49)) +
        _rss_item("Recovered", rss.now - timedelta(hours=47))
    )
    rss.responses[healthy] = (
        _rss_item("AlreadySeen", rss.now - timedelta(hours=9)) +
        _rss_item("New", rss.now - timedelta(hours=1))
    )
    assert rss.run() == ["Recovered", "New"]
    assert rss.requests == [damaged, healthy]
    assert "Invalid RSS checkpoint" in caplog.text
    assert "private-value" not in caplog.text
    assert "not-a-timestamp" not in caplog.text
    saved = rss.db.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()[0]
    assert datetime.fromisoformat(saved) >= rss.now.replace(tzinfo=None)
    assert rss.run() == []


@pytest.mark.parametrize("bad_stamp", ["invalid-global", None, "0001-01-01T00:00:00+01:00",
                                       "9999-01-01T00:00:00"])
def test_invalid_global_checkpoint_preserves_valid_feed_offsets(rss, bad_stamp, caplog):
    first, second = "https://example.invalid/first", "https://example.invalid/second"
    rss.db.executemany("INSERT INTO sources VALUES (?, ?, 1)", [("A", first), ("B", second)])
    rss.db.execute("UPDATE metadata SET value = ?", (bad_stamp,))
    key = "rss_scan:" + hashlib.sha256(first.encode()).hexdigest()
    valid = (rss.now - timedelta(hours=30)).astimezone(timezone(timedelta(hours=3)))
    rss.db.execute("INSERT INTO metadata VALUES (?, ?)", (key, valid.isoformat()))
    rss.responses[first] = _rss_item("FromOffset", rss.now - timedelta(hours=29))
    rss.responses[second] = (
        _rss_item("TooOld", rss.now - timedelta(hours=25)) +
        _rss_item("Default", rss.now - timedelta(hours=23))
    )
    assert rss.run() == ["FromOffset", "Default"]
    assert "invalid-global" not in caplog.text
    assert rss.run() == []


def test_invalid_feed_checkpoint_does_not_advance_on_outage(rss):
    url = "https://example.invalid/interrupted"
    rss.db.execute("INSERT INTO sources VALUES ('A', ?, 1)", (url,))
    key = "rss_scan:" + hashlib.sha256(url.encode()).hexdigest()
    rss.db.execute("INSERT INTO metadata VALUES (?, 'broken')", (key,))
    rss.responses[url] = RuntimeError("HTTP 403")
    assert rss.run() == []
    rss.responses[url] = _rss_item("AfterOutage", rss.now - timedelta(hours=36))
    assert rss.run() == ["AfterOutage"]
    assert rss.run() == []


def test_combined_feed_failure_recovers_with_bounded_window(rss):
    rss.db.execute("INSERT INTO sources VALUES ('AI', 'https://export.arxiv.org/rss/cs.AI', 1)")
    rss.db.execute("UPDATE metadata SET value = datetime('now', '-7 days')")
    url = "https://rss.arxiv.org/rss/cs.AI"
    rss.responses[url] = RuntimeError("HTTP 403")
    assert rss.run() == []
    assert rss.requests == [url]
    rss.responses[url] = (
        _rss_item("Too old", rss.now - timedelta(hours=49), "cs.AI") +
        _rss_item("Recent", rss.now - timedelta(hours=47), "cs.AI")
    )
    assert rss.run() == ["Recent"]
    assert rss.run() == []


def test_failed_processing_does_not_commit_feed_progress(rss, monkeypatch):
    url = "https://example.invalid/news"
    rss.db.execute("INSERT INTO sources VALUES ('News', ?, 1)", (url,))
    rss.responses[url] = _rss_item("Pending", rss.now - timedelta(hours=1))
    with monkeypatch.context() as patch:
        patch.setattr(sources, "filter_high_signal_headlines", lambda rows, recent: rows)
        patch.setattr(fetcher, "process_batch", lambda rows, **kw: rows)
        def crash(*args, **kwargs):
            raise RuntimeError("simulated save failure")
        patch.setattr(fetcher, "save_to_db", crash)
        with pytest.raises(RuntimeError, match="simulated save failure"):
            rss.run()
    assert rss.run() == ["Pending"]


@pytest.fixture
def cycle(monkeypatch, tmp_path):
    path = str(tmp_path / "synthetic.db")
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(sources, "DB_PATH", path)
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE sources(name TEXT, url TEXT, is_active INTEGER);
            INSERT INTO sources VALUES ('Papers with Code', 'https://example.invalid/', 1);
            CREATE TABLE articles(source_url TEXT);
            CREATE TABLE processing_attempts(url TEXT, attempted_at TEXT);
            INSERT INTO processing_attempts VALUES ('https://example.invalid/7', CURRENT_TIMESTAMP);
        """)
        monkeypatch.setattr(sources, "get_last_scan_timestamp", lambda: datetime(2026, 1, 1))
        monkeypatch.setattr(sources, "get_recent_published_titles", lambda hours: [])
        published = datetime.now(timezone.utc).isoformat()
        monkeypatch.setattr(sources, "_fetch_huggingface_papers", lambda: [
            {"title": f"Synthetic paper {i}", "link": f"https://example.invalid/{i}",
             "source": "Hugging Face Papers", "published": published,
             "pre_extracted_content": "tiny" if i == 0 else "Synthetic document. " * 10}
            for i in range(8)
        ])
        monkeypatch.setattr(sources, "filter_high_signal_headlines", lambda rows, recent: rows[:6])
        monkeypatch.setenv("FETCHER_MAX_ARTICLES", "4")
        monkeypatch.setenv("FETCHER_BATCH_SIZE", "2")
        monkeypatch.setenv("FETCHER_MAX_ANALYZED_ARTICLES_PER_DAY", "0")
        monkeypatch.setattr(fetcher, "init_db", lambda: None)
        monkeypatch.setattr(fetcher, "update_last_scan_timestamp", lambda stamp, checkpoints: None)
        monkeypatch.setattr(fetcher, "time", SimpleNamespace(sleep=lambda seconds: None))
        monkeypatch.setattr(fetcher, "remove_duplicates", lambda **kwargs: None)
        monkeypatch.setattr(fetcher, "run_due_publication_checks", lambda: None)
        monkeypatch.setattr(fetcher, "promote_next_article", lambda: None)
        monkeypatch.setattr(fetcher, "SocialDistributor", object)
        monkeypatch.setitem(sys.modules, "generate_missing_audio", SimpleNamespace(
            generate_audio_for_recent_articles=lambda limit: None))
        monkeypatch.setattr(fetcher, "save_to_db", lambda processed, batch, *args, **kwargs:
                            SimpleNamespace(articles_saved=int(batch[0]["link"].endswith("/0")), posts_count=0))
        monkeypatch.setenv("GEMINI_API_KEY", "synthetic")
        monkeypatch.setattr(lead_extractor, "LeadExtractor", object)
        monkeypatch.setattr(ai_processor, "is_spam_source", lambda *args: False)
        monkeypatch.setattr(ai_processor, "log_processing_attempt", lambda *args, **kw: None)
        monkeypatch.setattr(ai_processor.ai_config, "ARTICLE_RESEARCH_ENABLED", False)
        monkeypatch.setattr(ai_processor, "_triage_batch", lambda rows: rows[:1])
        monkeypatch.setattr(ai_processor.budget, "can_make_request", lambda estimate, **kwargs: True)
        article = SimpleNamespace(batch_id=0, model_dump=lambda: {"batch_id": 0, "status": "SUCCESS"})
        gateway = SimpleNamespace(generate_structured=lambda *args, **kw: ([article], None))
        monkeypatch.setattr(ai_processor, "AIGateway", lambda **kw: gateway)
        yield conn


def test_real_stages_accumulate_once_and_empty_cycle_resets(cycle, monkeypatch):
    fetcher.main()
    monkeypatch.setattr(sources, "_fetch_huggingface_papers", lambda: [])
    fetcher.main()
    rows = cycle.execute("""
        SELECT status, raw_candidates, fresh_candidates, deduplicated_candidates,
               headline_selected, cap_selected, content_prepared, triage_kept,
               analysis_returned, articles_saved
        FROM fetcher_cycle_metrics ORDER BY rowid
    """).fetchall()
    assert [tuple(row) for row in rows] == [
        ("COMPLETED", 8, 8, 7, 6, 4, 3, 2, 2, 1),
        ("COMPLETED", 0, 0, 0, 0, 0, 0, 0, 0, 0),
    ]


def test_feed_dates_obey_scan_and_freshness(cycle, monkeypatch):
    cycle.execute("UPDATE sources SET name = 'Synthetic news'")
    cycle.commit()
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    last_scan = now - timedelta(days=5)
    recent = now - timedelta(hours=1)
    stale = now - timedelta(days=4)
    entries = [
        SimpleNamespace(title="Undated report", link="https://example.invalid/missing"),
        SimpleNamespace(title="Malformed", published_parsed=(2026, 13, 1, 0, 0, 0)),
        SimpleNamespace(title="Already scanned", published_parsed=last_scan.timetuple()),
        SimpleNamespace(title="Original date wins", link="https://example.invalid/original",
                        published_parsed=stale.timetuple(), updated_parsed=recent.timetuple()),
        SimpleNamespace(title="Future", link="https://example.invalid/future",
                        published_parsed=(now + timedelta(days=1)).timetuple()),
        SimpleNamespace(title="Update only", link="https://example.invalid/update",
                        updated_parsed=recent.timetuple()),
    ]
    response = SimpleNamespace(headers={"content-type": "application/rss+xml"}, content=b"")
    monkeypatch.setattr(sources, "_fetch_feed_response", lambda *args: response)
    monkeypatch.setattr(sources.feedparser, "parse", lambda data: SimpleNamespace(entries=entries))
    monkeypatch.setattr(sources, "get_last_scan_timestamp", lambda: last_scan)
    monkeypatch.setattr(sources, "time", SimpleNamespace(sleep=lambda seconds: None))
    monkeypatch.setattr(sources, "_fetch_huggingface_papers", lambda: [])
    metrics = fetcher.FetcherCycleMetrics()
    result = sources.fetch_all_sources(metrics=metrics)
    assert [(r["title"], r["published"]) for r in result] == [("Update only", recent.isoformat())]
    assert (metrics.raw_candidates, metrics.fresh_candidates, metrics.headline_selected) == (3, 1, 1)


def test_recent_title_filter_keeps_followups_and_uses_72_real_hours(cycle, monkeypatch):
    from fetcher import db_init

    monkeypatch.setattr(db_init, "DB_PATH", sources.DB_PATH)
    monkeypatch.setattr(sources, "get_recent_published_titles", db_init.get_recent_published_titles)
    cycle.execute("ALTER TABLE articles ADD COLUMN title TEXT")
    cycle.execute("ALTER TABLE articles ADD COLUMN published_at TEXT")
    cycle.execute("ALTER TABLE articles ADD COLUMN is_published INTEGER DEFAULT 1")
    incident = "Meta Muse AI Agent Leaks User Address"
    old = "OpenAI Releases Reasoning Model for Healthcare"
    withdrawn = "NVIDIA Announces Inference Chip for Data Centers"
    cycle.executemany(
        "INSERT INTO articles(title, published_at, is_published) VALUES (?, datetime('now', ?), ?)",
        [(incident, "-71 hours", 1), (old, "-73 hours", 1), (withdrawn, "-12 hours", 0)],
    )
    cycle.commit()
    titles = [incident, f"Regulators Investigate {incident}", old, withdrawn]
    monkeypatch.setattr(sources, "_fetch_huggingface_papers", lambda: [
        {"title": title, "link": f"https://example.invalid/story/{i}",
         "source": "Synthetic", "published": datetime.now(timezone.utc).isoformat()}
        for i, title in enumerate(titles)
    ])
    results = sources.fetch_all_sources()
    assert [row["title"] for row in results] == titles[1:]


def test_stale_papers_do_not_consume_cap_or_trigger_headline_filter(cycle, monkeypatch):
    papers = [{"title": f"Synthetic paper {i}", "link": f"https://example.invalid/paper/{i}",
               "source": "Hugging Face Papers", "published": "2000-01-01"} for i in range(100)]
    monkeypatch.setattr(sources, "_fetch_huggingface_papers", lambda: papers)
    seen = []
    def capture_headlines(rows, recent):
        seen.append(rows)
        return []

    monkeypatch.setattr(sources, "filter_high_signal_headlines", capture_headlines)
    fetcher.main()
    assert seen == []
    row, = cycle.execute("SELECT raw_candidates, fresh_candidates, cap_selected FROM fetcher_cycle_metrics")
    assert tuple(row) == (100, 0, 0)
    fresh = {"title": "Latest paper", "link": "https://example.invalid/latest",
             "source": "Hugging Face Papers", "published": datetime.now(timezone.utc).isoformat()}
    papers.append(fresh)
    sources.fetch_all_sources()
    assert seen == [[fresh]]


def test_triage_rejection_does_not_count_as_analysis(cycle, monkeypatch):
    monkeypatch.setattr(ai_processor, "_triage_batch", lambda rows: [])
    monkeypatch.setattr(ai_processor, "AIGateway", lambda **kw: pytest.fail("unexpected analysis"))
    fetcher.main()
    row = cycle.execute("SELECT * FROM fetcher_cycle_metrics").fetchone()
    assert (row["content_prepared"], row["triage_kept"], row["analysis_returned"]) == (3, 0, 0)
    assert row["articles_saved"] == 0


def test_failed_cycle_keeps_partial_counts_without_sensitive_error_text(cycle, monkeypatch):
    def fail_save(*args, **kwargs):
        raise RuntimeError("synthetic-contact@example.invalid")

    monkeypatch.setattr(fetcher, "save_to_db", fail_save)
    with pytest.raises(RuntimeError, match="synthetic-contact"):
        fetcher.main()
    row, = cycle.execute("SELECT * FROM fetcher_cycle_metrics")
    assert (row["status"], row["error_text"]) == ("FAILED", "RuntimeError")
    assert (row["analysis_returned"], row["articles_saved"]) == (1, 0)


def test_metrics_storage_failure_cannot_mask_ingestion_result(cycle, monkeypatch, caplog):
    def unavailable(metrics):
        raise sqlite3.OperationalError("sensitive database detail")

    monkeypatch.setattr(fetcher, "record_fetcher_cycle", unavailable)
    fetcher.main()
    assert "OperationalError" in caplog.text
    assert "sensitive database detail" not in caplog.text
    def fail_startup():
        raise RuntimeError("startup failure")

    monkeypatch.setattr(fetcher, "init_db", fail_startup)
    with pytest.raises(RuntimeError, match="startup failure"):
        fetcher.main()
