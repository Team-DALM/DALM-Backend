"""사용자 차단."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status

from app.api.common import RequestLocale, authenticated_user_id, decode_cursor, encode_cursor
from app.api.dependencies import get_safety_repository, require_access_token
from app.auth.tokens import TokenClaims
from app.core.i18n import display_text
from app.db.repositories import SafetyRepository
from app.schemas import ApiResponse, BlockedUser, BlockedUserListData, PublicUser

router = APIRouter()


@router.get(
    "/v1/blocks",
    response_model=ApiResponse[BlockedUserListData],
    tags=["Safety"],
    summary="차단 사용자 목록 조회",
    description="로그인 사용자가 차단한 사용자 목록을 커서 기반 페이지네이션으로 조회합니다.",
)
async def list_blocked_users(
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    locale: RequestLocale,
    repository: Annotated[SafetyRepository, Depends(get_safety_repository)],
    size: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: str | None = None,
) -> ApiResponse[BlockedUserListData]:
    user_id = authenticated_user_id(claims)
    rows = await repository.list_blocks(user_id, size=size, cursor=decode_cursor(cursor))
    has_next = len(rows) > size
    page = rows[:size]
    next_cursor = (
        encode_cursor(page[-1].blocked_at, page[-1].user_id) if has_next and page else None
    )
    return ApiResponse(
        data=BlockedUserListData(
            items=[
                BlockedUser(
                    user=PublicUser(
                        id=row.user_id,
                        nickname=display_text(row.nickname, locale),
                        profile_image_url=row.profile_image_url,
                    ),
                    blocked_at=row.blocked_at,
                )
                for row in page
            ],
            total_count=await repository.count_blocks(user_id),
            next_cursor=next_cursor,
            has_next=has_next,
        )
    )


@router.post(
    "/v1/blocks/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Safety"],
    summary="사용자 차단",
    description="지정한 사용자를 차단합니다. 본인은 차단할 수 없으며 중복 차단은 거절됩니다.",
)
async def block_user(
    user_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[SafetyRepository, Depends(get_safety_repository)],
) -> None:
    await repository.block(authenticated_user_id(claims), user_id)


@router.delete(
    "/v1/blocks/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Safety"],
    summary="사용자 차단 해제",
    description="지정한 사용자의 차단을 해제합니다. 이미 해제된 경우에도 성공으로 처리합니다.",
)
async def unblock_user(
    user_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[SafetyRepository, Depends(get_safety_repository)],
) -> None:
    await repository.unblock(authenticated_user_id(claims), user_id)

