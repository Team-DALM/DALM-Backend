"""알림 목록·읽음 처리, 기기 토큰, 알림 수신 설정."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status

from app.api.common import RequestLocale, authenticated_user_id, decode_cursor, encode_cursor
from app.api.dependencies import (
    get_notification_preference_repository,
    get_notification_repository,
    require_access_token,
)
from app.auth.tokens import TokenClaims
from app.core.errors import ApiError
from app.core.i18n import normalize_locale, notification_text
from app.db.models import Notification
from app.db.repositories import NotificationPreferenceRepository, NotificationRepository
from app.schemas import (
    ApiResponse,
    DeviceTokenRemovalRequest,
    DeviceTokenRequest,
    NotificationData,
    NotificationListData,
    NotificationListItemData,
    NotificationSettingsData,
    UpdateNotificationSettingsRequest,
)

router = APIRouter()


def notification_data(notification: Notification, locale: str = "ko") -> NotificationData:
    return NotificationData(
        id=notification.id,
        type=notification.type,
        title=notification_text(notification.title, locale),
        message=notification_text(notification.message, locale),
        target_type=notification.target_type,
        target_id=notification.target_id,
        is_read=notification.read_at is not None,
        created_at=notification.created_at,
    )


@router.get(
    "/v1/notifications",
    response_model=ApiResponse[NotificationListData],
    tags=["Notifications"],
    summary="알림 목록 조회",
    description="로그인 사용자의 알림을 최신순으로 조회하며 읽지 않은 알림 개수를 함께 반환합니다.",
)
async def list_notifications(
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    locale: RequestLocale,
    repository: Annotated[NotificationRepository, Depends(get_notification_repository)],
    unread_only: bool = False,
    size: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: str | None = None,
) -> ApiResponse[NotificationListData]:
    items, unread_count = await repository.list(
        authenticated_user_id(claims),
        unread_only=unread_only,
        size=size,
        cursor=decode_cursor(cursor),
    )
    has_next = len(items) > size
    page = items[:size]
    next_cursor = None
    if has_next:
        last_item, _, _ = page[-1]
        next_cursor = encode_cursor(last_item.created_at, last_item.id)
    return ApiResponse(
        data=NotificationListData(
            items=[
                NotificationListItemData(
                    **notification_data(item, locale).model_dump(),
                    my_image_url=my_image_url,
                    partner_image_url=partner_image_url,
                )
                for item, my_image_url, partner_image_url in page
            ],
            unread_count=unread_count,
            next_cursor=next_cursor,
            has_next=has_next,
        )
    )


@router.patch(
    "/v1/notifications/{notification_id}/read",
    response_model=ApiResponse[NotificationData],
    tags=["Notifications"],
    summary="알림 읽음 처리",
    description="로그인 사용자의 지정한 알림 한 건을 읽음 상태로 변경합니다.",
)
async def mark_notification_read(
    notification_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    locale: RequestLocale,
    repository: Annotated[NotificationRepository, Depends(get_notification_repository)],
) -> ApiResponse[NotificationData]:
    item = await repository.mark_read(authenticated_user_id(claims), notification_id)
    return ApiResponse(data=notification_data(item, locale))


@router.patch(
    "/v1/notifications/read-all",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Notifications"],
    summary="모든 알림 읽음 처리",
    description="로그인 사용자의 읽지 않은 알림을 모두 읽음 상태로 변경합니다.",
)
async def mark_all_notifications_read(
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[NotificationRepository, Depends(get_notification_repository)],
) -> None:
    await repository.mark_all_read(authenticated_user_id(claims))


@router.delete(
    "/v1/notifications/{notification_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Notifications"],
    summary="알림 삭제",
    description="로그인 사용자의 알림 한 건을 삭제합니다. 이미 삭제한 경우에도 성공으로 처리합니다.",
    responses={404: {"description": "알림을 찾을 수 없음"}},
)
async def delete_notification(
    notification_id: UUID,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[NotificationRepository, Depends(get_notification_repository)],
) -> None:
    await repository.delete(authenticated_user_id(claims), notification_id)


def notification_settings_data(settings) -> NotificationSettingsData:
    return NotificationSettingsData(
        validation_enabled=settings.validation_enabled,
        match_enabled=settings.match_enabled,
        postcard_enabled=settings.postcard_enabled,
        search_expired_enabled=settings.search_expired_enabled,
        system_enabled=settings.system_enabled,
        reminder_time=settings.reminder_time,
        quiet_start=settings.quiet_start,
        quiet_end=settings.quiet_end,
    )


@router.post(
    "/v1/device-tokens",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Notifications"],
    summary="기기 푸시 토큰 등록",
    description=(
        "푸시 알림 발송에 사용할 iOS 또는 Android 기기 토큰을 등록하거나 갱신합니다. "
        "이미 등록된 토큰이면 새로 만들지 않고 사용자·platform·locale만 갱신합니다. "
        "푸시 언어는 사용자가 아니라 토큰마다 저장하므로 기기마다 다른 언어를 쓸 수 있습니다."
    ),
)
async def register_device_token(
    request: DeviceTokenRequest,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    locale: RequestLocale,
    repository: Annotated[
        NotificationPreferenceRepository,
        Depends(get_notification_preference_repository),
    ],
) -> None:
    token = request.token.strip()
    if not token:
        raise ApiError(422, "INVALID_DEVICE_TOKEN", "기기 토큰을 입력해주세요.")
    await repository.register_device(
        authenticated_user_id(claims), token, request.platform,
        # 본문 locale이 있으면 그 값(모르는 값은 ko), 없으면 Accept-Language(없으면 ko).
        locale=(normalize_locale(request.locale) or "ko") if request.locale else locale,
    )


@router.delete(
    "/v1/device-tokens",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Notifications"],
    summary="기기 푸시 토큰 해제",
    description="본인에게 연결된 기기만 해제합니다. 이미 해제된 토큰도 성공합니다.",
)
async def unregister_device_token(
    request: DeviceTokenRemovalRequest,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[
        NotificationPreferenceRepository,
        Depends(get_notification_preference_repository),
    ],
) -> None:
    token = request.token.strip()
    if not token:
        raise ApiError(422, "INVALID_DEVICE_TOKEN", "기기 토큰을 입력해주세요.")
    await repository.unregister_device(authenticated_user_id(claims), token)


@router.get(
    "/v1/notification-settings",
    response_model=ApiResponse[NotificationSettingsData],
    tags=["Notifications"],
    summary="알림 설정 조회",
    description="로그인 사용자의 알림 유형별 수신 설정을 조회합니다. 최초 조회 시 기본 설정을 생성합니다.",
)
async def get_notification_settings(
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[
        NotificationPreferenceRepository,
        Depends(get_notification_preference_repository),
    ],
) -> ApiResponse[NotificationSettingsData]:
    settings = await repository.get_settings(authenticated_user_id(claims))
    return ApiResponse(data=notification_settings_data(settings))


@router.patch(
    "/v1/notification-settings",
    response_model=ApiResponse[NotificationSettingsData],
    tags=["Notifications"],
    summary="알림 설정 변경",
    description=(
        "전달한 설정만 변경합니다. 알림 시각은 한국 시간 HH:MM이며, "
        "기록 알림 시각 또는 방해 금지의 두 시각을 null로 보내면 해당 설정을 해제합니다."
    ),
)
async def update_notification_settings(
    request: UpdateNotificationSettingsRequest,
    claims: Annotated[TokenClaims, Depends(require_access_token)],
    repository: Annotated[
        NotificationPreferenceRepository,
        Depends(get_notification_preference_repository),
    ],
) -> ApiResponse[NotificationSettingsData]:
    values = {
        name: value for name, value in request.model_dump(exclude_unset=True).items()
        if value is not None or name in {"reminder_time", "quiet_start", "quiet_end"}
    }
    if not values:
        raise ApiError(422, "EMPTY_NOTIFICATION_SETTINGS", "변경할 알림 설정을 입력해주세요.")
    settings = await repository.update_settings(authenticated_user_id(claims), values)
    return ApiResponse(data=notification_settings_data(settings))

