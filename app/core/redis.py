from functools import lru_cache

from redis.asyncio import Redis

from app.core.config import get_settings


@lru_cache
def get_redis() -> Redis:
    return Redis.from_url(str(get_settings().redis_url), decode_responses=True, socket_timeout=2)
