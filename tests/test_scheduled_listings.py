"""Scheduled articles must not produce links to temporarily unavailable pages."""
import sqlite3
import sys
from contextlib import closing
from types import SimpleNamespace

import pytest
from flask import template_rendered


@pytest.fixture
def listing(client, monkeypatch, tmp_path, _patch_db):
    import db
    from routes import public

    path = tmp_path / "listings.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    monkeypatch.setattr(public, "_fetch_editorials", lambda: [])
    with closing(sqlite3.connect(_patch_db)) as source, closing(sqlite3.connect(path)) as conn:
        source.backup(conn)
        conn.execute("UPDATE articles SET is_published=0")
        conn.execute("DELETE FROM carousel_slots")
        ids = []
        for i in range(47):
            future = i >= 27
            slug = f"scheduled-{i}" if future else f"released-{i}"
            ids.append(conn.execute(
                """INSERT INTO articles (slug, title, category, published_at, is_published, image)
                   VALUES (?, ?, ?, ?, 1, '/static/fallbacks/tools_0.jpg')""",
                (slug, "Needle " + slug if future or i < 9 else slug,
                 "Unreleased" if future else "Tools",
                 "2099-01-01T10:00:00Z" if future else "2025-01-01T10:00:00Z"),
            ).lastrowid)
        conn.execute("INSERT INTO carousel_slots(article_id, position) VALUES (?, 1)", (ids[-1],))
        conn.execute("INSERT INTO carousel_slots(article_id, position) VALUES (?, 2)", (ids[26],))
        conn.commit()

    def render(url, ranked=()):
        hits = [{"id": ids[i], "score": 0.9} for i in ranked]
        monkeypatch.setitem(sys.modules, "embedding_service", SimpleNamespace(
            search_articles=lambda q, limit: hits,
        ))
        data = {}

        def capture(sender, template, context, **kwargs):
            data.update(context)

        with template_rendered.connected_to(capture, client.application):
            response = client.get(url)
        assert response.status_code == 200
        assert b"/article/scheduled-" not in response.data
        return data

    return render


def test_search_filters_before_count_and_limit(listing):
    results = listing("/?q=Needle")
    assert results["search_mode"] == "keyword"
    assert results["total_pages"] == 1
    assert len(results["articles"]) == 9


def test_scheduled_only_semantic_hits_fall_back_to_released_keywords(listing):
    results = listing("/?q=Needle", range(27, 47))
    assert results["search_mode"] == "keyword"
    assert results["total_pages"] == 1
    assert [a["slug"] for a in results["articles"]] == [f"released-{i}" for i in range(8, -1, -1)]


def test_semantic_results_keep_visible_rank_order(listing):
    results = listing("/?q=Needle", [30, 2, 31, 1, *range(32, 43)])
    assert results["search_mode"] == "semantic"
    assert results["total_pages"] == 1
    assert [a["slug"] for a in results["articles"]] == ["released-2", "released-1"]


def test_scheduled_pin_is_replaced_and_empty_topic_is_hidden(listing):
    home = listing("/")
    assert "Unreleased" not in home["categories"]
    assert home["carousel_articles"][0]["slug"] == "released-26"
    assert len(home["carousel_articles"]) == 10
    assert home["total_pages"] == 2


def test_later_pages_filter_before_offset_and_count(listing):
    page = listing("/?page=2")
    assert page["total_pages"] == 2
    assert [a["slug"] for a in page["articles"]] == [f"released-{i}" for i in range(8, -1, -1)]
