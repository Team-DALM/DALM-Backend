"""카카오·Apple 로그인과 서비스 토큰."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status

from app.api.common import AccountLimit, rate_limit_response
from app.api.dependencies import get_auth_service, get_token_service, require_access_token
from app.auth.service import AuthService
from app.auth.tokens import TokenClaims, TokenService
from app.schemas import (
    ApiResponse,
    AppleLoginRequest,
    AuthData,
    KakaoLoginRequest,
    RefreshTokenRequest,
    TokenPair,
)

router = APIRouter()


@router.post(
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


@router.post(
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


@router.post(
    "/v1/auth/refresh",
    response_model=ApiResponse[TokenPair],
    tags=["Auth"],
    summary="서비스 토큰 재발급",
    description="Refresh Token을 검증하고 새로운 Access Token과 Refresh Token을 발급합니다.",
    responses={429: rate_limit_response},
)
async def refresh_token(
    limit_account: AccountLimit,
    request: RefreshTokenRequest,
    service: Annotated[TokenService, Depends(get_token_service)],
) -> ApiResponse[TokenPair]:
    if limit_account.enabled:
        claims = service.decode(request.refresh_token, "refresh")
        await limit_account("refresh", claims.subject, 30)
    return ApiResponse(data=await service.rotate(request.refresh_token))


@router.post(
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

