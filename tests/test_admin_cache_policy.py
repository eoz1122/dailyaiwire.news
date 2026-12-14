"""Private responses must not inherit the public site's caching policy."""

import pytest
from flask import Response


def assert_private(response):
    assert response.cache_control.max_age == 0
    assert response.cache_control.no_store
    assert response.cache_control.private
    assert not response.cache_control.public
    assert response.cache_control.s_maxage is None
    assert "Cookie" in response.vary


@pytest.mark.parametrize("path", ["/admin", "/admin/", "/admin/subscribers", "/login"])
def test_entry_points_are_not_stored(client, path):
    response = client.get(path, follow_redirects=False)
    assert response.status_code in {200, 301, 302, 308}
    assert_private(response)


@pytest.mark.parametrize("path", ["/admin/users", "/admin/subscribers"])
def test_authenticated_admin_page_is_private(auth_client, path):
    response = auth_client.get(path)
    assert response.status_code == 200
    assert_private(response)


def test_logout_and_admin_errors_are_private(client):
    assert_private(client.post("/logout", follow_redirects=False))
    missing = client.get("/admin/no-such-page")
    assert missing.status_code == 404
    assert_private(missing)


def test_explicit_shared_admin_csv_header_is_overridden(client):
    app = client.application
    with app.test_request_context("/admin/seo.csv"):
        response = Response("synthetic", mimetype="text/csv")
        response.headers["Cache-Control"] = "public, max-age=900, s-maxage=900"
        response.vary.add("Accept-Encoding")
        result = app.process_response(response)
    assert_private(result)
    assert "Accept-Encoding" in result.vary


def test_unchanged_public_cache_policies(client):
    with client.application.test_request_context("/administration"):
        public = client.application.process_response(Response("public", mimetype="text/html"))
        assert public.cache_control.public and not public.cache_control.no_store
    with client.application.test_request_context("/about"):
        explicit = Response("public", mimetype="text/html")
        explicit.headers["Cache-Control"] = "no-store"
        assert client.application.process_response(explicit).headers["Cache-Control"] == "no-store"
