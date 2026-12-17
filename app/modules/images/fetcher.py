"""Secure image download (SRS 8.1, 20).

- Only http(s) URLs; http only if explicitly allowed (dev).
- Host must be one of the provider's `allowed_image_domains` (exact or subdomain).
- Every resolved IP must be public (no loopback/private/link-local/metadata) -> SSRF protection.
- Redirects are followed manually (max 3) and every hop is re-validated.
- Size limit enforced while streaming (Content-Length is not trusted).
- Conditional requests (ETag / Last-Modified) avoid re-downloading unchanged images.

Residual risk: DNS rebinding between our check and httpx's own resolution. Mitigated by the
domain allowlist (only provider CDNs) and the short time window.
"""

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from app.core.config import get_settings

MAX_REDIRECTS = 3
# Vendors send more than JPEG/PNG/WebP (AVIF from modern CDNs, GIF/BMP from old catalogs). The content
# type is only a first filter: the bytes are still checked by Pillow (header, size, integrity).
ALLOWED_CONTENT_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/pjpeg",
    "image/png",
    "image/webp",
    "image/avif",
    "image/gif",
    "image/bmp",
    "image/x-ms-bmp",
    "application/octet-stream",
    "binary/octet-stream",
}


class FetchError(Exception):
    """Image could not be retrieved (-> quality_status = inaccessible)."""


class BlockedURLError(FetchError):
    """URL not allowed (scheme, domain or IP)."""


class TooLargeError(Exception):
    """Source exceeds the configured size limit (-> quality_status = invalid)."""


@dataclass(frozen=True, slots=True)
class FetchResult:
    data: bytes | None  # None when not modified (304)
    etag: str | None
    last_modified: str | None
    content_type: str | None

    @property
    def not_modified(self) -> bool:
        return self.data is None


def host_allowed(host: str, allowed_domains: list[str]) -> bool:
    host = host.lower().rstrip(".")
    for domain in allowed_domains:
        d = domain.lower().strip().lstrip(".").rstrip(".")
        if d and (host == d or host.endswith(f".{d}")):
            return True
    return False


async def _check_public_ip(host: str, port: int) -> None:
    if get_settings().image_allow_private_ips:
        return
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise FetchError(f"DNS resolution failed for {host}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise BlockedURLError(f"{host} resolves to a non-public address")


async def validate_url(url: str, allowed_domains: list[str]) -> None:
    parts = urlsplit(url)
    allowed_schemes = {"https", "http"} if get_settings().image_allow_http else {"https"}
    if parts.scheme not in allowed_schemes:
        raise BlockedURLError(f"scheme '{parts.scheme}' not allowed")
    if not parts.hostname:
        raise BlockedURLError("URL has no host")
    if parts.username or parts.password:
        raise BlockedURLError("credentials in URL not allowed")
    if not host_allowed(parts.hostname, allowed_domains):
        raise BlockedURLError(f"host '{parts.hostname}' is not an approved provider image domain")
    await _check_public_ip(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))


async def fetch_image(
    url: str,
    *,
    allowed_domains: list[str],
    max_bytes: int,
    etag: str | None = None,
    last_modified: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FetchResult:
    headers = {
        "User-Agent": "bazarify-images/1.0",
        "Accept": "image/avif,image/webp,image/png,image/jpeg,image/*;q=0.8",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    timeout = httpx.Timeout(get_settings().image_download_timeout_s, connect=10.0)

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, transport=transport) as client:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            await validate_url(current, allowed_domains)
            try:
                async with client.stream("GET", current, headers=headers) as resp:
                    if resp.is_redirect and "location" in resp.headers:
                        current = urljoin(current, resp.headers["location"])
                        continue
                    if resp.status_code == 304:
                        return FetchResult(None, etag, last_modified, None)
                    if resp.status_code != 200:
                        raise FetchError(f"HTTP {resp.status_code}")
                    ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower() or None
                    if ctype and ctype not in ALLOWED_CONTENT_TYPES:
                        raise FetchError(f"unexpected content-type {ctype}")
                    declared = resp.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > max_bytes:
                        raise TooLargeError(f"source is {declared} bytes (limit {max_bytes})")
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in resp.aiter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise TooLargeError(f"source exceeds {max_bytes} bytes")
                        chunks.append(chunk)
                    return FetchResult(
                        b"".join(chunks), resp.headers.get("etag"), resp.headers.get("last-modified"), ctype
                    )
            except httpx.HTTPError as exc:
                raise FetchError(f"{type(exc).__name__}: {exc}") from exc
        raise FetchError("too many redirects")
