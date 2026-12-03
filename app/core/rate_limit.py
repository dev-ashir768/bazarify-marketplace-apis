"""Fixed-window rate limiting backed by Redis (SRS 20).

    dependencies=[Depends(user_rate_limit("reviews:create", limit=10, window_s=3600))]   # per user
    dependencies=[Depends(ip_rate_limit("search", limit=120, window_s=60))]              # per client IP

Client IP comes from the ASGI scope; behind Nginx the server must trust proxy headers
(gunicorn/uvicorn `--forwarded-allow-ips`) so it is the real visitor IP, not Nginx's.
Fails open if Redis is unavailable (availability over strictness for these limits).
429 responses carry `Retry-After`.
"""

import time
from collections.abc import Awaitable, Callable

from fastapi import Request

from app.core.config import get_settings
from app.core.deps import CurrentUser
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.redis import get_redis
from app.modules.users.models import User

log = get_logger(__name__)


class RateLimitedError(AppError):
    status_code = 429
    code = "rate_limited"

    def __init__(
        self, message: str = "Too many requests, please try again later", retry_after: int = 60
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after


async def hit(scope: str, ident: str, *, limit: int, window_s: int) -> bool:
    """Count one request; True if still within the limit."""
    return (await _count(scope, ident, window_s)) <= limit


async def _count(scope: str, ident: str, window_s: int) -> int:
    if not get_settings().rate_limits_enabled:
        return 0
    key = f"rl:{scope}:{ident}:{int(time.time() // window_s)}"
    try:
        r = get_redis()
        count = await r.incr(key)
        if count == 1:
            await r.expire(key, window_s)
    except Exception:
        log.warning("rate_limit_unavailable", scope=scope)
        return 0
    return int(count)


def _retry_after(window_s: int) -> int:
    return max(1, window_s - int(time.time()) % window_s)


async def enforce(scope: str, ident: str, *, limit: int, window_s: int) -> None:
    if await _count(scope, ident, window_s) > limit:
        raise RateLimitedError(retry_after=_retry_after(window_s))


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def user_rate_limit(scope: str, *, limit: int, window_s: int) -> Callable[[User], Awaitable[None]]:
    async def _check(user: CurrentUser) -> None:
        await enforce(scope, str(user.id), limit=limit, window_s=window_s)

    return _check


def ip_rate_limit(scope: str, *, limit: int, window_s: int) -> Callable[[Request], Awaitable[None]]:
    async def _check(request: Request) -> None:
        await enforce(scope, client_ip(request), limit=limit, window_s=window_s)

    return _check
