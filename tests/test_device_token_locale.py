"""푸시 토큰 언어: 새 앱의 locale 필드, 옛 앱 호환, 같은 토큰 재등록, 토큰별 푸시 언어."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db.models import DeviceToken
from app.db.repositories import NotificationPreferenceRepository
from app.notifications.push import deliver_next
from app.notifications.templates import TEMPLATES
from app.schemas import DeviceTokenRequest
from tests.test_notification_preferences import USER_ID, make_client


def test_device_token_request_ignores_unknown_fields():
    request = DeviceTokenRequest.model_validate(
        {"token": "t", "platform": "IOS", "locale": "ja", "app_version": "2.0.0"}
    )
    assert request.locale == "ja"
    assert DeviceTokenRequest.model_config.get("extra") == "ignore"


@pytest.mark.parametrize(("body", "accept_language", "expected"), [
    ({"locale": "ja"}, None, "ja"),                 # 새 앱
    ({"locale": "en"}, "ja", "en"),                 # 본문이 헤더보다 우선
    ({}, "ja, ko;q=0.5", "ja"),                     # 옛 앱 + 새 헤더
    ({}, None, "ko"),                               # 옛 앱
    ({"locale": "fr"}, "ja", "ko"),                 # 모르는 값은 ko
    ({"locale": "ja-JP"}, None, "ja"),
    ({"locale": "en", "extra_field": 1}, None, "en"),
])
def test_register_device_token_resolves_locale(body, accept_language, expected):
    client, headers, repository = make_client()
    if accept_language:
        headers = {**headers, "Accept-Language": accept_language}
    response = client.post(
        "/v1/device-tokens", headers=headers, json={"token": "fcm", "platform": "IOS", **body}
    )
    assert response.status_code == 204
    assert repository.device_locale == expected


# SQLite는 숫자로만 된 UUID 문자열(예: 1111…)을 숫자로 바꿔 저장하므로 문자가 섞인 ID를 쓴다.
SQLITE_USER_ID = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")


def _sqlite_repository():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    DeviceToken.__table__.create(engine)
    session = Session(engine)
    async_session = SimpleNamespace(
        execute=AsyncMock(side_effect=session.execute),
        add=session.add,
        commit=AsyncMock(side_effect=session.commit),
    )
    return NotificationPreferenceRepository(async_session), session, engine


def test_same_token_is_updated_in_place_not_duplicated():
    repository, session, engine = _sqlite_repository()
    try:
        asyncio.run(repository.register_device(SQLITE_USER_ID, "fcm-1", "IOS", locale="ko"))
        asyncio.run(repository.register_device(SQLITE_USER_ID, "fcm-1", "ANDROID", locale="ja"))
        asyncio.run(repository.register_device(SQLITE_USER_ID, "fcm-1", "ANDROID", locale="en"))
        assert session.scalar(select(func.count()).select_from(DeviceToken)) == 1
        row = session.scalar(select(DeviceToken))
        assert (row.token, row.platform, row.locale) == ("fcm-1", "ANDROID", "en")
    finally:
        session.close()
        engine.dispose()


def test_locale_is_stored_per_token_for_the_same_user():
    repository, session, engine = _sqlite_repository()
    try:
        asyncio.run(repository.register_device(SQLITE_USER_ID, "phone", "IOS", locale="ja"))
        asyncio.run(repository.register_device(SQLITE_USER_ID, "tablet", "ANDROID", locale="en"))
        rows = dict(session.execute(select(DeviceToken.token, DeviceToken.locale)).all())
        assert rows == {"phone": "ja", "tablet": "en"}
    finally:
        session.close()
        engine.dispose()


class _FakeMessaging:
    class UnregisteredError(Exception):
        pass

    def __init__(self):
        self.sent = []

    @staticmethod
    def Notification(title, body):
        return {"title": title, "body": body}

    @staticmethod
    def Message(token, notification, data):
        return {"token": token, **notification}

    def send(self, message, app):
        self.sent.append(message)


def test_push_is_rendered_in_each_device_locale():
    template = TEMPLATES["MATCHED"]
    event = SimpleNamespace(
        id=uuid4(), user_id=USER_ID, type="MATCHED", title=template.title,
        message=template.message, target_type="MATCH", target_id=uuid4(),
        created_at=datetime.now(UTC), push_available_at=None, push_finished_at=None,
    )
    old = datetime.now(UTC) - timedelta(days=1)
    devices = [
        SimpleNamespace(token="ko-phone", locale="ko", created_at=old),
        SimpleNamespace(token="ja-phone", locale="ja", created_at=old),
        SimpleNamespace(token="en-tablet", locale="en", created_at=old),
        SimpleNamespace(token="legacy", created_at=old),  # locale 없음 → ko
    ]

    class FakeSession:
        scalar = AsyncMock(return_value=event)
        get = AsyncMock(return_value=None)  # 알림 설정 없음 → 기본 켜짐
        scalars = AsyncMock(return_value=devices)
        commit = AsyncMock()
        delete = AsyncMock()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    database = SimpleNamespace(session_factory=FakeSession)
    messaging = _FakeMessaging()
    asyncio.run(deliver_next(database, messaging, object(), Exception))
    assert {message["token"]: message["title"] for message in messaging.sent} == {
        "ko-phone": "닮은 순간을 발견했어요",
        "ja-phone": "似た瞬間が見つかりました",
        "en-tablet": "We found a matching moment",
        "legacy": "닮은 순간을 발견했어요",
    }
    assert event.push_finished_at is not None


def test_openapi_documents_locale_field():
    client, _, _ = make_client()
    schema = client.get("/openapi.json").json()["components"]["schemas"]["DeviceTokenRequest"]
    locale = schema["properties"]["locale"]
    assert locale["examples"] == ["ko", "en", "ja"]
    assert "Accept-Language" in locale["description"]
    assert schema["required"] == ["token", "platform"]
