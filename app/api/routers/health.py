import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text

from app.core.config import settings
from app.core.database import engine

router = APIRouter(tags=["health"])


async def database_health() -> str:
    try:
        async with asyncio.timeout(3), engine.connect() as db:
            await db.execute(text("SELECT 1"))
        return "healthy"
    except Exception:
        return "unhealthy"


async def redis_health() -> str:
    try:
        async with (
            asyncio.timeout(3),
            Redis.from_url(
                settings.REDIS_URL, socket_connect_timeout=2, socket_timeout=2
            ) as redis,
        ):
            await redis.ping()
        return "healthy"
    except Exception:
        return "unhealthy"


@router.get("/health")
async def health():
    db_status, redis_status = await asyncio.gather(database_health(), redis_health())
    healthy = db_status == redis_status == "healthy"
    return JSONResponse(
        status_code=200 if healthy else 503,
        headers={"Cache-Control": "no-store"},
        content={
            "status": "healthy" if healthy else "degraded",
            "app": settings.APP_NAME,
            "env": settings.APP_ENV,
            "dependencies": {
                "database": db_status,
                "redis": redis_status,
                "version": "1.0.0",
            },
        },
    )
