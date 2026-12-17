"""온보딩, 프로필, 회원 탈퇴."""

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, UploadFile, status

from app.api.common import authenticated_user_id
from app.api.dependencies import get_token_service, get_user_repository, require_access_token
from app.auth.tokens import TokenClaims, TokenService
from app.core.errors import ApiError
from app.db.repositories import UserRepository
from app.schemas import ApiResponse, LoginProviderData, UserProfile, UserStats, WithdrawRequest
from app.users.nickname import (
    NICKNAME_MAX_LENGTH,
    NICKNAME_MIN_LENGTH,
    NICKNAME_RULE_DESCRIPTION,
    nickname_characters_allowed,
    normalize_nickname,
)

router = APIRouter()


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


@router.post(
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


@router.get(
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


@router.get(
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


@router.patch(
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


@router.delete(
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

