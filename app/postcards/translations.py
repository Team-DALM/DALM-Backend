"""엽서 자동 번역: 받는 사람의 언어가 원문과 다를 때 AI 워커가 세 언어로 번역한다.

- 원문(content)은 그대로 저장하고 응답의 content도 원문이다. 번역은 받는 사람에게만 따로 준다.
- 매칭 설명 작업과 같은 선점(claim) → 결과/실패 계약이다. 엽서 하나에 작업은 하나다.
- 언어가 같으면 작업을 만들지 않아 엽서 내용을 외부(AI)로 보내지 않는다.
- 엽서 내용은 로그에 남기지 않는다.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES, clean_translations
from app.db.models import Postcard, PostcardTranslationJob
from app.postcards.content import contains_profanity

TRANSLATION_MAX_LENGTH = 800

TranslationStatus = Literal["NOT_NEEDED", "PENDING", "COMPLETED", "FAILED"]


@dataclass(frozen=True)
class TranslationView:
    source_language: str | None
    translated_content: str | None
    status: TranslationStatus
    needs_job: bool = False


def original_language(source_language: str | None, sender_locale: str | None) -> str:
    """번역 필요 여부를 가를 원문 언어. AI 판정 → 보낼 때 요청 언어 → 옛 엽서는 ko."""
    return source_language or sender_locale or DEFAULT_LOCALE


def translation_view(
    *,
    viewer_id: UUID,
    receiver_id: UUID,
    locale: str,
    sender_locale: str | None,
    source_language: str | None,
    content_translations: Mapping | None,
    job_status: str | None,
) -> TranslationView:
    """요청한 사람·언어에 맞는 번역 응답 필드와, 지금 작업을 만들어야 하는지."""
    shown_source = source_language or sender_locale
    if viewer_id != receiver_id or locale == original_language(source_language, sender_locale):
        return TranslationView(shown_source, None, "NOT_NEEDED")
    text = content_translations.get(locale) if isinstance(content_translations, Mapping) else None
    if isinstance(text, str) and text.strip():
        return TranslationView(shown_source, text, "COMPLETED")
    if job_status is None:
        return TranslationView(shown_source, None, "PENDING", needs_job=True)
    if job_status in ("PENDING", "PROCESSING"):
        return TranslationView(shown_source, None, "PENDING")
    # FAILED, 또는 COMPLETED인데 그 언어만 정리·검사에서 빠졌다. 다시 만들지 않는다.
    return TranslationView(shown_source, None, "FAILED")


def clean_postcard_translations(value: object, source_language: str) -> dict[str, str] | None:
    """원문 언어 키·모르는 키·빈 문자열·800자 초과 값을 버리고, 한국어 번역은 욕설 검사를 한다."""
    targets = tuple(locale for locale in SUPPORTED_LOCALES if locale != source_language)
    cleaned = clean_translations(value, max_length=TRANSLATION_MAX_LENGTH, locales=targets)
    if cleaned and "ko" in cleaned and contains_profanity(cleaned["ko"]):
        del cleaned["ko"]
    return cleaned or None


class PostcardTranslationJobRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def claim_next(self, *, worker_id: str, lease_seconds: int):
        """(작업, 엽서) 또는 None."""
        now = datetime.now(UTC)
        job = (
            await self._session.execute(
                select(PostcardTranslationJob)
                .where(
                    or_(
                        and_(
                            PostcardTranslationJob.status == "PENDING",
                            or_(
                                PostcardTranslationJob.next_attempt_at.is_(None),
                                PostcardTranslationJob.next_attempt_at <= now,
                            ),
                        ),
                        and_(
                            PostcardTranslationJob.status == "PROCESSING",
                            PostcardTranslationJob.started_at
                            < now - timedelta(seconds=lease_seconds),
                        ),
                    )
                )
                .order_by(PostcardTranslationJob.created_at, PostcardTranslationJob.id)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
        ).scalar_one_or_none()
        if job is None:
            await self._session.rollback()
            return None
        postcard = await self._session.get(Postcard, job.postcard_id)
        if postcard is None or postcard.receiver_deleted_at is not None:
            # 받는 사람이 지운 엽서는 외부(AI)로 보내지 않고 끝낸다.
            job.status = "FAILED"
            job.error_code = "POSTCARD_NOT_AVAILABLE"
            job.completed_at = now
            await self._session.commit()
            return None
        job.status = "PROCESSING"
        job.worker_id = worker_id
        job.attempt_count += 1
        job.started_at = now
        job.next_attempt_at = None
        await self._session.commit()
        return job, postcard

    async def apply_result(
        self,
        job_id: UUID,
        *,
        worker_id: str,
        source_language: str,
        translations: dict[str, str] | None,
        llm_model: str | None,
        model_name: str,
        model_version: str,
    ) -> PostcardTranslationJob:
        job = await self._locked_job(job_id, worker_id, completed_ok=True)
        if job.status == "COMPLETED":
            return job
        postcard = await self._session.get(Postcard, job.postcard_id, with_for_update=True)
        if postcard is not None:
            postcard.source_language = source_language
            postcard.content_translations = translations
        job.status = "COMPLETED"
        job.llm_model = llm_model
        job.model_name = model_name
        job.model_version = model_version
        job.worker_id = None
        job.completed_at = datetime.now(UTC)
        await self._session.commit()
        return job

    async def record_failure(
        self,
        job_id: UUID,
        *,
        worker_id: str,
        error_code: str,
        error_message: str | None,
        retryable: bool,
        max_attempts: int,
        retry_base_seconds: int,
    ) -> PostcardTranslationJob:
        job = await self._locked_job(job_id, worker_id)
        now = datetime.now(UTC)
        job.error_code = error_code
        job.error_message = error_message
        job.worker_id = None
        job.started_at = None
        if retryable and job.attempt_count < max_attempts:
            job.status = "PENDING"
            job.next_attempt_at = now + timedelta(
                seconds=retry_base_seconds * 2 ** (job.attempt_count - 1)
            )
        else:
            job.status = "FAILED"
            job.completed_at = now
        await self._session.commit()
        return job

    async def _locked_job(
        self, job_id: UUID, worker_id: str, *, completed_ok: bool = False
    ) -> PostcardTranslationJob:
        job = (
            await self._session.execute(
                select(PostcardTranslationJob)
                .where(PostcardTranslationJob.id == job_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if job is None:
            raise ApiError(
                404, "TRANSLATION_JOB_NOT_FOUND", "엽서 번역 작업을 찾을 수 없습니다."
            )
        if job.status == "COMPLETED":
            if completed_ok:
                return job
            raise ApiError(
                409, "TRANSLATION_ALREADY_COMPLETED", "이미 완료된 엽서 번역 작업입니다."
            )
        if job.status != "PROCESSING" or job.worker_id != worker_id:
            raise ApiError(
                409, "TRANSLATION_LEASE_LOST", "엽서 번역 작업의 실행 권한이 만료되었습니다."
            )
        return job
