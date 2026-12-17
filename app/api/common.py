"""라우터들이 함께 쓰는 의존성과 응답 도우미."""

import base64
import binascii
import hmac
import math
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request

from app.auth.tokens import TokenClaims
from app.core.config import Settings
from app.core.errors import ApiError
from app.core.i18n import Locale, request_locale
from app.core.rate_limits import RateLimiter
from app.photos.storage import SignedUrlCache

RequestLocale = Annotated[Locale, Depends(request_locale)]

rate_limit_response = {
    "description": "요청 빈도 제한 초과. Retry-After 헤더에 재시도까지 남은 초를 반환합니다.",
    "headers": {"Retry-After": {"schema": {"type": "integer", "minimum": 1}}},
}


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


AppSettings = Annotated[Settings, Depends(get_settings)]


class AccountRateLimit:
    """계정 단위 빈도 제한. 제한기가 없으면(Redis 없는 테스트 등) 아무것도 하지 않는다."""

    def __init__(self, limiter: RateLimiter | None) -> None:
        self.limiter = limiter

    @property
    def enabled(self) -> bool:
        return self.limiter is not None

    async def __call__(self, scope: str, subject: str, limit: int) -> None:
        if self.limiter is not None:
            await self.limiter.check(f"account:{scope}", subject, limit=limit)


def get_account_limit(request: Request) -> AccountRateLimit:
    return AccountRateLimit(request.app.state.rate_limiter)


AccountLimit = Annotated[AccountRateLimit, Depends(get_account_limit)]


def verify_internal_key(settings: Settings, internal_key: str | None) -> None:
    expected_key = settings.internal_api_key
    if expected_key is None:
        raise ApiError(
            503,
            "INTERNAL_API_NOT_CONFIGURED",
            "내부 API 인증이 설정되지 않았습니다.",
        )
    if internal_key is None or not hmac.compare_digest(internal_key, expected_key):
        raise ApiError(401, "INVALID_INTERNAL_API_KEY", "내부 API 인증에 실패했습니다.")


def get_internal_key_verifier(settings: AppSettings) -> Callable[[str | None], None]:
    return partial(verify_internal_key, settings)


InternalKeyVerifier = Annotated[Callable[[str | None], None], Depends(get_internal_key_verifier)]


def get_image_url_cache(request: Request) -> SignedUrlCache:
    return request.app.state.image_url_cache


ImageUrlCacheDep = Annotated[SignedUrlCache, Depends(get_image_url_cache)]


def authenticated_user_id(claims: TokenClaims) -> UUID:
    try:
        return UUID(claims.subject)
    except ValueError as exc:
        raise ApiError(401, "INVALID_ACCESS_TOKEN", "유효하지 않은 인증 정보입니다.") from exc


def remaining_days(expires_at: datetime | None) -> int | None:
    if expires_at is None:
        return None
    value = math.ceil((expires_at - datetime.now(UTC)).total_seconds() / 86400)
    return min(7, max(0, value))


def encode_cursor(registered_at: datetime, photo_id: UUID) -> str:
    raw = f"{registered_at.isoformat()}|{photo_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(value: str | None) -> tuple[datetime, UUID] | None:
    if value is None:
        return None
    try:
        padded = value + "=" * (-len(value) % 4)
        timestamp, photo_id = base64.urlsafe_b64decode(padded).decode().split("|", 1)
        parsed = datetime.fromisoformat(timestamp)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed, UUID(photo_id)
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise ApiError(422, "INVALID_CURSOR", "cursor 형식이 올바르지 않습니다.") from exc

