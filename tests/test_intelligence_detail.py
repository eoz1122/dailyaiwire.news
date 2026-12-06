"""Public article JSON must not grow when the storage schema changes."""
import sqlite3
from contextlib import closing

import pytest


PUBLIC_FIELDS = {
    "id", "slug", "title", "image", "social_image", "category", "gist",
    "why_it_matters", "bull_case", "bear_case", "key_details", "eli5",
    "deep_analysis", "source", "source_url", "published_at", "narration_script",
    "thought_provoking_question", "importance_score", "original_author",
    "hashtags", "design_tokens", "url",
}
DETAIL = "/api/intelligence/test-article-slug"


@pytest.fixture
def article_db(_patch_db, tmp_path, monkeypatch):
    from routes import api

    path = tmp_path / "article.db"
    with closing(sqlite3.connect(_patch_db)) as source, closing(sqlite3.connect(path)) as target:
        source.backup(target)
        target.execute("ALTER TABLE articles ADD COLUMN future_internal_note TEXT")
        target.execute(
            "UPDATE articles SET future_internal_note=?, hashtags=?, original_author=? WHERE slug=?",
            ("synthetic-private-note", '["Research"]', "Example Author", "test-article-slug"),
        )
        target.commit()

    def connect():
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(api, "get_db_connection", connect)
    return path


def test_detail_preserves_public_contract_without_internal_columns(client, article_db):
    response = client.get(DETAIL)
    assert response.status_code == 200
    data = response.get_json()
    assert "future_internal_note" not in data
    assert set(data) == PUBLIC_FIELDS
    assert data["key_details"] == ["Fact 1", "Fact 2"]
    assert data["hashtags"] == ["Research"]
    assert data["design_tokens"]["intensity"] == "standard"
    assert data["importance_score"] == 75
    assert data["source_url"] == "https://example.com/test-article"
    assert data["original_author"] == "Example Author"
    assert data["url"] == "https://dailyaiwire.news/article/test-article-slug"


def test_unpublished_detail_uses_the_existing_not_found_response(client, article_db):
    with closing(sqlite3.connect(article_db)) as conn, conn:
        conn.execute("UPDATE articles SET is_published=0 WHERE slug=?", ("test-article-slug",))
    response = client.get(DETAIL)
    assert response.status_code == 404
    assert response.get_json() == {"error": "Article not found", "slug": "test-article-slug"}


def test_web_startup_upgrades_legacy_detail_schema(client, article_db, monkeypatch):
    import app as web

    monkeypatch.setattr(web, "DB_PATH", str(article_db))
    with closing(sqlite3.connect(article_db)) as conn, conn:
        for field in ("social_image", "narration_script", "thought_provoking_question",
                      "importance_score", "original_author", "hashtags", "design_tokens"):
            conn.execute(f"ALTER TABLE articles DROP COLUMN {field}")
        conn.execute("UPDATE articles SET is_published=0 WHERE slug='test-article-with-diagram'")

    web.init_db_migrations()
    response = client.get(DETAIL)
    assert response.status_code == 200
    data = response.get_json()
    assert set(data) == PUBLIC_FIELDS
    assert data["importance_score"] == 50
    assert data["original_author"] is None
    assert data["hashtags"] == []
    assert data["title"] == "Test Article Title"
    assert client.get("/api/intelligence/test-article-with-diagram").status_code == 404

    with closing(sqlite3.connect(article_db)) as conn, conn:
        conn.execute("UPDATE articles SET original_author='Recovered author' WHERE slug='test-article-slug'")
    web.init_db_migrations()
    assert client.get(DETAIL).get_json()["original_author"] == "Recovered author"
