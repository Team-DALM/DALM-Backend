"""FastAPI 앱 조립: 설정·외부 연결 생성, 미들웨어, 예외 처리, 라우터 등록."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes import (
    admin,
    auth,
    blocks,
    home,
    matches,
    moderation,
    moments,
    notifications,
    photos,
    postcards,
    reports,
    system,
    users,
    worker_jobs,
)
from app.api.routes.system import HealthDependency
from app.auth.apple import AppleClient
from app.auth.kakao import KakaoClient
from app.auth.token_store import (
    InMemoryRefreshTokenStore,
    RedisRefreshTokenStore,
    RefreshTokenStore,
)
from app.auth.tokens import TokenService
from app.core.cache import Cache
from app.core.config import Settings
from app.core.database import Database
from app.core.errors import (
    ApiError,
    api_error_handler,
    infrastructure_error_handler,
    request_validation_error_handler,
)
from app.core.i18n import resolve_locale
from app.core.rate_limits import IP_LIMITS, RateLimiter, client_ip_limit
from app.notifications.push import push_credentials, run_push_delivery
from app.photos.storage import (
    PhotoStorage,
    S3PhotoStorage,
    SignedUrlCache,
    UnconfiguredPhotoStorage,
)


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
    app.state.settings = resolved_settings
    app.state.database = resolved_database
    app.state.cache = resolved_cache
    app.state.rate_limiter = limiter
    app.state.token_service = TokenService(resolved_settings, resolved_refresh_store)
    app.state.kakao_client = resolved_kakao_client
    app.state.apple_client = resolved_apple_client
    app.state.photo_storage = resolved_photo_storage
    app.state.image_url_cache = SignedUrlCache(
        reuse_seconds=resolved_settings.photo_signed_url_reuse_seconds
    )
    app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RedisError, infrastructure_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(SQLAlchemyError, infrastructure_error_handler)  # type: ignore[arg-type]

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

    app.include_router(system.router)
    app.include_router(admin.router)
    app.include_router(auth.router)
    app.include_router(users.router)
    app.include_router(home.router)
    app.include_router(photos.router)
    app.include_router(worker_jobs.router)
    app.include_router(moments.router)
    app.include_router(matches.router)
    app.include_router(reports.router)
    app.include_router(moderation.router)
    app.include_router(blocks.router)
    app.include_router(notifications.router)
    app.include_router(postcards.router)

    return app


app = create_app()
