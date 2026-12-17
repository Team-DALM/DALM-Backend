import ast
import asyncio
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.i18n import (
    DISPLAY_TEXTS,
    ERROR_MESSAGES,
    ERROR_TEMPLATES,
    FEATURE_LABELS,
    MONTHLY_SUMMARY_TEMPLATES,
    NOTIFICATION_TEXTS,
    REJECTION_DEFAULT,
    REJECTION_MESSAGES,
    clean_translations,
    parse_accept_language,
    pick_text,
)
from app.db.repositories import MatchCardRow, MatchDetailRow
from app.matching.jobs import AI_LABEL_KO
from app.notifications.push import push_text
from app.notifications.templates import TEMPLATES
from app.schemas import PhotoValidationResultRequest
from tests.test_home_apis import FakeHomeRepository, auth, make_client, photo
from tests.test_notifications import FakeNotificationRepository
from tests.test_notifications import make_client as make_notification_client

APP = Path(__file__).resolve().parents[1] / "app"
HANGUL = re.compile("[가-힣]")


@pytest.mark.parametrize(("header", "expected"), [
    (None, "ko"), ("", "ko"), ("ko", "ko"), ("en, ko;q=0.5", "en"), ("ja, ko;q=0.5", "ja"),
    ("en-US,en;q=0.9", "en"), ("ja-JP", "ja"), ("fr, de;q=0.8", "ko"), ("fr, ja;q=0.3", "ja"),
    ("ko;q=0.4, en;q=0.9", "en"), ("en;q=0, ja", "ja"), ("*", "ko"), ("EN", "en"),
    ("en;q=abc, ja;q=0.5", "ja"), (" , ;q=1", "ko"),
])
def test_accept_language_picks_first_supported_by_quality(header, expected):
    assert parse_accept_language(header) == expected


# --- 번역 표가 빠짐없는지 -----------------------------------------------------------------

def _api_error_messages():
    """app 코드의 ApiError(상태, 코드, "문구") 중 고정 문구와 f-string 코드를 모은다."""
    literal, formatted = set(), set()
    for path in APP.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "ApiError":
                if len(node.args) < 3:
                    continue
                code, message = node.args[1], node.args[2]
                if isinstance(message, ast.Constant):
                    literal.add(message.value)
                elif isinstance(message, ast.JoinedStr) and isinstance(code, ast.Constant):
                    formatted.add(code.value)
    return literal, formatted


def test_every_error_message_has_english_and_japanese():
    literal, formatted = _api_error_messages()
    literal |= {"요청값이 올바르지 않습니다.", "일시적으로 서비스를 이용할 수 없습니다."}
    missing = sorted(literal - ERROR_MESSAGES.keys())
    assert not missing, f"app/i18n.py ERROR_MESSAGES에 번역이 없음: {missing}"
    assert formatted <= ERROR_TEMPLATES.keys()
    for template in ERROR_TEMPLATES.values():
        assert set(template) == {"ko", "en", "ja"}


def _assert_pairs_complete(table):
    for korean, (english, japanese) in table.items():
        assert HANGUL.search(korean), korean
        assert english.strip() and not HANGUL.search(english), korean
        assert japanese.strip() and not HANGUL.search(japanese), korean


def test_translation_tables_have_no_blank_or_untranslated_entries():
    for table in (ERROR_MESSAGES, NOTIFICATION_TEXTS, FEATURE_LABELS, DISPLAY_TEXTS):
        _assert_pairs_complete(table)
    for texts in [*REJECTION_MESSAGES.values(), REJECTION_DEFAULT,
                  *MONTHLY_SUMMARY_TEMPLATES.values()]:
        assert set(texts) == {"ko", "en", "ja"}
        assert all(text.strip() for text in texts.values())


def test_every_rejection_code_has_translations():
    codes = PhotoValidationResultRequest.model_fields["rejection_code"].annotation.__args__[0]
    assert set(codes.__args__) <= REJECTION_MESSAGES.keys()
    assert {"VALIDATION_TIMEOUT", "VALIDATION_FAILED"} <= REJECTION_MESSAGES.keys()


def _notification_literals():
    texts = {text for template in TEMPLATES.values() for text in (template.title, template.message)}
    for path in APP.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Notification":
                for keyword in node.keywords:
                    if keyword.arg in {"title", "message"} and isinstance(keyword.value, ast.Constant):
                        texts.add(keyword.value.value)
    return texts


def test_every_notification_text_has_translations():
    missing = sorted(_notification_literals() - NOTIFICATION_TEXTS.keys())
    assert not missing, f"app/i18n.py NOTIFICATION_TEXTS에 번역이 없음: {missing}"


def test_every_ai_label_has_translations():
    missing = sorted(set(AI_LABEL_KO.values()) - FEATURE_LABELS.keys())
    assert not missing, f"app/i18n.py FEATURE_LABELS에 번역이 없음: {missing}"


# --- 오류 응답 ---------------------------------------------------------------------------

def test_error_message_follows_accept_language_and_sets_content_language():
    client, _ = make_client(FakeHomeRepository())
    for header, expected in [
        ({}, "인증이 필요합니다."),
        ({"Accept-Language": "en, ko;q=0.5"}, "Please sign in."),
        ({"Accept-Language": "ja, ko;q=0.5"}, "ログインが必要です。"),
        ({"Accept-Language": "fr"}, "인증이 필요합니다."),
    ]:
        response = client.get("/v1/photos/today", headers=header)
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "AUTHENTICATION_REQUIRED"
        assert response.json()["error"]["message"] == expected
        assert response.headers["content-language"] == parse_accept_language(
            header.get("Accept-Language")
        )


def test_validation_error_and_success_responses_carry_content_language():
    client, token = make_client(FakeHomeRepository())
    response = client.get(
        "/v1/moments/monthly-summary?month=2026-13",
        headers={**auth(token), "Accept-Language": "ja"},
    )
    assert response.json()["error"]["message"] == "リクエストの値が正しくありません。"
    ok = client.get("/v1/photos/today", headers=auth(token))
    assert ok.headers["content-language"] == "ko"
    assert "Accept-Language" in ok.headers["vary"]


def test_formatted_error_uses_params():
    from app.core.errors import ApiError
    from app.core.i18n import error_message

    error = ApiError(413, "IMAGE_TOO_LARGE", "사진 파일은 30 MiB 이하여야 합니다. 크기를 줄여 다시 등록해 주세요.",
                     params={"limit": "30 MiB"})
    assert error_message(error.code, error.message, "en", error.params).startswith(
        "Photos must be 30 MiB or smaller"
    )
    assert error_message(error.code, error.message, "ko", error.params) == error.message


# --- 사진 거절·AI 문구 --------------------------------------------------------------------

def test_rejection_message_is_localized_by_code():
    repository = FakeHomeRepository()
    repository.today_photo = photo(
        status="REJECTED", ai_title=None, search_expires_at=None,
        rejection_code="TOO_DARK", rejection_message="사진이 너무 어둡습니다.",
    )
    client, token = make_client(repository)
    korean = client.get("/v1/photos/today", headers=auth(token)).json()["data"]["photo"]
    english = client.get(
        "/v1/photos/today", headers={**auth(token), "Accept-Language": "en"}
    ).json()["data"]["photo"]
    assert korean["rejection"] == {"code": "TOO_DARK", "message": "사진이 너무 어둡습니다."}
    assert english["rejection"] == {"code": "TOO_DARK", "message": "The photo is too dark."}


def test_ai_title_uses_stored_translation_and_falls_back_to_korean():
    repository = FakeHomeRepository()
    repository.today_photo = photo(
        ai_title="노을이 번지는 골목",
        ai_title_translations={"en": "Alley in the Afterglow"},
    )
    client, token = make_client(repository)

    def title(language):
        headers = {**auth(token), **({"Accept-Language": language} if language else {})}
        return client.get("/v1/photos/today", headers=headers).json()["data"]["photo"]["ai_title"]

    assert title(None) == "노을이 번지는 골목"
    assert title("en") == "Alley in the Afterglow"
    assert title("ja") == "노을이 번지는 골목"


def test_match_explanation_and_unviewed_title_are_localized():
    repository = FakeHomeRepository()
    now = datetime.now(UTC)
    repository.match_detail = MatchDetailRow(
        match_id=uuid4(), my_photo_id=uuid4(), my_image_url="/m", my_registered_at=now,
        my_deleted=False, partner_photo_id=uuid4(), partner_image_url="/p",
        partner_registered_at=now, partner_deleted=False, partner_id=uuid4(),
        partner_nickname="알 수 없는 사용자", explanation="두 사람 모두 하늘을 봤어요.",
        matched_at=now, hidden=False, postcard_permission="CAN_SEND",
        explanation_translations={"en": "You both looked up at the sky.", "ja": "二人とも空を見上げました。"},
    )
    repository.unviewed = (MatchCardRow(
        match_id=uuid4(), my_photo_id=uuid4(), my_image_url="/m", partner_image_url="/p",
        ai_title="두 사람 모두 하늘을 봤어요.", matched_at=now,
        ai_title_translations={"ja": "二人とも空を見上げました。"},
    ), 1)
    client, token = make_client(repository)
    headers = {**auth(token), "Accept-Language": "ja"}
    detail = client.get(f"/v1/matches/{uuid4()}", headers=headers).json()["data"]
    assert detail["explanation"] == "二人とも空を見上げました。"
    assert detail["partner"]["nickname"] == "不明なユーザー"
    unviewed = client.get("/v1/matches/unviewed/next", headers=headers).json()["data"]
    assert unviewed["match"]["ai_title"] == "二人とも空を見上げました。"
    korean = client.get(f"/v1/matches/{uuid4()}", headers=auth(token)).json()["data"]
    assert korean["explanation"] == "두 사람 모두 하늘을 봤어요."


def test_clean_translations_keeps_only_supported_non_empty_values():
    assert clean_translations(
        {"en": " Dusk ", "ja": "", "fr": "Crépuscule", "ko": "노을", "zh": None}, max_length=10
    ) == {"en": "Dusk"}
    assert clean_translations({"en": "x" * 11}, max_length=10) is None
    assert clean_translations(None, max_length=10) is None
    assert clean_translations(["en"], max_length=10) is None
    assert pick_text("원문", {"en": "  "}, "en") == "원문"
    assert pick_text(None, {"en": "x"}, "en") is None


# --- 월별 요약·시선 태그 --------------------------------------------------------------------

def test_monthly_summary_sentence_and_feature_labels_follow_language():
    repository = FakeHomeRepository()

    async def ai_labels(user_id, month):
        return [(datetime(2026, 12, 1, 12, tzinfo=UTC),
                 {"scene": ["alley", "evening"], "mood": ["calm"], "objects": ["new_code"]})]

    repository.list_monthly_photo_features = ai_labels
    client, token = make_client(repository)
    url = "/v1/moments/monthly-summary?month=2026-12"
    english = client.get(url, headers={**auth(token), "Accept-Language": "en"}).json()["data"]
    assert english["summary_text"] == "This month, you captured ‘alley’ scenes the most."
    assert english["feature_counts"]["mood"] == {"차분한": 1}  # 키는 그대로 한국어
    assert english["feature_labels"] == {
        "scene": {"골목": "alley", "저녁": "evening"},
        "mood": {"차분한": "calm"},
        "objects": {"new_code": "new_code"},
    }
    japanese = client.get(url, headers={**auth(token), "Accept-Language": "ja"}).json()["data"]
    assert japanese["summary_text"] == "今月は「路地」の場面をいちばん多く撮りました。"
    assert japanese["feature_labels"]["mood"] == {"차분한": "穏やか"}
    korean = client.get(url, headers=auth(token)).json()["data"]
    assert korean["feature_labels"]["scene"] == {"골목": "골목", "저녁": "저녁"}


# --- 알림·푸시 -----------------------------------------------------------------------------

def _stored_notification(type_="MATCHED"):
    template = TEMPLATES[type_]
    return SimpleNamespace(
        id=uuid4(), type=type_, title=template.title, message=template.message,
        target_type=template.target_type, target_id=uuid4(), read_at=None,
        created_at=datetime.now(UTC) - timedelta(minutes=1),
    )


def test_stored_korean_notifications_are_rendered_in_request_language():
    repository = FakeNotificationRepository()
    custom = SimpleNamespace(**{**_stored_notification().__dict__, "id": uuid4(),
                                "title": "운영자 공지", "message": "직접 쓴 문구"})
    repository.items = [_stored_notification(), custom]
    client, headers, _ = make_notification_client(repository)
    items = client.get("/v1/notifications", headers={**headers, "Accept-Language": "en"}).json()[
        "data"]["items"]
    assert (items[0]["title"], items[0]["message"]) == (
        "We found a matching moment", "See the moment that runs alongside yours."
    )
    assert (items[1]["title"], items[1]["message"]) == ("운영자 공지", "직접 쓴 문구")
    korean = client.get("/v1/notifications", headers=headers).json()["data"]["items"][0]
    assert korean["title"] == "닮은 순간을 발견했어요"
    read = client.patch(
        f"/v1/notifications/{repository.items[0].id}/read",
        headers={**headers, "Accept-Language": "ja"},
    ).json()["data"]
    assert read["title"] == "似た瞬間が見つかりました"


def test_push_text_uses_device_locale():
    event = _stored_notification("POSTCARD_RECEIVED")
    assert push_text(event, "ja") == {
        "title": "ポストカードが届きました",
        "body": "平行な瞬間から届いたメッセージを確かめてみましょう。",
    }
    assert push_text(event, None)["title"] == "엽서가 도착했어요"
    assert push_text(event, "fr")["title"] == "엽서가 도착했어요"


# --- 내부 작업자 결과 형식 --------------------------------------------------------------------

def _internal_client(monkeypatch, repository_class):
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from app import main
    from app.api.dependencies import get_session
    from app.api.routes import worker_jobs
    from tests.test_home_apis import TEST_SETTINGS, FakeDependency

    monkeypatch.setattr(
        worker_jobs, repository_class.__name__.removeprefix("Fake"), repository_class
    )

    async def no_match(session, photo_id):
        return None

    monkeypatch.setattr(worker_jobs, "orchestrate_match", no_match)
    app = main.create_app(
        replace(TEST_SETTINGS, internal_api_key="internal"),
        database=FakeDependency(), cache=FakeDependency(),
    )

    async def session():
        yield None

    app.dependency_overrides[get_session] = session
    return TestClient(app)


class FakePhotoEmbeddingJobRepository:
    received = None

    def __init__(self, session):
        pass

    async def apply_result(self, job_id, *, worker_id, embedding):
        type(self).received = embedding
        return SimpleNamespace(id=job_id, photo_id=uuid4(), status="COMPLETED")


class FakeMatchExplanationJobRepository:
    received = None

    def __init__(self, session):
        pass

    async def apply_result(self, job_id, **values):
        type(self).received = values
        return SimpleNamespace(id=job_id, match_id=uuid4(), status="COMPLETED", result_source="VLM")


EMBEDDING_BODY = {
    "worker_id": "w1", "scene": [1.0], "object_action": [1.0], "composition": [1.0],
    "color": [1.0], "mood": [1.0], "labels": {}, "model_name": "m", "model_version": "1",
}


def test_embedding_result_accepts_title_translations(monkeypatch):
    client = _internal_client(monkeypatch, FakePhotoEmbeddingJobRepository)
    headers = {"X-DALM-Internal-Key": "internal"}
    response = client.post(f"/internal/v1/photo-embeddings/{uuid4()}/result", headers=headers, json={
        **EMBEDDING_BODY, "ai_title": "노을이 번지는 골목",
        "ai_title_translations": {"en": "Alley in the Afterglow", "ja": "夕焼けがにじむ路地",
                                  "fr": "Ruelle", "zh": ""},
    })
    assert response.status_code == 200
    embedding = FakePhotoEmbeddingJobRepository.received
    assert embedding.ai_title == "노을이 번지는 골목"
    assert embedding.ai_title_translations == {
        "en": "Alley in the Afterglow", "ja": "夕焼けがにじむ路地"
    }


def test_embedding_result_from_old_worker_still_works(monkeypatch):
    client = _internal_client(monkeypatch, FakePhotoEmbeddingJobRepository)
    response = client.post(
        f"/internal/v1/photo-embeddings/{uuid4()}/result",
        headers={"X-DALM-Internal-Key": "internal"},
        json={**EMBEDDING_BODY, "ai_title": "비 갠 골목"},
    )
    assert response.status_code == 200
    assert FakePhotoEmbeddingJobRepository.received.ai_title_translations is None


def test_match_explanation_result_accepts_translations(monkeypatch):
    client = _internal_client(monkeypatch, FakeMatchExplanationJobRepository)
    response = client.post(
        f"/internal/v1/match-explanations/{uuid4()}/result",
        headers={"X-DALM-Internal-Key": "internal"},
        json={"worker_id": "w1", "explanation": "저녁 하늘을 함께 봤어요.", "source": "VLM",
              "model_name": "m", "model_version": "1",
              "explanation_translations": {"en": "You both watched the evening sky.", "xx": "?"}},
    )
    assert response.status_code == 200
    assert FakeMatchExplanationJobRepository.received["explanation_translations"] == {
        "en": "You both watched the evening sky."
    }


def test_match_explanation_repository_stores_translations_only_for_vlm():
    from app.matching.explanations import MatchExplanationJobRepository
    from tests.test_match_explanations import _job, _Result, _Session

    for source, expected in (("VLM", {"en": "Sky"}), ("TEMPLATE", None)):
        job = _job()
        match = SimpleNamespace(id=job.match_id, explanation="템플릿", explanation_translations=None)
        session = _Session([_Result(one=job)], {job.match_id: match})
        asyncio.run(MatchExplanationJobRepository(session).apply_result(
            job.id, worker_id="w1", explanation="하늘", source=source, model_name="m",
            model_version="1", explanation_translations={"en": "Sky"},
        ))
        assert match.explanation_translations == expected
