"""Fixed-window rate limiting backed by Redis (SRS 20).

    @router.post(..., dependencies=[Depends(user_rate_limit("reviews:create", limit=10, window_s=3600))])

Keys on the authenticated user. Fails open if Redis is unavailable (availability over
strictness for these limits).
"""

import time
from collections.abc import Awaitable, Callable

from app.core.deps import CurrentUser
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.redis import get_redis
from app.modules.users.models import User

log = get_logger(__name__)


class RateLimitedError(AppError):
    status_code = 429
    code = "rate_limited"


async def hit(scope: str, ident: str, *, limit: int, window_s: int) -> bool:
    """Count one request; True if still within the limit."""
    key = f"rl:{scope}:{ident}:{int(time.time() // window_s)}"
    try:
        r = get_redis()
        count = await r.incr(key)
        if count == 1:
            await r.expire(key, window_s)
    except Exception:
        log.warning("rate_limit_unavailable", scope=scope)
        return True
    return int(count) <= limit


def user_rate_limit(scope: str, *, limit: int, window_s: int) -> Callable[[User], Awaitable[None]]:
    async def _check(user: CurrentUser) -> None:
        if not await hit(scope, str(user.id), limit=limit, window_s=window_s):
            raise RateLimitedError("Too many requests, please try again later")

    return _check
