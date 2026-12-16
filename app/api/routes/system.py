"""서버와 의존 서비스 상태 확인."""

import asyncio
from typing import Protocol

from fastapi import APIRouter, Request, Response, status
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

router = APIRouter()


class HealthDependency(Protocol):
    async def ping(self) -> None: ...

    async def close(self) -> None: ...


async def _dependency_status(dependency: HealthDependency) -> str:
    try:
        await dependency.ping()
        return "ok"
    except (OSError, RedisError, SQLAlchemyError):
        return "unavailable"


@router.get(
    "/health",
    tags=["System"],
    summary="서버 상태 확인",
    description="API 프로세스가 정상적으로 응답하는지 확인합니다.",
)
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get(
    "/ready",
    tags=["System"],
    summary="서비스 준비 상태 확인",
    description="PostgreSQL과 Redis 연결 상태를 확인합니다.",
)
async def readiness(request: Request) -> Response:
    database_status, redis_status = await asyncio.gather(
        _dependency_status(request.app.state.database),
        _dependency_status(request.app.state.cache),
    )
    ready = database_status == "ok" and redis_status == "ok"
    return JSONResponse(
        status_code=status.HTTP_200_OK if ready else status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "status": "ready" if ready else "not_ready",
            "dependencies": {
                "database": database_status,
                "redis": redis_status,
            },
        },
    )

