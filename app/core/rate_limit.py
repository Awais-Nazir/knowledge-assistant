import hashlib

from redis.asyncio import Redis

from app.core.config import settings
from app.core.exceptions import AppException


async def rate_limit(namespace: str, identity: str, limit: int, seconds: int):
    key = namespace + ":" + hashlib.sha256(identity.encode()).hexdigest()
    try:
        async with Redis.from_url(settings.REDIS_URL) as redis:
            count = await redis.eval(
                "local n=redis.call('INCR',KEYS[1]); "
                "if n==1 then redis.call('EXPIRE',KEYS[1],ARGV[1]) end; return n",
                1,
                key,
                seconds,
            )
    except Exception as exc:
        raise AppException("Please try again shortly.", 503) from exc
    if count > limit:
        raise AppException("Request limit reached. Please try again later.", 429)
