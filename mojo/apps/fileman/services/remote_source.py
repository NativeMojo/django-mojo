"""Read a public HTTPS file under one DNS, socket and transfer budget."""
import http.client
import ipaddress
import re
import ssl
import time
from contextlib import contextmanager
from urllib.parse import unquote, urljoin, urlsplit

from mojo.helpers import bounded_transport as transport
from mojo.helpers.dns.probe import resolve_addresses
from mojo.helpers.safe_fetch import is_blocked_ip

TIMEOUT = 300
MAX_REDIRECTS = 3


class ImportErrorCode(ValueError):
    """Only fixed reason codes may leave this layer."""


def target(url):
    if (not isinstance(url, str) or not url.isascii() or len(url) > 8192
            or any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url or "#" in url):
        raise ImportErrorCode("invalid_source")
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        valid = (parts.scheme == "https" and parts.port in (None, 443)
                 and "@" not in parts.netloc and "%" not in host
                 and bool(host) and not host.rstrip(".").endswith(".localhost")
                 and host.rstrip(".") != "localhost")
    except ValueError:
        valid = False
    if not valid:
        raise ImportErrorCode("invalid_source")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return parts
    if is_blocked_ip(ip) or not ip.is_global:
        raise ImportErrorCode("invalid_source")
    return parts


def public_addresses(host, deadline, resolve=resolve_addresses):
    addresses = resolve(host, deadline)
    if not addresses or any(is_blocked_ip(ip) or not ipaddress.ip_address(ip).is_global
                            for ip in addresses):
        raise ImportErrorCode("invalid_source")
    return addresses


@contextmanager
def request(parts, deadline):
    # Dial only the vetted numeric addresses. Retain the hostname for Host,
    # SNI and certificate verification. No ambient cookies, proxies or auth.
    host = parts.hostname
    raw = transport.connect_tcp(host, 443, deadline, timeout=15, resolver=public_addresses)
    try:
        with ssl.create_default_context().wrap_socket(raw, server_hostname=host) as tls:
            conn = http.client.HTTPSConnection(host, 443)
            conn.sock = transport.DeadlineSocket(tls, deadline, timeout=20)
            try:
                path = parts.path or "/"
                if parts.query:
                    path += "?" + parts.query
                conn.request("GET", path, headers={"Accept-Encoding": "identity", "Connection": "close"})
                with conn.getresponse() as response:
                    yield response
            finally:
                conn.close()
    finally:
        raw.close()


@contextmanager
def download(url, *, opener=request):
    deadline = time.monotonic() + TIMEOUT
    for hop in range(MAX_REDIRECTS + 1):
        parts = target(url)
        with opener(parts, deadline) as response:
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location or hop == MAX_REDIRECTS:
                    raise ImportErrorCode("invalid_redirect")
                url = urljoin(url, location)
                continue
            if response.status in (401, 403, 404, 410):
                raise ImportErrorCode("source_unavailable")
            if response.status != 200 or response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise ImportErrorCode("download_failed")
            length = response.getheader("Content-Length")
            if length is not None and (not re.fullmatch(r"[0-9]{1,16}", length)
                                       or response.getheader("Transfer-Encoding")):
                raise ImportErrorCode("invalid_size")
            yield parts, response, int(length) if length is not None else None
            return


def versioned_object(parts, response):
    """An authenticated, immutable S3 version can use a server-side copy.

    Never reinterpret arbitrary URLs or assume a client's bucket permissions.
    Only use the version served by S3 itself after a successful HTTPS GET.
    """
    version = response.getheader("x-amz-version-id")
    if not version or version == "null":
        return None
    match = re.fullmatch(r"([a-z0-9.-]+)\.s3(?:\.[a-z0-9-]+)?\.amazonaws\.com", parts.hostname)
    if not match:
        return None
    key = unquote(parts.path[1:], errors="strict")
    if not key or any(i in (".", "..") for i in key.split("/")):
        return None
    return {"Bucket": match[1], "Key": key, "VersionId": version}
