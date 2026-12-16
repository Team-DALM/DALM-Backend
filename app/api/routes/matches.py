"""매칭 조회와 확인·평가·공개 범위."""

from datetime import datetime
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends

from app.api.common import RequestLocale, authenticated_user_id
from app.api.dependencies import get_home_repository, require_access_token
from app.auth.tokens import TokenClaims
from app.core.errors import ApiError
from app.core.i18n import display_text, pick_text
from app.db.repositories import HomeRepository, MatchDetailRow
from app.schemas import (
    ApiResponse,
    MatchDetailData,
    MatchedPhoto,
    MatchPartner,
    MatchRatingData,
    MatchRatingRequest,
    MatchVisibilityData,
    MatchVisibilityRequest,
    UnviewedMatch,
    UnviewedMatchData,
    ViewedMatchData,
)

router = APIRouter()


@router.get(
    "/v1/matches/unviewed/next",
    response_model=ApiResponse[UnviewedMatchData],
    tags=["Matches"],
    summary="확인하지 않은 다음 매칭 조회",
    description="아직 확인하지 않은 매칭 중 다음 항목과 전체 미확인 개수를 조회합니다.",
)
async def get_next_unviewed_match(
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    locale: RequestLocale,
    repository: Annotated[HomeRepository, Depends(get_home_repository)],
) -> ApiResponse[UnviewedMatchData]:
    row, count = await repository.get_next_unviewed_match(
        authenticated_user_id(claims), datetime.now(ZoneInfo("Asia/Seoul")).date()
    )
    match = UnviewedMatch(**{
        **row.__dict__,
        "ai_title": pick_text(row.ai_title, row.ai_title_translations, locale),
    }) if row else None
    return ApiResponse(data=UnviewedMatchData(match=match, unviewed_match_count=count))


@router.patch(
    "/v1/matches/{match_id}/viewed",
    response_model=ApiResponse[ViewedMatchData],
    tags=["Matches"],
    summary="매칭 확인 처리",
    description="지정한 매칭을 사용자가 확인한 상태로 변경합니다.",
)
async def mark_match_viewed(
    match_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[HomeRepository, Depends(get_home_repository)],
) -> ApiResponse[ViewedMatchData]:
    viewed_at = await repository.mark_match_viewed(authenticated_user_id(claims), match_id)
    if viewed_at is None:
        raise ApiError(404, "MATCH_NOT_FOUND", "매칭을 찾을 수 없습니다.")
    return ApiResponse(data=ViewedMatchData(match_id=match_id, viewed_at=viewed_at))


def match_detail_data(row: MatchDetailRow, locale: str = "ko") -> MatchDetailData:
    return MatchDetailData(
        id=row.match_id,
        my_photo=MatchedPhoto(
            id=row.my_photo_id,
            image_url=row.my_image_url,
            registered_at=row.my_registered_at,
            deleted=row.my_deleted,
        ),
        partner_photo=MatchedPhoto(
            id=row.partner_photo_id,
            image_url=row.partner_image_url,
            registered_at=row.partner_registered_at,
            deleted=row.partner_deleted,
        ),
        partner=MatchPartner(
            id=row.partner_id, nickname=display_text(row.partner_nickname, locale)
        ),
        explanation=pick_text(row.explanation, row.explanation_translations, locale),
        similarity_scores=row.similarity_scores,
        distance_km=row.distance_km,
        matched_at=row.matched_at,
        hidden=row.hidden,
        postcard_permission=row.postcard_permission,
        partner_language=row.partner_language,
    )


@router.get(
    "/v1/matches/{match_id}",
    response_model=ApiResponse[MatchDetailData],
    tags=["Matches"],
    summary="매칭 상세 조회",
    description="매칭에 참여한 내 사진과 상대 사진, 매칭 설명 및 엽서 발송 가능 상태를 조회합니다.",
)
async def get_match(
    match_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    locale: RequestLocale,
    repository: Annotated[HomeRepository, Depends(get_home_repository)],
) -> ApiResponse[MatchDetailData]:
    row = await repository.get_match_detail(authenticated_user_id(claims), match_id)
    if row is None:
        raise ApiError(404, "MATCH_NOT_FOUND", "매칭을 찾을 수 없습니다.")
    return ApiResponse(data=match_detail_data(row, locale))


@router.put(
    "/v1/matches/{match_id}/rating",
    response_model=ApiResponse[MatchRatingData],
    tags=["Matches"],
    summary="내 매칭 평가 저장",
    description="본인이 참여한 매칭의 유사도를 네 단계로 평가합니다. 재요청 시 내 평가를 갱신합니다.",
)
async def set_match_rating(
    match_id: UUID,
    request: MatchRatingRequest,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[HomeRepository, Depends(get_home_repository)],
) -> ApiResponse[MatchRatingData]:
    saved = await repository.set_match_rating(
        authenticated_user_id(claims), match_id, request.rating.value
    )
    if not saved:
        raise ApiError(404, "MATCH_NOT_FOUND", "매칭을 찾을 수 없습니다.")
    return ApiResponse(data=MatchRatingData(match_id=match_id, rating=request.rating))


@router.patch(
    "/v1/matches/{match_id}/visibility",
    response_model=ApiResponse[MatchVisibilityData],
    tags=["Matches"],
    summary="매칭 숨김 상태 변경",
    description="내 순간 목록에서 지정한 매칭을 숨기거나 다시 표시합니다.",
)
async def update_match_visibility(
    match_id: UUID,
    request: MatchVisibilityRequest,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[HomeRepository, Depends(get_home_repository)],
) -> ApiResponse[MatchVisibilityData]:
    hidden = await repository.update_match_visibility(
        authenticated_user_id(claims), match_id, hidden=request.hidden
    )
    if hidden is None:
        raise ApiError(404, "MATCH_NOT_FOUND", "매칭을 찾을 수 없습니다.")
    return ApiResponse(data=MatchVisibilityData(match_id=match_id, hidden=hidden))

