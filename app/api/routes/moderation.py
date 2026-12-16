"""운영자용 신고 검토·제재 API."""

import hmac
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, status
from fastapi.responses import RedirectResponse

from app.api.common import AppSettings, decode_cursor, encode_cursor
from app.api.dependencies import get_photo_storage, get_report_repository, get_token_service
from app.api.routes.reports import report_data
from app.auth.tokens import TokenService
from app.core.errors import ApiError
from app.db.models import Photo, Postcard
from app.db.repositories import ReportRepository
from app.photos.storage import PhotoStorage
from app.schemas import ApiResponse, ModerationActionRequest, UpdateReportStatusRequest

router = APIRouter()


def moderation_operator(
    app_settings: AppSettings,
    moderation_key: Annotated[str | None, Header(alias="X-DALM-Moderation-Key")] = None,
) -> str:
    operators = app_settings.moderation_operator_keys
    shared_key = app_settings.moderation_api_key
    if not operators and not shared_key:
        raise ApiError(503, "MODERATION_NOT_CONFIGURED", "신고 처리 인증이 설정되지 않았습니다.")
    if moderation_key:
        supplied = moderation_key.encode()
        for operator_id, key in operators:
            if hmac.compare_digest(supplied, key.encode()):
                return operator_id
        if shared_key and hmac.compare_digest(supplied, shared_key.encode()):
            return "shared-key"
    raise ApiError(401, "INVALID_MODERATION_KEY", "신고 처리 인증에 실패했습니다.")


@router.get("/internal/v1/reports", include_in_schema=False)
async def moderation_reports(
    operator: Annotated[str, Depends(moderation_operator)],
    repository: Annotated[ReportRepository, Depends(get_report_repository)],
    size: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: str | None = None,
    report_status: Annotated[
        Literal["PENDING", "REVIEWING", "RESOLVED", "REJECTED"] | None,
        Query(alias="status"),
    ] = None,
):
    rows = await repository.list(None, size=size, cursor=decode_cursor(cursor), status=report_status)
    page = rows[:size]
    has_next = len(rows) > size
    await repository.audit(operator, "LIST_REPORTS")
    return ApiResponse(data={
        "items": [report_data(row) for row in page],
        "has_next": has_next,
        "next_cursor": encode_cursor(page[-1].created_at, page[-1].id) if has_next else None,
    })


@router.get("/internal/v1/reports/{report_id}", include_in_schema=False)
async def moderation_report(
    report_id: UUID,
    operator: Annotated[str, Depends(moderation_operator)],
    repository: Annotated[ReportRepository, Depends(get_report_repository)],
):
    report, target = await repository.moderation_target(report_id)
    target_data = None
    if isinstance(target, Photo):
        target_data = {
            "owner_id": target.user_id,
            "status": target.status,
            "has_image": bool(target.storage_key and target.purge_available_at is None),
        }
    elif isinstance(target, Postcard):
        # 신고 처리는 원문 기준이다. 번역은 운영자가 참고하도록 같이 보여 준다.
        target_data = {
            "sender_id": target.sender_id,
            "content": target.content,
            "source_language": target.source_language or target.sender_locale,
            "content_translations": target.content_translations,
        }
    elif target is not None:
        target_data = {"status": target.status, "nickname": target.nickname}
    await repository.audit(operator, "VIEW_REPORT", report_id)
    return ApiResponse(data={
        **report_data(report).model_dump(),
        "reporter_id": report.reporter_id,
        "detail": report.detail,
        "target": target_data,
    })


@router.get("/internal/v1/reports/{report_id}/image", include_in_schema=False)
async def moderation_report_image(
    report_id: UUID,
    operator: Annotated[str, Depends(moderation_operator)],
    repository: Annotated[ReportRepository, Depends(get_report_repository)],
    storage: Annotated[PhotoStorage, Depends(get_photo_storage)],
) -> RedirectResponse:
    _, target = await repository.moderation_target(report_id)
    if not isinstance(target, Photo) or not target.storage_key or target.purge_available_at:
        raise ApiError(404, "PHOTO_NOT_FOUND", "사진을 찾을 수 없습니다.")
    signed_url = await storage.signed_url(target.storage_key, 60)
    await repository.audit(operator, "VIEW_PHOTO", report_id)
    return RedirectResponse(signed_url, headers={"Cache-Control": "no-store"})


@router.patch(
    "/internal/v1/reports/{report_id}/status",
    status_code=status.HTTP_204_NO_CONTENT,
    include_in_schema=False,
)
async def update_report_status(
    report_id: UUID,
    request: UpdateReportStatusRequest,
    operator: Annotated[str, Depends(moderation_operator)],
    repository: Annotated[ReportRepository, Depends(get_report_repository)],
) -> None:
    await repository.update_status(report_id, request.status, operator)


@router.post(
    "/internal/v1/reports/{report_id}/actions",
    status_code=status.HTTP_204_NO_CONTENT,
    include_in_schema=False,
)
async def enforce_report(
    report_id: UUID,
    request: ModerationActionRequest,
    operator: Annotated[str, Depends(moderation_operator)],
    repository: Annotated[ReportRepository, Depends(get_report_repository)],
    token_service: Annotated[TokenService, Depends(get_token_service)],
) -> None:
    user_id = await repository.enforce(report_id, operator, request.action)
    if user_id is not None:
        await token_service.restrict(str(user_id))

