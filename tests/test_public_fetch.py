"""External lead downloads must not reach private networks or follow unsafe redirects."""

import gzip
import socket
import zlib
from unittest.mock import Mock

import pytest


@pytest.fixture
def transport(monkeypatch):
    from services import public_fetch

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
    ])
    pool = Mock()
    pool.request.return_value = response()
    factory = Mock(return_value=pool)
    monkeypatch.setattr(public_fetch.urllib3, "HTTPSConnectionPool", factory)
    monkeypatch.setattr(public_fetch.urllib3, "HTTPConnectionPool", factory)
    return public_fetch, factory, pool


def response(status=200, body=b"<p>Public content</p>", **headers):
    result = Mock(status=status, headers={"Content-Type": "text/html", **headers})
    result.read.return_value = body
    return result


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com/a", "http://127.0.0.1/",
    "http://169.254.169.254/", "http://10.0.0.1/", "http://[::1]/",
    "http://[::ffff:127.0.0.1]/", "http://224.0.0.1/", "http://0.0.0.0/",
    "https://user:pass@example.com/", "http://example.com:8000/",
])
def test_rejects_unsafe_targets_before_opening_transport(transport, url):
    public_fetch, factory, _ = transport
    assert public_fetch.fetch_public_html(url) is None
    factory.assert_not_called()


def test_blocks_mixed_public_private_dns(transport, monkeypatch):
    public_fetch, factory, _ = transport
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
        for ip in ["93.184.216.34", "192.168.1.2"]
    ])
    assert public_fetch.fetch_public_html("https://example.com/") is None
    factory.assert_not_called()


def test_pins_dns_but_preserves_tls_hostname_and_host_header(transport):
    public_fetch, factory, pool = transport
    assert public_fetch.fetch_public_html("https://example.com/contact?q=1") == "<p>Public content</p>"
    assert factory.call_args.kwargs["host"] == "93.184.216.34"
    assert factory.call_args.kwargs["assert_hostname"] == "example.com"
    assert factory.call_args.kwargs["server_hostname"] == "example.com"
    args, kwargs = pool.request.call_args
    assert args == ("GET", "/contact?q=1")
    assert kwargs["headers"]["Host"] == "example.com"
    assert kwargs["redirect"] is False
    assert kwargs["retries"] is False
    pool.close.assert_called_once()


def test_blocks_redirect_to_private_address(transport):
    public_fetch, factory, pool = transport
    pool.request.return_value = response(302, Location="http://169.254.169.254/latest/")
    assert public_fetch.fetch_public_html("https://example.com/") is None
    assert factory.call_count == 1


def test_follows_revalidated_public_relative_redirect(transport):
    public_fetch, factory, pool = transport
    pool.request.side_effect = [response(302, Location="/contact"), response()]
    assert public_fetch.fetch_public_html("https://example.com/") == "<p>Public content</p>"
    assert factory.call_count == 2
    assert pool.request.call_args.args == ("GET", "/contact")


def test_bounds_redirects_and_download_size(transport):
    public_fetch, factory, pool = transport
    pool.request.return_value = response(302, Location="/again")
    assert public_fetch.fetch_public_html("https://example.com/") is None
    assert factory.call_count <= 5
    pool.request.return_value = response(body=b"x" * (public_fetch.MAX_HTML_BYTES + 1))
    assert public_fetch.fetch_public_html("https://example.com/") is None


def test_network_failure_does_not_escape_into_fetcher(transport):
    public_fetch, _, pool = transport
    pool.request.side_effect = public_fetch.urllib3.exceptions.HTTPError("unavailable")
    assert public_fetch.fetch_public_html("https://example.com/") is None
    pool.close.assert_called_once()


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw-deflate", None],
                         ids=["gzip", "deflate", "raw-deflate", "unlabelled-gzip"])
@pytest.mark.parametrize("size", [64, 65], ids=["at-limit", "over-limit"])
def test_compressed_html_respects_decoded_limit(transport, monkeypatch, encoding, size):
    fetch, _, pool = transport
    monkeypatch.setattr(fetch, "MAX_HTML_BYTES", 64)
    html = b"<p>" + b"x" * (size - 7) + b"</p>"
    if encoding == "raw-deflate":
        wire = zlib.compress(html, wbits=-zlib.MAX_WBITS)
        headers = {"Content-Encoding": "deflate"}
    else:
        wire = zlib.compress(html) if encoding == "deflate" else gzip.compress(html)
        headers = {"Content-Encoding": encoding} if encoding else {}
    reply = response(body=wire, **headers)
    pool.request.return_value = reply
    make_decoder = zlib.decompressobj
    decodes = Mock()

    def observe_decoder(window):
        decoder = make_decoder(window)

        class ObservedDecoder:
            def decompress(self, data, max_length=0):
                decodes(window, max_length)
                return decoder.decompress(data, max_length)

            def __getattr__(self, name):
                return getattr(decoder, name)

        return ObservedDecoder()

    monkeypatch.setattr(zlib, "decompressobj", observe_decoder)
    assert len(wire) < 64
    assert fetch.fetch_public_html("https://example.com/") == (html.decode() if size == 64 else None)
    if encoding == "raw-deflate":
        assert decodes.call_args_list[-1].args == (-zlib.MAX_WBITS, 65)
        assert all(attempt.args[1] == 65 for attempt in decodes.call_args_list)
    else:
        decodes.assert_called_once_with(zlib.MAX_WBITS if encoding == "deflate" else zlib.MAX_WBITS + 16, 65)
    reply.read.assert_called_once_with(65, decode_content=False)
    reply.close.assert_called_once()


@pytest.mark.parametrize("wire, encoding", [
    (gzip.compress(b"hello")[:-1], "gzip"),
    (gzip.compress(b"hello") + gzip.compress(b"world"), "gzip"),
    (zlib.compress(b"hello", wbits=-zlib.MAX_WBITS)[:-1], "deflate"),
    (zlib.compress(b"hello", wbits=-zlib.MAX_WBITS) + b"extra", "deflate"),
    (b"hello", "br"),
    (b"hello", "gzip, deflate"),
], ids=["truncated", "second-member", "truncated-raw", "trailing-raw", "unsupported", "stacked"])
def test_rejects_incomplete_trailing_or_unsupported_compression(transport, wire, encoding):
    fetch, _, pool = transport
    pool.request.return_value = response(body=wire, **{"Content-Encoding": encoding})
    assert fetch.fetch_public_html("https://example.com/") is None


def test_lead_extractor_uses_guard_for_article_and_contact_pages(monkeypatch):
    from services import lead_extractor

    guarded = Mock(return_value="<p>contact us</p>")
    monkeypatch.setattr(lead_extractor, "fetch_public_html", guarded, raising=False)
    monkeypatch.setattr(lead_extractor.trafilatura, "fetch_url", Mock(side_effect=AssertionError("unguarded fetch")))
    monkeypatch.setattr(lead_extractor.budget, "can_make_request", lambda **k: True)
    extractor = lead_extractor.LeadExtractor.__new__(lead_extractor.LeadExtractor)
    extractor.model_name = "unused"
    extractor.gateway = Mock()
    extractor.gateway.generate_structured.side_effect = RuntimeError("offline test")
    extractor.extract_and_log("https://example.com/story", "Example")
    assert guarded.call_args.args == ("https://example.com/story",)
    guarded.reset_mock()
    monkeypatch.setattr(lead_extractor.trafilatura, "extract", lambda body: "Contact editorial@example.org")
    assert extractor._hunt_for_contact_email("https://example.com/story") == (
        "editorial@example.org", "https://example.com/contact"
    )
    guarded.assert_called_once_with("https://example.com/contact")
