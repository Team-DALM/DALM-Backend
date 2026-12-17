"""운영 통계 API(가입자 수)."""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from fastapi.security import APIKeyHeader

from app.api.common import AppSettings
from app.api.dependencies import get_user_repository
from app.core.errors import ApiError
from app.db.repositories import UserRepository
from app.schemas import ApiResponse, UserCount

router = APIRouter()

user_stats_key = APIKeyHeader(
    name="X-DALM-User-Stats-Key", scheme_name="UserStatsKey", auto_error=False
)


@router.get(
    "/v1/admin/users/count",
    response_model=ApiResponse[UserCount],
    tags=["Admin"],
    summary="가입자 수 조회",
    description="계정 상태, 최근 14일 신규 가입, 사진·매칭·엽서의 누적 및 오늘 건수를 조회합니다.",
    responses={401: {"description": "통계 API 키 인증 실패"}},
)
async def get_user_count(
    app_settings: AppSettings,
    key: Annotated[str | None, Depends(user_stats_key)],
    repository: Annotated[UserRepository, Depends(get_user_repository)],
    response: Response,
) -> ApiResponse[UserCount]:
    expected_key = app_settings.user_stats_api_key
    if not expected_key or not key or not hmac.compare_digest(key.encode(), expected_key.encode()):
        raise ApiError(401, "INVALID_USER_STATS_KEY", "통계 API 키 인증에 실패했습니다.")
    response.headers["Cache-Control"] = "no-store"
    return ApiResponse(data=UserCount(**await repository.dashboard_stats()))
