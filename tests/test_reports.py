import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from app.api.dependencies import get_report_repository
from app.auth.token_store import InMemoryRefreshTokenStore
from app.core.config import Settings
from app.main import create_app

SETTINGS = Settings(jwt_secret="test-secret-that-is-long-enough-for-report-tests")
USER_ID = UUID("11111111-1111-1111-1111-111111111111")


class FakeDependency:
    async def ping(self): pass
    async def close(self): pass


class FakeReportRepository:
    def __init__(self):
        self.values = None
        self.reports = []

    async def create(self, **values):
        self.values = values
        report = SimpleNamespace(
            id=uuid4(), status="PENDING", created_at=datetime.now(UTC), **values
        )
        self.reports.append(report)
        return report

    async def list(self, reporter_id, *, size, cursor):
        assert reporter_id == USER_ID
        return self.reports

    async def count(self, reporter_id):
        assert reporter_id == USER_ID
        return len(self.reports)

    async def get(self, reporter_id, report_id):
        assert reporter_id == USER_ID
        return next((report for report in self.reports if report.id == report_id), None)


def make_client():
    dependency = FakeDependency()
    repository = FakeReportRepository()
    app = create_app(
        SETTINGS, database=dependency, cache=dependency,
        refresh_store=InMemoryRefreshTokenStore(),
    )
    app.dependency_overrides[get_report_repository] = lambda: repository
    client = TestClient(app)
    token = asyncio.run(client.app.state.token_service.issue_pair(str(USER_ID))).access_token
    return client, {"Authorization": f"Bearer {token}"}, repository


def test_create_user_report():
    client, headers, repository = make_client()
    target_id = uuid4()

    response = client.post(
        "/v1/reports",
        headers=headers,
        json={
            "target_type": "USER",
            "target_id": str(target_id),
            "reason_code": "HATE_OR_DISCRIMINATION",
            "detail": "  불쾌한 표현  ",
        },
    )

    assert response.status_code == 201
    assert response.json()["data"]["status"] == "PENDING"
    assert repository.values["reporter_id"] == USER_ID
    assert repository.values["detail"] == "불쾌한 표현"


def test_report_rejects_unknown_reason():
    client, headers, repository = make_client()

    response = client.post(
        "/v1/reports",
        headers=headers,
        json={"target_type": "USER", "target_id": str(uuid4()), "reason_code": "UNKNOWN"},
    )

    assert response.status_code == 422
    assert repository.values is None


def test_postcard_report_can_be_seen_in_my_history():
    client, headers, _ = make_client()

    response = client.post(
        "/v1/reports",
        headers=headers,
        json={
            "target_type": "POSTCARD",
            "target_id": str(uuid4()),
            "reason_code": "OFFENSIVE_POSTCARD",
        },
    )

    assert response.status_code == 201
    report = response.json()["data"]
    assert report["target_type"] == "POSTCARD"
    history = client.get("/v1/reports", headers=headers).json()["data"]
    assert history["items"] == [report]
    assert history["total_count"] == 1
    detail = client.get(f"/v1/reports/{report['id']}", headers=headers)
    assert detail.json()["data"] == {
        **report, "detail": None,
        "timeline": [{"status": "PENDING", "occurred_at": report["created_at"]}],
    }
    assert client.get(f"/v1/reports/{uuid4()}", headers=headers).status_code == 404


def test_operator_credential_applies_account_restriction_to_existing_tokens():
    dependency = FakeDependency()
    target_id = uuid4()

    class ModerationRepository:
        async def enforce(self, report_id, operator_id, action):
            assert operator_id == "moderator-1"
            assert action == "RESTRICT_USER"
            return target_id

    app = create_app(
        Settings(jwt_secret=SETTINGS.jwt_secret, moderation_operator_keys=(("moderator-1", "test-key"),)),
        database=dependency, cache=dependency, refresh_store=InMemoryRefreshTokenStore(),
    )
    app.dependency_overrides[get_report_repository] = ModerationRepository
    client = TestClient(app)
    tokens = asyncio.run(app.state.token_service.issue_pair(str(target_id)))
    action_url = f"/internal/v1/reports/{uuid4()}/actions"
    payload = {"action": "RESTRICT_USER"}

    assert client.post(action_url, json=payload).status_code == 401
    assert client.post(
        action_url, headers={"X-DALM-Moderation-Key": "test-key"}, json=payload,
    ).status_code == 204
    restricted = client.get("/v1/reports", headers={"Authorization": f"Bearer {tokens.access_token}"})
    assert restricted.status_code == 403
    assert restricted.json()["error"]["code"] == "ACCOUNT_RESTRICTED"
    assert client.post(
        "/v1/auth/refresh", json={"refresh_token": tokens.refresh_token},
    ).status_code == 403
