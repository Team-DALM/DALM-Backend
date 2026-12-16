import asyncio
from types import SimpleNamespace
from uuid import UUID

from fastapi.testclient import TestClient

from app.api.dependencies import get_notification_preference_repository
from app.auth.token_store import InMemoryRefreshTokenStore
from app.core.config import Settings
from app.main import create_app

SETTINGS = Settings(jwt_secret="test-secret-that-is-long-enough-for-preference-tests")
USER_ID = UUID("11111111-1111-1111-1111-111111111111")


class FakeDependency:
    async def ping(self):
        pass

    async def close(self):
        pass


class FakeRepository:
    def __init__(self):
        self.device = None
        self.settings = SimpleNamespace(
            validation_enabled=True,
            match_enabled=True,
            postcard_enabled=True,
            search_expired_enabled=True,
            system_enabled=True,
            reminder_time=None,
            quiet_start=None,
            quiet_end=None,
        )

    async def register_device(self, user_id, token, platform, *, locale="ko"):
        self.device = (user_id, token, platform)
        self.device_locale = locale

    async def unregister_device(self, user_id, token):
        if self.device and self.device[:2] == (user_id, token):
            self.device = None

    async def get_settings(self, user_id):
        return self.settings

    async def update_settings(self, user_id, values):
        for key, value in values.items():
            setattr(self.settings, key, value)
        return self.settings


def make_client():
    dependency = FakeDependency()
    repository = FakeRepository()
    app = create_app(
        SETTINGS,
        database=dependency,
        cache=dependency,
        refresh_store=InMemoryRefreshTokenStore(),
    )
    app.dependency_overrides[get_notification_preference_repository] = lambda: repository
    client = TestClient(app)
    token = asyncio.run(client.app.state.token_service.issue_pair(str(USER_ID))).access_token
    return client, {"Authorization": f"Bearer {token}"}, repository


def test_register_device_token():
    client, headers, repository = make_client()
    response = client.post(
        "/v1/device-tokens", headers=headers, json={"token": " fcm-token ", "platform": "IOS"}
    )
    assert response.status_code == 204
    assert repository.device == (USER_ID, "fcm-token", "IOS")
    assert repository.device_locale == "ko"


def test_register_device_token_locale_prefers_body_then_accept_language():
    client, headers, repository = make_client()
    body = {"token": "fcm-token", "platform": "ANDROID"}
    client.post("/v1/device-tokens", headers={**headers, "Accept-Language": "ja"}, json=body)
    assert repository.device_locale == "ja"
    client.post(
        "/v1/device-tokens", headers={**headers, "Accept-Language": "ja"},
        json={**body, "locale": "en"},
    )
    assert repository.device_locale == "en"
    client.post("/v1/device-tokens", headers={**headers, "Accept-Language": "fr"}, json=body)
    assert repository.device_locale == "ko"
    response = client.post("/v1/device-tokens", headers=headers, json={**body, "locale": "fr"})
    assert response.status_code == 204
    assert repository.device_locale == "ko"


def test_unregister_device_is_scoped_to_the_authenticated_owner():
    client, headers, repository = make_client()
    other_user = UUID("22222222-2222-2222-2222-222222222222")
    asyncio.run(repository.register_device(other_user, "fcm-token", "IOS"))
    request = {"token": " fcm-token "}
    assert client.request("DELETE", "/v1/device-tokens", json=request).status_code == 401
    assert (
        client.request("DELETE", "/v1/device-tokens", headers=headers, json=request).status_code
        == 204
    )
    assert repository.device == (other_user, "fcm-token", "IOS")

    asyncio.run(repository.register_device(USER_ID, "fcm-token", "IOS"))
    for _ in range(2):
        response = client.request("DELETE", "/v1/device-tokens", headers=headers, json=request)
        assert response.status_code == 204
        assert repository.device is None


def test_get_and_patch_notification_settings():
    client, headers, repository = make_client()
    initial = client.get("/v1/notification-settings", headers=headers)
    updated = client.patch(
        "/v1/notification-settings",
        headers=headers,
        json={"match_enabled": False, "postcard_enabled": False, "reminder_time": "21:00"},
    )
    assert initial.json()["data"]["match_enabled"] is True
    assert updated.json()["data"]["match_enabled"] is False
    assert repository.settings.postcard_enabled is False
    assert updated.json()["data"]["reminder_time"] == "21:00"


def test_empty_settings_patch_is_rejected():
    client, headers, _ = make_client()
    response = client.patch("/v1/notification-settings", headers=headers, json={})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "EMPTY_NOTIFICATION_SETTINGS"


def test_quiet_hours_resume_next_morning():
    from datetime import UTC, datetime

    from app.notifications.push import quiet_hours_end

    # 23:00, 07:59 and 08:00 in Seoul.
    start = datetime(2026, 12, 7, 14, tzinfo=UTC)
    just_before_end = datetime(2026, 12, 7, 22, 59, tzinfo=UTC)
    end = datetime(2026, 12, 7, 23, tzinfo=UTC)
    assert quiet_hours_end(start, "23:00", "08:00") == end
    assert quiet_hours_end(just_before_end, "23:00", "08:00") == end
    assert quiet_hours_end(end, "23:00", "08:00") is None


def test_reminder_time_can_be_cleared():
    client, headers, repository = make_client()
    repository.settings.reminder_time = "21:00"
    response = client.patch(
        "/v1/notification-settings", headers=headers, json={"reminder_time": None}
    )
    assert response.status_code == 200
    assert response.json()["data"]["reminder_time"] is None
