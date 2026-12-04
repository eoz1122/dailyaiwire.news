"""Signup verification must precede persistence and email delivery."""

import sqlite3
import time
from unittest.mock import Mock

import pytest
import requests

import db


@pytest.fixture
def guarded(client, monkeypatch):
    import newsletter_sender
    from services.subscribers import ensure_subscribers_schema, ensure_subscriber_events_schema

    monkeypatch.setenv('SUBSCRIBE_TURNSTILE_ENABLED', 'true')
    monkeypatch.setenv('TURNSTILE_SITE_KEY', 'test-public-site-key')
    monkeypatch.setenv('TURNSTILE_SECRET_KEY', 'test-private-secret')
    monkeypatch.setenv('TURNSTILE_EXPECTED_HOSTNAMES', 'dailyaiwire.news,www.dailyaiwire.news')
    conn = sqlite3.connect(db.DB_PATH)
    ensure_subscribers_schema(conn)
    ensure_subscriber_events_schema(conn)
    conn.execute('DELETE FROM subscribers')
    conn.execute('DELETE FROM subscriber_events')
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='confirmation_deliveries'").fetchone():
        conn.execute('DELETE FROM confirmation_deliveries')
    conn.commit()
    conn.close()
    send = Mock(return_value={'accepted': True, 'message_id': 'verified-private-test'})
    monkeypatch.setattr(newsletter_sender, 'send_confirmation_email', send)
    return client, send


def submit(client, token='verified-token'):
    return client.post('/subscribe', data={
        'email': 'real-reader@example.com', 'form_loaded_at': str(time.time() - 30),
        'subscribe_placement': 'article_sidebar', 'subscribe_source_path': '/article/example',
        'cf-turnstile-response': token,
    })


def reply(monkeypatch, payload=None, status=200, error=None):
    post = Mock(side_effect=error) if error else Mock(return_value=Mock(
        status_code=status, json=Mock(return_value=payload or {
            'success': True, 'hostname': 'dailyaiwire.news', 'action': 'newsletter_signup',
        })))
    monkeypatch.setattr(requests, 'post', post)
    return post


@pytest.mark.parametrize('token', ['', 'x' * 2049])
def test_missing_or_oversize_challenge_cannot_create_or_send(guarded, monkeypatch, token):
    client, send = guarded
    api = reply(monkeypatch)
    response = submit(client, token)
    assert response.status_code == 400
    assert b'real-reader@example.com' in response.data
    assert b'Try signup again' in response.data
    assert 'no-store' in response.headers['Cache-Control']
    send.assert_not_called()
    api.assert_not_called()
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute('SELECT COUNT(*) FROM subscribers').fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM subscriber_events WHERE event_type='created'").fetchone()[0] == 0


@pytest.mark.parametrize('result', [
    {'success': False, 'error-codes': ['timeout-or-duplicate']},
    {'success': True, 'hostname': 'evil.example', 'action': 'newsletter_signup'},
    {'success': True, 'hostname': [], 'action': 'newsletter_signup'},
    {'success': True, 'hostname': {}, 'action': 'newsletter_signup'},
    {'success': True, 'hostname': 'dailyaiwire.news', 'action': 'another_action'},
    {'success': 'true', 'hostname': 'dailyaiwire.news', 'action': 'newsletter_signup'},
    {'success': True, 'hostname': 'dailyaiwire.news', 'action': 'newsletter_signup', 'error-codes': 123},
    [],
])
def test_invalid_replayed_or_wrong_origin_challenge_is_retryable(guarded, monkeypatch, result):
    client, send = guarded
    api = reply(monkeypatch)
    api.return_value.json.return_value = result
    response = submit(client)
    assert response.status_code == 400
    send.assert_not_called()
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute('SELECT COUNT(*) FROM subscribers').fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM subscriber_events WHERE event_type='blocked'").fetchone()[0] == 0


@pytest.mark.parametrize('failure', ['timeout', 'http', 'json', 'missing_secret'])
def test_verification_outage_fails_closed_without_losing_email(guarded, monkeypatch, failure):
    client, send = guarded
    api = reply(monkeypatch)
    if failure == 'timeout': api.side_effect = requests.Timeout('private details')
    if failure == 'http': api.return_value.status_code = 503
    if failure == 'json': api.return_value.json.side_effect = ValueError('private details')
    if failure == 'missing_secret': monkeypatch.delenv('TURNSTILE_SECRET_KEY')
    response = submit(client)
    assert response.status_code == 503
    assert b'real-reader@example.com' in response.data
    assert b'private details' not in response.data
    send.assert_not_called()


def test_verified_reader_can_signup_after_a_rejected_challenge(guarded, monkeypatch):
    client, send = guarded
    api = reply(monkeypatch)
    assert submit(client, '').status_code == 400
    accepted = submit(client)
    assert accepted.status_code == 302 and 'status=pending' in accepted.location
    send.assert_called_once()
    args, kwargs = api.call_args
    assert args == ('https://challenges.cloudflare.com/turnstile/v0/siteverify',)
    assert kwargs['timeout'] == 5
    assert kwargs['data'] == {'secret': 'test-private-secret', 'response': 'verified-token'}
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute('SELECT status FROM subscribers').fetchone()[0] == 'PENDING'


def test_pending_resend_also_requires_a_fresh_challenge(guarded, monkeypatch):
    client, send = guarded
    reply(monkeypatch)
    assert submit(client).status_code == 302
    send.reset_mock()
    assert submit(client, '').status_code == 400
    send.assert_not_called()


@pytest.mark.parametrize('path', ['/', '/subscribe', '/article/test-article-slug'])
def test_every_signup_form_contains_challenge_and_csp_allows_it(guarded, path):
    from bs4 import BeautifulSoup
    client, _ = guarded
    response = client.get(path)
    assert response.status_code == 200
    soup = BeautifulSoup(response.data, 'html.parser')
    forms = soup.select('form[action="/subscribe"]')
    assert forms
    assert all(form.select_one('[data-subscribe-turnstile]') for form in forms)
    assert soup.select_one('script[src="/static/subscribe-turnstile.js?v=1"]')
    assert b'test-private-secret' not in response.data
    directives = response.headers['Content-Security-Policy'].split(';')
    assert all('https://challenges.cloudflare.com' in d for d in directives if d.strip().split(' ')[0] in ('script-src', 'script-src-elem'))


def test_rollback_flag_uses_existing_signup_flow(guarded, monkeypatch):
    client, send = guarded
    monkeypatch.setenv('SUBSCRIBE_TURNSTILE_ENABLED', 'false')
    api = reply(monkeypatch)
    response = submit(client, '')
    assert response.status_code == 302
    send.assert_called_once()
    api.assert_not_called()
    assert b'data-subscribe-turnstile' not in client.get('/subscribe').data
