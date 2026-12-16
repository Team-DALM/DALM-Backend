"""홈 화면 상태."""

from datetime import datetime
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends

from app.api.common import authenticated_user_id, remaining_days
from app.api.dependencies import get_home_repository, require_access_token
from app.auth.tokens import TokenClaims
from app.db.repositories import HomeRepository
from app.schemas import ApiResponse, HomeData, HomeMatchSummary, HomePhotoSummary, HomeState

router = APIRouter()


@router.get(
    "/v1/home",
    response_model=ApiResponse[HomeData],
    tags=["Home"],
    summary="홈 화면 상태 조회",
    description="로그인 사용자의 오늘 날짜와 사진 등록 가능 여부를 조회합니다.",
)
async def get_home(
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[HomeRepository, Depends(get_home_repository)],
) -> ApiResponse[HomeData]:
    user_id = authenticated_user_id(claims)
    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    today_photo = await repository.get_today_photo(user_id, today)
    searching = await repository.list_searching_photos(
        user_id,
        today=today,
        exclude_today=True,
        size=3,
        cursor=None,
    )
    unviewed_match, _ = await repository.get_next_unviewed_match(user_id, today)

    can_upload = today_photo is None or today_photo.status in {"REJECTED", "DELETED"}
    active_today = (
        HomePhotoSummary(
            id=today_photo.id,
            image_url=today_photo.image_url,
            captured_at=today_photo.registered_at,
            search_candidate_count=getattr(today_photo, "search_candidate_count", None),
            search_day=(
                max(1, 8 - (remaining_days(today_photo.search_expires_at) or 7))
                if today_photo.status == "SEARCHING"
                else 1
            ),
        )
        if today_photo is not None and today_photo.status not in {"REJECTED", "DELETED"}
        else None
    )
    searching_summaries = [
        HomePhotoSummary(
            id=photo.id,
            image_url=photo.image_url,
            captured_at=photo.registered_at,
            search_candidate_count=getattr(photo, "search_candidate_count", None),
            search_day=max(1, 8 - (remaining_days(photo.search_expires_at) or 7)),
        )
        for photo in searching[:3]
    ]
    new_match = (
        HomeMatchSummary(
            id=unviewed_match.match_id,
            photo_id=unviewed_match.my_photo_id,
            photo_image_url=unviewed_match.partner_image_url,
            matched_at=unviewed_match.matched_at,
            distance_km=unviewed_match.distance_km,
        )
        if unviewed_match
        else None
    )
    if today_photo is not None and today_photo.status == "MATCHED":
        home_state = HomeState.TODAY_MATCHED
    elif today_photo is not None and today_photo.status in {"VALIDATING", "SEARCHING"}:
        home_state = HomeState.TODAY_SEARCHING
    elif new_match is not None:
        home_state = HomeState.PREVIOUS_MATCHED
    elif searching_summaries:
        home_state = HomeState.TODAY_AVAILABLE_WITH_HISTORY
    else:
        home_state = HomeState.EMPTY
    return ApiResponse(
        data=HomeData(
            date=today,
            state=home_state,
            can_upload_today=can_upload,
            today_photo=active_today,
            searching_photos=searching_summaries,
            new_match=new_match,
        )
    )

