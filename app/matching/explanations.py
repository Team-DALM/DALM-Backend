"""매칭 설명 문장 작업: 매칭 확정 후 AI 워커(VLM)가 두 사진을 보고 더 구체적인 문장을 돌려준다.

사진 검증·임베딩 작업과 같은 선점(claim) → 결과/실패 계약이다. 결과의 source가 VLM일 때만
matches.explanation을 바꾸고, TEMPLATE이면 매칭 때 저장한 문장을 그대로 둔다.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.db.models import Match, MatchExplanationJob, MatchParticipant, Photo, PhotoEmbedding


class MatchExplanationJobRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def claim_next(self, *, worker_id: str, lease_seconds: int):
        """(작업, 매칭, [사진 A, 사진 B], {photo_id: labels}) 또는 None."""
        now = datetime.now(UTC)
        job = (
            await self._session.execute(
                select(MatchExplanationJob)
                .where(
                    or_(
                        and_(
                            MatchExplanationJob.status == "PENDING",
                            or_(
                                MatchExplanationJob.next_attempt_at.is_(None),
                                MatchExplanationJob.next_attempt_at <= now,
                            ),
                        ),
                        and_(
                            MatchExplanationJob.status == "PROCESSING",
                            MatchExplanationJob.started_at < now - timedelta(seconds=lease_seconds),
                        ),
                    )
                )
                .order_by(MatchExplanationJob.created_at, MatchExplanationJob.id)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
        ).scalar_one_or_none()
        if job is None:
            await self._session.rollback()
            return None
        match = await self._session.get(Match, job.match_id)
        photos = list(
            (
                await self._session.execute(
                    select(Photo)
                    .join(MatchParticipant, MatchParticipant.photo_id == Photo.id)
                    .where(MatchParticipant.match_id == job.match_id)
                    .order_by(Photo.id)
                )
            ).scalars()
        )
        if (
            match is None
            or len(photos) != 2
            or any(photo.deleted_at is not None or photo.storage_key is None for photo in photos)
        ):
            # 사진이 지워졌으면 외부(VLM)로 보내지 않고 끝낸다. 매칭 때 문장은 그대로 남는다.
            job.status = "FAILED"
            job.error_code = "PHOTO_NOT_AVAILABLE"
            job.completed_at = now
            await self._session.commit()
            return None
        labels = dict(
            (
                await self._session.execute(
                    select(PhotoEmbedding.photo_id, PhotoEmbedding.labels).where(
                        PhotoEmbedding.photo_id.in_([photo.id for photo in photos])
                    )
                )
            ).all()
        )
        job.status = "PROCESSING"
        job.worker_id = worker_id
        job.attempt_count += 1
        job.started_at = now
        job.next_attempt_at = None
        await self._session.commit()
        return job, match, photos, labels

    async def apply_result(
        self,
        job_id: UUID,
        *,
        worker_id: str,
        explanation: str,
        source: str,
        model_name: str,
        model_version: str,
        explanation_translations: dict[str, str] | None = None,
    ) -> MatchExplanationJob:
        job = await self._locked_job(job_id, worker_id, completed_ok=True)
        if job.status == "COMPLETED":
            return job
        if source == "VLM":
            match = await self._session.get(Match, job.match_id, with_for_update=True)
            if match is not None:
                match.explanation = explanation
                match.explanation_translations = explanation_translations
        job.status = "COMPLETED"
        job.result_source = source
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
    ) -> MatchExplanationJob:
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
    ) -> MatchExplanationJob:
        job = (
            await self._session.execute(
                select(MatchExplanationJob)
                .where(MatchExplanationJob.id == job_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if job is None:
            raise ApiError(404, "EXPLANATION_JOB_NOT_FOUND", "매칭 설명 작업을 찾을 수 없습니다.")
        if job.status == "COMPLETED":
            if completed_ok:
                return job
            raise ApiError(409, "EXPLANATION_ALREADY_COMPLETED", "이미 완료된 매칭 설명 작업입니다.")
        if job.status != "PROCESSING" or job.worker_id != worker_id:
            raise ApiError(
                409, "EXPLANATION_LEASE_LOST", "매칭 설명 작업의 실행 권한이 만료되었습니다."
            )
        return job
