"""Only published articles with playable audio can receive tracking events."""
from contextlib import closing
import sqlite3

import pytest


@pytest.mark.parametrize(("published", "male", "female", "expected"), [
    (1, None, "   ", 404),
    (0, "/audio/test.mp3", None, 404),
    (1, None, "/audio/test.mp3", 200),
    (1, "/audio/test.mp3", None, 200),
])
def test_audio_tracking_eligibility(client, _patch_db, tmp_path, monkeypatch, published, male, female, expected):
    from routes import api

    path = tmp_path / "audio.db"

    def connect():
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(api, "get_db_connection", connect)
    with closing(sqlite3.connect(_patch_db)) as source, closing(connect()) as conn:
        source.backup(conn)
        article = conn.execute(
            "INSERT INTO articles (is_published, audio_male, audio_female, audio_plays) "
            "VALUES (?, ?, ?, 0)", (published, male, female),
        ).lastrowid
        conn.commit()
        response = client.post(f"/api/track-audio/{article}", headers={"User-Agent": "Mozilla/5.0"})
        assert response.status_code == expected
        plays = conn.execute("SELECT audio_plays FROM articles WHERE id=?", (article,)).fetchone()[0]
        events = conn.execute("SELECT count(*) FROM audio_play_events WHERE article_id=?", (article,)).fetchone()[0]
        assert plays == events == int(expected == 200)
