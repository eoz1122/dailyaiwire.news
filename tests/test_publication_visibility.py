import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

import db


@pytest.fixture
def records(tmp_path, monkeypatch, client):
    path = tmp_path / "publication.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE blog_posts (id INTEGER PRIMARY KEY, slug TEXT UNIQUE,
                title TEXT, content TEXT, published_at TEXT, is_published INTEGER);
            INSERT INTO blog_posts VALUES
                (1, 'lab-probe', 'Lab probe title', 'Lab probe body', '2026-01-01', 0);
            CREATE TABLE articles (id INTEGER PRIMARY KEY, slug TEXT, title TEXT,
                gist TEXT, category TEXT, importance_score INTEGER, source TEXT,
                published_at TEXT, is_published INTEGER);
            INSERT INTO articles VALUES
                (1, 'open-story', 'Open story title', 'Open story gist',
                 'AI', 70, 'Test', '2026-01-01', 1),
                (2, 'pulled-story', 'Pulled story title', 'Pulled story gist',
                 'AI', 70, 'Test', '2026-01-01', 1);
            CREATE TABLE newsletters (id INTEGER PRIMARY KEY, subject TEXT,
                intro_text TEXT, article_ids TEXT, article_metadata TEXT,
                status TEXT, scheduled_date TEXT);
            CREATE TABLE newsletter_deliveries (newsletter_id INTEGER);
            INSERT INTO newsletters VALUES
                (1, 'Synthetic sent edition', 'Weekly note on Pulled story', '[1,2]',
                 '{"2":"Pulled story blurb"}', 'SENT', '2026-01-02'),
                (2, 'Unsent edition', '', '[1]', '{}', 'DRAFT', NULL);
        """)
        yield conn


def test_lab_detail_follows_publication_state(client, records):
    def assert_hidden():
        response = client.get("/lab/lab-probe")
        assert response.status_code == 404
        assert b"Lab probe title" not in response.data
        assert b"Lab probe body" not in response.data

    assert_hidden()
    with records:
        records.execute("UPDATE blog_posts SET is_published = 1 WHERE id = 1")
    response = client.get("/lab/lab-probe")
    assert response.status_code == 200
    assert b"Lab probe body" in response.data
    with records:
        records.execute("UPDATE blog_posts SET is_published = 0 WHERE id = 1")
    assert_hidden()


@pytest.mark.parametrize(("title", "date"), [
    ("   ", "2026-01-01"),
    ("Lab probe title", None),
])
def test_incomplete_lab_post_is_hidden_on_index_and_detail(client, records, title, date):
    with records:
        records.execute(
            "UPDATE blog_posts SET is_published = 1, title = ?, published_at = ? WHERE id = 1",
            (title, date),
        )
    index = client.get("/lab")
    assert index.status_code == 200
    assert b"/lab/lab-probe" not in index.data
    assert client.get("/lab/lab-probe").status_code == 404


def test_lab_with_unknown_publication_state_is_not_public(client, records):
    with records:
        records.execute("ALTER TABLE blog_posts DROP COLUMN is_published")
    index = client.get("/lab")
    assert index.status_code == 200
    assert b"Lab probe title" not in index.data
    assert client.get("/lab/lab-probe").status_code == 404


def test_sent_issue_removes_withdrawn_story_on_next_read(client, records):
    url = "/signal/1"
    response = client.get(url)
    assert response.status_code == 200
    assert b"Pulled story blurb" in response.data
    with records:
        records.execute("UPDATE articles SET is_published = 0 WHERE id = 2")
    response = client.get(url)
    assert response.status_code == 200
    assert b"Synthetic sent edition" in response.data
    assert b"Open story gist" in response.data
    assert b'href="/article/open-story"' in response.data
    for marker in (b"Pulled story title", b"Pulled story gist",
                   b"Pulled story blurb", b"/article/pulled-story"):
        assert marker not in response.data


def test_sent_issue_survives_with_no_public_stories(client, records):
    with records:
        records.execute("UPDATE articles SET is_published = 0")
    response = client.get("/signal/1")
    assert response.status_code == 200
    assert b"Synthetic sent edition" in response.data
    assert b"0 stories curated" in response.data
    assert b"/article/open-story" not in response.data
    assert b"/article/pulled-story" not in response.data
    assert client.get("/signal/2").status_code == 404


@pytest.mark.parametrize(("path", "plural", "singular"), [
    ("/", "curated stories", "curated story"),
    ("/signal", "stories", "story"),
    ("/signal/1", "stories curated", "story curated"),
])
def test_public_issue_tracks_withdrawals_and_republication(client, records, path, plural, singular):
    def check(count):
        response = client.get(path)
        assert response.status_code == 200
        assert b"Synthetic sent edition" in response.data
        # Check the whole document, including the detail page's description.
        assert (b"Weekly note on Pulled story" in response.data) == (count == 2)
        assert f"{count} {singular if count == 1 else plural}".encode() in response.data

    check(2)
    with records:
        records.execute("UPDATE articles SET is_published = 0 WHERE id = 2")
    check(1)
    with records:
        records.execute("UPDATE articles SET is_published = 0")
    check(0)
    with records:
        records.execute("UPDATE articles SET is_published = 1")
    check(2)


@pytest.mark.parametrize(("path", "zero_count"), [
    ("/", b"0 curated stories"),
    ("/signal", b"0 stories"),
    ("/signal/1", b"0 stories curated"),
])
def test_deep_article_ids_hide_intro_without_losing_issue(client, records, path, zero_count):
    # Decoder depth limits vary. Isolate the failure to the story ID parser.
    with patch("services.newsletter_visibility.json") as decoder:
        decoder.loads.side_effect = RecursionError
        response = client.get(path)
        decoder.loads.assert_called_once_with("[1,2]")
    assert response.status_code == 200
    assert b"Synthetic sent edition" in response.data
    assert zero_count in response.data
    assert b"Weekly note on Pulled story" not in response.data


@pytest.mark.parametrize(("ids", "count", "show_intro"), [
    ('[1, 999]', 1, False),
    ('[1, false, "bad"]', 1, False),
    ('[1, "1"]', 1, True),
    ('[]', 0, True),
    ('not-json', 0, False),
    ('{"1": true}', 0, False),
])
def test_archive_checks_each_issue_independently(client, records, ids, count, show_intro):
    with records:
        records.execute("UPDATE newsletters SET article_ids = ? WHERE id = 1", (ids,))
        records.execute(
            "UPDATE newsletters SET status = 'SENT', intro_text = 'Other note' WHERE id = 2"
        )
    response = client.get("/signal")
    assert response.status_code == 200
    assert b"Other note" in response.data
    assert (b"Weekly note on Pulled story" in response.data) == show_intro
    detail = client.get("/signal/1")
    assert detail.status_code == 200
    assert (b"Weekly note on Pulled story" in detail.data) == show_intro
    assert f"{count} {'story' if count == 1 else 'stories'} curated".encode() in detail.data
