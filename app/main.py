import asyncio
import base64
import binascii
import hmac
import math
from collections import Counter, defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, date, datetime
from typing import Annotated, Literal, Protocol
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import APIKeyHeader
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import (
    get_auth_service,
    get_home_repository,
    get_notification_preference_repository,
    get_notification_repository,
    get_photo_storage,
    get_photo_validation_repository,
    get_postcard_repository,
    get_report_repository,
    get_safety_repository,
    get_session,
    get_token_service,
    get_user_repository,
    require_access_token,
)
from app.auth.apple import AppleClient
from app.auth.kakao import KakaoClient
from app.auth.service import AuthService
from app.auth.token_store import (
    InMemoryRefreshTokenStore,
    RedisRefreshTokenStore,
    RefreshTokenStore,
)
from app.auth.tokens import TokenClaims, TokenService
from app.core.cache import Cache
from app.core.config import Settings
from app.core.database import Database
from app.core.errors import (
    ApiError,
    api_error_handler,
    infrastructure_error_handler,
    request_validation_error_handler,
)
from app.core.i18n import (
    Locale,
    clean_translations,
    display_text,
    feature_label,
    monthly_summary,
    normalize_locale,
    notification_text,
    pick_text,
    request_locale,
    resolve_locale,
)
from app.core.rate_limits import IP_LIMITS, RateLimiter, client_ip_limit
from app.db.models import Notification, Photo, PhotoEmbeddingJob, PhotoValidation, Postcard, Report
from app.db.repositories import (
    HomeRepository,
    MatchDetailRow,
    NotificationPreferenceRepository,
    NotificationRepository,
    PhotoValidationRepository,
    PostcardRepository,
    PostcardRow,
    ReportRepository,
    SafetyRepository,
    UserRepository,
)
from app.matching.explanations import MatchExplanationJobRepository
from app.matching.jobs import PhotoEmbeddingJobRepository, label_ko, orchestrate_match
from app.notifications.push import push_credentials, run_push_delivery
from app.photos.embeddings import PhotoEmbeddingData
from app.photos.storage import (
    PhotoStorage,
    S3PhotoStorage,
    SignedUrlCache,
    UnconfiguredPhotoStorage,
)
from app.photos.upload import process_photo, variant_storage_key
from app.postcards.translations import (
    PostcardTranslationJobRepository,
    clean_postcard_translations,
    translation_view,
)
from app.schemas import (
    ApiResponse,
    AppleLoginRequest,
    AuthData,
    BlockedUser,
    BlockedUserListData,
    CreatePhotoData,
    CreateReportRequest,
    DeviceTokenRemovalRequest,
    DeviceTokenRequest,
    HomeData,
    HomeMatchSummary,
    HomePhotoSummary,
    HomeState,
    KakaoLoginRequest,
    LoginProviderData,
    MatchDetailData,
    MatchedPhoto,
    MatchExplanationResultRequest,
    MatchPartner,
    MatchRatingData,
    MatchRatingRequest,
    MatchVisibilityData,
    MatchVisibilityRequest,
    ModerationActionRequest,
    MomentListData,
    MomentPhoto,
    MonthlyMomentSummaryData,
    NotificationData,
    NotificationListData,
    NotificationListItemData,
    NotificationSettingsData,
    PeakRegistrationTimeRange,
    PhotoAnalysisProgress,
    PhotoEmbeddingResultRequest,
    PhotoRejection,
    PhotoValidationClaimData,
    PhotoValidationClaimRequest,
    PhotoValidationFailureData,
    PhotoValidationFailureRequest,
    PhotoValidationJobData,
    PhotoValidationResultData,
    PhotoValidationResultRequest,
    PostcardData,
    PostcardListData,
    PostcardTranslationResultRequest,
    PostcardUser,
    PostcardVisibilityData,
    PostcardVisibilityRequest,
    PublicUser,
    RefreshTokenRequest,
    ReportData,
    ReportDetailData,
    ReportListData,
    ReportTimelineEvent,
    SendPostcardRequest,
    TodayPhoto,
    TodayPhotoData,
    TodayPhotoWithMatchStatus,
    TokenPair,
    UnviewedMatch,
    UnviewedMatchData,
    UpdateNotificationSettingsRequest,
    UpdateReportStatusRequest,
    UserCount,
    UserProfile,
    UserStats,
    ViewedMatchData,
    WithdrawRequest,
)
from app.users.nickname import (
    NICKNAME_MAX_LENGTH,
    NICKNAME_MIN_LENGTH,
    NICKNAME_RULE_DESCRIPTION,
    nickname_characters_allowed,
    normalize_nickname,
)


class HealthDependency(Protocol):
    async def ping(self) -> None: ...

    async def close(self) -> None: ...


async def _dependency_status(dependency: HealthDependency) -> str:
    try:
        await dependency.ping()
        return "ok"
    except (OSError, RedisError, SQLAlchemyError):
        return "unavailable"


def create_app(
    settings: Settings | None = None,
    *,
    database: HealthDependency | None = None,
    cache: HealthDependency | None = None,
    refresh_store: RefreshTokenStore | None = None,
    kakao_client: KakaoClient | None = None,
    apple_client: AppleClient | None = None,
    photo_storage: PhotoStorage | None = None,
    rate_limiter: RateLimiter | None = None,
) -> FastAPI:
    resolved_settings = settings or Settings.from_env()
    resolved_database = database or Database(resolved_settings.database_url)
    resolved_cache = cache or Cache(resolved_settings.redis_url)
    limiter = rate_limiter
    if limiter is None and isinstance(resolved_cache, Cache):
        limiter = RateLimiter(resolved_cache.client)
    if refresh_store is not None:
        resolved_refresh_store = refresh_store
    elif cache is not None:
        resolved_refresh_store = InMemoryRefreshTokenStore()
    else:
        resolved_refresh_store = RedisRefreshTokenStore(resolved_cache.client)  # type: ignore[attr-defined]
    resolved_kakao_client = kakao_client or KakaoClient(
        resolved_settings.kakao_user_info_url,
        resolved_settings.kakao_timeout_seconds,
    )
    resolved_apple_client = apple_client or AppleClient(
        resolved_settings.apple_jwks_url,
        resolved_settings.apple_issuer,
        resolved_settings.apple_client_ids,
        resolved_settings.apple_timeout_seconds,
    )
    resolved_photo_storage = photo_storage or (
        S3PhotoStorage(resolved_settings.s3_bucket, region=resolved_settings.aws_region)
        if resolved_settings.s3_bucket
        else UnconfiguredPhotoStorage()
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.database = resolved_database
        app.state.cache = resolved_cache
        credentials = push_credentials()
        push_task = (
            asyncio.create_task(run_push_delivery(resolved_database, credentials))
            if credentials else None
        )
        try:
            yield
        finally:
            if push_task:
                push_task.cancel()
                await asyncio.gather(push_task, return_exceptions=True)
            await asyncio.gather(
                resolved_database.close(),
                resolved_cache.close(),
            )

    app = FastAPI(
        title="DALM API",
        description=(
            "DALM Flutter 앱에서 사용하는 백엔드 REST API입니다.\n\n"
            "**언어**: 모든 요청의 `Accept-Language`를 q값 순서로 읽어 ko·en·ja 중 첫 번째 언어로 "
            "서버 문구(error.message, 사진 거절 사유, 알림 제목·본문, 월별 요약 문장, 시선 태그 "
            "표시 이름, AI 사진 제목·매칭 설명)를 줍니다. 헤더가 없거나 지원하지 않는 언어뿐이면 ko이고, "
            "결정한 언어는 응답의 `Content-Language`에 담습니다. 응답 필드 이름·키는 언어와 상관없이 같습니다."
        ),
        version="0.1.0",
        openapi_tags=[
            {"name": "Auth", "description": "카카오 로그인과 서비스 토큰 관리"},
            {"name": "Users", "description": "사용자 온보딩, 프로필 및 회원 탈퇴"},
            {"name": "Home", "description": "홈 화면 상태 조회"},
            {"name": "Photos", "description": "등록 사진 조회 및 삭제"},
            {"name": "Moments", "description": "상태별 순간 목록 조회"},
            {"name": "Matches", "description": "매칭 조회, 확인 및 숨김 상태 관리"},
            {"name": "Safety", "description": "사용자 차단과 콘텐츠 신고"},
            {"name": "Notifications", "description": "알림 조회, 읽음 처리 및 수신 설정"},
            {"name": "Postcards", "description": "매칭 상대와 주고받는 엽서 및 보관함"},
            {"name": "Internal", "description": "내부 서비스 간 연동"},
            {"name": "System", "description": "서버 및 의존 서비스 상태 확인"},
        ],
        lifespan=lifespan,
    )
    app.state.token_service = TokenService(resolved_settings, resolved_refresh_store)
    app.state.kakao_client = resolved_kakao_client
    app.state.apple_client = resolved_apple_client
    app.state.photo_storage = resolved_photo_storage
    image_url_cache = SignedUrlCache(
        reuse_seconds=resolved_settings.photo_signed_url_reuse_seconds
    )
    app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RedisError, infrastructure_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(SQLAlchemyError, infrastructure_error_handler)  # type: ignore[arg-type]

    async def limit_account(scope: str, subject: str, limit: int) -> None:
        if limiter is not None:
            await limiter.check(f"account:{scope}", subject, limit=limit)

    @app.middleware("http")
    async def limit_public_writes(request: Request, call_next):
        rule = IP_LIMITS.get(request.url.path.rstrip("/")) if request.method == "POST" else None
        if limiter is not None and rule is not None:
            scope, limit = rule
            # Uvicorn only honors forwarded addresses from configured trusted proxies.
            host = request.client.host if request.client else None
            bucket, identity, quota = client_ip_limit(host, scope, limit)
            try:
                await limiter.check(
                    bucket, identity, limit=quota, enforce=resolved_settings.enforce_ip_rate_limits
                )
            except ApiError as exc:
                return await api_error_handler(request, exc)
            except RedisError as exc:
                if resolved_settings.enforce_ip_rate_limits:
                    return await infrastructure_error_handler(request, exc)
        return await call_next(request)

    @app.middleware("http")
    async def content_language(request: Request, call_next):
        # 가장 바깥 미들웨어: 오류 응답을 포함한 모든 응답에 결정된 언어를 알린다.
        locale = resolve_locale(request)
        response = await call_next(request)
        response.headers["Content-Language"] = locale
        if "accept-language" not in response.headers.get("Vary", "").lower():
            vary = response.headers.get("Vary")
            response.headers["Vary"] = f"{vary}, Accept-Language" if vary else "Accept-Language"
        return response

    RequestLocale = Annotated[Locale, Depends(request_locale)]

    def verify_internal_key(internal_key: str | None) -> None:
        expected_key = resolved_settings.internal_api_key
        if expected_key is None:
            raise ApiError(
                503,
                "INTERNAL_API_NOT_CONFIGURED",
                "내부 API 인증이 설정되지 않았습니다.",
            )
        if internal_key is None or not hmac.compare_digest(internal_key, expected_key):
            raise ApiError(401, "INVALID_INTERNAL_API_KEY", "내부 API 인증에 실패했습니다.")

    @app.get(
        "/health",
        tags=["System"],
        summary="서버 상태 확인",
        description="API 프로세스가 정상적으로 응답하는지 확인합니다.",
    )
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    user_stats_key = APIKeyHeader(
        name="X-DALM-User-Stats-Key", scheme_name="UserStatsKey", auto_error=False
    )

    @app.get(
        "/v1/admin/users/count",
        response_model=ApiResponse[UserCount],
        tags=["Admin"],
        summary="가입자 수 조회",
        description="전체 가입 계정 수와 활성·제한·탈퇴 계정 수를 조회합니다.",
        responses={401: {"description": "통계 API 키 인증 실패"}},
    )
    async def get_user_count(
        key: Annotated[str | None, Depends(user_stats_key)],
        repository: Annotated[UserRepository, Depends(get_user_repository)],
        response: Response,
    ) -> ApiResponse[UserCount]:
        expected_key = resolved_settings.user_stats_api_key
        if not expected_key or not key or not hmac.compare_digest(key.encode(), expected_key.encode()):
            raise ApiError(401, "INVALID_USER_STATS_KEY", "통계 API 키 인증에 실패했습니다.")
        response.headers["Cache-Control"] = "no-store"
        return ApiResponse(data=UserCount(**await repository.count_by_status()))

    @app.get(
        "/ready",
        tags=["System"],
        summary="서비스 준비 상태 확인",
        description="PostgreSQL과 Redis 연결 상태를 확인합니다.",
    )
    async def readiness() -> Response:
        database_status, redis_status = await asyncio.gather(
            _dependency_status(resolved_database),
            _dependency_status(resolved_cache),
        )
        ready = database_status == "ok" and redis_status == "ok"
        return JSONResponse(
            status_code=status.HTTP_200_OK if ready else status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "ready" if ready else "not_ready",
                "dependencies": {
                    "database": database_status,
                    "redis": redis_status,
                },
            },
        )

    rate_limit_response = {
        "description": "요청 빈도 제한 초과. Retry-After 헤더에 재시도까지 남은 초를 반환합니다.",
        "headers": {"Retry-After": {"schema": {"type": "integer", "minimum": 1}}},
    }

    @app.post(
        "/v1/auth/kakao",
        response_model=ApiResponse[AuthData],
        tags=["Auth"],
        summary="카카오 로그인",
        description=(
            "Flutter에서 발급받은 카카오 Access Token으로 로그인합니다. "
            "처음 로그인한 사용자는 회원 정보를 생성하며 HTTP 201을 반환합니다."
        ),
        responses={429: rate_limit_response},
    )
    async def login_with_kakao(
        request: KakaoLoginRequest,
        response: Response,
        service: Annotated[AuthService, Depends(get_auth_service)],
    ) -> ApiResponse[AuthData]:
        data, is_new_user = await service.login_with_kakao(request.access_token)
        response.status_code = status.HTTP_201_CREATED if is_new_user else status.HTTP_200_OK
        return ApiResponse(data=data)

    @app.post(
        "/v1/auth/apple",
        response_model=ApiResponse[AuthData],
        tags=["Auth"],
        summary="Apple 로그인",
        description=(
            "Apple에서 발급받은 Identity Token으로 로그인합니다. "
            "처음 로그인한 사용자는 회원 정보를 생성하며 HTTP 201을 반환합니다."
        ),
        responses={429: rate_limit_response},
    )
    async def login_with_apple(
        request: AppleLoginRequest,
        response: Response,
        service: Annotated[AuthService, Depends(get_auth_service)],
    ) -> ApiResponse[AuthData]:
        data, is_new_user = await service.login_with_apple(request.identity_token)
        response.status_code = status.HTTP_201_CREATED if is_new_user else status.HTTP_200_OK
        return ApiResponse(data=data)

    @app.post(
        "/v1/auth/refresh",
        response_model=ApiResponse[TokenPair],
        tags=["Auth"],
        summary="서비스 토큰 재발급",
        description="Refresh Token을 검증하고 새로운 Access Token과 Refresh Token을 발급합니다.",
        responses={429: rate_limit_response},
    )
    async def refresh_token(
        request: RefreshTokenRequest,
        service: Annotated[TokenService, Depends(get_token_service)],
    ) -> ApiResponse[TokenPair]:
        if limiter is not None:
            claims = service.decode(request.refresh_token, "refresh")
            await limit_account("refresh", claims.subject, 30)
        return ApiResponse(data=await service.rotate(request.refresh_token))

    @app.post(
        "/v1/auth/logout",
        status_code=status.HTTP_204_NO_CONTENT,
        tags=["Auth"],
        summary="로그아웃",
        description="Bearer Access Token을 검증한 뒤 전달받은 Refresh Token을 폐기합니다.",
    )
    async def logout(
        request: RefreshTokenRequest,
        claims: Annotated[TokenClaims, Depends(require_access_token)],
        service: Annotated[TokenService, Depends(get_token_service)],
    ) -> None:
        await service.revoke(request.refresh_token, claims.subject)

    def normalized_nickname(value: str) -> str:
        nickname = normalize_nickname(value)
        if not NICKNAME_MIN_LENGTH <= len(nickname) <= NICKNAME_MAX_LENGTH:
            raise ApiError(422, "INVALID_NICKNAME", "닉네임은 2~20자로 입력해주세요.")
        if not nickname_characters_allowed(nickname):
            raise ApiError(422, "INVALID_NICKNAME", "닉네임에 쓸 수 없는 문자가 있어요.")
        return nickname

    def normalized_bio(value: str | None) -> str | None:
        if value is None:
            return None
        bio = value.strip()
        if len(bio) > 100:
            raise ApiError(422, "INVALID_BIO", "한 줄 소개는 100자 이하로 입력해주세요.")
        return bio or None

    async def user_profile(repository: UserRepository, user) -> UserProfile:
        photo_count, match_count, received_postcard_count = await repository.get_stats(user.id)
        return UserProfile(
            id=user.id,
            nickname=user.nickname,
            profile_image_url=None,
            bio=user.bio,
            status=user.status,
            stats=UserStats(
                photo_count=photo_count,
                match_count=match_count,
                received_postcard_count=received_postcard_count,
            ),
            created_at=user.created_at,
        )

    @app.post(
        "/v1/users/onboarding",
        response_model=ApiResponse[UserProfile],
        status_code=status.HTTP_201_CREATED,
        tags=["Users"],
        summary="사용자 온보딩 완료",
        description=(
            "필수 약관 동의와 닉네임 등 초기 프로필 정보를 저장하여 온보딩을 완료합니다. "
            "프로필 이미지 업로드는 저장소 설정 전까지 지원하지 않습니다."
        ),
    )
    async def complete_onboarding(
        claims: Annotated[TokenClaims, Depends(require_access_token)],
        repository: Annotated[UserRepository, Depends(get_user_repository)],
        nickname: Annotated[str, Form(
            description=NICKNAME_RULE_DESCRIPTION,
            json_schema_extra={"minLength": NICKNAME_MIN_LENGTH, "maxLength": NICKNAME_MAX_LENGTH},
        )],
        service_terms_agreed: Annotated[bool, Form()],
        privacy_policy_agreed: Annotated[bool, Form()],
        age_14_confirmed: Annotated[bool, Form()],
        profile_image: Annotated[UploadFile | None, File()] = None,
        bio: Annotated[str | None, Form()] = None,
        marketing_agreed: Annotated[bool, Form()] = False,
        service_terms_version: Annotated[str, Form()] = "1.0",
        privacy_policy_version: Annotated[str, Form()] = "1.0",
    ) -> ApiResponse[UserProfile]:
        if profile_image is not None:
            raise ApiError(
                503,
                "PROFILE_IMAGE_STORAGE_NOT_CONFIGURED",
                "프로필 이미지 저장소가 아직 준비되지 않았습니다.",
            )
        if not (service_terms_agreed and privacy_policy_agreed and age_14_confirmed):
            raise ApiError(422, "REQUIRED_TERMS_NOT_AGREED", "필수 약관에 동의해야 합니다.")
        user = await repository.complete_onboarding(
            authenticated_user_id(claims),
            nickname=normalized_nickname(nickname),
            bio=normalized_bio(bio),
            marketing_agreed=marketing_agreed,
            service_terms_version=service_terms_version,
            privacy_policy_version=privacy_policy_version,
        )
        return ApiResponse(data=await user_profile(repository, user))

    @app.get(
        "/v1/users/me",
        response_model=ApiResponse[UserProfile],
        tags=["Users"],
        summary="내 프로필 조회",
        description="로그인 사용자의 프로필과 사진·매칭·받은 엽서 통계를 조회합니다.",
    )
    async def get_my_profile(
        claims: Annotated[TokenClaims, Depends(require_access_token)],
        repository: Annotated[UserRepository, Depends(get_user_repository)],
    ) -> ApiResponse[UserProfile]:
        user = await repository.get_by_id(authenticated_user_id(claims))
        if user is None or user.status == "WITHDRAWN":
            raise ApiError(404, "USER_NOT_FOUND", "사용자를 찾을 수 없습니다.")
        if user.onboarding_required:
            raise ApiError(409, "ONBOARDING_REQUIRED", "온보딩을 먼저 완료해주세요.")
        return ApiResponse(data=await user_profile(repository, user))

    @app.get(
        "/v1/users/me/login-provider",
        response_model=ApiResponse[LoginProviderData],
        tags=["Users"],
        summary="내 로그인 제공자 조회",
        description="현재 계정에 연결된 카카오 또는 애플 로그인 제공자를 조회합니다.",
    )
    async def get_my_login_provider(
        claims: Annotated[TokenClaims, Depends(require_access_token)],
        repository: Annotated[UserRepository, Depends(get_user_repository)],
    ) -> ApiResponse[LoginProviderData]:
        user = await repository.get_by_id(authenticated_user_id(claims))
        if user is None or user.status == "WITHDRAWN":
            raise ApiError(404, "USER_NOT_FOUND", "사용자를 찾을 수 없습니다.")
        if user.kakao_id:
            return ApiResponse(data=LoginProviderData(provider="KAKAO"))
        if user.apple_id:
            return ApiResponse(data=LoginProviderData(provider="APPLE"))
        raise ApiError(404, "LOGIN_PROVIDER_NOT_FOUND", "연결된 로그인 제공자가 없습니다.")

    @app.patch(
        "/v1/users/me",
        response_model=ApiResponse[UserProfile],
        tags=["Users"],
        summary="내 프로필 수정",
        description=(
            "로그인 사용자의 닉네임과 한 줄 소개를 수정합니다. "
            "프로필 이미지 변경은 저장소 설정 전까지 지원하지 않습니다."
        ),
    )
    async def update_my_profile(
        claims: Annotated[TokenClaims, Depends(require_access_token)],
        repository: Annotated[UserRepository, Depends(get_user_repository)],
        nickname: Annotated[str | None, Form(
            description=f"바꿀 닉네임. 생략하면 그대로. {NICKNAME_RULE_DESCRIPTION}",
            json_schema_extra={"minLength": NICKNAME_MIN_LENGTH, "maxLength": NICKNAME_MAX_LENGTH},
        )] = None,
        bio: Annotated[str | None, Form()] = None,
        profile_image: Annotated[UploadFile | None, File()] = None,
        remove_profile_image: Annotated[bool, Form()] = False,
    ) -> ApiResponse[UserProfile]:
        if profile_image is not None or remove_profile_image:
            raise ApiError(
                503,
                "PROFILE_IMAGE_STORAGE_NOT_CONFIGURED",
                "프로필 이미지 저장소가 아직 준비되지 않았습니다.",
            )
        if nickname is None and bio is None:
            raise ApiError(422, "EMPTY_PROFILE_UPDATE", "수정할 프로필 정보를 입력해주세요.")
        user = await repository.update_profile(
            authenticated_user_id(claims),
            nickname=normalized_nickname(nickname) if nickname is not None else None,
            bio=normalized_bio(bio),
            update_bio=bio is not None,
        )
        return ApiResponse(data=await user_profile(repository, user))

    @app.delete(
        "/v1/users/me",
        status_code=status.HTTP_202_ACCEPTED,
        tags=["Users"],
        summary="회원 탈퇴",
        description="계정을 탈퇴 처리하고 사진 정리를 예약하며 모든 Refresh Token을 폐기합니다.",
    )
    async def withdraw_my_account(
        request: WithdrawRequest,
        claims: Annotated[TokenClaims, Depends(require_access_token)],
        repository: Annotated[UserRepository, Depends(get_user_repository)],
        token_service: Annotated[TokenService, Depends(get_token_service)],
    ) -> None:
        del request
        await repository.withdraw(authenticated_user_id(claims))
        await token_service.revoke_all(claims.subject)

    @app.get(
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

    @app.post(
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
        raw = await image.read(resolved_settings.photo_max_bytes + 1)
        await image.close()
        processed = process_photo(
            raw,
            image.content_type,
            max_bytes=resolved_settings.photo_max_bytes,
            min_width=resolved_settings.photo_min_width,
            min_height=resolved_settings.photo_min_height,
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
                mock_passed=resolved_settings.mock_validation_on_upload,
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
                status="SEARCHING" if resolved_settings.mock_validation_on_upload else "VALIDATING",
                registered_at=photo.registered_at,
            )
        )

    @app.post(
        "/internal/v1/photo-validations/{job_id}/result",
        response_model=ApiResponse[PhotoValidationResultData],
        tags=["Internal"],
        summary="사진 검증 결과 반영",
        description="내부 AI 검증 서비스의 최종 결과를 원자적으로 사진 상태에 반영합니다.",
    )
    async def apply_photo_validation_result(
        job_id: UUID,
        body: PhotoValidationResultRequest,
        repository: Annotated[
            PhotoValidationRepository, Depends(get_photo_validation_repository)
        ],
        internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
    ) -> ApiResponse[PhotoValidationResultData]:
        verify_internal_key(internal_key)
        result = await repository.apply_result(job_id, **body.model_dump())
        return ApiResponse(
            data=PhotoValidationResultData(
                job_id=result.id,
                photo_id=result.photo_id,
                status=result.status,
                photo_status="SEARCHING" if result.status == "PASSED" else "REJECTED",
                completed_at=result.completed_at,
            )
        )

    @app.post(
        "/internal/v1/photo-validations/claim",
        response_model=ApiResponse[PhotoValidationClaimData],
        tags=["Internal"],
        summary="사진 검증 작업 선점",
        description="대기 중이거나 실행 제한 시간을 넘긴 사진 검증 작업 하나를 선점합니다.",
    )
    async def claim_photo_validation(
        body: PhotoValidationClaimRequest,
        repository: Annotated[
            PhotoValidationRepository, Depends(get_photo_validation_repository)
        ],
        storage: Annotated[PhotoStorage, Depends(get_photo_storage)],
        internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
    ) -> ApiResponse[PhotoValidationClaimData]:
        verify_internal_key(internal_key)
        claimed = await repository.claim_next(
            worker_id=body.worker_id,
            lease_seconds=resolved_settings.validation_lease_seconds,
        )
        if claimed is None:
            return ApiResponse(data=PhotoValidationClaimData(job=None))
        validation, photo = claimed
        image_url = await storage.signed_url(
            photo.storage_key,
            resolved_settings.photo_signed_url_ttl_seconds,
        )
        return ApiResponse(
            data=PhotoValidationClaimData(
                job=PhotoValidationJobData(
                    job_id=validation.id,
                    photo_id=photo.id,
                    storage_key=photo.storage_key,
                    image_url=image_url,
                    checks=[
                        "QUALITY",
                        "SCREENSHOT",
                        "TEXT_DOMINANT",
                        "QR_BARCODE",
                        "SENSITIVE_INFORMATION",
                        "SAFETY",
                        "ADVERTISEMENT",
                    ],
                    attempt=validation.attempt_count,
                )
            )
        )

    @app.post(
        "/internal/v1/photo-validations/{job_id}/failure",
        response_model=ApiResponse[PhotoValidationFailureData],
        tags=["Internal"],
        summary="사진 검증 실행 오류 반영",
        description="AI 실행 오류를 기록하고 재시도 또는 최종 실패 상태를 결정합니다.",
    )
    async def fail_photo_validation(
        job_id: UUID,
        body: PhotoValidationFailureRequest,
        repository: Annotated[
            PhotoValidationRepository, Depends(get_photo_validation_repository)
        ],
        internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
    ) -> ApiResponse[PhotoValidationFailureData]:
        verify_internal_key(internal_key)
        result = await repository.record_failure(
            job_id,
            **body.model_dump(),
            max_attempts=resolved_settings.validation_max_attempts,
            retry_base_seconds=resolved_settings.validation_retry_base_seconds,
        )
        return ApiResponse(
            data=PhotoValidationFailureData(
                job_id=result.id,
                status=result.status,
                attempt_count=result.attempt_count,
                next_attempt_at=result.next_attempt_at,
            )
        )

    @app.post(
        "/internal/v1/photo-embeddings/claim", tags=["Internal"],
        summary="사진 임베딩 작업 선점", description="대기 중인 임베딩 작업 하나를 선점합니다."
    )
    async def claim_photo_embedding(
        body: PhotoValidationClaimRequest,
        session: Annotated[AsyncSession, Depends(get_session)],
        storage: Annotated[PhotoStorage, Depends(get_photo_storage)],
        internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
    ):
        verify_internal_key(internal_key)
        claimed = await PhotoEmbeddingJobRepository(session).claim_next(
            worker_id=body.worker_id, lease_seconds=resolved_settings.validation_lease_seconds
        )
        if claimed is None:
            return ApiResponse(data={"job": None})
        job, photo = claimed
        return ApiResponse(data={"job": {
            "job_id": job.id, "photo_id": photo.id,
            "image_url": await storage.signed_url(
                photo.storage_key, resolved_settings.photo_signed_url_ttl_seconds
            ),
            "attempt": job.attempt_count,
        }})

    @app.post(
        "/internal/v1/photo-embeddings/{job_id}/result", tags=["Internal"],
        summary="사진 임베딩 결과 반영",
        description="임베딩을 저장하고 후보 탐색과 자동 매칭을 실행합니다."
    )
    async def apply_photo_embedding_result(
        job_id: UUID,
        body: PhotoEmbeddingResultRequest,
        session: Annotated[AsyncSession, Depends(get_session)],
        internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
    ):
        verify_internal_key(internal_key)
        payload = body.model_dump(exclude={"worker_id"})
        payload["ai_title_translations"] = (
            clean_translations(payload.get("ai_title_translations"), max_length=100)
            if payload.get("ai_title") is not None else None
        )
        embedding = PhotoEmbeddingData(**{key: tuple(value) if key not in {
            "ai_title", "ai_title_translations", "labels", "model_name", "model_version"
        } else value for key, value in payload.items()})
        job = await PhotoEmbeddingJobRepository(session).apply_result(
            job_id, worker_id=body.worker_id, embedding=embedding
        )
        match_id = await orchestrate_match(session, job.photo_id)
        return ApiResponse(data={"job_id": job.id, "photo_id": job.photo_id,
                                 "status": job.status, "match_id": match_id})

    @app.post(
        "/internal/v1/photo-embeddings/{job_id}/failure", tags=["Internal"],
        summary="사진 임베딩 실패 반영", description="실패를 기록하고 재시도 여부를 결정합니다."
    )
    async def fail_photo_embedding(
        job_id: UUID,
        body: PhotoValidationFailureRequest,
        session: Annotated[AsyncSession, Depends(get_session)],
        internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
    ):
        verify_internal_key(internal_key)
        job = await PhotoEmbeddingJobRepository(session).record_failure(
            job_id, **body.model_dump(), max_attempts=resolved_settings.validation_max_attempts,
            retry_base_seconds=resolved_settings.validation_retry_base_seconds,
        )
        return ApiResponse(data={"job_id": job.id, "status": job.status,
                                 "attempt_count": job.attempt_count,
                                 "next_attempt_at": job.next_attempt_at})

    @app.post(
        "/internal/v1/match-explanations/claim", tags=["Internal"],
        summary="매칭 설명 작업 선점",
        description="확정된 매칭의 두 사진으로 닮은 이유 문장을 쓸 작업 하나를 선점합니다.",
    )
    async def claim_match_explanation(
        body: PhotoValidationClaimRequest,
        session: Annotated[AsyncSession, Depends(get_session)],
        storage: Annotated[PhotoStorage, Depends(get_photo_storage)],
        internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
    ):
        verify_internal_key(internal_key)
        claimed = await MatchExplanationJobRepository(session).claim_next(
            worker_id=body.worker_id, lease_seconds=resolved_settings.validation_lease_seconds
        )
        if claimed is None:
            return ApiResponse(data={"job": None})
        job, match, photos, labels = claimed
        ttl = resolved_settings.photo_signed_url_ttl_seconds
        source, candidate = photos
        return ApiResponse(data={"job": {
            "job_id": job.id, "match_id": match.id,
            "source_photo_id": source.id, "candidate_photo_id": candidate.id,
            "source_image_url": await storage.signed_url(source.storage_key, ttl),
            "candidate_image_url": await storage.signed_url(candidate.storage_key, ttl),
            "explanation": match.explanation,
            "source_labels": labels.get(source.id) or {},
            "candidate_labels": labels.get(candidate.id) or {},
            "attempt": job.attempt_count,
        }})

    @app.post(
        "/internal/v1/match-explanations/{job_id}/result", tags=["Internal"],
        summary="매칭 설명 결과 반영",
        description="VLM 문장이면 매칭 설명을 바꾸고, 템플릿이면 기존 문장을 유지합니다.",
    )
    async def apply_match_explanation_result(
        job_id: UUID,
        body: MatchExplanationResultRequest,
        session: Annotated[AsyncSession, Depends(get_session)],
        internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
    ):
        verify_internal_key(internal_key)
        job = await MatchExplanationJobRepository(session).apply_result(
            job_id, worker_id=body.worker_id, explanation=body.explanation.strip(),
            source=body.source, model_name=body.model_name, model_version=body.model_version,
            explanation_translations=clean_translations(
                body.explanation_translations, max_length=200
            ),
        )
        return ApiResponse(data={"job_id": job.id, "match_id": job.match_id, "status": job.status,
                                 "result_source": job.result_source})

    @app.post(
        "/internal/v1/match-explanations/{job_id}/failure", tags=["Internal"],
        summary="매칭 설명 실패 반영", description="실패를 기록하고 재시도 여부를 결정합니다.",
    )
    async def fail_match_explanation(
        job_id: UUID,
        body: PhotoValidationFailureRequest,
        session: Annotated[AsyncSession, Depends(get_session)],
        internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
    ):
        verify_internal_key(internal_key)
        job = await MatchExplanationJobRepository(session).record_failure(
            job_id, **body.model_dump(), max_attempts=resolved_settings.validation_max_attempts,
            retry_base_seconds=resolved_settings.validation_retry_base_seconds,
        )
        return ApiResponse(data={"job_id": job.id, "status": job.status,
                                 "attempt_count": job.attempt_count,
                                 "next_attempt_at": job.next_attempt_at})

    @app.post(
        "/internal/v1/postcard-translations/claim", tags=["Internal"],
        summary="엽서 번역 작업 선점",
        description="받는 사람의 언어가 원문과 다른 엽서 하나를 세 언어로 번역할 작업을 선점합니다.",
    )
    async def claim_postcard_translation(
        body: PhotoValidationClaimRequest,
        session: Annotated[AsyncSession, Depends(get_session)],
        internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
    ):
        verify_internal_key(internal_key)
        claimed = await PostcardTranslationJobRepository(session).claim_next(
            worker_id=body.worker_id, lease_seconds=resolved_settings.validation_lease_seconds
        )
        if claimed is None:
            return ApiResponse(data={"job": None})
        job, postcard = claimed
        return ApiResponse(data={"job": {
            "job_id": job.id, "postcard_id": postcard.id, "content": postcard.content,
            "sender_locale": postcard.sender_locale, "attempt": job.attempt_count,
        }})

    @app.post(
        "/internal/v1/postcard-translations/{job_id}/result", tags=["Internal"],
        summary="엽서 번역 결과 반영",
        description=(
            "AI가 판정한 원문 언어와 언어별 번역을 저장합니다. 원문 언어 키·모르는 키·빈 문자열·"
            "800자 초과 값과 욕설이 걸린 한국어 번역은 버리고, 남은 번역이 없어도 완료로 처리합니다."
        ),
    )
    async def apply_postcard_translation_result(
        job_id: UUID,
        body: PostcardTranslationResultRequest,
        session: Annotated[AsyncSession, Depends(get_session)],
        internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
    ):
        verify_internal_key(internal_key)
        translations = clean_postcard_translations(body.translations, body.source_language)
        job = await PostcardTranslationJobRepository(session).apply_result(
            job_id, worker_id=body.worker_id, source_language=body.source_language,
            translations=translations, llm_model=body.llm_model,
            model_name=body.model_name, model_version=body.model_version,
        )
        return ApiResponse(data={"job_id": job.id, "postcard_id": job.postcard_id,
                                 "status": job.status,
                                 "languages": sorted(translations or {})})

    @app.post(
        "/internal/v1/postcard-translations/{job_id}/failure", tags=["Internal"],
        summary="엽서 번역 실패 반영", description="실패를 기록하고 재시도 여부를 결정합니다.",
    )
    async def fail_postcard_translation(
        job_id: UUID,
        body: PhotoValidationFailureRequest,
        session: Annotated[AsyncSession, Depends(get_session)],
        internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
    ):
        verify_internal_key(internal_key)
        job = await PostcardTranslationJobRepository(session).record_failure(
            job_id, **body.model_dump(), max_attempts=resolved_settings.validation_max_attempts,
            retry_base_seconds=resolved_settings.validation_retry_base_seconds,
        )
        return ApiResponse(data={"job_id": job.id, "status": job.status,
                                 "attempt_count": job.attempt_count,
                                 "next_attempt_at": job.next_attempt_at})

    @app.get(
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
            storage, key, resolved_settings.photo_signed_url_ttl_seconds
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

    @app.get(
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

    @app.get(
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

    @app.get(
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

    @app.delete(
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

    @app.get(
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

    @app.get(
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

    @app.get(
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

    @app.patch(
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

    @app.get(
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

    @app.put(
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

    @app.patch(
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

    def report_data(report: Report) -> ReportData:
        return ReportData(
            id=report.id,
            target_type=report.target_type,
            target_id=report.target_id,
            reason_code=report.reason_code,
            status=report.status,
            created_at=report.created_at,
        )

    @app.post(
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

    @app.get(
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

    @app.get(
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

    def moderation_operator(
        moderation_key: Annotated[str | None, Header(alias="X-DALM-Moderation-Key")] = None,
    ) -> str:
        operators = resolved_settings.moderation_operator_keys
        shared_key = resolved_settings.moderation_api_key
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

    @app.get("/internal/v1/reports", include_in_schema=False)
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

    @app.get("/internal/v1/reports/{report_id}", include_in_schema=False)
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

    @app.get("/internal/v1/reports/{report_id}/image", include_in_schema=False)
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

    @app.patch(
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

    @app.post(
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

    @app.get(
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

    @app.post(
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

    @app.delete(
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

    @app.get(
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

    @app.patch(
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

    @app.patch(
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

    @app.delete(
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

    @app.post(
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

    @app.get(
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

    @app.get(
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

    @app.get(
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

    @app.delete(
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

    @app.patch(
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

    @app.patch(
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

    @app.post(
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

    @app.delete(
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

    @app.get(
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

    @app.patch(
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

    return app


app = create_app()
