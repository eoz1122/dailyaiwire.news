"""Crash a disposable broadcast worker; the fake transport never deduplicates."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Barrier
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
PEOPLE = ("a@example.invalid", "b@example.invalid", "c@example.invalid")


def _worker(phase):
    sys.path.insert(0, str(ROOT))
    import db
    db.DB_PATH = str(Path.cwd() / "issue.db")
    import newsletter_sender as s

    s.build_email_html = lambda *a, **kw: "<p>Synthetic issue</p>"
    s.time = SimpleNamespace(sleep=lambda _: None)
    connect = sqlite3.connect
    provider = os.environ["DAILYAIWIRE_EMAIL_PROVIDER"]

    def fake_post(url, *, headers, json, timeout):
        if provider == "brevo":
            assert url == "https://api.brevo.com/v3/smtp/email"
            assert headers["api-key"] == "fake-brevo"
            who = json["to"][0]["email"]
            assert json["headers"]["idempotencyKey"]
        else:
            assert url == "https://api.resend.com/emails"
            assert headers["Authorization"] == "Bearer fake-resend"
            who, = json["to"]
            assert headers["Idempotency-Key"]
        assert who in PEOPLE
        with closing(connect("provider.db")) as conn, conn:
            conn.execute("INSERT INTO accepted VALUES (?)", (who,))
        if phase == "timeout" and who == PEOPLE[1]:
            raise TimeoutError("lost provider response")
        id_field = "messageId" if provider == "brevo" else "id"
        return SimpleNamespace(status_code=201, text="{}", json=lambda: {id_field: who})

    s.requests.post = fake_post
    s.requests.sessions.Session.request = lambda *a, **kw: pytest.fail("network forbidden")
    if phase == "crash":
        def instrument(path, *a, **kw):
            conn = connect(path, *a, **kw)
            if str(path) == db.DB_PATH:
                conn.create_function("cut_power", 0, lambda: os._exit(86))
                conn.execute("""CREATE TEMP TRIGGER cut_before_receipt_commit
                    AFTER INSERT ON main.newsletter_deliveries
                    WHEN NEW.recipient_email = 'b@example.invalid' AND NEW.status = 'ACCEPTED'
                    BEGIN SELECT cut_power(); END""")
            return conn
        sqlite3.connect = instrument

    summary = s.get_newsletter_audience_summary(1)
    if not s.reserve_newsletter_send(1):
        return 23
    s.send_newsletter(1, reservation_held=True, expected_recipient_count=summary["remaining_count"])
    return 0


if __name__ == "__main__":
    sys.exit(_worker(sys.argv[1]))


@pytest.fixture
def issue(tmp_path, monkeypatch):
    import newsletter_sender as s
    from services.resend_webhooks import ensure_resend_webhook_schema

    path = tmp_path / "issue.db"
    monkeypatch.setattr(s, "DB_PATH", str(path))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE newsletters(id INTEGER PRIMARY KEY, subject TEXT, status TEXT)")
        conn.execute("INSERT INTO newsletters VALUES(1,'Local issue','DRAFT')")
        ensure_resend_webhook_schema(conn)
        conn.executemany("INSERT INTO subscribers(email,status) VALUES(?,'ACTIVE')",
                         [(email,) for email in PEOPLE])
        s.ensure_newsletter_delivery_safety_schema(conn)
    with closing(sqlite3.connect(tmp_path / "provider.db")) as conn, conn:
        conn.execute("CREATE TABLE accepted(email TEXT)")
    return path


def worker(path, phase, provider="brevo"):
    env = {"PATH": os.defpath, "HOME": str(path.parent), "TMPDIR": str(path.parent),
           "PYTHON_DOTENV_DISABLED": "1", "SECRET_KEY": "synthetic-secret",
           f"{provider.upper()}_API_KEY": f"fake-{provider}", "DAILYAIWIRE_EMAIL_PROVIDER": provider}
    run = subprocess.run([sys.executable, "-B", __file__, phase], cwd=path.parent,
                         env=env, capture_output=True, text=True, timeout=20)
    assert run.returncode in (0, 23, 86), run.stderr
    return run.returncode


def accepted(path):
    with closing(sqlite3.connect(path.parent / "provider.db")) as conn:
        return [row[0] for row in conn.execute("SELECT email FROM accepted ORDER BY rowid")]


def expire(path):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE newsletters SET broadcast_started_at=datetime('now','-3 hours')")


@pytest.mark.parametrize("provider", ["brevo", "resend"])
def test_restart_holds_unknown_recipient_and_finishes_untouched(issue, provider):
    import newsletter_sender as s
    assert worker(issue, "crash", provider) == 86
    assert accepted(issue) == list(PEOPLE[:2])
    assert worker(issue, "resume", provider) == 23
    assert accepted(issue) == list(PEOPLE[:2])
    expire(issue)
    assert worker(issue, "resume", provider) == 0
    assert accepted(issue) == list(PEOPLE)
    summary = s.get_newsletter_audience_summary(1)
    assert summary["newsletter"]["status"] == "PARTIAL"
    assert (summary["remaining_count"], summary["delivered_count"], summary["held_count"]) == (0, 2, 1)
    assert [r["recipient_email"] for r in summary["held_recipients"]] == [PEOPLE[1]]
    worker(issue, "resume", provider)
    assert accepted(issue) == list(PEOPLE)
    with closing(sqlite3.connect(issue)) as conn:
        receipts = conn.execute("""
            SELECT email_provider, provider_message_id, resend_message_id
            FROM newsletter_deliveries ORDER BY recipient_email
        """).fetchall()
    assert receipts == [(provider, who, who if provider == "resend" else None)
                        for who in (PEOPLE[0], PEOPLE[2])]


def test_timeout_and_receipt_storage_failure_stay_on_hold(issue):
    import newsletter_sender as s
    with closing(sqlite3.connect(issue)) as conn, conn:
        conn.execute("""CREATE TRIGGER fail_receipt AFTER INSERT ON newsletter_deliveries
            WHEN NEW.recipient_email='a@example.invalid'
            BEGIN SELECT RAISE(ABORT, 'receipt disk error'); END""")
    assert worker(issue, "timeout") == 0
    assert accepted(issue) == list(PEOPLE)
    worker(issue, "resume")
    assert accepted(issue) == list(PEOPLE)
    summary = s.get_newsletter_audience_summary(1)
    assert (summary["delivered_count"], summary["held_count"], summary["remaining_count"]) == (1, 2, 0)


def test_cannot_send_without_durable_claim(issue):
    with closing(sqlite3.connect(issue)) as conn, conn:
        conn.execute("""CREATE TRIGGER fail_claim BEFORE INSERT ON newsletter_send_attempts
            WHEN NEW.recipient_email='b@example.invalid'
            BEGIN SELECT RAISE(ABORT, 'attempt disk error'); END""")
    assert worker(issue, "send") == 0
    assert accepted(issue) == [PEOPLE[0], PEOPLE[2]]


def test_atomic_claim_rechecks_receipts_subscription_and_worker_generation(issue):
    import newsletter_sender as s
    from services.newsletter_attempts import claim
    assert s.reserve_newsletter_send(1)
    ready = Barrier(2)

    def contend(who):
        with closing(sqlite3.connect(issue)) as conn:
            ready.wait(timeout=5)
            return claim(conn, 1, who, "fake-key", 1)

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(contend, (PEOPLE[0], PEOPLE[0].upper()))) == [False, True]
    expire(issue)
    assert s.reserve_newsletter_send(1)
    with closing(sqlite3.connect(issue)) as conn:
        assert not claim(conn, 1, PEOPLE[1], "stale-owner", 1)
        with conn:
            conn.execute("UPDATE subscribers SET status='UNSUBSCRIBED' WHERE email=?", (PEOPLE[1],))
            conn.execute("INSERT INTO newsletter_deliveries(newsletter_id,recipient_email,status) "
                         "VALUES(1,?,'DELIVERED')", (PEOPLE[2].upper(),))
        assert not claim(conn, 1, PEOPLE[1], "opted-out", 2)
        assert not claim(conn, 1, PEOPLE[2], "already-recorded", 2)


@pytest.mark.parametrize("status", ["SENDING", "PARTIAL"])
def test_pre_ledger_interrupted_broadcast_is_not_replayed(issue, status):
    with closing(sqlite3.connect(issue)) as conn, conn:
        conn.execute("UPDATE newsletters SET status=?", (status,))
    expire(issue)
    assert worker(issue, "resume") == 23
    assert not accepted(issue)


def test_review_page_allows_stale_worker_to_finish_with_only_a_hold(issue, auth_client, monkeypatch):
    from bs4 import BeautifulSoup
    import newsletter_sender as s
    import threading

    with closing(sqlite3.connect(issue)) as conn, conn:
        conn.execute("DELETE FROM subscribers WHERE email=?", (PEOPLE[2],))
    assert worker(issue, "crash") == 86
    url = "/admin/newsletter/send/1"

    def review():
        response = auth_client.get(url)
        assert response.status_code == 200
        return BeautifulSoup(response.data, "html.parser")

    assert review().select_one(f'form[action="{url}"] button').has_attr("disabled")
    expire(issue)
    page = review()
    assert PEOPLE[1] in page.get_text()
    assert page.select_one('[name="expected_recipient_count"]')["value"] == "0"
    assert not page.select_one(f'form[action="{url}"] button').has_attr("disabled")
    monkeypatch.setattr(s, "EMAIL_PROVIDER", "brevo")
    monkeypatch.setattr(s, "BREVO_API_KEY", "fake-brevo")
    monkeypatch.setattr(s, "_post_private_email", lambda *a, **kw: pytest.fail("held recipient dispatched"))
    monkeypatch.setattr(threading, "Thread", lambda target, **kw: SimpleNamespace(start=target))
    assert auth_client.post(url, data={"expected_recipient_count": "0"}).status_code == 302
    assert s.get_newsletter_audience_summary(1)["newsletter"]["status"] == "PARTIAL"
