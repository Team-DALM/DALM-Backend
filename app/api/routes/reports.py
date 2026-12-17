"""사용자 신고 접수와 조회."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status

from app.api.common import (
    AccountLimit,
    authenticated_user_id,
    decode_cursor,
    encode_cursor,
    rate_limit_response,
)
from app.api.dependencies import get_report_repository, require_access_token
from app.auth.tokens import TokenClaims
from app.core.errors import ApiError
from app.db.models import Report
from app.db.repositories import ReportRepository
from app.schemas import (
    ApiResponse,
    CreateReportRequest,
    ReportData,
    ReportDetailData,
    ReportListData,
    ReportTimelineEvent,
)

router = APIRouter()


def report_data(report: Report) -> ReportData:
    return ReportData(
        id=report.id,
        target_type=report.target_type,
        target_id=report.target_id,
        reason_code=report.reason_code,
        status=report.status,
        created_at=report.created_at,
    )


@router.post(
    "/v1/reports",
    response_model=ApiResponse[ReportData],
    status_code=status.HTTP_201_CREATED,
    tags=["Safety"],
    summary="콘텐츠 또는 사용자 신고",
    description=(
        "사진·엽서·사용자를 신고합니다. 사용자 신고 시 해당 사용자를 함께 차단하며, "
        "사진 신고 시 관련 매칭을, 받은 엽서를 신고하면 해당 엽서를 내 목록에서 숨깁니다."
    ),
    responses={429: rate_limit_response},
)
async def create_report(
    limit_account: AccountLimit,
    request: CreateReportRequest,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[ReportRepository, Depends(get_report_repository)],
) -> ApiResponse[ReportData]:
    user_id = authenticated_user_id(claims)
    await limit_account("report", str(user_id), 12)
    report = await repository.create(
        reporter_id=user_id,
        target_type=request.target_type,
        target_id=request.target_id,
        reason_code=request.reason_code,
        detail=request.detail.strip() if request.detail else None,
    )
    return ApiResponse(data=report_data(report))


@router.get(
    "/v1/reports",
    response_model=ApiResponse[ReportListData],
    tags=["Safety"],
    summary="내 신고 내역 조회",
    description="로그인 사용자가 접수한 신고 목록과 현재 처리 상태를 최신순으로 조회합니다.",
)
async def list_my_reports(
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[ReportRepository, Depends(get_report_repository)],
    size: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: str | None = None,
) -> ApiResponse[ReportListData]:
    user_id = authenticated_user_id(claims)
    rows = await repository.list(user_id, size=size, cursor=decode_cursor(cursor))
    has_next = len(rows) > size
    page = rows[:size]
    next_cursor = encode_cursor(page[-1].created_at, page[-1].id) if has_next else None
    return ApiResponse(data=ReportListData(
        items=[report_data(row) for row in page],
        total_count=await repository.count(user_id),
        next_cursor=next_cursor,
        has_next=has_next,
    ))


@router.get(
    "/v1/reports/{report_id}",
    response_model=ApiResponse[ReportDetailData],
    tags=["Safety"],
    summary="내 신고 상세 조회",
    description="본인이 접수한 신고의 사유와 현재 처리 상태를 확인합니다.",
)
async def get_my_report(
    report_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[ReportRepository, Depends(get_report_repository)],
) -> ApiResponse[ReportDetailData]:
    report = await repository.get(authenticated_user_id(claims), report_id)
    if report is None:
        raise ApiError(404, "REPORT_NOT_FOUND", "신고를 찾을 수 없습니다.")
    timeline = [ReportTimelineEvent(status="PENDING", occurred_at=report.created_at)]
    if getattr(report, "review_started_at", None):
        timeline.append(ReportTimelineEvent(
            status="REVIEWING", occurred_at=report.review_started_at,
        ))
    if getattr(report, "resolved_at", None):
        timeline.append(ReportTimelineEvent(
            status=report.status, occurred_at=report.resolved_at,
        ))
    return ApiResponse(data=ReportDetailData(
        **report_data(report).model_dump(), detail=report.detail, timeline=timeline,
    ))

