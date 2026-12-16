import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import main
from app.api.dependencies import get_session
from app.api.routes import worker_jobs
from app.core.errors import ApiError
from app.db.models import Notification, Postcard, PostcardTranslationJob
from app.db.repositories import PostcardRepository, PostcardRow
from app.postcards.translations import (
    PostcardTranslationJobRepository,
    clean_postcard_translations,
    translation_view,
)
from app.schemas import PostcardTranslationResultRequest
from tests.test_postcards import (
    SETTINGS,
    USER_ID,
    FakeDependency,
    FakePostcardRepository,
    make_client,
)

SENDER_ID = uuid4()


def received(**values):
    """USER_ID가 받은 엽서."""
    base = PostcardRow(
        uuid4(), uuid4(), SENDER_ID, "달음", USER_ID, "나란", "안녕하세요",
        None, datetime.now(UTC), "https://example.com/moment.jpg",
        sender_locale="ko",
    )
    return replace(base, **values)


class TranslatingRepository(FakePostcardRepository):
    """작업을 만들면 그 엽서 행에 작업 상태가 붙는다(실제 DB의 outer join과 같게)."""

    async def ensure_translation_jobs(self, postcard_ids):
        await super().ensure_translation_jobs(postcard_ids)
        self.rows = [
            replace(item, translation_job_status="PENDING") if item.id in postcard_ids else item
            for item in self.rows
        ]


def detail(client, headers, item, language):
    response = client.get(
        f"/v1/postcards/{item.id}", headers={**headers, "Accept-Language": language}
    )
    assert response.status_code == 200
    return response.json()["data"]


# ---------------------------------------------------------------------------
# 응답 필드 표
# ---------------------------------------------------------------------------


def view(**values):
    base = {
        "viewer_id": USER_ID, "receiver_id": USER_ID, "locale": "en", "sender_locale": "ko",
        "source_language": None, "content_translations": None, "job_status": None,
    }
    return translation_view(**{**base, **values})


def test_sender_sees_only_original():
    result = view(viewer_id=SENDER_ID, content_translations={"en": "Hello"}, job_status="COMPLETED")
    assert (result.status, result.translated_content, result.needs_job) == ("NOT_NEEDED", None, False)
    assert result.source_language == "ko"


def test_same_language_needs_no_translation():
    result = view(locale="ko")
    assert (result.status, result.translated_content, result.needs_job) == ("NOT_NEEDED", None, False)


def test_ai_detected_language_wins_over_sender_locale():
    # 앱은 ko였지만 실제로 영어로 썼다면 영어로 읽는 사람에게 번역이 필요 없다.
    result = view(source_language="en", job_status="COMPLETED", content_translations={"ko": "안녕"})
    assert result.status == "NOT_NEEDED" and result.source_language == "en"


@pytest.mark.parametrize(("job_status", "expected"), [
    (None, "PENDING"), ("PENDING", "PENDING"), ("PROCESSING", "PENDING"),
    ("FAILED", "FAILED"), ("COMPLETED", "FAILED"),
])
def test_status_without_translation(job_status, expected):
    result = view(job_status=job_status, content_translations={"ja": "こんにちは"})
    assert result.status == expected and result.translated_content is None
    assert result.needs_job is (job_status is None)


def test_completed_translation_is_returned():
    result = view(job_status="COMPLETED", source_language="ko", content_translations={"en": "Hi"})
    assert (result.status, result.translated_content) == ("COMPLETED", "Hi")


def test_legacy_postcard_is_treated_as_korean():
    assert view(sender_locale=None, locale="ko").status == "NOT_NEEDED"
    legacy = view(sender_locale=None, locale="ja")
    assert legacy.status == "PENDING" and legacy.needs_job and legacy.source_language is None


# ---------------------------------------------------------------------------
# 보낼 때 작업 생성
# ---------------------------------------------------------------------------


def send_with_receiver_locale(receiver_locale, sender_language="ko"):
    session = Mock()
    session.execute = AsyncMock(side_effect=[
        Mock(all=Mock(return_value=[
            (SimpleNamespace(user_id=USER_ID), None),
            (SimpleNamespace(user_id=uuid4()), None),
        ])),
        Mock(first=Mock(return_value=None)),
        Mock(scalar_one_or_none=Mock(return_value=None)),
        Mock(scalar_one_or_none=Mock(return_value=receiver_locale)),
    ])
    session.commit = AsyncMock()
    repository = PostcardRepository(session)
    repository.get = AsyncMock(return_value=received(sender_id=USER_ID, receiver_id=uuid4()))
    client, headers, _ = make_client(repository)
    response = client.post(
        f"/v1/matches/{uuid4()}/postcards",
        headers={**headers, "Accept-Language": sender_language},
        json={"content": "반가워요"},
    )
    assert response.status_code == 201
    added = [call.args[0] for call in session.add.call_args_list]
    postcard = next(item for item in added if isinstance(item, Postcard))
    assert postcard.sender_locale == sender_language
    assert any(isinstance(item, Notification) for item in added)
    session.commit.assert_awaited_once()
    return response.json()["data"], [i for i in added if isinstance(i, PostcardTranslationJob)]


def test_same_language_send_creates_no_job():
    data, jobs = send_with_receiver_locale("ko")
    assert jobs == []
    assert data["translation_status"] == "NOT_NEEDED" and data["translated_content"] is None


def test_different_language_send_creates_job():
    _, jobs = send_with_receiver_locale("ja")
    assert len(jobs) == 1 and jobs[0].status == "PENDING"


def test_receiver_without_device_gets_job_when_reading_instead():
    _, jobs = send_with_receiver_locale(None)
    assert jobs == []


def test_send_passes_request_locale():
    client, headers, repository = make_client()
    client.post(
        f"/v1/matches/{uuid4()}/postcards", headers={**headers, "Accept-Language": "ja"},
        json={"content": "こんにちは"},
    )
    assert repository.sender_locale == "ja"


# ---------------------------------------------------------------------------
# 받는 사람이 읽을 때 작업 생성
# ---------------------------------------------------------------------------


def test_receiver_reading_other_language_creates_one_job():
    repository = TranslatingRepository()
    item = received()
    repository.rows = [item]
    client, headers, _ = make_client(repository)

    first = detail(client, headers, item, "en")
    second = detail(client, headers, item, "en")
    listed = client.get(
        "/v1/postcards/received", headers={**headers, "Accept-Language": "en"}
    ).json()["data"]["items"][0]

    assert repository.translation_jobs == [item.id]
    for data in (first, second, listed):
        assert data["translation_status"] == "PENDING"
        assert data["translated_content"] is None
        assert data["content"] == "안녕하세요"
        assert data["source_language"] == "ko"


def test_receiver_reading_same_language_creates_no_job():
    repository = TranslatingRepository()
    item = received()
    repository.rows = [item]
    client, headers, _ = make_client(repository)

    data = detail(client, headers, item, "ko")

    assert repository.translation_jobs == []
    assert data["translation_status"] == "NOT_NEEDED"


def test_failed_job_is_not_recreated_on_read():
    repository = TranslatingRepository()
    item = received(translation_job_status="FAILED")
    repository.rows = [item]
    client, headers, _ = make_client(repository)

    data = detail(client, headers, item, "en")

    assert repository.translation_jobs == []
    assert data["translation_status"] == "FAILED" and data["translated_content"] is None


def test_receiver_gets_completed_translation_and_original_content():
    repository = TranslatingRepository()
    item = received(
        source_language="ko", content_translations={"en": "Hello", "ja": "こんにちは"},
        translation_job_status="COMPLETED",
    )
    repository.rows = [item]
    client, headers, _ = make_client(repository)

    english = detail(client, headers, item, "en")
    japanese = detail(client, headers, item, "ja")

    assert english["content"] == "안녕하세요"
    assert (english["translation_status"], english["translated_content"]) == ("COMPLETED", "Hello")
    assert japanese["translated_content"] == "こんにちは"
    assert repository.translation_jobs == []


def test_sender_never_gets_translation():
    repository = TranslatingRepository()
    item = received(
        sender_id=USER_ID, receiver_id=SENDER_ID, source_language="ko",
        content_translations={"en": "Hello"}, translation_job_status="COMPLETED",
    )
    repository.rows = [item]
    client, headers, _ = make_client(repository)

    data = client.get(
        "/v1/postcards/sent", headers={**headers, "Accept-Language": "en"}
    ).json()["data"]["items"][0]

    assert data["translation_status"] == "NOT_NEEDED"
    assert data["translated_content"] is None
    assert data["content"] == "안녕하세요"
    assert repository.translation_jobs == []


def test_legacy_postcard_without_locale_is_listed():
    repository = TranslatingRepository()
    item = received(sender_locale=None)
    repository.rows = [item]
    client, headers, _ = make_client(repository)

    korean = detail(client, headers, item, "ko")

    assert korean["source_language"] is None
    assert korean["translation_status"] == "NOT_NEEDED"
    assert repository.translation_jobs == []


# ---------------------------------------------------------------------------
# result 정리 규칙
# ---------------------------------------------------------------------------


def test_clean_drops_source_unknown_empty_and_long_values():
    cleaned = clean_postcard_translations(
        {"ko": "원문", "en": "x" * 801, "ja": " こんにちは ", "fr": "Bonjour", "zh": ""}, "ko"
    )
    assert cleaned == {"ja": "こんにちは"}
    # 영어는 한국어보다 길어지므로 800자까지 받고, 801자부터 버린다.
    assert clean_postcard_translations({"en": "x" * 800}, "ja") == {"en": "x" * 800}
    assert clean_postcard_translations({"en": "x" * 801, "ko": "안녕"}, "ja") == {"ko": "안녕"}


def test_clean_accepts_korean_for_foreign_original():
    assert clean_postcard_translations({"ko": "안녕", "en": "Hi"}, "ja") == {"ko": "안녕", "en": "Hi"}


def test_clean_drops_profane_korean_translation_only():
    cleaned = clean_postcard_translations({"ko": "이 씨발", "ja": "こんにちは"}, "en")
    assert cleaned == {"ja": "こんにちは"}


def test_clean_with_nothing_left_is_none():
    assert clean_postcard_translations({"en": "Hello"}, "en") is None
    assert clean_postcard_translations(None, "ko") is None


@pytest.mark.parametrize("body", [
    {"source_language": "fr"}, {"source_language": "zh"}, {"model_name": ""},
])
def test_result_request_validation(body):
    base = {"worker_id": "w1", "source_language": "ko", "translations": {"en": "Hi"},
            "llm_model": "gemini-3.5-flash-lite", "model_name": "parallel-translator",
            "model_version": "0.1.0"}
    PostcardTranslationResultRequest(**base)
    with pytest.raises(ValidationError):
        PostcardTranslationResultRequest(**{**base, **body})


class FakeJobRepository:
    received = None

    def __init__(self, session):
        pass

    async def apply_result(self, job_id, **values):
        type(self).received = values
        return SimpleNamespace(id=job_id, postcard_id=uuid4(), status="COMPLETED")


def internal_client(monkeypatch):
    monkeypatch.setattr(worker_jobs, "PostcardTranslationJobRepository", FakeJobRepository)
    app = main.create_app(
        replace(SETTINGS, internal_api_key="internal"),
        database=FakeDependency(), cache=FakeDependency(),
    )

    async def session():
        yield None

    app.dependency_overrides[get_session] = session
    return TestClient(app)


def test_result_api_cleans_translations(monkeypatch):
    client = internal_client(monkeypatch)
    response = client.post(
        f"/internal/v1/postcard-translations/{uuid4()}/result",
        headers={"X-DALM-Internal-Key": "internal"},
        json={"worker_id": "w1", "source_language": "ko",
              "translations": {"ko": "원문", "en": "Hello", "ja": "x" * 801},
              "llm_model": "gemini-3.5-flash-lite", "model_name": "parallel-translator",
              "model_version": "0.1.0"},
    )
    assert response.status_code == 200
    assert response.json()["data"]["languages"] == ["en"]
    assert FakeJobRepository.received["translations"] == {"en": "Hello"}
    assert FakeJobRepository.received["source_language"] == "ko"


def test_result_api_rejects_unknown_source_language(monkeypatch):
    FakeJobRepository.received = None
    client = internal_client(monkeypatch)
    response = client.post(
        f"/internal/v1/postcard-translations/{uuid4()}/result",
        headers={"X-DALM-Internal-Key": "internal"},
        json={"worker_id": "w1", "source_language": "fr", "translations": {"en": "Hello"},
              "model_name": "parallel-translator", "model_version": "0.1.0"},
    )
    assert response.status_code == 422
    assert FakeJobRepository.received is None


# ---------------------------------------------------------------------------
# 작업 저장소 (claim·result·failure)
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, one=None):
        self._one = one

    def scalar_one_or_none(self):
        return self._one


class _Session:
    def __init__(self, results, objects=None):
        self.results = list(results)
        self.objects = objects or {}
        self.commits = 0

    async def execute(self, statement):
        return self.results.pop(0)

    async def get(self, model, key, **kwargs):
        return self.objects.get(key)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass


def _job(status="PROCESSING", worker_id="w1", attempt_count=1):
    return SimpleNamespace(
        id=uuid4(), postcard_id=uuid4(), status=status, worker_id=worker_id,
        attempt_count=attempt_count, llm_model=None, model_name=None, model_version=None,
        completed_at=None, started_at=datetime.now(UTC), next_attempt_at=None,
        error_code=None, error_message=None,
    )


def _apply(job, translations):
    postcard = SimpleNamespace(id=job.postcard_id, source_language=None, content_translations=None)
    session = _Session([_Result(one=job)], {job.postcard_id: postcard})
    result = asyncio.run(
        PostcardTranslationJobRepository(session).apply_result(
            job.id, worker_id="w1", source_language="ja", translations=translations,
            llm_model="gemini-3.5-flash-lite", model_name="parallel-translator",
            model_version="0.1.0",
        )
    )
    return result, postcard


def test_result_saves_language_and_translations():
    job, postcard = _apply(_job(), {"ko": "안녕", "en": "Hi"})
    assert postcard.source_language == "ja"
    assert postcard.content_translations == {"ko": "안녕", "en": "Hi"}
    assert job.status == "COMPLETED" and job.worker_id is None
    assert job.llm_model == "gemini-3.5-flash-lite"


def test_result_with_no_translations_still_completes():
    job, postcard = _apply(_job(), None)
    assert job.status == "COMPLETED" and postcard.content_translations is None
    assert postcard.source_language == "ja"


def test_completed_result_is_idempotent():
    done = _job(status="COMPLETED", worker_id=None)
    job, postcard = _apply(done, {"en": "Hi"})
    assert job is done and postcard.content_translations is None


def test_result_from_other_worker_is_rejected():
    with pytest.raises(ApiError) as error:
        _apply(_job(worker_id="w2"), {"en": "Hi"})
    assert error.value.status_code == 409


def test_retryable_failure_backs_off_then_fails():
    def fail(job):
        session = _Session([_Result(one=job)])
        return asyncio.run(
            PostcardTranslationJobRepository(session).record_failure(
                job.id, worker_id="w1", error_code="LLM_UNAVAILABLE", error_message="timeout",
                retryable=True, max_attempts=3, retry_base_seconds=10,
            )
        )

    retried = fail(_job(attempt_count=1))
    assert retried.status == "PENDING" and retried.next_attempt_at is not None
    assert fail(_job(attempt_count=3)).status == "FAILED"


def test_claim_returns_postcard():
    job = _job(status="PENDING", worker_id=None, attempt_count=0)
    postcard = SimpleNamespace(id=job.postcard_id, receiver_deleted_at=None)
    session = _Session([_Result(one=job)], {job.postcard_id: postcard})
    claimed = asyncio.run(
        PostcardTranslationJobRepository(session).claim_next(worker_id="w1", lease_seconds=60)
    )
    assert claimed == (job, postcard)
    assert job.status == "PROCESSING" and job.attempt_count == 1 and job.worker_id == "w1"


def test_claim_skips_postcard_deleted_by_receiver():
    job = _job(status="PENDING", worker_id=None, attempt_count=0)
    postcard = SimpleNamespace(id=job.postcard_id, receiver_deleted_at=datetime.now(UTC))
    session = _Session([_Result(one=job)], {job.postcard_id: postcard})
    claimed = asyncio.run(
        PostcardTranslationJobRepository(session).claim_next(worker_id="w1", lease_seconds=60)
    )
    assert claimed is None
    assert job.status == "FAILED" and job.error_code == "POSTCARD_NOT_AVAILABLE"
