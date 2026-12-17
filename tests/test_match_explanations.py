import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.errors import ApiError
from app.db.models import MatchExplanationJob
from app.matching.explanations import MatchExplanationJobRepository
from app.matching.service import SqlMatchFinalizationStore, finalize_match
from app.schemas import MatchExplanationResultRequest


class _Rows(list):
    def all(self):
        return self


class _Result:
    def __init__(self, values=None, first=None, one=None):
        self.values = values or []
        self._first = first
        self._one = one

    def scalars(self):
        return _Rows(self.values)

    def first(self):
        return self._first

    def scalar_one_or_none(self):
        return self._one


class _Session:
    def __init__(self, results, objects=None):
        self.results = list(results)
        self.objects = objects or {}
        self.added = []
        self.commits = 0

    async def execute(self, statement):
        return self.results.pop(0)

    async def get(self, model, key, **kwargs):
        return self.objects.get(key)

    def add(self, value):
        self.added.append(value)

    def add_all(self, values):
        self.added.extend(values)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass


def _finalize(create_explanation_job):
    now = datetime.now(UTC)
    photos = [
        SimpleNamespace(
            id=uuid4(), user_id=uuid4(), status="SEARCHING", search_expires_at=now + timedelta(days=1)
        )
        for _ in range(2)
    ]
    session = _Session([_Result(photos), _Result([p.user_id for p in photos]), _Result(first=None)])
    match_id = asyncio.run(
        finalize_match(
            SqlMatchFinalizationStore(session, create_explanation_job=create_explanation_job),
            photos[0].id, photos[1].id, explanation="닮은 장면", now=now,
        )
    )
    return match_id, [v for v in session.added if isinstance(v, MatchExplanationJob)]


def test_ai_match_creates_explanation_job_in_same_transaction():
    match_id, jobs = _finalize(True)
    assert len(jobs) == 1
    assert jobs[0].match_id == match_id and jobs[0].status == "PENDING"


def test_legacy_match_does_not_create_explanation_job():
    _, jobs = _finalize(False)
    assert jobs == []


def _job(status="PROCESSING", worker_id="w1", attempt_count=1):
    return SimpleNamespace(
        id=uuid4(), match_id=uuid4(), status=status, worker_id=worker_id,
        attempt_count=attempt_count, result_source=None, model_name=None, model_version=None,
        completed_at=None, started_at=datetime.now(UTC), next_attempt_at=None,
        error_code=None, error_message=None,
    )


def _apply(job, source):
    match = SimpleNamespace(id=job.match_id, explanation="템플릿 문장")
    session = _Session([_Result(one=job)], {job.match_id: match})
    result = asyncio.run(
        MatchExplanationJobRepository(session).apply_result(
            job.id, worker_id="w1", explanation="VLM 문장", source=source,
            model_name="parallel-explainer", model_version="0.1.0",
        )
    )
    return result, match


def test_vlm_result_replaces_match_explanation():
    job, match = _apply(_job(), "VLM")
    assert match.explanation == "VLM 문장"
    assert job.status == "COMPLETED" and job.result_source == "VLM" and job.worker_id is None


def test_template_result_keeps_match_explanation():
    job, match = _apply(_job(), "TEMPLATE")
    assert match.explanation == "템플릿 문장"
    assert job.status == "COMPLETED" and job.result_source == "TEMPLATE"


def test_completed_result_is_idempotent():
    done = _job(status="COMPLETED", worker_id=None)
    job, match = _apply(done, "VLM")
    assert job is done and match.explanation == "템플릿 문장"


def test_result_from_other_worker_is_rejected():
    with pytest.raises(ApiError) as error:
        _apply(_job(worker_id="w2"), "VLM")
    assert error.value.status_code == 409


def test_retryable_failure_backs_off_then_fails():
    def fail(job):
        session = _Session([_Result(one=job)])
        return asyncio.run(
            MatchExplanationJobRepository(session).record_failure(
                job.id, worker_id="w1", error_code="VLM_UNAVAILABLE", error_message="timeout",
                retryable=True, max_attempts=3, retry_base_seconds=10,
            )
        )

    retried = fail(_job(attempt_count=1))
    assert retried.status == "PENDING" and retried.next_attempt_at is not None
    assert fail(_job(attempt_count=3)).status == "FAILED"


def test_claim_skips_deleted_photo_without_sending_it():
    job = _job(status="PENDING", worker_id=None, attempt_count=0)
    match = SimpleNamespace(id=job.match_id, explanation="템플릿 문장")
    photos = [SimpleNamespace(id=uuid4(), deleted_at=None, storage_key="a"),
              SimpleNamespace(id=uuid4(), deleted_at=datetime.now(UTC), storage_key="b")]
    session = _Session([_Result(one=job), _Result(photos)], {job.match_id: match})
    claimed = asyncio.run(
        MatchExplanationJobRepository(session).claim_next(worker_id="w1", lease_seconds=60)
    )
    assert claimed is None
    assert job.status == "FAILED" and job.error_code == "PHOTO_NOT_AVAILABLE"


@pytest.mark.parametrize("body", [
    {"source": "GPT"},
    {"explanation": ""},
    {"explanation": "가" * 201},
])
def test_result_request_validation(body):
    base = {"worker_id": "w1", "explanation": "두 사진 모두 노을을 담고 있어요.", "source": "VLM",
            "model_name": "parallel-explainer", "model_version": "0.1.0"}
    MatchExplanationResultRequest(**base)
    with pytest.raises(ValidationError):
        MatchExplanationResultRequest(**{**base, **body})
