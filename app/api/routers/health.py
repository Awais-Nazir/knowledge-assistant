from fastapi import APIRouter
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text

from app.core.config import settings
from app.core.database import engine

router = APIRouter(tags=["health"])


@router.get("/health")
async def health():
    try:
        async with engine.connect() as db:
            await db.execute(text("SELECT 1"))
        db_status = "healthy"
    except Exception:
        db_status = "unhealthy"

    try:
        async with Redis.from_url(
            settings.REDIS_URL, socket_connect_timeout=2, socket_timeout=2
        ) as redis:
            await redis.ping()
        redis_status = "healthy"
    except Exception:
        redis_status = "unhealthy"

    healthy = db_status == redis_status == "healthy"
    return JSONResponse(
        status_code=200 if healthy else 503,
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
