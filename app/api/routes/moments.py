"""순간 목록과 월간 요약."""

from collections import Counter, defaultdict
from datetime import date, datetime
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query

from app.api.common import (
    RequestLocale,
    authenticated_user_id,
    decode_cursor,
    encode_cursor,
    remaining_days,
)
from app.api.dependencies import get_home_repository, require_access_token
from app.auth.tokens import TokenClaims
from app.core.errors import ApiError
from app.core.i18n import feature_label, monthly_summary, pick_text
from app.db.repositories import HomeRepository
from app.matching.jobs import label_ko
from app.schemas import (
    ApiResponse,
    MomentListData,
    MomentPhoto,
    MonthlyMomentSummaryData,
    PeakRegistrationTimeRange,
)

router = APIRouter()


@router.get(
    "/v1/moments",
    response_model=ApiResponse[MomentListData],
    tags=["Moments"],
    summary="상태별 순간 목록 조회",
    description=(
        "로그인 사용자의 순간을 전체·매칭 중·매칭 완료·만료·숨김 상태로 필터링하여 "
        "커서 기반 페이지네이션으로 조회합니다. month에 current 또는 YYYY-MM을 지정하면 "
        "한국 시간 기준 해당 월 등록 사진과 상태별 집계를 반환합니다. 생략하면 전체 기간을 조회합니다."
    ),
)
async def list_moments(
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    locale: RequestLocale,
    repository: Annotated[HomeRepository, Depends(get_home_repository)],
    photo_status: Annotated[
        str,
        Query(alias="status", pattern="^(ALL|SEARCHING|MATCHED|EXPIRED|HIDDEN)$"),
    ] = "ALL",
    exclude_today: bool = False,
    size: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: str | None = None,
    month: Annotated[
        str | None,
        Query(
            pattern=r"^(current|[0-9]{4}-(0[1-9]|1[0-2]))$",
            description="조회 월 (current 또는 YYYY-MM). 생략하면 전체 기간",
        ),
    ] = None,
) -> ApiResponse[MomentListData]:
    user_id = authenticated_user_id(claims)
    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    month_start = None
    if month == "current":
        month_start = today.replace(day=1)
    elif month is not None:
        try:
            month_start = date.fromisoformat(f"{month}-01")
        except ValueError as exc:
            raise ApiError(422, "INVALID_MONTH", "유효한 조회 월을 입력해주세요.") from exc
    photos = await repository.list_moments(
        user_id,
        status=photo_status,
        today=today,
        exclude_today=exclude_today,
        month=month_start,
        size=size,
        cursor=decode_cursor(cursor),
    )
    counts = await repository.count_moments(
        user_id,
        today=today,
        exclude_today=exclude_today,
        month=month_start,
    )
    total_count = await repository.count_moment_list(
        user_id, status=photo_status, today=today, exclude_today=exclude_today, month=month_start,
    )
    has_next = len(photos) > size
    page = photos[:size]
    next_cursor = (
        encode_cursor(page[-1].registered_at, page[-1].photo_id) if has_next and page else None
    )
    return ApiResponse(
        data=MomentListData(
            items=[
                MomentPhoto(
                    photo_id=photo.photo_id,
                    image_url=photo.image_url,
                    ai_title=pick_text(photo.ai_title, photo.ai_title_translations, locale),
                    status=photo.status,
                    registered_at=photo.registered_at,
                    search_expires_at=photo.search_expires_at,
                    remaining_days=(
                        remaining_days(photo.search_expires_at)
                        if photo.status == "SEARCHING"
                        else None
                    ),
                    match_id=photo.match_id,
                    matched_at=photo.matched_at,
                    hidden=photo.hidden,
                    search_candidate_count=photo.search_candidate_count,
                    postcard_permission=photo.postcard_permission,
                )
                for photo in page
            ],
            total_count=total_count,
            searching_count=counts.searching,
            matched_count=counts.matched,
            expired_count=counts.expired,
            hidden_count=counts.hidden,
            next_cursor=next_cursor,
            has_next=has_next,
        )
    )


@router.get(
    "/v1/moments/monthly-summary",
    response_model=ApiResponse[MonthlyMomentSummaryData],
    tags=["Moments"],
    summary="월별 나의 시선 요약",
    description="내 사진의 한국 시간 기준 등록 시간대와 저장된 이미지 특징 태그를 집계합니다.",
)
async def get_monthly_moment_summary(
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    locale: RequestLocale,
    repository: Annotated[HomeRepository, Depends(get_home_repository)],
    month: Annotated[
        str | None,
        Query(
            pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$",
            description="조회 월 (YYYY-MM). 생략하면 이번 달",
        ),
    ] = None,
) -> ApiResponse[MonthlyMomentSummaryData]:
    timezone = ZoneInfo("Asia/Seoul")
    try:
        start = date.fromisoformat(f"{month}-01") if month else datetime.now(timezone).date()
        start = start.replace(day=1)
        if start == date.max.replace(day=1):
            raise ValueError
    except ValueError as exc:
        raise ApiError(422, "INVALID_MONTH", "유효한 조회 월을 입력해주세요.") from exc

    user_id = authenticated_user_id(claims)
    photos = await repository.list_monthly_photo_features(user_id, start)
    counts = await repository.count_moments(
        user_id, today=datetime.now(timezone).date(), exclude_today=False, month=start
    )
    received_postcard_count = await repository.count_monthly_received_postcards(user_id, start)
    hours: Counter[int] = Counter()
    features: defaultdict[str, Counter[str]] = defaultdict(Counter)
    photos_by_feature: Counter[str] = Counter()
    analyzed = 0
    for registered_at, labels in photos:
        hours[registered_at.astimezone(timezone).hour] += 1
        photo_features = {
            feature: tags for feature, tags in (labels or {}).items()
            if feature != "source" and tags
        }
        analyzed += bool(photo_features)
        for feature, tags in photo_features.items():
            features[feature].update({label_ko(tag) for tag in tags})
            photos_by_feature[feature] += 1
    peak_time_range = None
    if hours:
        start_hour = max(
            range(0, 24, 3),
            key=lambda start: sum(hours[hour] for hour in range(start, start + 3)),
        )
        peak_time_range = PeakRegistrationTimeRange(
            start_time=f"{start_hour:02d}:00",
            end_time=f"{start_hour + 3:02d}:00",
        )
    scene_counts = features.get("scene")
    if scene_counts:
        top_scene = min(scene_counts, key=lambda tag: (-scene_counts[tag], tag))
        summary_text = monthly_summary(
            "top_scene", locale, scene=feature_label(top_scene, locale)
        )
    else:
        summary_text = monthly_summary("analyzed", locale) if analyzed else None
    return ApiResponse(data=MonthlyMomentSummaryData(
        summary_text=summary_text,
        month=start.isoformat()[:7],
        photo_count=len(photos),
        matched_count=counts.matched,
        received_postcard_count=received_postcard_count,
        analyzed_photo_count=analyzed,
        registration_hours=dict(hours),
        peak_registration_time_range=peak_time_range,
        feature_counts=dict(features),
        feature_labels={
            feature: {tag: feature_label(tag, locale) for tag in tags}
            for feature, tags in features.items()
        },
        feature_percentages={
            feature: {
                tag: round(count * 100 / photos_by_feature[feature])
                for tag, count in tags.items()
            }
            for feature, tags in features.items()
        },
    ))

