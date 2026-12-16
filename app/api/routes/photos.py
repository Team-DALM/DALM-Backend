"""사진 등록·조회·삭제와 이미지 주소."""

from contextlib import suppress
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import (
    AccountLimit,
    AppSettings,
    ImageUrlCacheDep,
    RequestLocale,
    authenticated_user_id,
    rate_limit_response,
    remaining_days,
)
from app.api.dependencies import (
    get_home_repository,
    get_photo_storage,
    get_session,
    require_access_token,
)
from app.auth.tokens import TokenClaims
from app.core.errors import ApiError
from app.core.i18n import pick_text
from app.db.models import Photo, PhotoEmbeddingJob, PhotoValidation
from app.db.repositories import HomeRepository
from app.photos.storage import PhotoStorage
from app.photos.upload import process_photo, variant_storage_key
from app.schemas import (
    ApiResponse,
    CreatePhotoData,
    PhotoAnalysisProgress,
    PhotoRejection,
    TodayPhoto,
    TodayPhotoData,
    TodayPhotoWithMatchStatus,
)

router = APIRouter()


@router.post(
    "/v1/photos",
    response_model=ApiResponse[CreatePhotoData],
    status_code=status.HTTP_202_ACCEPTED,
    tags=["Photos"],
    summary="오늘 사진 등록",
    responses={
        429: rate_limit_response,
        409: {"description": "온보딩 미완료, 오늘 사진 존재, 중복 사진 또는 등록 충돌"},
        413: {"description": "사진 파일 크기 제한 초과 (IMAGE_TOO_LARGE)"},
    },
    description=(
        "4:5 사진을 검증하고 EXIF 정보를 제거한 뒤 비공개 저장소에 저장합니다. "
        "등록 직후 상태는 VALIDATING이며, mock 즉시 검증 모드에서는 SEARCHING입니다."
    ),
)
async def create_photo(
    app_settings: AppSettings,
    limit_account: AccountLimit,
    image: Annotated[UploadFile, File(description="JPEG, PNG 또는 WEBP 형식의 4:5 이미지")],
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[HomeRepository, Depends(get_home_repository)],
    storage: Annotated[PhotoStorage, Depends(get_photo_storage)],
    latitude_cell: Annotated[int | None, Form(
        ge=-900, le=900, description="위치 공유 동의 시 0.1도 단위 위도 셀",
    )] = None,
    longitude_cell: Annotated[int | None, Form(
        ge=-1800, le=1800, description="위치 공유 동의 시 0.1도 단위 경도 셀",
    )] = None,
) -> ApiResponse[CreatePhotoData]:
    if (latitude_cell is None) != (longitude_cell is None):
        raise ApiError(422, "INCOMPLETE_LOCATION", "위도와 경도를 함께 전달해주세요.")
    photo_id = uuid4()
    user_id = authenticated_user_id(claims)
    await limit_account("photo", str(user_id), 6)
    raw = await image.read(app_settings.photo_max_bytes + 1)
    await image.close()
    processed = process_photo(
        raw,
        image.content_type,
        max_bytes=app_settings.photo_max_bytes,
        min_width=app_settings.photo_min_width,
        min_height=app_settings.photo_min_height,
    )
    storage_key = f"photos/{user_id}/{photo_id}/original.webp"
    image_variants = {
        variant.name: {
            "key": variant_storage_key(storage_key, variant.name),
            "width": variant.width,
            "height": variant.height,
        }
        for variant in processed.variants
    }
    uploaded_keys: list[str] = []
    try:
        for variant in processed.variants:
            key = image_variants[variant.name]["key"]
            await storage.upload(key, variant.content, processed.content_type)
            uploaded_keys.append(key)
        await storage.upload(storage_key, processed.content, processed.content_type)
        uploaded_keys.append(storage_key)
    except Exception:
        for key in uploaded_keys:
            with suppress(Exception):
                await storage.delete(key)
        raise
    try:
        photo = await repository.create_photo(
            photo_id=photo_id,
            user_id=user_id,
            image_url=f"/v1/photos/{photo_id}/image",
            storage_key=storage_key,
            checksum=processed.checksum,
            registered_date=datetime.now(ZoneInfo("Asia/Seoul")).date(),
            mock_passed=app_settings.mock_validation_on_upload,
            latitude_cell=latitude_cell,
            longitude_cell=longitude_cell,
            image_variants=image_variants,
        )
    except Exception:
        for key in uploaded_keys:
            with suppress(Exception):
                await storage.delete(key)
        raise
    return ApiResponse(
        data=CreatePhotoData(
            photo_id=photo_id,
            status="SEARCHING" if app_settings.mock_validation_on_upload else "VALIDATING",
            registered_at=photo.registered_at,
        )
    )


@router.get(
    "/v1/photos/{photo_id}/image",
    response_class=RedirectResponse,
    tags=["Photos"],
    summary="사진 이미지 접근",
    description=(
        "사진 접근 권한을 확인한 후 짧게 유효한 비공개 저장소 URL로 이동합니다. "
        "size=thumb는 긴 변 400px, size=medium은 긴 변 1080px WebP 축소본이고, "
        "size=full이나 size 생략은 원본입니다. 원본이 요청 크기보다 작거나 축소본이 아직 "
        "없는 사진은 원본으로 이동하며, 실제로 준 크기를 X-DALM-Image-Size 헤더로 알려 줍니다. "
        "같은 사진·크기에는 일정 시간 같은 URL을 돌려주고, 307 응답의 Cache-Control "
        "max-age는 그 URL을 다시 써도 되는 남은 초입니다."
    ),
    responses={
        307: {
            "description": "비공개 저장소의 서명 URL로 이동",
            "headers": {
                "Location": {"schema": {"type": "string"}},
                "Cache-Control": {
                    "description": "private, max-age=<같은 URL을 재사용해도 되는 초>",
                    "schema": {"type": "string"},
                },
                "X-DALM-Image-Size": {
                    "description": "실제로 준 크기 (thumb, medium, full)",
                    "schema": {"type": "string", "enum": ["thumb", "medium", "full"]},
                },
            },
        }
    },
)
async def get_photo_image(
    app_settings: AppSettings,
    image_url_cache: ImageUrlCacheDep,
    photo_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[HomeRepository, Depends(get_home_repository)],
    storage: Annotated[PhotoStorage, Depends(get_photo_storage)],
    size: Annotated[
        Literal["thumb", "medium", "full"] | None,
        Query(description="이미지 크기. thumb(긴 변 약 400px), medium(약 1080px), full(원본). 생략하면 원본"),
    ] = None,
) -> RedirectResponse:
    photo = await repository.get_photo(photo_id)
    if photo is None or photo.deleted_at is not None or photo.storage_key is None:
        raise ApiError(404, "PHOTO_NOT_FOUND", "사진을 찾을 수 없습니다.")
    if not await repository.can_access_photo(authenticated_user_id(claims), photo_id):
        raise ApiError(403, "PHOTO_ACCESS_DENIED", "사진에 접근할 권한이 없습니다.")
    key, served_size = photo.storage_key, "full"
    variant = (getattr(photo, "image_variants", None) or {}).get(size or "full")
    if isinstance(variant, dict) and variant.get("key"):
        key, served_size = variant["key"], size or "full"
    signed_url, max_age = await image_url_cache.get(
        storage, key, app_settings.photo_signed_url_ttl_seconds
    )
    return RedirectResponse(
        signed_url,
        status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        headers={
            "Cache-Control": f"private, max-age={max_age}" if max_age else "no-store",
            "Vary": "Authorization",
            "X-DALM-Image-Size": served_size,
        },
    )


@router.get(
    "/v1/photos/today",
    response_model=ApiResponse[TodayPhotoData],
    tags=["Photos"],
    summary="오늘의 사진 조회",
    description="로그인 사용자가 오늘 등록한 사진과 본인의 매칭 확인 시각을 조회합니다.",
    responses={
        200: {
            "content": {
                "application/json": {
                    "example": {
                        "data": {
                            "can_register": False,
                            "photo": {
                                "id": "11111111-1111-4111-8111-111111111111",
                                "status": "MATCHED",
                                "image_url": "/v1/photos/11111111-1111-4111-8111-111111111111/image",
                                "registered_at": "2026-12-09T01:00:00Z",
                                "match_id": "22222222-2222-4222-8222-222222222222",
                                "partner_image_url": "/v1/photos/33333333-3333-4333-8333-333333333333/image",
                                "matched_at": "2026-12-09T03:00:00Z",
                                "match_viewed_at": "2026-12-09T03:15:00Z",
                            },
                        },
                        "error": None,
                    },
                },
            },
        },
    },
)
async def get_today_photo(
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[HomeRepository, Depends(get_home_repository)],
    locale: RequestLocale,
) -> ApiResponse[TodayPhotoData]:
    user_id = authenticated_user_id(claims)
    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    photo = await repository.get_today_photo(user_id, today)
    if photo is None:
        return ApiResponse(data=TodayPhotoData(can_register=True, photo=None))

    match = None
    if photo.status == "MATCHED":
        match = await repository.get_match_card_for_photo(user_id, photo.id)
    rejection = PhotoRejection.from_photo_status(
        photo.status, photo.rejection_code, photo.rejection_message, locale
    )
    return ApiResponse(
        data=TodayPhotoData(
            can_register=photo.status == "REJECTED",
            photo=TodayPhotoWithMatchStatus(
                id=photo.id,
                status=photo.status,
                image_url=photo.image_url,
                ai_title=pick_text(
                    photo.ai_title, getattr(photo, "ai_title_translations", None), locale
                ),
                registered_at=photo.registered_at,
                search_expires_at=photo.search_expires_at,
                remaining_days=(
                    remaining_days(photo.search_expires_at)
                    if photo.status == "SEARCHING"
                    else None
                ),
                rejection=rejection,
                match_id=match.match_id if match else None,
                partner_image_url=match.partner_image_url if match else None,
                matched_at=match.matched_at if match else None,
                match_viewed_at=match.viewed_at if match else None,
                distance_km=match.distance_km if match else None,
                search_candidate_count=getattr(photo, "search_candidate_count", None),
            ),
        )
    )


@router.get(
    "/v1/photos/{photo_id}",
    response_model=ApiResponse[TodayPhoto],
    tags=["Photos"],
    summary="사진 상세 조회",
    description="로그인 사용자가 등록한 사진의 처리·매칭 상태를 상세 조회합니다.",
)
async def get_photo(
    photo_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[HomeRepository, Depends(get_home_repository)],
    locale: RequestLocale,
) -> ApiResponse[TodayPhoto]:
    user_id = authenticated_user_id(claims)
    photo = await repository.get_photo(photo_id)
    if photo is None or photo.status == "DELETED":
        raise ApiError(404, "PHOTO_NOT_FOUND", "사진을 찾을 수 없습니다.")
    if photo.user_id != user_id:
        raise ApiError(403, "PHOTO_NOT_OWNED", "본인의 사진만 조회할 수 있습니다.")
    match = (
        await repository.get_match_card_for_photo(user_id, photo.id)
        if photo.status == "MATCHED"
        else None
    )
    rejection = PhotoRejection.from_photo_status(
        photo.status, photo.rejection_code, photo.rejection_message, locale
    )
    return ApiResponse(
        data=TodayPhoto(
            id=photo.id,
            status=photo.status,
            image_url=photo.image_url,
            ai_title=pick_text(
                photo.ai_title, getattr(photo, "ai_title_translations", None), locale
            ),
            registered_at=photo.registered_at,
            search_expires_at=photo.search_expires_at,
            remaining_days=(
                remaining_days(photo.search_expires_at) if photo.status == "SEARCHING" else None
            ),
            rejection=rejection,
            match_id=match.match_id if match else None,
            partner_image_url=match.partner_image_url if match else None,
            matched_at=match.matched_at if match else None,
            distance_km=match.distance_km if match else None,
            search_candidate_count=getattr(photo, "search_candidate_count", None),
        )
    )


@router.get(
    "/v1/photos/{photo_id}/analysis-progress",
    response_model=ApiResponse[PhotoAnalysisProgress],
    tags=["Photos"],
    summary="사진 분석 작업 단계 조회",
    description="내 사진의 검증과 이미지 특징 추출 상태, 완료한 단계 기준 진행률을 반환합니다.",
)
async def get_analysis_progress(
    photo_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ApiResponse[PhotoAnalysisProgress]:
    user_id = authenticated_user_id(claims)
    row = (await session.execute(
        select(PhotoValidation.status, PhotoEmbeddingJob.status, Photo.status)
        .select_from(Photo)
        .outerjoin(PhotoValidation, PhotoValidation.photo_id == Photo.id)
        .outerjoin(PhotoEmbeddingJob, PhotoEmbeddingJob.photo_id == Photo.id)
        .where(
            Photo.id == photo_id,
            Photo.user_id == user_id,
            Photo.status != "DELETED",
        )
    )).one_or_none()
    if row is None:
        raise ApiError(404, "PHOTO_NOT_FOUND", "사진을 찾을 수 없습니다.")
    validation, embedding, photo_status = row
    if photo_status == "REJECTED" and validation in {None, "PENDING", "PROCESSING"}:
        validation = "FAILED"
    progress = None
    if embedding == "COMPLETED":
        progress = 100
    elif validation == "PASSED" or embedding is not None:
        progress = 50
    elif validation is not None:
        progress = 0
    return ApiResponse(data=PhotoAnalysisProgress(
        validation_status=validation, embedding_status=embedding, progress_percent=progress,
    ))


@router.delete(
    "/v1/photos/{photo_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Photos"],
    summary="사진 삭제",
    description="매칭 전 본인 사진을 즉시 숨기고 저장소 원본과 분석 데이터 정리를 예약합니다.",
)
async def delete_photo(
    photo_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[HomeRepository, Depends(get_home_repository)],
) -> None:
    await repository.delete_photo(authenticated_user_id(claims), photo_id)

