import asyncio
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.dependencies import get_notification_repository
from app.auth.token_store import InMemoryRefreshTokenStore
from app.core.config import Settings
from app.core.errors import ApiError
from app.db.models import Block, MatchParticipant, Notification, Photo, Postcard, Report
from app.db.repositories import NotificationRepository
from app.main import create_app

SETTINGS = Settings(jwt_secret="test-secret-that-is-long-enough-for-notification-tests")
USER_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")


class FakeDependency:
    async def ping(self): pass
    async def close(self): pass


def notification(index=0, read=False):
    return SimpleNamespace(
        id=uuid4(), type="MATCHED", title="새로운 순간", message="닮은 순간을 찾았어요.",
        target_type="MATCH", target_id=uuid4(),
        read_at=datetime.now(UTC) if read else None,
        created_at=datetime.now(UTC) - timedelta(minutes=index),
    )


class FakeNotificationRepository:
    def __init__(self):
        self.items = []
        self.marked = None
        self.all_read = False

    async def list(self, user_id, **kwargs):
        assert user_id == USER_ID
        return [(item, None, None) for item in self.items], sum(
            item.read_at is None for item in self.items
        )

    async def mark_read(self, user_id, notification_id):
        self.marked = notification_id
        for item in self.items:
            if item.id == notification_id:
                item.read_at = datetime.now(UTC)
                return item
        raise ApiError(404, "NOTIFICATION_NOT_FOUND", "알림을 찾을 수 없습니다.")

    async def mark_all_read(self, user_id):
        assert user_id == USER_ID
        self.all_read = True


def make_client(repository=None):
    dependency = FakeDependency()
    repository = repository or FakeNotificationRepository()
    app = create_app(
        SETTINGS, database=dependency, cache=dependency,
        refresh_store=InMemoryRefreshTokenStore(),
    )
    app.dependency_overrides[get_notification_repository] = lambda: repository
    client = TestClient(app)
    token = asyncio.run(client.app.state.token_service.issue_pair(str(USER_ID))).access_token
    return client, {"Authorization": f"Bearer {token}"}, repository


def test_list_notifications_returns_unread_count_and_cursor():
    repository = FakeNotificationRepository()
    repository.items = [notification(i, read=i == 0) for i in range(3)]
    client, headers, _ = make_client(repository)

    response = client.get("/v1/notifications?size=2", headers=headers)

    data = response.json()["data"]
    assert response.status_code == 200
    assert len(data["items"]) == 2
    assert data["unread_count"] == 2
    assert data["has_next"] is True
    assert data["next_cursor"]


def test_mark_notification_read_is_idempotent():
    repository = FakeNotificationRepository()
    item = notification()
    repository.items = [item]
    client, headers, _ = make_client(repository)

    response = client.patch(f"/v1/notifications/{item.id}/read", headers=headers)

    assert response.status_code == 200
    assert response.json()["data"]["is_read"] is True


def test_mark_unknown_notification_returns_404():
    client, headers, _ = make_client()

    response = client.patch(f"/v1/notifications/{uuid4()}/read", headers=headers)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOTIFICATION_NOT_FOUND"


def test_mark_all_notifications_read():
    client, headers, repository = make_client()

    response = client.patch("/v1/notifications/read-all", headers=headers)

    assert response.status_code == 204
    assert repository.all_read is True


def test_delete_is_scoped_to_owner_and_excludes_unread_notification():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    create_notification_tables(engine)
    with Session(engine) as session:
        target_id, other_id = uuid4(), uuid4()
        session.add_all(
            [
                Notification(id=target_id, user_id=USER_ID, type="MATCHED", title="알림", message="본문"),
                Notification(id=other_id, user_id=uuid4(), type="MATCHED", title="알림", message="본문"),
            ]
        )
        session.commit()
        repository = NotificationRepository(
            SimpleNamespace(
                execute=AsyncMock(side_effect=session.execute),
                commit=AsyncMock(side_effect=session.commit),
            )
        )
        client, headers, _ = make_client(repository)
        path = f"/v1/notifications/{target_id}"

        assert client.delete(path).status_code == 401
        forbidden = client.delete(f"/v1/notifications/{other_id}", headers=headers)
        assert forbidden.status_code == 404
        assert forbidden.json()["error"]["code"] == "NOTIFICATION_NOT_FOUND"
        assert session.get(Notification, other_id).deleted_at is None

        assert client.get("/v1/notifications", headers=headers).json()["data"]["unread_count"] == 1
        assert client.delete(path, headers=headers).status_code == 204
        deleted_at = session.get(Notification, target_id).deleted_at
        assert deleted_at is not None
        assert client.delete(path, headers=headers).status_code == 204
        assert session.get(Notification, target_id).deleted_at == deleted_at

        for query in ("", "?unread_only=true"):
            data = client.get(f"/v1/notifications{query}", headers=headers).json()["data"]
            assert data["items"] == []
            assert data["unread_count"] == 0

        assert client.patch(f"{path}/read", headers=headers).status_code == 404
    engine.dispose()


def create_notification_tables(engine):
    for model in (Notification, Photo, MatchParticipant, Postcard, Block, Report):
        model.__table__.create(engine)


def test_notification_list_resolves_scene_images_by_event():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    create_notification_tables(engine)
    partner_id, my_photo_id, partner_photo_id, match_id, postcard_id = (
        uuid4() for _ in range(5)
    )
    my_url = "https://example.com/mine.jpg"
    partner_url = "https://example.com/partner.jpg"
    events = [
        ("MATCHED", "MATCH", match_id, my_url, partner_url),
        ("POSTCARD_RECEIVED", "POSTCARD", postcard_id, my_url, partner_url),
        ("VALIDATION_PASSED", "PHOTO", my_photo_id, my_url, None),
        ("SEARCH_EXPIRED", "PHOTO", my_photo_id, my_url, None),
        ("SYSTEM", "PHOTO", my_photo_id, None, None),
        ("PHOTO_REJECTED", "PHOTO", my_photo_id, None, None),
        ("SEARCH_EXPIRED", "PHOTO", partner_photo_id, None, None),
        ("MATCHED", "MATCH", uuid4(), None, None),
    ]
    with Session(engine) as session:
        session.add_all([
            Photo(id=my_photo_id, user_id=USER_ID, image_url=my_url,
                  status="MATCHED", registered_date=date.today()),
            Photo(id=partner_photo_id, user_id=partner_id, image_url=partner_url,
                  status="MATCHED", registered_date=date.today()),
            MatchParticipant(match_id=match_id, user_id=USER_ID, photo_id=my_photo_id),
            MatchParticipant(match_id=match_id, user_id=partner_id, photo_id=partner_photo_id),
            Postcard(id=postcard_id, match_id=match_id, sender_id=partner_id,
                     receiver_id=USER_ID, content="엽서"),
        ])
        expected = {}
        for event, target_type, target_id, own, partner in events:
            item_id = uuid4()
            expected[str(item_id)] = (own, partner)
            session.add(Notification(
                id=item_id, user_id=USER_ID, type=event, target_type=target_type,
                target_id=target_id, title="알림", message="본문",
            ))
        session.commit()
        repository = NotificationRepository(SimpleNamespace(
            execute=AsyncMock(side_effect=session.execute),
        ))
        client, headers, _ = make_client(repository)

        def scene_images():
            response = client.get("/v1/notifications", headers=headers)
            assert response.status_code == 200
            return {
                item["id"]: (item["my_image_url"], item["partner_image_url"])
                for item in response.json()["data"]["items"]
            }

        assert scene_images() == expected

        session.add(Block(blocker_id=partner_id, blocked_id=USER_ID))
        session.commit()
        assert scene_images() == {item_id: (own, None) for item_id, (own, _) in expected.items()}
    engine.dispose()
