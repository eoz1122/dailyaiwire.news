import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

from bs4 import BeautifulSoup


def _insert_article(conn, *, slug, verified_views, views, strong=True, published_at="2026-07-15T12:00:00"):
    deep_analysis = " ".join(["substantive original analysis"] * (520 if strong else 20))
    conn.execute(
        """
        INSERT INTO articles (
            slug, title, image, social_image, category, gist, why_it_matters,
            bull_case, bear_case, key_details, eli5, deep_analysis, source,
            source_url, full_json, published_at, importance_score, is_published,
            views, verified_views, design_tokens, compass_score
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            slug,
            f"High-value indexing candidate {slug}",
            "/static/uploads/high-value.jpg",
            f"/static/img/social/{slug}.png",
            "Policy",
            "A detailed summary that explains the development and its practical implications for decision makers.",
            "This matters because it adds concrete context, identifies affected stakeholders, and explains the likely operational consequences.",
            "The upside is measurable adoption, stronger implementation evidence, and clearer outcomes for practitioners.",
            "The risk is that implementation complexity, weak oversight, and uncertain incentives could limit those outcomes.",
            '["Original evidence", "Operational consequence", "Clear tradeoff"]',
            "A simple explanation.",
            deep_analysis,
            "MIT Technology Review" if strong else "News",
            f"https://example.com/{slug}",
            "{}",
            published_at,
            100 if strong else 50,
            1,
            views,
            verified_views,
            "{}",
            0.95 if strong else 0.5,
        ),
    )
    return conn.execute("SELECT id FROM articles WHERE slug = ?", (slug,)).fetchone()[0]


def _cleanup(conn):
    conn.execute("DELETE FROM google_index_promotions")
    conn.execute("DELETE FROM articles WHERE slug LIKE 'promotion-test-%'")
    conn.commit()


def test_promote_next_article_uses_verified_views_and_skips_weak_content(_patch_db):
    from services.indexing_promotions import ensure_google_index_promotions_table, promote_next_article

    conn = sqlite3.connect(_patch_db)
    conn.row_factory = sqlite3.Row
    ensure_google_index_promotions_table(conn)
    _cleanup(conn)

    weak_id = _insert_article(
        conn,
        slug="promotion-test-weak-bot-traffic",
        verified_views=2,
        views=50000,
        strong=False,
    )
    verified_winner_id = _insert_article(
        conn,
        slug="promotion-test-verified-winner",
        verified_views=90,
        views=100,
    )
    _insert_article(
        conn,
        slug="promotion-test-raw-view-runner-up",
        verified_views=20,
        views=10000,
    )
    conn.commit()

    promoted = promote_next_article(as_of=datetime(2026, 7, 15, 14, tzinfo=timezone.utc), conn=conn)

    assert promoted["article_id"] == verified_winner_id
    assert promoted["article_id"] != weak_id
    assert promoted["verified_views_at_promotion"] == 90
    conn.close()


def test_bad_source_does_not_cancel_an_eligible_pick(_patch_db):
    from services.indexing_promotions import ensure_google_index_promotions_table, promote_next_article

    with closing(sqlite3.connect(_patch_db)) as conn:
        ensure_google_index_promotions_table(conn)
        _cleanup(conn)
        valid = _insert_article(conn, slug="promotion-test-valid", verified_views=10, views=10)
        broken = _insert_article(conn, slug="promotion-test-broken", verified_views=0, views=0)
        conn.execute("UPDATE articles SET source_url=? WHERE id=?", ("https://[broken/story", broken))
        conn.commit()
        pick = promote_next_article(as_of=datetime(2026, 7, 15, 14, tzinfo=timezone.utc), conn=conn)
        assert pick["article_id"] == valid


def test_promote_next_article_is_limited_to_one_new_article_per_day(_patch_db):
    from services.indexing_promotions import ensure_google_index_promotions_table, promote_next_article

    conn = sqlite3.connect(_patch_db)
    conn.row_factory = sqlite3.Row
    ensure_google_index_promotions_table(conn)
    _cleanup(conn)

    first_id = _insert_article(
        conn,
        slug="promotion-test-first-day",
        verified_views=50,
        views=60,
    )
    second_id = _insert_article(
        conn,
        slug="promotion-test-second-day",
        published_at="2026-07-16T00:00:00Z",
        verified_views=40,
        views=55,
    )
    conn.commit()

    now = datetime(2026, 7, 15, 23, 59, tzinfo=timezone.utc)
    first = promote_next_article(as_of=now, conn=conn)
    repeated = promote_next_article(as_of=now, conn=conn)
    second = promote_next_article(as_of=now + timedelta(minutes=1), conn=conn)

    assert first["article_id"] == first_id
    assert repeated["article_id"] == first_id
    assert second["article_id"] == second_id
    assert conn.execute("SELECT COUNT(*) FROM google_index_promotions").fetchone()[0] == 2
    conn.close()


def test_today_quality_beats_traffic_and_excludes_future_and_drafts(_patch_db):
    from services.indexability import score_article
    from services.indexing_promotions import ensure_google_index_promotions_table, promote_next_article

    conn = sqlite3.connect(_patch_db)
    conn.row_factory = sqlite3.Row
    ensure_google_index_promotions_table(conn)
    _cleanup(conn)

    as_of = datetime(2026, 7, 15, 2, 0, tzinfo=timezone(timedelta(hours=2)))
    for slug, timestamp in [
        ("yesterday", "2026-07-14T23:59:59Z"),
        ("scheduled", "2026-07-15T00:00:01Z"),
        ("draft", "2026-07-15T00:00:00Z"),
        ("weak", "2026-07-15T00:00:00Z"),
    ]:
        _insert_article(conn, slug="promotion-test-" + slug, published_at=timestamp,
                        verified_views=5000, views=9999, strong=slug != "weak")
    conn.execute("UPDATE articles SET is_published=0 WHERE slug='promotion-test-draft'")
    assert promote_next_article(as_of=as_of, conn=conn) is None

    lower = _insert_article(
        conn,
        slug="promotion-test-lower",
        verified_views=1000,
        views=1000,
        published_at="2026-07-15T00:00:00Z",
    )
    conn.execute("UPDATE articles SET importance_score=45 WHERE id=?", (lower,))
    eligible_id = _insert_article(
        conn,
        slug="promotion-test-fresh",
        verified_views=0,
        views=0,
        published_at="2026-07-15T02:00:00+02:00",
    )
    conn.commit()
    scores = [score_article(dict(conn.execute("SELECT * FROM articles WHERE id=?", (ident,)).fetchone()))
              for ident in (lower, eligible_id)]
    assert scores[0].sitemap_eligible and scores[0].score < scores[1].score

    promoted = promote_next_article(
        target_day=date(2026, 7, 15),
        as_of=as_of,
        conn=conn,
    )

    assert promoted["article_id"] == eligible_id
    assert promoted["promoted_on"] == "2026-07-15"
    conn.execute("UPDATE articles SET is_published=0 WHERE id=?", (eligible_id,))
    promote_next_article(as_of=as_of + timedelta(hours=1), conn=conn)
    assert conn.execute("SELECT COUNT(*) FROM google_index_promotions").fetchone()[0] == 1
    conn.close()


def test_promote_next_article_prefers_recent_eligible_content(_patch_db):
    from services.indexing_promotions import ensure_google_index_promotions_table, promote_next_article

    conn = sqlite3.connect(_patch_db)
    conn.row_factory = sqlite3.Row
    ensure_google_index_promotions_table(conn)
    _cleanup(conn)

    as_of = datetime(2026, 7, 15, 15, 0, tzinfo=timezone.utc)
    stale_popular_id = _insert_article(
        conn,
        slug="promotion-test-stale-popular",
        verified_views=1000,
        views=1200,
        published_at="2026-04-01T12:00:00",
    )
    recent_id = _insert_article(
        conn,
        slug="promotion-test-recent-reader-pick",
        verified_views=20,
        views=30,
        published_at="2026-07-15T14:59:00",
    )
    conn.commit()

    promoted = promote_next_article(
        target_day=date(2026, 7, 15),
        as_of=as_of,
        conn=conn,
    )

    assert promoted["article_id"] == recent_id
    assert promoted["article_id"] != stale_popular_id
    conn.close()


def test_fetch_cycle_picks_after_dedup_and_rechecks_when_idle(monkeypatch):
    import fetcher
    import sys
    from types import SimpleNamespace

    events = []
    batches = iter([[{"title": "Synthetic"}], []])
    monkeypatch.setattr(fetcher, "init_db", lambda: None)
    monkeypatch.setattr(fetcher, "fetch_all_sources", lambda *, metrics, scan: next(batches))
    monkeypatch.setattr(fetcher, "record_fetcher_cycle", lambda metrics: None)
    monkeypatch.setattr(fetcher, "update_last_scan_timestamp", lambda stamp, checkpoints: None)
    monkeypatch.setattr(fetcher, "process_batch", lambda batch, *, metrics: batch)
    monkeypatch.setattr(fetcher, "remove_duplicates", lambda **kw: events.append("dedup"))
    monkeypatch.setattr(fetcher, "promote_next_article", lambda: events.append("pick"))
    monkeypatch.setattr(fetcher, "run_due_publication_checks", lambda: events.append("checks"))
    monkeypatch.setattr(fetcher, "time", SimpleNamespace(sleep=lambda seconds: None))
    monkeypatch.setenv("FETCHER_MAX_ANALYZED_ARTICLES_PER_DAY", "0")
    monkeypatch.setenv("FETCHER_MAX_ARTICLES", "16")
    monkeypatch.setitem(sys.modules, "generate_missing_audio", SimpleNamespace(
        generate_audio_for_recent_articles=lambda limit: events.append("audio")))

    def save(*args, **kwargs):
        events.append("save")
        return SimpleNamespace(articles_saved=1, posts_count=0)

    monkeypatch.setattr(fetcher, "save_to_db", save)
    fetcher.main()
    fetcher.main()
    assert events == ["save", "dedup", "pick", "checks", "audio", "pick", "checks"]


def test_repeated_ingestion_failures_still_drain_pending_checks(monkeypatch):
    import fetcher
    from types import SimpleNamespace

    events = []
    sleeps = []

    def clock():
        if len(sleeps) >= 2:
            raise KeyboardInterrupt
        return 10000 + sum(sleeps)

    def fail_ingestion(metrics):
        events.append("ingest")
        raise RuntimeError("synthetic ingestion failure")

    monkeypatch.setattr(fetcher, "time", SimpleNamespace(
        time=clock, sleep=sleeps.append, strftime=lambda fmt: "00:00:00",
    ))
    monkeypatch.setattr(fetcher, "init_db", lambda: None)
    monkeypatch.setattr(fetcher, "_ingest_cycle", fail_ingestion)
    monkeypatch.setattr(fetcher, "record_fetcher_cycle", lambda metrics: None)
    monkeypatch.setattr(fetcher, "run_due_publication_checks", lambda: events.append("checks"))
    monkeypatch.setattr(fetcher, "promote_next_article", lambda: events.append("pick"))

    fetcher.main_loop()

    assert events == ["ingest", "checks", "ingest", "checks"]
    assert sleeps == [60, 60]


def test_article_robots_and_sitemap_are_controlled_by_promotion(client, _patch_db):
    from services.indexing_promotions import ensure_google_index_promotions_table

    conn = sqlite3.connect(_patch_db)
    conn.row_factory = sqlite3.Row
    ensure_google_index_promotions_table(conn)
    _cleanup(conn)

    promoted_id = _insert_article(
        conn,
        slug="promotion-test-indexable",
        verified_views=60,
        views=70,
    )
    _insert_article(
        conn,
        slug="promotion-test-not-indexable-yet",
        verified_views=50,
        views=65,
    )
    conn.execute(
        """
        INSERT INTO google_index_promotions (
            article_id, promoted_on, verified_views_at_promotion, raw_views_at_promotion
        ) VALUES (?, ?, ?, ?)
        """,
        (promoted_id, "2026-07-15", 60, 70),
    )
    conn.commit()
    conn.close()

    promoted_page = client.get("/article/promotion-test-indexable")
    waiting_page = client.get("/article/promotion-test-not-indexable-yet")
    sitemap = client.get("/sitemap-core.xml")

    assert promoted_page.status_code == 200
    assert 'content="index, follow' in promoted_page.get_data(as_text=True)
    assert promoted_page.headers.get("X-Robots-Tag") is None

    assert waiting_page.status_code == 200
    assert 'content="noindex, follow"' in waiting_page.get_data(as_text=True)
    assert waiting_page.headers.get("X-Robots-Tag") == "noindex, follow"

    sitemap_xml = sitemap.get_data(as_text=True)
    assert "promotion-test-indexable" in sitemap_xml
    assert "promotion-test-not-indexable-yet" not in sitemap_xml


def test_rescheduled_pick_is_temporarily_hidden_without_freeing_slot(client, _patch_db):
    from services.indexing_promotions import ensure_google_index_promotions_table, promote_next_article

    slug = "promotion-test-rescheduled"
    now = datetime(2026, 7, 15, 14, tzinfo=timezone.utc)
    with closing(sqlite3.connect(_patch_db)) as conn:
        ensure_google_index_promotions_table(conn)
        _cleanup(conn)
        try:
            pick = _insert_article(conn, slug=slug, verified_views=20, views=20)
            _insert_article(conn, slug="promotion-test-other", verified_views=1, views=1)
            assert promote_next_article(as_of=now, conn=conn)["article_id"] == pick
            conn.execute("UPDATE articles SET published_at='2099-01-01T12:00:00Z' WHERE id=?", (pick,))
            conn.commit()
            assert promote_next_article(as_of=now, conn=conn)["article_id"] == pick
            hidden = client.get(f"/article/{slug}")
            assert hidden.status_code == 404
            assert hidden.cache_control.no_store
            assert b"noindex, follow" in hidden.data
            assert f"High-value indexing candidate {slug}".encode() not in hidden.data
            assert b"substantive original analysis" not in hidden.data
            assert slug.encode() not in client.get("/sitemap-core.xml").data
            assert slug.encode() not in client.get("/reader-picks").data
            detail = client.get(f"/api/intelligence/{slug}")
            assert detail.status_code == 404 and detail.cache_control.no_store
            feed = client.get("/api/intelligence").get_json()
            assert slug not in {row["slug"] for row in feed["articles"]}

            conn.execute("UPDATE articles SET published_at='2026-07-15T12:00:00Z' WHERE id=?", (pick,))
            conn.commit()
            released = client.get(f"/article/{slug}")
            assert released.status_code == 200 and b'content="index, follow' in released.data
            assert client.get(f"/api/intelligence/{slug}").status_code == 200
            assert client.get("/api/intelligence").get_json()["meta"]["total_articles"] == (
                feed["meta"]["total_articles"] + 1
            )
        finally:
            _cleanup(conn)


def test_homepage_and_related_section_link_to_reader_picks(client, _patch_db):
    from services.indexing_promotions import ensure_google_index_promotions_table

    conn = sqlite3.connect(_patch_db)
    conn.row_factory = sqlite3.Row
    ensure_google_index_promotions_table(conn)
    _cleanup(conn)

    promoted_id = _insert_article(
        conn,
        slug="promotion-test-reader-pick",
        verified_views=80,
        views=95,
        published_at="2026-07-14T12:00:00",
    )
    conn.execute(
        """
        INSERT INTO google_index_promotions (
            article_id, promoted_on, verified_views_at_promotion, raw_views_at_promotion
        ) VALUES (?, ?, ?, ?)
        """,
        (promoted_id, "2026-07-15", 80, 95),
    )
    conn.commit()
    conn.close()

    homepage_html = client.get("/").get_data(as_text=True)
    article_html = client.get("/article/test-article-slug").get_data(as_text=True)

    assert 'data-reader-picks="true"' in homepage_html
    assert 'aria-labelledby="reader-picks-title"' in homepage_html
    assert '>Reader Picks</h2>' in homepage_html
    assert 'data-reader-pick-slug="promotion-test-reader-pick"' in homepage_html
    assert 'href="/article/promotion-test-reader-pick"' in article_html


def test_reader_picks_archive_reaches_every_public_pick(client, _patch_db):
    from services.indexing_promotions import ensure_google_index_promotions_table

    with closing(sqlite3.connect(_patch_db)) as conn:
        ensure_google_index_promotions_table(conn)
        _cleanup(conn)
        try:
            empty = client.get("/reader-picks")
            assert empty.status_code == 200
            assert b"noindex, follow" in empty.data
            assert b"/reader-picks" not in client.get("/sitemap-core.xml").data
            start = date(2025, 1, 1)
            for i in range(155):
                day = (start + timedelta(days=i)).isoformat()
                ident = _insert_article(conn, slug=f"promotion-test-{i}", verified_views=0,
                                        views=0, published_at=day + "T12:00:00Z")
                conn.execute("INSERT INTO google_index_promotions(article_id, promoted_on) VALUES (?, ?)",
                             (ident, day))
            conn.execute("UPDATE articles SET is_published=0 WHERE slug='promotion-test-153'")
            conn.execute("UPDATE articles SET published_at='2099-01-01' WHERE slug='promotion-test-154'")
            _insert_article(conn, slug="promotion-test-unselected", verified_views=999, views=999)
            conn.commit()
            homepage = BeautifulSoup(client.get("/").data, "html.parser")
            assert homepage.select_one('a[href="/reader-picks"]')
            assert homepage.select_one("[data-reader-pick-slug]")["data-reader-pick-slug"] == "promotion-test-152"
            article = BeautifulSoup(client.get("/article/promotion-test-1").data, "html.parser")
            assert article.select_one('a[href="/reader-picks"]')
            assert article.select_one('a[href="/article/promotion-test-0"]')

            paths = ["/reader-picks"]
            links = []
            for path in paths:
                response = client.get(path)
                assert response.status_code == 200
                page = BeautifulSoup(response.data, "html.parser")
                assert page.select_one('link[rel=canonical]')["href"] == "https://dailyaiwire.news" + path
                assert page.select_one('meta[name=robots]')["content"].startswith("index,")
                links.extend(a["href"] for a in page.select('a[href^="/article/"]'))
                for a in page.select('a[href^="/reader-picks/page/"]'):
                    if a["href"] not in paths:
                        paths.append(a["href"])
            assert len(paths) == 6
            assert links == [f"/article/promotion-test-{i}" for i in reversed(range(153))]
            xml = client.get("/sitemap-core.xml").get_data(as_text=True)
            for path in paths:
                assert f"<loc>https://dailyaiwire.news{path}</loc>" in xml
            for hidden in ("promotion-test-153", "promotion-test-154", "promotion-test-unselected"):
                assert hidden not in xml
            assert client.get("/reader-picks/page/7").status_code == 404
            assert client.get("/reader-picks/page/1").location.endswith("/reader-picks")
        finally:
            _cleanup(conn)


def test_promotion_lookup_does_not_run_schema_ddl_after_migration(_patch_db, monkeypatch):
    import services.indexing_promotions as promotions

    conn = sqlite3.connect(_patch_db)
    promotions.ensure_google_index_promotions_table(conn)
    conn.commit()

    def fail_if_called(_conn=None):
        raise AssertionError("schema DDL must not run during a normal article request")

    monkeypatch.setattr(promotions, "ensure_google_index_promotions_table", fail_if_called)

    assert promotions.is_article_promoted(-1, conn=conn) is False
    conn.close()
