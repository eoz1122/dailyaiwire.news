import sqlite3
from contextlib import closing

import db


def test_signup_stages_are_only_daily_counts(client, monkeypatch):
    from app import app
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)

    def hit(body, origin="https://localhost", mime="text/plain"):
        return client.post("/api/subscribe-stage", data=body, content_type=mime,
                           base_url="https://localhost", headers={"Origin": origin})

    assert hit("submit_attempted").status_code == 204
    assert hit("submit_attempted").status_code == 204
    assert hit("verification_failed").status_code == 204
    for body, origin, mime in [
        ("someone@example.invalid", "https://localhost", "text/plain"),
        ("submit_attempted", "https://elsewhere.invalid", "text/plain"),
        ("submit_attempted", "", "text/plain"),
        ("submit_attempted", "https://localhost", "application/json"),
        ("x" * 10000, "https://localhost", "text/plain"),
    ]:
        assert 400 <= hit(body, origin, mime).status_code < 500
    with closing(sqlite3.connect(db.DB_PATH)) as conn:
        cols = conn.execute("pragma table_info(signup_stage_counts)").fetchall()
        assert [c[1] for c in cols] == ["day_utc", "stage", "total"]
        rows = conn.execute("select stage,total from signup_stage_counts where day_utc=date('now')").fetchall()
        assert dict(rows) == {"submit_attempted": 2, "verification_failed": 1}
