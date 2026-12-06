"""Analytics should use the same normalized request identity as the limiter."""
import pytest
from flask import request
from werkzeug.test import Client
from werkzeug.wrappers import Response


@pytest.mark.parametrize(
    ("peer", "forwarded"),
    [
        pytest.param("192.0.2.10", (), id="direct"),
        pytest.param("192.0.2.20", ("192.0.2.10",), id="single-proxy"),
        pytest.param("192.0.2.20", ("192.0.2.10", "192.0.2.30"), id="multi-proxy"),
    ],
)
def test_client_ip_agreement(peer, forwarded, monkeypatch):
    from app import app
    from extensions import limiter
    from routes import api, public

    observed = {}

    def observe(environ, start_response):
        with app.request_context(environ):
            observed.update(
                normalized=request.remote_addr,
                limiter=limiter._key_func(),
                article_analytics=public._extract_client_ip(),
                api_analytics=api._extract_client_ip(),
            )
        return Response(status=204)(environ, start_response)

    # Keep the actual ProxyFix configuration; replace only the downstream app.
    middleware = app.wsgi_app
    monkeypatch.setattr(middleware, "app", observe)
    headers = {}
    if forwarded:
        headers = {"X-Forwarded-For": ", ".join(forwarded), "X-Real-IP": forwarded[-1]}
    response = Client(middleware).get("/", headers=headers, environ_overrides={"REMOTE_ADDR": peer})
    assert response.status_code == 204
    assert observed["normalized"] and observed["limiter"] == observed["normalized"]
    assert observed == dict.fromkeys(observed, observed["limiter"])
