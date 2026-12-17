"""엽서 보내기와 받은·보낸 엽서함."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, status

from app.api.common import RequestLocale, authenticated_user_id, decode_cursor, encode_cursor
from app.api.dependencies import get_postcard_repository, require_access_token
from app.auth.tokens import TokenClaims
from app.core.errors import ApiError
from app.core.i18n import display_text
from app.db.repositories import PostcardRepository, PostcardRow
from app.postcards.translations import translation_view
from app.schemas import (
    ApiResponse,
    PostcardData,
    PostcardListData,
    PostcardUser,
    PostcardVisibilityData,
    PostcardVisibilityRequest,
    SendPostcardRequest,
)

router = APIRouter()


def postcard_view(row: PostcardRow, viewer_id: UUID, locale: str):
    return translation_view(
        viewer_id=viewer_id, receiver_id=row.receiver_id, locale=locale,
        sender_locale=row.sender_locale, source_language=row.source_language,
        content_translations=row.content_translations,
        job_status=row.translation_job_status,
    )


async def postcards_data(
    rows: list[PostcardRow], viewer_id: UUID, locale: str, repository: PostcardRepository
) -> list[PostcardData]:
    """받는 사람이 다른 언어로 읽는데 번역도 작업도 없으면 작업을 만든다(엽서당 하나)."""
    views = [postcard_view(row, viewer_id, locale) for row in rows]
    missing = [row.id for row, view in zip(rows, views, strict=True) if view.needs_job]
    if missing:
        await repository.ensure_translation_jobs(missing)
    return [postcard_data(row, locale, view) for row, view in zip(rows, views, strict=True)]


def postcard_data(row: PostcardRow, locale: str, view) -> PostcardData:
    return PostcardData(
        id=row.id,
        match_id=row.match_id,
        sender=PostcardUser(id=row.sender_id, nickname=row.sender_nickname),
        receiver=PostcardUser(id=row.receiver_id, nickname=row.receiver_nickname),
        content=display_text(row.content, locale),
        is_read=row.read_at is not None,
        read_at=row.read_at,
        sent_at=row.sent_at,
        moment_thumbnail_url=row.moment_thumbnail_url,
        source_language=view.source_language,
        translated_content=view.translated_content,
        translation_status=view.status,
    )


@router.post(
    "/v1/matches/{match_id}/postcards",
    response_model=ApiResponse[PostcardData],
    status_code=status.HTTP_201_CREATED,
    tags=["Postcards"],
    summary="엽서 발송",
    description=(
        "매칭된 상대에게 엽서를 발송합니다. 먼저 등록된 사진의 사용자가 시작하고, 이후 "
        "서로 한 장씩 번갈아 답장합니다. Idempotency-Key로 같은 요청을 안전하게 재시도할 수 있습니다. "
        "욕설·비속어가 포함된 새 엽서는 발송할 수 없습니다."
    ),
    responses={
        422: {
            "description": "유효하지 않은 본문 또는 욕설·비속어(POSTCARD_PROFANITY_NOT_ALLOWED)"
        }
    },
)
async def send_postcard(
    match_id: UUID,
    request: SendPostcardRequest,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    locale: RequestLocale,
    repository: Annotated[PostcardRepository, Depends(get_postcard_repository)],
    idempotency_key: Annotated[UUID | None, Header(alias="Idempotency-Key")] = None,
) -> ApiResponse[PostcardData]:
    content = request.content.strip()
    if not content:
        raise ApiError(422, "INVALID_POSTCARD_CONTENT", "엽서 내용을 입력해주세요.")
    user_id = authenticated_user_id(claims)
    row = await repository.send(
        user_id, match_id, content, idempotency_key, sender_locale=locale
    )
    return ApiResponse(data=(await postcards_data([row], user_id, locale, repository))[0])


async def postcard_list(
    mailbox: str, user_id: UUID, repository: PostcardRepository, size: int, cursor: str | None,
    *, hidden: bool, match_id: UUID | None, locale: str = "ko",
) -> ApiResponse[PostcardListData]:
    rows = await repository.list(
        user_id, mailbox=mailbox, size=size, cursor=decode_cursor(cursor),
        hidden=hidden, match_id=match_id,
    )
    has_next = len(rows) > size
    page = rows[:size]
    next_cursor = encode_cursor(page[-1].sent_at, page[-1].id) if has_next and page else None
    return ApiResponse(
        data=PostcardListData(
            items=await postcards_data(page, user_id, locale, repository),
            total_count=await repository.count(
                user_id, mailbox=mailbox, hidden=hidden, match_id=match_id
            ),
            next_cursor=next_cursor,
            has_next=has_next,
        )
    )


@router.get(
    "/v1/postcards/received",
    response_model=ApiResponse[PostcardListData],
    tags=["Postcards"],
    summary="받은 엽서 목록 조회",
    description="로그인 사용자가 받은 엽서를 최신순으로 페이지네이션하여 조회합니다.",
)
async def list_received_postcards(
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    locale: RequestLocale,
    repository: Annotated[PostcardRepository, Depends(get_postcard_repository)],
    size: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: str | None = None,
    hidden: bool = False,
    match_id: UUID | None = None,
) -> ApiResponse[PostcardListData]:
    return await postcard_list(
        "received", authenticated_user_id(claims), repository, size, cursor,
        hidden=hidden, match_id=match_id, locale=locale,
    )


@router.get(
    "/v1/postcards/sent",
    response_model=ApiResponse[PostcardListData],
    tags=["Postcards"],
    summary="보낸 엽서 목록 조회",
    description="로그인 사용자가 보낸 엽서를 최신순으로 페이지네이션하여 조회합니다.",
)
async def list_sent_postcards(
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    locale: RequestLocale,
    repository: Annotated[PostcardRepository, Depends(get_postcard_repository)],
    size: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: str | None = None,
    hidden: bool = False,
    match_id: UUID | None = None,
) -> ApiResponse[PostcardListData]:
    return await postcard_list(
        "sent", authenticated_user_id(claims), repository, size, cursor,
        hidden=hidden, match_id=match_id, locale=locale,
    )


@router.get(
    "/v1/postcards/{postcard_id}",
    response_model=ApiResponse[PostcardData],
    tags=["Postcards"],
    summary="엽서 상세 조회",
    description="로그인 사용자가 보내거나 받은 엽서 한 건의 상세 내용을 조회합니다.",
)
async def get_postcard(
    postcard_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    locale: RequestLocale,
    repository: Annotated[PostcardRepository, Depends(get_postcard_repository)],
) -> ApiResponse[PostcardData]:
    user_id = authenticated_user_id(claims)
    row = await repository.get(user_id, postcard_id)
    return ApiResponse(data=(await postcards_data([row], user_id, locale, repository))[0])


@router.delete(
    "/v1/postcards/{postcard_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Postcards"],
    summary="엽서 삭제",
    description="엽서를 로그인 사용자의 보관함에서만 삭제합니다. 상대방 보관함에는 영향을 주지 않습니다.",
)
async def delete_postcard(
    postcard_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[PostcardRepository, Depends(get_postcard_repository)],
) -> None:
    await repository.delete(authenticated_user_id(claims), postcard_id)


@router.patch(
    "/v1/postcards/{postcard_id}/visibility",
    response_model=ApiResponse[PostcardVisibilityData],
    tags=["Postcards"],
    summary="엽서 숨김 또는 복원",
    description="받거나 보낸 엽서를 내 보관함에서만 숨기거나 다시 표시합니다.",
)
async def set_postcard_visibility(
    postcard_id: UUID,
    request: PostcardVisibilityRequest,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[PostcardRepository, Depends(get_postcard_repository)],
) -> ApiResponse[PostcardVisibilityData]:
    await repository.set_visibility(
        authenticated_user_id(claims), postcard_id, hidden=request.hidden
    )
    return ApiResponse(data=PostcardVisibilityData(
        postcard_id=postcard_id, hidden=request.hidden
    ))


@router.patch(
    "/v1/postcards/{postcard_id}/read",
    response_model=ApiResponse[PostcardData],
    tags=["Postcards"],
    summary="엽서 읽음 처리",
    description="로그인 사용자가 받은 엽서를 읽음 상태로 변경합니다.",
)
async def mark_postcard_read(
    postcard_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    locale: RequestLocale,
    repository: Annotated[PostcardRepository, Depends(get_postcard_repository)],
) -> ApiResponse[PostcardData]:
    user_id = authenticated_user_id(claims)
    row = await repository.mark_read(user_id, postcard_id)
    return ApiResponse(data=(await postcards_data([row], user_id, locale, repository))[0])

