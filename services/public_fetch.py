"""Bounded HTML downloads with public-address validation and DNS pinning."""

import ipaddress
import logging
import socket
import ssl
import zlib
from urllib.parse import urljoin, urlsplit, urlunsplit

import certifi
import urllib3
from trafilatura.utils import detect_encoding

logger = logging.getLogger(__name__)
MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 4


def _public_address(raw):
    address = ipaddress.ip_address(raw)
    if isinstance(address, ipaddress.IPv6Address):
        # Avoid transition mechanisms that can embed private IPv4 destinations.
        if address.ipv4_mapped or address.sixtofour or address.teredo:
            raise ValueError("IPv6 transition address")
        if address in ipaddress.ip_network("64:ff9b::/96"):
            raise ValueError("IPv6 translation address")
    if not address.is_global or address.is_multicast or address.is_reserved:
        raise ValueError("Non-public address")
    return str(address)


def _target(url):
    if not isinstance(url, str) or any(ord(char) < 33 for char in url):
        raise ValueError("Invalid URL")
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Unsupported URL")
    if parsed.username is not None or parsed.password is not None or "%" in parsed.hostname:
        raise ValueError("URL credentials or scoped address")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if port not in {80, 443}:
        raise ValueError("Unsupported port")
    hostname = parsed.hostname.encode("idna").decode("ascii")
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        answers = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(_public_address(answer[4][0]) for answer in answers))
    else:
        addresses = [_public_address(str(literal))]
    if not addresses:
        raise ValueError("No public addresses")
    authority = f"[{hostname}]" if ":" in hostname else hostname
    if parsed.port is not None:
        authority += f":{port}"
    path = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
    return parsed.scheme, hostname, port, authority, path, addresses[0]


def _inflate_html(body, window):
    decoder = zlib.decompressobj(window)
    decoded = decoder.decompress(body, MAX_HTML_BYTES + 1)
    if len(decoded) > MAX_HTML_BYTES or not decoder.eof or decoder.unused_data:
        return None
    return decoded


def _read_html(response):
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding not in {"identity", "gzip", "deflate"}:
        return None
    length = response.headers.get("Content-Length")
    if length is not None and not 0 <= int(length) <= MAX_HTML_BYTES:
        return None
    body = response.read(MAX_HTML_BYTES + 1, decode_content=False)
    if len(body) > MAX_HTML_BYTES:
        return None

    if encoding == "identity" and body.startswith(b"\x1f\x8b"):
        encoding = "gzip"
    if encoding != "identity":
        window = zlib.MAX_WBITS + 16 if encoding == "gzip" else zlib.MAX_WBITS
        try:
            body = _inflate_html(body, window)
        except zlib.error:
            if encoding != "deflate":
                raise
            # Some HTTP servers send raw DEFLATE without the zlib wrapper.
            body = _inflate_html(body, -zlib.MAX_WBITS)
        if body is None:
            return None

    # Charset detection only: never pass bounded bytes to an auto-decompressor.
    for charset in detect_encoding(body):
        try:
            return body.decode(charset)
        except (LookupError, UnicodeError):
            continue
    return body.decode("utf-8", errors="replace")


def fetch_public_html(url):
    """Return HTML or None. Never use ambient proxies or automatically follow redirects."""
    current = url
    for hop in range(MAX_REDIRECTS + 1):
        pool = None
        response = None
        try:
            scheme, hostname, port, authority, path, address = _target(current)
            options = {
                "host": address,
                "port": port,
                "timeout": urllib3.Timeout(connect=5, read=10, total=15),
                "maxsize": 1,
            }
            if scheme == "https":
                pool = urllib3.HTTPSConnectionPool(
                    **options, server_hostname=hostname, assert_hostname=hostname,
                    cert_reqs=ssl.CERT_REQUIRED, ca_certs=certifi.where(),
                )
            else:
                pool = urllib3.HTTPConnectionPool(**options)
            response = pool.request(
                "GET", path,
                headers={"Host": authority, "User-Agent": "DailyAIWire/1.0",
                         "Accept": "text/html,application/xhtml+xml", "Accept-Encoding": "gzip, deflate"},
                redirect=False, retries=False, preload_content=False,
            )
            if response.status in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                if not location or hop == MAX_REDIRECTS:
                    return None
                current = urljoin(current, location)
                continue
            if response.status != 200:
                return None
            content_type = response.headers.get("Content-Type", "text/html").split(";", 1)[0].strip().lower()
            if content_type not in {"text/html", "application/xhtml+xml", "text/plain"}:
                return None
            return _read_html(response)
        except (ValueError, UnicodeError, OSError, zlib.error, urllib3.exceptions.HTTPError) as error:
            logger.warning("External HTML fetch refused or unavailable (%s)", type(error).__name__)
            return None
        finally:
            if response is not None:
                response.close()
            if pool is not None:
                pool.close()
    return None
