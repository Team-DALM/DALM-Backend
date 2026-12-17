"""AI 워커용 내부 작업 API(사진 검증·임베딩, 매칭 설명, 엽서 번역)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import AppSettings, InternalKeyVerifier
from app.api.dependencies import get_photo_storage, get_photo_validation_repository, get_session
from app.core.i18n import clean_translations
from app.db.repositories import PhotoValidationRepository
from app.matching.explanations import MatchExplanationJobRepository
from app.matching.jobs import PhotoEmbeddingJobRepository, orchestrate_match
from app.photos.embeddings import PhotoEmbeddingData
from app.photos.storage import PhotoStorage
from app.postcards.translations import PostcardTranslationJobRepository, clean_postcard_translations
from app.schemas import (
    ApiResponse,
    MatchExplanationResultRequest,
    PhotoEmbeddingResultRequest,
    PhotoValidationClaimData,
    PhotoValidationClaimRequest,
    PhotoValidationFailureData,
    PhotoValidationFailureRequest,
    PhotoValidationJobData,
    PhotoValidationResultData,
    PhotoValidationResultRequest,
    PostcardTranslationResultRequest,
)

router = APIRouter()


@router.post(
    "/internal/v1/photo-validations/{job_id}/result",
    response_model=ApiResponse[PhotoValidationResultData],
    tags=["Internal"],
    summary="사진 검증 결과 반영",
    description="내부 AI 검증 서비스의 최종 결과를 원자적으로 사진 상태에 반영합니다.",
)
async def apply_photo_validation_result(
    verify_internal_key: InternalKeyVerifier,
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


@router.post(
    "/internal/v1/photo-validations/claim",
    response_model=ApiResponse[PhotoValidationClaimData],
    tags=["Internal"],
    summary="사진 검증 작업 선점",
    description="대기 중이거나 실행 제한 시간을 넘긴 사진 검증 작업 하나를 선점합니다.",
)
async def claim_photo_validation(
    app_settings: AppSettings,
    verify_internal_key: InternalKeyVerifier,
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
        lease_seconds=app_settings.validation_lease_seconds,
    )
    if claimed is None:
        return ApiResponse(data=PhotoValidationClaimData(job=None))
    validation, photo = claimed
    image_url = await storage.signed_url(
        photo.storage_key,
        app_settings.photo_signed_url_ttl_seconds,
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


@router.post(
    "/internal/v1/photo-validations/{job_id}/failure",
    response_model=ApiResponse[PhotoValidationFailureData],
    tags=["Internal"],
    summary="사진 검증 실행 오류 반영",
    description="AI 실행 오류를 기록하고 재시도 또는 최종 실패 상태를 결정합니다.",
)
async def fail_photo_validation(
    app_settings: AppSettings,
    verify_internal_key: InternalKeyVerifier,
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
        max_attempts=app_settings.validation_max_attempts,
        retry_base_seconds=app_settings.validation_retry_base_seconds,
    )
    return ApiResponse(
        data=PhotoValidationFailureData(
            job_id=result.id,
            status=result.status,
            attempt_count=result.attempt_count,
            next_attempt_at=result.next_attempt_at,
        )
    )


@router.post(
    "/internal/v1/photo-embeddings/claim", tags=["Internal"],
    summary="사진 임베딩 작업 선점", description="대기 중인 임베딩 작업 하나를 선점합니다."
)
async def claim_photo_embedding(
    app_settings: AppSettings,
    verify_internal_key: InternalKeyVerifier,
    body: PhotoValidationClaimRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    storage: Annotated[PhotoStorage, Depends(get_photo_storage)],
    internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
):
    verify_internal_key(internal_key)
    claimed = await PhotoEmbeddingJobRepository(session).claim_next(
        worker_id=body.worker_id, lease_seconds=app_settings.validation_lease_seconds
    )
    if claimed is None:
        return ApiResponse(data={"job": None})
    job, photo = claimed
    return ApiResponse(data={"job": {
        "job_id": job.id, "photo_id": photo.id,
        "image_url": await storage.signed_url(
            photo.storage_key, app_settings.photo_signed_url_ttl_seconds
        ),
        "attempt": job.attempt_count,
    }})


@router.post(
    "/internal/v1/photo-embeddings/{job_id}/result", tags=["Internal"],
    summary="사진 임베딩 결과 반영",
    description="임베딩을 저장하고 후보 탐색과 자동 매칭을 실행합니다."
)
async def apply_photo_embedding_result(
    verify_internal_key: InternalKeyVerifier,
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


@router.post(
    "/internal/v1/photo-embeddings/{job_id}/failure", tags=["Internal"],
    summary="사진 임베딩 실패 반영", description="실패를 기록하고 재시도 여부를 결정합니다."
)
async def fail_photo_embedding(
    app_settings: AppSettings,
    verify_internal_key: InternalKeyVerifier,
    job_id: UUID,
    body: PhotoValidationFailureRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
):
    verify_internal_key(internal_key)
    job = await PhotoEmbeddingJobRepository(session).record_failure(
        job_id, **body.model_dump(), max_attempts=app_settings.validation_max_attempts,
        retry_base_seconds=app_settings.validation_retry_base_seconds,
    )
    return ApiResponse(data={"job_id": job.id, "status": job.status,
                             "attempt_count": job.attempt_count,
                             "next_attempt_at": job.next_attempt_at})


@router.post(
    "/internal/v1/match-explanations/claim", tags=["Internal"],
    summary="매칭 설명 작업 선점",
    description="확정된 매칭의 두 사진으로 닮은 이유 문장을 쓸 작업 하나를 선점합니다.",
)
async def claim_match_explanation(
    app_settings: AppSettings,
    verify_internal_key: InternalKeyVerifier,
    body: PhotoValidationClaimRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    storage: Annotated[PhotoStorage, Depends(get_photo_storage)],
    internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
):
    verify_internal_key(internal_key)
    claimed = await MatchExplanationJobRepository(session).claim_next(
        worker_id=body.worker_id, lease_seconds=app_settings.validation_lease_seconds
    )
    if claimed is None:
        return ApiResponse(data={"job": None})
    job, match, photos, labels = claimed
    ttl = app_settings.photo_signed_url_ttl_seconds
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


@router.post(
    "/internal/v1/match-explanations/{job_id}/result", tags=["Internal"],
    summary="매칭 설명 결과 반영",
    description="VLM 문장이면 매칭 설명을 바꾸고, 템플릿이면 기존 문장을 유지합니다.",
)
async def apply_match_explanation_result(
    verify_internal_key: InternalKeyVerifier,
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


@router.post(
    "/internal/v1/match-explanations/{job_id}/failure", tags=["Internal"],
    summary="매칭 설명 실패 반영", description="실패를 기록하고 재시도 여부를 결정합니다.",
)
async def fail_match_explanation(
    app_settings: AppSettings,
    verify_internal_key: InternalKeyVerifier,
    job_id: UUID,
    body: PhotoValidationFailureRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
):
    verify_internal_key(internal_key)
    job = await MatchExplanationJobRepository(session).record_failure(
        job_id, **body.model_dump(), max_attempts=app_settings.validation_max_attempts,
        retry_base_seconds=app_settings.validation_retry_base_seconds,
    )
    return ApiResponse(data={"job_id": job.id, "status": job.status,
                             "attempt_count": job.attempt_count,
                             "next_attempt_at": job.next_attempt_at})


@router.post(
    "/internal/v1/postcard-translations/claim", tags=["Internal"],
    summary="엽서 번역 작업 선점",
    description="받는 사람의 언어가 원문과 다른 엽서 하나를 세 언어로 번역할 작업을 선점합니다.",
)
async def claim_postcard_translation(
    app_settings: AppSettings,
    verify_internal_key: InternalKeyVerifier,
    body: PhotoValidationClaimRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
):
    verify_internal_key(internal_key)
    claimed = await PostcardTranslationJobRepository(session).claim_next(
        worker_id=body.worker_id, lease_seconds=app_settings.validation_lease_seconds
    )
    if claimed is None:
        return ApiResponse(data={"job": None})
    job, postcard = claimed
    return ApiResponse(data={"job": {
        "job_id": job.id, "postcard_id": postcard.id, "content": postcard.content,
        "sender_locale": postcard.sender_locale, "attempt": job.attempt_count,
    }})


@router.post(
    "/internal/v1/postcard-translations/{job_id}/result", tags=["Internal"],
    summary="엽서 번역 결과 반영",
    description=(
        "AI가 판정한 원문 언어와 언어별 번역을 저장합니다. 원문 언어 키·모르는 키·빈 문자열·"
        "800자 초과 값과 욕설이 걸린 한국어 번역은 버리고, 남은 번역이 없어도 완료로 처리합니다."
    ),
)
async def apply_postcard_translation_result(
    verify_internal_key: InternalKeyVerifier,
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


@router.post(
    "/internal/v1/postcard-translations/{job_id}/failure", tags=["Internal"],
    summary="엽서 번역 실패 반영", description="실패를 기록하고 재시도 여부를 결정합니다.",
)
async def fail_postcard_translation(
    app_settings: AppSettings,
    verify_internal_key: InternalKeyVerifier,
    job_id: UUID,
    body: PhotoValidationFailureRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    internal_key: Annotated[str | None, Header(alias="X-DALM-Internal-Key")] = None,
):
    verify_internal_key(internal_key)
    job = await PostcardTranslationJobRepository(session).record_failure(
        job_id, **body.model_dump(), max_attempts=app_settings.validation_max_attempts,
        retry_base_seconds=app_settings.validation_retry_base_seconds,
    )
    return ApiResponse(data={"job_id": job.id, "status": job.status,
                             "attempt_count": job.attempt_count,
                             "next_attempt_at": job.next_attempt_at})

