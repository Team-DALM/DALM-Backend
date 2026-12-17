from datetime import date as Date
from datetime import datetime
from enum import StrEnum
from typing import Any, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.i18n import rejection_message

AI_TEXT_LOCALE_NOTE = (
    "Accept-Language가 en·ja이고 그 언어 문구가 저장돼 있으면 그 언어로, 없으면 한국어 원문으로 준다"
)

T = TypeVar("T")


class ApiResponse(BaseModel, Generic[T]):
    """API 공통 성공 응답."""

    data: T = Field(description="요청 결과 데이터")
    error: None = Field(default=None, description="성공 응답에서는 항상 null")


class KakaoLoginRequest(BaseModel):
    """카카오 로그인 요청."""

    access_token: str = Field(
        min_length=1,
        description="Flutter 카카오 SDK에서 발급받은 카카오 Access Token",
        examples=["kakao-access-token"],
    )


class AppleLoginRequest(BaseModel):
    """Apple 로그인 요청."""

    identity_token: str = Field(
        min_length=1,
        description="Apple 로그인에서 발급받은 Identity Token",
        examples=["apple-identity-token"],
    )


class RefreshTokenRequest(BaseModel):
    """토큰 재발급 또는 로그아웃 요청."""

    refresh_token: str = Field(
        min_length=1,
        description="DALM 로그인 또는 토큰 재발급 응답으로 받은 Refresh Token",
    )


class TokenPair(BaseModel):
    """DALM 서비스 인증 토큰 묶음."""

    access_token: str = Field(description="보호 API 호출에 사용하는 JWT Access Token")
    refresh_token: str = Field(description="서비스 토큰 재발급에 사용하는 Refresh Token")
    token_type: Literal["Bearer"] = Field(
        default="Bearer",
        description="Authorization 헤더에 사용하는 인증 방식",
    )
    expires_in: int = Field(description="Access Token 만료까지 남은 시간(초)")


class AuthUser(BaseModel):
    """로그인한 사용자 정보."""

    id: UUID = Field(description="사용자 고유 ID")
    nickname: str | None = Field(description="사용자 닉네임. 미설정 시 null")
    status: str = Field(description="사용자 계정 상태")


class AuthData(BaseModel):
    """로그인 결과."""

    is_new_user: bool = Field(description="이번 로그인에서 새로 가입한 사용자인지 여부")
    onboarding_required: bool = Field(description="약관 동의와 프로필 설정이 필요한지 여부")
    tokens: TokenPair = Field(description="DALM 서비스 인증 토큰")
    user: AuthUser = Field(description="로그인한 사용자 정보")


class UserStats(BaseModel):
    """사용자 활동 통계."""

    photo_count: int = Field(ge=0, description="등록한 전체 사진 수")
    match_count: int = Field(ge=0, description="성사된 전체 매칭 수")
    received_postcard_count: int = Field(default=0, ge=0, description="받은 엽서함에 표시되는 전체 엽서 수")


class DailySignups(BaseModel):
    date: Date = Field(description="한국 기준 가입일")
    count: int = Field(ge=0, description="신규 가입자 수")


class UserCount(BaseModel):
    daily: list[DailySignups] = Field(description="한국 시간 기준 오늘까지 14일간 신규 가입")
    photos: int = Field(ge=0, description="누적 사진 업로드 건수")
    photos_today: int = Field(ge=0, description="오늘 사진 업로드 건수")
    matches: int = Field(ge=0, description="누적 매칭 건수")
    matches_today: int = Field(ge=0, description="오늘 매칭 건수")
    postcards: int = Field(ge=0, description="누적 엽서 발송 건수")
    postcards_today: int = Field(ge=0, description="오늘 엽서 발송 건수")
    total: int = Field(ge=0, description="탈퇴 계정을 포함한 전체 가입 계정 수")
    active: int = Field(ge=0, description="활성 계정 수")
    restricted: int = Field(ge=0, description="제한 계정 수")
    withdrawn: int = Field(ge=0, description="탈퇴 계정 수")


class UserProfile(BaseModel):
    """사용자 프로필."""

    id: UUID = Field(description="사용자 고유 ID")
    nickname: str = Field(description="사용자 닉네임")
    profile_image_url: str | None = Field(default=None, description="프로필 이미지 URL")
    bio: str | None = Field(default=None, description="사용자 한 줄 소개")
    status: str = Field(description="사용자 계정 상태")
    stats: UserStats = Field(description="사용자 활동 통계")
    created_at: datetime = Field(description="사용자 가입 시각")


class LoginProviderData(BaseModel):
    provider: Literal["KAKAO", "APPLE"] = Field(description="계정에 연결된 소셜 로그인 제공자")


class WithdrawRequest(BaseModel):
    """회원 탈퇴 확인 요청."""

    confirmation: Literal[True] = Field(description="회원 탈퇴 확인 값. 반드시 true")


class HomeState(StrEnum):
    """홈 화면 표시 상태."""

    EMPTY = "EMPTY"
    TODAY_AVAILABLE_WITH_HISTORY = "TODAY_AVAILABLE_WITH_HISTORY"
    TODAY_SEARCHING = "TODAY_SEARCHING"
    PREVIOUS_MATCHED = "PREVIOUS_MATCHED"
    TODAY_MATCHED = "TODAY_MATCHED"


class HomePhotoSummary(BaseModel):
    """홈 화면에 표시할 사진 요약."""

    id: UUID = Field(description="사진 고유 ID")
    image_url: str = Field(description="사진 이미지 URL")
    captured_at: datetime = Field(description="사진 촬영 시각")
    search_day: int = Field(description="매칭 탐색 진행 일수", ge=1, le=7)
    search_candidate_count: int | None = Field(default=None, ge=0, description="최근 탐색 실행에서 비교한 후보 수")


class HomeMatchSummary(BaseModel):
    """홈 화면에 표시할 새 매칭 요약."""

    id: UUID = Field(description="매칭 고유 ID")
    photo_id: UUID = Field(description="내 사진 고유 ID")
    photo_image_url: str = Field(description="매칭된 상대 사진 이미지 URL")
    matched_at: datetime = Field(description="매칭 성사 시각")
    distance_km: float | None = Field(
        default=None,
        description="상대와의 거리(km). 알 수 없으면 null",
        ge=0,
    )


class HomeData(BaseModel):
    """홈 화면 구성에 필요한 상태 데이터."""

    date: Date = Field(description="한국 시간 기준 오늘 날짜")
    state: HomeState = Field(description="프론트 화면 분기에 사용하는 홈 상태")
    can_upload_today: bool = Field(description="오늘 새 사진을 등록할 수 있는지 여부")
    today_photo: HomePhotoSummary | None = Field(
        default=None,
        description="오늘 등록한 사진. 없으면 null",
    )
    searching_photos: list[HomePhotoSummary] = Field(
        default_factory=list,
        description="현재 매칭을 탐색 중인 사진 목록",
    )
    new_match: HomeMatchSummary | None = Field(
        default=None,
        description="새로 확인할 매칭. 없으면 null",
    )


class PhotoRejection(BaseModel):
    """사진 검증 거절 사유."""

    code: str = Field(description="프론트 분기 처리용 거절 코드")
    message: str = Field(description="사용자에게 표시할 거절 사유. Accept-Language(ko·en·ja) 언어로 준다")

    @classmethod
    def from_photo_status(
        cls, status: str, code: str | None, message: str | None, locale: str = "ko"
    ) -> "PhotoRejection | None":
        if status != "REJECTED":
            return None
        # Older timeout/worker failures stored a message without a code.
        return cls(
            code=code or "VALIDATION_FAILED",
            message=rejection_message(code or "VALIDATION_FAILED", message, locale),
        )


class CreatePhotoData(BaseModel):
    """사진 등록 및 비동기 검사 접수 결과."""

    photo_id: UUID = Field(description="등록된 사진 고유 ID")
    status: Literal["VALIDATING", "SEARCHING"] = Field(description="등록 직후 사진 처리 상태. mock 즉시 검증 모드에서는 SEARCHING")
    registered_at: datetime = Field(description="사진 등록 시각")


class PhotoValidationResultRequest(BaseModel):
    """AI 사진 검증 서비스가 전달하는 최종 결과."""

    status: Literal["PASSED", "REJECTED"] = Field(description="사진 검증 최종 결과")
    scores: dict[str, float] | None = Field(default=None, description="항목별 검증 점수")
    rejection_code: Literal[
        "TOO_BLURRY",
        "TOO_DARK",
        "SCREENSHOT",
        "TEXT_DOMINANT",
        "QR_OR_BARCODE",
        "SENSITIVE_INFORMATION",
        "SEXUAL_OR_VIOLENT",
        "ADVERTISEMENT",
        "DUPLICATE_PHOTO",
    ] | None = Field(default=None, description="사진 검증 거절 사유 코드")
    model_name: str = Field(min_length=1, max_length=100, description="검증 모델 이름")
    model_version: str = Field(min_length=1, max_length=50, description="검증 모델 버전")
    processing_time_ms: int = Field(ge=0, description="검증 처리 시간(밀리초)")
    worker_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="작업을 선점한 워커 식별자",
    )

    @model_validator(mode="after")
    def validate_result(self) -> "PhotoValidationResultRequest":
        if self.status == "REJECTED" and self.rejection_code is None:
            raise ValueError("REJECTED 결과에는 rejection_code가 필요합니다.")
        if self.status == "PASSED" and self.rejection_code is not None:
            raise ValueError("PASSED 결과에는 rejection_code를 지정할 수 없습니다.")
        if self.scores and any(not 0 <= score <= 1 for score in self.scores.values()):
            raise ValueError("scores 값은 0 이상 1 이하여야 합니다.")
        return self


class PhotoValidationResultData(BaseModel):
    job_id: UUID = Field(description="사진 검증 작업 고유 ID")
    photo_id: UUID = Field(description="검증된 사진 고유 ID")
    status: Literal["PASSED", "REJECTED"] = Field(description="반영된 검증 결과")
    photo_status: Literal["SEARCHING", "REJECTED"] = Field(description="변경된 사진 상태")
    completed_at: datetime = Field(description="검증 결과 반영 시각")


class PhotoValidationClaimRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=100, description="작업을 실행할 워커 식별자")


class PhotoValidationJobData(BaseModel):
    job_id: UUID = Field(description="사진 검증 작업 고유 ID")
    photo_id: UUID = Field(description="검증할 사진 고유 ID")
    storage_key: str = Field(description="비공개 저장소 객체 키")
    image_url: str = Field(description="짧게 유효한 사진 다운로드 URL")
    checks: list[str] = Field(description="AI 워커가 수행할 검증 항목")
    attempt: int = Field(ge=1, description="현재 검증 시도 횟수")


class PhotoValidationClaimData(BaseModel):
    job: PhotoValidationJobData | None = Field(
        default=None, description="선점한 작업이며 대기 작업이 없으면 null"
    )


class PhotoValidationFailureRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=100, description="작업을 선점한 워커 식별자")
    error_code: str = Field(min_length=1, max_length=50, description="AI 처리 오류 코드")
    error_message: str | None = Field(
        default=None, max_length=500, description="운영 확인용 오류 설명"
    )
    retryable: bool = Field(description="자동 재시도 가능한 오류인지 여부")


class PhotoValidationFailureData(BaseModel):
    job_id: UUID = Field(description="사진 검증 작업 고유 ID")
    status: Literal["PENDING", "FAILED"] = Field(description="오류 반영 후 작업 상태")
    attempt_count: int = Field(ge=1, description="누적 실행 시도 횟수")
    next_attempt_at: datetime | None = Field(
        default=None, description="다음 자동 재시도 가능 시각"
    )


class TodayPhoto(BaseModel):
    """오늘 등록한 사진과 처리 상태."""

    id: UUID = Field(description="사진 고유 ID")
    status: str = Field(description="사진 처리 상태")
    image_url: str = Field(description="내 사진 이미지 URL")
    ai_title: str | None = Field(
        default=None, description=f"AI가 생성한 사진 제목. {AI_TEXT_LOCALE_NOTE}"
    )
    registered_at: datetime = Field(description="사진 등록 시각")
    search_expires_at: datetime | None = Field(
        default=None,
        description="매칭 탐색 종료 예정 시각",
    )
    remaining_days: int | None = Field(
        default=None,
        description="매칭 탐색 종료까지 남은 일수",
        ge=0,
        le=7,
    )
    rejection: PhotoRejection | None = Field(
        default=None,
        description="사진이 거절된 경우의 사유",
    )
    match_id: UUID | None = Field(
        default=None,
        description="성사된 매칭 고유 ID",
    )
    partner_image_url: str | None = Field(
        default=None,
        description="매칭된 상대 사진 이미지 URL",
    )
    matched_at: datetime | None = Field(
        default=None,
        description="매칭 성사 시각",
    )
    distance_km: int | None = Field(default=None, ge=0, description="양쪽이 공유한 대략적 위치 간 거리")
    search_candidate_count: int | None = Field(default=None, ge=0, description="최근 탐색 실행에서 비교한 후보 수")



class TodayPhotoWithMatchStatus(TodayPhoto):
    match_viewed_at: datetime | None = Field(
        default=None,
        description="요청 사용자가 이 매칭을 처음 확인한 시각. 미확인 또는 조회 가능한 매칭이 없으면 null",
        examples=["2026-12-09T03:15:00Z", None],
    )


class TodayPhotoData(BaseModel):
    """오늘의 사진 조회 결과."""

    can_register: bool = Field(description="오늘 사진을 등록할 수 있는지 여부")
    photo: TodayPhotoWithMatchStatus | None = Field(description="오늘 등록한 사진. 없으면 null")


class MomentPhoto(BaseModel):
    """상태별 순간 사진."""

    photo_id: UUID = Field(description="사진 고유 ID")
    image_url: str = Field(description="사진 이미지 URL")
    ai_title: str | None = Field(
        default=None, description=f"AI가 생성한 사진 제목. {AI_TEXT_LOCALE_NOTE}"
    )
    search_candidate_count: int | None = Field(default=None, ge=0, description="최근 탐색 실행에서 비교한 후보 수")
    status: str = Field(description="사진 처리 상태")
    registered_at: datetime = Field(description="사진 등록 시각")
    search_expires_at: datetime | None = Field(
        default=None,
        description="매칭 탐색 종료 예정 시각",
    )
    remaining_days: int | None = Field(
        default=None,
        description="매칭 탐색 종료까지 남은 일수",
        ge=0,
        le=7,
    )
    match_id: UUID | None = Field(default=None, description="성사된 매칭 고유 ID")
    matched_at: datetime | None = Field(default=None, description="매칭 성사 시각")
    hidden: bool = Field(default=False, description="내 순간 목록에서 숨김 처리되었는지 여부")
    postcard_permission: (
        Literal[
            "CAN_SEND",
            "WAITING_FOR_FIRST",
            "WAITING_FOR_REPLY",
            "BLOCKED",
        ]
        | None
    ) = Field(
        default=None,
        description="매칭 완료 순간의 엽서 발송 가능 상태. 매칭 전에는 null",
    )


class MomentListData(BaseModel):
    """상태별 순간 목록 조회 결과."""

    items: list[MomentPhoto] = Field(description="현재 페이지의 순간 목록")
    total_count: int = Field(ge=0, description="현재 목록 필터에 해당하는 전체 순간 수")
    searching_count: int = Field(ge=0, description="전체 탐색 중 순간 수")
    matched_count: int = Field(ge=0, description="전체 발견(매칭 완료) 순간 수")
    expired_count: int = Field(ge=0, description="전체 지나간(탐색 만료) 순간 수")
    hidden_count: int = Field(ge=0, description="전체 숨긴 순간 수")
    next_cursor: str | None = Field(description="다음 페이지 조회용 커서. 없으면 null")
    has_next: bool = Field(description="다음 페이지 존재 여부")


class PeakRegistrationTimeRange(BaseModel):
    start_time: str = Field(description="시작 시각 (HH:MM, 포함)")
    end_time: str = Field(description="종료 시각 (HH:MM, 미포함). 자정은 24:00")


class MonthlyMomentSummaryData(BaseModel):
    month: str = Field(description="조회 월 (YYYY-MM)")
    summary_text: str | None = Field(
        description="AI 이미지 태그로 서버가 조립한 월별 요약 문장. Accept-Language(ko·en·ja) 언어로 준다"
    )
    photo_count: int = Field(ge=0, description="해당 월에 등록하고 검증을 통과한 사진 수")
    matched_count: int = Field(ge=0, description="해당 월에 등록한 사진 중 숨기지 않은 발견 순간 수")
    received_postcard_count: int = Field(ge=0, description="해당 월에 받은 엽서함에 도착한 엽서 수")
    analyzed_photo_count: int = Field(ge=0, description="분류 태그가 있는 사진 수")
    registration_hours: dict[int, int] = Field(description="한국 시간 기준 시간대별 사진 등록 수")
    peak_registration_time_range: PeakRegistrationTimeRange | None = Field(
        description="한국 시간 기준 등록 수가 가장 많은 3시간 구간. 동률이면 가장 이른 구간, 사진이 없으면 null"
    )
    feature_counts: dict[str, dict[str, int]] = Field(
        description="이미지 특징별 태그 등장 사진 수. 태그 키는 언어와 상관없이 항상 한국어 단어"
    )
    feature_percentages: dict[str, dict[str, int]] = Field(
        description="이미지 특징별 태그가 등장한 사진의 비율 (같은 특징에 태그가 있는 사진 기준, 0~100)"
    )
    feature_labels: dict[str, dict[str, str]] = Field(
        default_factory=dict,
        description=(
            "feature_counts와 같은 {갈래: {한국어 태그: 표시 이름}}. 표시 이름은 Accept-Language(ko·en·ja) "
            "언어이고, 번역이 없으면 한국어 태그를 그대로 준다"
        ),
        examples=[{"mood": {"차분한": "calm"}, "scene": {"골목": "alley"}}],
    )


class UnviewedMatch(BaseModel):
    """아직 확인하지 않은 매칭."""

    match_id: UUID = Field(description="매칭 고유 ID")
    my_photo_id: UUID = Field(description="매칭에 사용된 내 사진 고유 ID")
    my_image_url: str = Field(description="내 사진 이미지 URL")
    partner_image_url: str = Field(description="매칭된 상대 사진 이미지 URL")
    ai_title: str | None = Field(
        default=None,
        description=f"AI가 생성한 매칭 제목(매칭 설명 문장과 같은 값). {AI_TEXT_LOCALE_NOTE}",
    )
    matched_at: datetime = Field(description="매칭 성사 시각")
    distance_km: int | None = Field(default=None, ge=0, description="양쪽이 공유한 대략적 위치 간 거리")



class UnviewedMatchData(BaseModel):
    """확인하지 않은 다음 매칭 조회 결과."""

    match: UnviewedMatch | None = Field(description="다음 미확인 매칭. 없으면 null")
    unviewed_match_count: int = Field(
        description="전체 미확인 매칭 개수",
        ge=0,
    )


class ViewedMatchData(BaseModel):
    """매칭 확인 처리 결과."""

    match_id: UUID = Field(description="확인 처리한 매칭 고유 ID")
    viewed_at: datetime = Field(description="매칭을 확인한 시각")


class MatchedPhoto(BaseModel):
    """매칭에 참여한 사진."""

    id: UUID = Field(description="사진 고유 ID")
    image_url: str = Field(description="사진 이미지 URL")
    registered_at: datetime = Field(description="사진 등록 시각")
    deleted: bool = Field(default=False, description="사진 삭제 여부")


class MatchPartner(BaseModel):
    """매칭 상대 사용자 정보."""

    id: UUID = Field(description="상대 사용자 고유 ID")
    nickname: str = Field(description="상대 사용자 닉네임")
    profile_image_url: str | None = Field(default=None, description="상대 프로필 이미지 URL")


class CreateReportRequest(BaseModel):
    """콘텐츠 또는 사용자 신고 요청."""

    target_type: Literal["PHOTO", "POSTCARD", "USER"] = Field(description="신고 대상 유형")
    target_id: UUID = Field(description="신고 대상 고유 ID")
    reason_code: Literal[
        "INAPPROPRIATE_PHOTO",
        "SEXUAL_OR_VIOLENT",
        "HATE_OR_DISCRIMINATION",
        "PERSONAL_INFORMATION",
        "ADVERTISEMENT",
        "OFFENSIVE_POSTCARD",
        "STOLEN_PHOTO",
        "NOT_A_PHOTO",
        "OTHER",
    ] = Field(description="신고 사유 코드")
    detail: str | None = Field(
        default=None,
        max_length=1000,
        description="신고 사유 상세 내용. 최대 1,000자",
    )


class ReportData(BaseModel):
    """접수된 신고 정보."""

    id: UUID = Field(description="신고 고유 ID")
    target_type: str = Field(description="신고 대상 유형")
    target_id: UUID = Field(description="신고 대상 고유 ID")
    reason_code: str = Field(description="신고 사유 코드")
    status: str = Field(description="신고 처리 상태")
    created_at: datetime = Field(description="신고 접수 시각")


class ReportTimelineEvent(BaseModel):
    status: str = Field(description="신고 처리 단계")
    occurred_at: datetime = Field(description="처리 단계 변경 시각")


class UpdateReportStatusRequest(BaseModel):
    status: Literal["REVIEWING", "RESOLVED", "REJECTED"] = Field(description="변경할 신고 상태")


class ModerationActionRequest(BaseModel):
    action: Literal["RESTRICT_CONTENT", "RESTRICT_USER"] = Field(description="신고 대상 제재 유형")


class PhotoAnalysisProgress(BaseModel):
    validation_status: Literal["PENDING", "PROCESSING", "PASSED", "REJECTED", "FAILED"] | None = Field(
        description="사진 검증 작업 상태. 기록이 없으면 null"
    )
    embedding_status: Literal["PENDING", "PROCESSING", "COMPLETED", "FAILED"] | None = Field(
        description="장면 특징 추출 작업 상태. 기록이 없으면 null"
    )
    progress_percent: Literal[0, 50, 100] | None = Field(
        description="검증과 특징 추출의 완료 단계를 반영한 진행률. 작업 기록이 없으면 null"
    )


class ReportDetailData(ReportData):
    detail: str | None = Field(description="신고자가 입력한 상세 사유")
    timeline: list[ReportTimelineEvent] = Field(description="시간순 신고 처리 단계")


class ReportListData(BaseModel):
    items: list[ReportData] = Field(description="내가 접수한 신고 목록")
    total_count: int = Field(ge=0, description="내가 접수한 전체 신고 수")
    next_cursor: str | None = Field(description="다음 페이지 커서")
    has_next: bool = Field(description="다음 페이지 존재 여부")


class PublicUser(BaseModel):
    """외부에 공개되는 사용자 요약 정보."""

    id: UUID = Field(description="사용자 고유 ID")
    nickname: str = Field(description="사용자 닉네임")
    profile_image_url: str | None = Field(default=None, description="프로필 이미지 URL")


class MatchDetailData(BaseModel):
    """매칭 상세 정보."""

    id: UUID = Field(description="매칭 고유 ID")
    my_photo: MatchedPhoto = Field(description="매칭에 참여한 내 사진")
    partner_photo: MatchedPhoto = Field(description="매칭된 상대 사진")
    partner: MatchPartner | None = Field(description="매칭 상대 정보. 탈퇴한 경우 null")
    explanation: str = Field(description=f"두 사진이 매칭된 이유. {AI_TEXT_LOCALE_NOTE}")
    similarity_scores: dict[str, float] | None = Field(
        default=None, description="매칭 당시 특징별 유사도와 저장된 종합 점수(overall) (0~1)"
    )
    matched_at: datetime = Field(description="매칭 성사 시각")
    hidden: bool = Field(description="내 순간 목록에서 숨김 처리되었는지 여부")
    postcard_permission: Literal[
        "CAN_SEND",
        "WAITING_FOR_FIRST",
        "WAITING_FOR_REPLY",
        "BLOCKED",
    ] = Field(description="현재 사용자의 엽서 발송 가능 상태")
    distance_km: int | None = Field(default=None, ge=0, description="양쪽이 공유한 대략적 위치 간 거리")
    partner_language: Literal["ko", "en", "ja"] | None = Field(
        default=None,
        description="상대가 가장 최근에 쓴 기기의 언어. 엽서가 그 언어로 번역돼 전해짐. 기기가 없으면 null",
    )



class MatchRating(StrEnum):
    LIKE = "LIKE"
    SOMEWHAT_SIMILAR = "SOMEWHAT_SIMILAR"
    UNSURE = "UNSURE"
    DISLIKE = "DISLIKE"


class MatchRatingRequest(BaseModel):
    rating: MatchRating = Field(description="매칭 유사도 평가 (매우 유사, 조금 유사, 잘 모르겠음, 전혀 유사하지 않음)")


class MatchRatingData(MatchRatingRequest):
    match_id: UUID = Field(description="평가한 매칭의 고유 ID")


class MatchVisibilityRequest(BaseModel):
    """매칭 숨김 상태 변경 요청."""

    hidden: bool = Field(description="숨기려면 true, 다시 표시하려면 false")


class MatchVisibilityData(BaseModel):
    """변경된 매칭 숨김 상태."""

    match_id: UUID = Field(description="매칭 고유 ID")
    hidden: bool = Field(description="변경 후 숨김 여부")


class BlockedUser(BaseModel):
    """차단한 사용자 정보."""

    user: PublicUser = Field(description="차단한 사용자 요약")
    blocked_at: datetime = Field(description="차단한 시각")


class BlockedUserListData(BaseModel):
    """차단 사용자 목록 조회 결과."""

    items: list[BlockedUser] = Field(description="현재 페이지의 차단 사용자 목록")
    total_count: int = Field(ge=0, description="전체 차단 사용자 수")
    next_cursor: str | None = Field(description="다음 페이지 조회용 커서. 없으면 null")
    has_next: bool = Field(description="다음 페이지 존재 여부")


class NotificationData(BaseModel):
    """사용자 알림 정보."""

    id: UUID = Field(description="알림 고유 ID")
    type: str = Field(description="알림 유형")
    title: str = Field(description="알림 제목")
    message: str = Field(description="알림 본문")
    target_type: str | None = Field(default=None, description="연결된 대상 유형")
    target_id: UUID | None = Field(default=None, description="연결된 대상 고유 ID")
    is_read: bool = Field(description="읽음 여부")
    created_at: datetime = Field(description="알림 생성 시각")


class NotificationListItemData(NotificationData):
    """목록에 표시할 알림과 장면 사진."""

    my_image_url: str | None = Field(description="내 장면 사진 URL. 없으면 null")
    partner_image_url: str | None = Field(description="상대 장면 사진 URL. 없으면 null")


class NotificationListData(BaseModel):
    """알림 목록 조회 결과."""

    items: list[NotificationListItemData] = Field(description="현재 페이지의 알림 목록")
    unread_count: int = Field(ge=0, description="전체 읽지 않은 알림 개수")
    next_cursor: str | None = Field(description="다음 페이지 조회용 커서. 없으면 null")
    has_next: bool = Field(description="다음 페이지 존재 여부")


class SendPostcardRequest(BaseModel):
    """엽서 발송 요청."""

    content: str = Field(
        min_length=1,
        max_length=200,
        description="엽서 본문. 공백 제거 후 1~200자. 욕설·비속어는 발송할 수 없음",
    )


class PostcardUser(BaseModel):
    """엽서 발신자 또는 수신자 정보."""

    id: UUID = Field(description="사용자 고유 ID")
    nickname: str = Field(description="사용자 닉네임")
    profile_image_url: str | None = Field(default=None, description="프로필 이미지 URL")


class PostcardData(BaseModel):
    """엽서 상세 정보."""

    id: UUID = Field(description="엽서 고유 ID")
    match_id: UUID = Field(description="엽서가 연결된 매칭 고유 ID")
    sender: PostcardUser = Field(description="엽서 발신자")
    receiver: PostcardUser = Field(description="엽서 수신자")
    content: str = Field(description="엽서 본문. 번역과 관계없이 언제나 보낸 사람이 쓴 원문")
    is_read: bool = Field(description="수신자의 읽음 여부")
    read_at: datetime | None = Field(description="수신자가 읽은 시각. 읽지 않았으면 null")
    sent_at: datetime = Field(description="엽서 발송 시각")
    moment_thumbnail_url: str = Field(description="매칭된 내 순간 썸네일 URL")
    source_language: Literal["ko", "en", "ja"] | None = Field(
        default=None,
        description="원문 언어. AI 판정 전에는 보낼 때의 요청 언어, 둘 다 없는 옛 엽서는 null",
    )
    translated_content: str | None = Field(
        default=None,
        description=(
            "요청 언어(Accept-Language)로 된 번역. 받는 사람에게만 주며, 번역이 필요 없거나 "
            "아직 없거나 실패면 null"
        ),
    )
    translation_status: Literal["NOT_NEEDED", "PENDING", "COMPLETED", "FAILED"] = Field(
        default="NOT_NEEDED",
        description=(
            "NOT_NEEDED: 보낸 사람이 조회했거나 요청 언어가 원문 언어와 같음. "
            "PENDING: 번역 대기·진행 중(몇 초 뒤 상세를 다시 조회). COMPLETED: translated_content 있음. "
            "FAILED: 번역 실패 또는 그 언어 번역만 검사에서 빠짐"
        ),
    )


class PostcardVisibilityRequest(BaseModel):
    hidden: bool = Field(description="숨기려면 true, 다시 표시하려면 false")


class PostcardVisibilityData(PostcardVisibilityRequest):
    postcard_id: UUID = Field(description="엽서 고유 ID")


class PostcardListData(BaseModel):
    """엽서 보관함 목록 조회 결과."""

    items: list[PostcardData] = Field(description="현재 페이지의 엽서 목록")
    total_count: int = Field(ge=0, description="요청한 엽서함과 숨김 조건에 해당하는 전체 엽서 수")
    next_cursor: str | None = Field(description="다음 페이지 조회용 커서. 없으면 null")
    has_next: bool = Field(description="다음 페이지 존재 여부")


class DeviceTokenRemovalRequest(BaseModel):
    """기기 푸시 토큰 해제 요청."""

    token: str = Field(min_length=1, max_length=512, description="FCM 기기 등록 토큰")


class DeviceTokenRequest(DeviceTokenRemovalRequest):
    """푸시 알림 기기 토큰 등록 요청."""

    # 앱 버전마다 보내는 필드가 다를 수 있어 모르는 필드는 거부하지 않고 무시한다.
    model_config = ConfigDict(extra="ignore")

    platform: Literal["IOS", "ANDROID"] = Field(description="기기 운영체제")
    locale: str | None = Field(
        default=None,
        max_length=35,
        description=(
            "이 기기로 보낼 푸시 알림 언어(ko, en, ja). 앱의 화면 언어를 보낸다. "
            "생략하면 요청의 Accept-Language로 정하고, 그것도 없으면 ko. "
            "그 밖의 값은 ko로 저장한다. 같은 토큰을 다시 보내면 언어와 platform만 갱신한다"
        ),
        json_schema_extra={"examples": ["ko", "en", "ja"]},
    )


class NotificationSettingsData(BaseModel):
    """알림 유형별 수신 설정."""

    validation_enabled: bool = Field(description="사진 검증 결과 알림 수신 여부")
    match_enabled: bool = Field(description="매칭 성사 알림 수신 여부")
    postcard_enabled: bool = Field(description="엽서 수신 알림 수신 여부")
    search_expired_enabled: bool = Field(description="매칭 탐색 만료 알림 수신 여부")
    system_enabled: bool = Field(description="서비스 공지 알림 수신 여부")
    reminder_time: str | None = Field(
        default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$", description="한국 시간 기준 기록 알림 시각. null이면 끔"
    )
    quiet_start: str | None = Field(
        default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$", description="한국 시간 기준 방해 금지 시작 시각"
    )
    quiet_end: str | None = Field(
        default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$", description="한국 시간 기준 방해 금지 종료 시각"
    )



class UpdateNotificationSettingsRequest(BaseModel):
    """알림 유형별 수신 설정 변경 요청."""

    validation_enabled: bool | None = Field(
        default=None, description="사진 검증 결과 알림 수신 여부"
    )
    match_enabled: bool | None = Field(default=None, description="매칭 성사 알림 수신 여부")
    postcard_enabled: bool | None = Field(default=None, description="엽서 수신 알림 수신 여부")
    search_expired_enabled: bool | None = Field(
        default=None,
        description="매칭 탐색 만료 알림 수신 여부",
    )
    system_enabled: bool | None = Field(default=None, description="서비스 공지 알림 수신 여부")
    reminder_time: str | None = Field(
        default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$", description="한국 시간 기준 기록 알림 시각. null이면 끔"
    )
    quiet_start: str | None = Field(
        default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$", description="한국 시간 기준 방해 금지 시작 시각"
    )
    quiet_end: str | None = Field(
        default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$", description="한국 시간 기준 방해 금지 종료 시각"
    )



class PhotoEmbeddingResultRequest(BaseModel):
    ai_title: str | None = Field(default=None, max_length=100, description="AI가 생성한 사진 제목")
    worker_id: str = Field(min_length=1, max_length=100, description="작업자 식별자")
    scene: list[float] = Field(min_length=1, description="장면 임베딩")
    object_action: list[float] = Field(min_length=1, description="객체·행동 임베딩")
    composition: list[float] = Field(min_length=1, description="구도 임베딩")
    color: list[float] = Field(min_length=1, description="색감 임베딩")
    mood: list[float] = Field(min_length=1, description="분위기 임베딩")
    labels: dict[str, list[str]] = Field(default_factory=dict, description="설명용 특징 라벨")
    ai_title_translations: dict[str, Any] | None = Field(
        default=None,
        description=(
            "ai_title의 언어별 문구 {\"en\": ..., \"ja\": ...}. 선택. en·ja 외 키, 빈 문자열, "
            "100자 초과 값은 무시한다. ai_title(한국어 원문)과 함께 보낸다"
        ),
        examples=[{"en": "Alley in the Afterglow", "ja": "夕焼けがにじむ路地"}],
    )
    model_name: str = Field(min_length=1, max_length=100, description="임베딩 모델 이름")
    model_version: str = Field(min_length=1, max_length=50, description="임베딩 모델 버전")


class PostcardTranslationResultRequest(BaseModel):
    """AI 워커가 돌려주는 엽서 번역. 원문 언어 판정과 원문 언어를 뺀 언어별 번역."""

    worker_id: str = Field(min_length=1, max_length=100, description="작업을 선점한 워커 식별자")
    source_language: Literal["ko", "en", "ja"] = Field(
        description="AI가 판정한 원문 언어. ko·en·ja가 아니면 422(워커는 failure로 보고)"
    )
    translations: dict[str, Any] | None = Field(
        default=None,
        description=(
            "언어별 번역 {\"en\": ..., \"ja\": ...}. 원문 언어 키, ko·en·ja 외 키, 빈 문자열, "
            "800자 초과 값, 욕설이 걸린 한국어 번역은 버린다. 남은 번역이 없어도 완료로 처리한다"
        ),
    )
    llm_model: str | None = Field(default=None, max_length=100, description="번역한 LLM 모델")
    model_name: str = Field(min_length=1, max_length=100, description="번역 모델 이름")
    model_version: str = Field(min_length=1, max_length=50, description="번역 모델 버전")


class MatchExplanationResultRequest(BaseModel):
    """AI 워커가 돌려주는 매칭 설명 문장. source가 VLM일 때만 matches.explanation을 바꾼다."""

    worker_id: str = Field(min_length=1, max_length=100, description="작업을 선점한 워커 식별자")
    explanation: str = Field(min_length=1, max_length=200, description="닮은 이유 문장")
    explanation_translations: dict[str, Any] | None = Field(
        default=None,
        description=(
            "explanation의 언어별 문구 {\"en\": ..., \"ja\": ...}. 선택. en·ja 외 키, 빈 문자열, "
            "200자 초과 값은 무시한다. source가 VLM일 때만 저장한다"
        ),
    )
    source: Literal["VLM", "TEMPLATE"] = Field(description="VLM이 쓴 문장인지, 템플릿 대체 문장인지")
    fallback_reason: str | None = Field(default=None, max_length=50, description="템플릿으로 대체한 이유")
    llm_model: str | None = Field(default=None, max_length=100, description="문장을 쓴 VLM 모델")
    model_name: str = Field(min_length=1, max_length=100, description="설명 모델 이름")
    model_version: str = Field(min_length=1, max_length=50, description="설명 모델 버전")
