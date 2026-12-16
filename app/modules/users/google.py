"""Verify a Google ID token ("Sign in with Google" credential) without trusting the client.

The website gets a signed JWT from Google's button; we check its signature against Google's
published keys, plus issuer, audience (OUR client id: a token minted for another app is refused),
expiry and a verified email. Keys are cached (Google rotates them every few days) and re-fetched
once when a token names a key we don't know.
"""

import asyncio
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
import jwt

from app.core.config import get_settings
from app.core.exceptions import AuthenticationError, ServiceUnavailableError
from app.core.logging import get_logger

log = get_logger(__name__)

JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
MIN_KEY_REFRESH_S = 30  # never hammer Google because of a flood of bad tokens
DEFAULT_KEY_TTL_S = 3600
INVALID = "Google sign-in could not be verified. Please try again."


@dataclass(frozen=True, slots=True)
class GoogleProfile:
    subject: str  # Google's stable account id ("sub")
    email: str
    name: str | None
    picture: str | None = None  # https://…googleusercontent.com/… (only that host is kept)


class _KeyCache:
    def __init__(self) -> None:
        self.keys: dict[str, dict[str, Any]] = {}
        self.expires_at = 0.0
        self.fetched_at = 0.0
        self.lock = asyncio.Lock()


_cache = _KeyCache()


async def _fetch_keys() -> tuple[dict[str, dict[str, Any]], float]:
    """Google's current signing keys by `kid`, and how long they may be cached."""
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(JWKS_URL)
        resp.raise_for_status()
    ttl = DEFAULT_KEY_TTL_S
    for part in resp.headers.get("cache-control", "").split(","):
        part = part.strip()
        if part.startswith("max-age="):
            ttl = max(60, int(part.removeprefix("max-age=") or ttl))
    return {k["kid"]: k for k in resp.json()["keys"]}, float(ttl)


async def _key_for(kid: str) -> dict[str, Any]:
    now = time.monotonic()
    async with _cache.lock:
        stale = now >= _cache.expires_at
        unknown = kid not in _cache.keys and now - _cache.fetched_at >= MIN_KEY_REFRESH_S
        if stale or unknown:
            try:
                keys, ttl = await _fetch_keys()
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                log.warning("google_jwks_fetch_failed", error=str(exc))
                if not _cache.keys:
                    raise ServiceUnavailableError("Google sign-in is temporarily unavailable") from exc
            else:
                _cache.keys, _cache.fetched_at, _cache.expires_at = keys, now, now + ttl
        key = _cache.keys.get(kid)
    if key is None:
        raise AuthenticationError(INVALID)
    return key


def client_ids() -> list[str]:
    return [c.strip() for c in get_settings().google_client_ids.split(",") if c.strip()]


def _safe_picture(value: object) -> str | None:
    """Google serves avatars from *.googleusercontent.com; anything else is ignored."""
    if not isinstance(value, str) or len(value) > 500:
        return None
    parts = urlsplit(value)
    host = parts.hostname or ""
    ok = parts.scheme == "https" and (
        host == "googleusercontent.com" or host.endswith(".googleusercontent.com")
    )
    return value if ok else None


async def verify_id_token(credential: str, *, nonce: str | None = None) -> GoogleProfile:
    ids = client_ids()
    if not ids:
        raise ServiceUnavailableError("Google sign-in isn't set up on this server")
    try:
        header = jwt.get_unverified_header(credential)
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise AuthenticationError(INVALID)
        key = jwt.PyJWK(await _key_for(header["kid"]))
        claims: dict[str, Any] = jwt.decode(
            credential,
            key.key,
            algorithms=["RS256"],
            audience=ids,
            issuer=list(ISSUERS),
            leeway=10,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise AuthenticationError(INVALID) from exc
    if nonce is not None and claims.get("nonce") != nonce:
        raise AuthenticationError(INVALID)
    email = claims.get("email")
    if not email or claims.get("email_verified") is not True:
        raise AuthenticationError("Your Google account's email isn't verified.")
    return GoogleProfile(
        subject=str(claims["sub"]),
        email=str(email).lower(),
        name=claims.get("name"),
        picture=_safe_picture(claims.get("picture")),
    )
