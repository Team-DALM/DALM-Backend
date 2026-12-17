import asyncio
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, insert, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.dependencies import get_home_repository, get_photo_storage
from app.auth.token_store import InMemoryRefreshTokenStore
from app.core.config import Settings
from app.db.models import Block, Match, MatchParticipant, Photo, Postcard, Report
from app.db.repositories import (
    HomeRepository,
    MatchCardRow,
    MatchDetailRow,
    MomentCounts,
    MomentRow,
    resolve_postcard_permission,
)
from app.main import create_app

TEST_SETTINGS = Settings(jwt_secret="test-secret-that-is-long-enough-for-home-apis")
USER_ID = UUID("11111111-1111-1111-1111-111111111111")


class FakeDependency:
    async def ping(self) -> None:
        return None

    async def close(self) -> None:
        return None


class FakeHomeRepository:
    def __init__(self) -> None:
        self.today_photo = None
        self.match_card = None
        self.searching_photos = []
        self.unviewed = (None, 0)
        self.viewed_at = None
        self.list_args = None
        self.match_detail = None
        self.visibility = None
        self.photos = {}
        self.deleted_photo = None

    async def get_today_photo(self, user_id, today):
        assert user_id == USER_ID
        assert isinstance(today, date)
        return self.today_photo

    async def get_match_card_for_photo(self, user_id, photo_id):
        return self.match_card

    async def get_photo(self, photo_id):
        return self.photos.get(photo_id)

    async def delete_photo(self, user_id, photo_id):
        assert user_id == USER_ID
        item = self.photos.get(photo_id)
        if item is None:
            from app.core.errors import ApiError

            raise ApiError(404, "PHOTO_NOT_FOUND", "사진을 찾을 수 없습니다.")
        self.deleted_photo = photo_id

    async def list_searching_photos(self, user_id, **kwargs):
        assert user_id == USER_ID
        self.list_args = kwargs
        return self.searching_photos

    async def list_monthly_photo_features(self, user_id, month):
        assert user_id == USER_ID
        assert month == date(2026, 12, 1)
        return [
            (datetime(2026, 12, 1, 12, tzinfo=UTC), {"scene": ["창가", "창가"]}),
            (datetime(2026, 12, 2, 12, tzinfo=UTC), {"source": ["mock"]}),
        ]

    async def list_moments(self, user_id, **kwargs):
        assert user_id == USER_ID
        self.list_args = kwargs
        return [
            MomentRow(
                photo_id=item.id,
                image_url=item.image_url,
                ai_title=item.ai_title,
                status=item.status,
                registered_at=item.registered_at,
                search_expires_at=item.search_expires_at,
                match_id=getattr(item, "match_id", None),
                matched_at=getattr(item, "matched_at", None),
                hidden=getattr(item, "hidden", False),
                postcard_permission=getattr(item, "postcard_permission", None),
            )
            for item in self.searching_photos
        ]

    async def count_moment_list(self, user_id, **kwargs):
        assert user_id == USER_ID
        self.total_count_args = kwargs
        return 5

    async def count_moments(self, user_id, **kwargs):
        assert user_id == USER_ID
        self.count_args = kwargs
        return MomentCounts(searching=3, matched=2, expired=3, hidden=1)

    async def count_monthly_received_postcards(self, user_id, month):
        assert user_id == USER_ID
        assert month == date(2026, 12, 1)
        return 4

    async def get_next_unviewed_match(self, user_id, today):
        assert user_id == USER_ID
        return self.unviewed

    async def mark_match_viewed(self, user_id, match_id):
        assert user_id == USER_ID
        return self.viewed_at

    async def get_match_detail(self, user_id, match_id):
        assert user_id == USER_ID
        return self.match_detail

    async def set_match_rating(self, user_id, match_id, rating):
        assert user_id == USER_ID
        if match_id != self.rateable_match_id:
            return False
        self.rating = rating
        return True

    async def update_match_visibility(self, user_id, match_id, *, hidden):
        assert user_id == USER_ID
        self.visibility = hidden
        return hidden


def make_client(repository: FakeHomeRepository | None) -> tuple[TestClient, str]:
    dependency = FakeDependency()
    app = create_app(
        TEST_SETTINGS,
        database=dependency,
        cache=dependency,
        refresh_store=InMemoryRefreshTokenStore(),
    )
    app.dependency_overrides[get_home_repository] = lambda: repository
    client = TestClient(app)
    token = asyncio.run(client.app.state.token_service.issue_pair(str(USER_ID))).access_token
    return client, token


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def photo(**overrides):
    values = {
        "id": uuid4(),
        "status": "SEARCHING",
        "image_url": "https://example.com/photo.jpg",
        "ai_title": "비가 그친 골목",
        "registered_at": datetime.now(UTC),
        "search_expires_at": datetime.now(UTC) + timedelta(days=6, hours=1),
        "rejection_code": None,
        "rejection_message": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_today_photo_returns_empty_contract() -> None:
    repository = FakeHomeRepository()
    client, token = make_client(repository)

    response = client.get("/v1/photos/today", headers=auth(token))

    assert response.status_code == 200
    assert response.json()["data"] == {"can_register": True, "photo": None}


def test_today_rejected_photo_can_be_registered_again() -> None:
    repository = FakeHomeRepository()
    repository.today_photo = photo(
        status="REJECTED",
        ai_title=None,
        search_expires_at=None,
        rejection_code="TOO_BLURRY",
        rejection_message="사진이 너무 흐릿해요.",
    )
    client, token = make_client(repository)

    data = client.get("/v1/photos/today", headers=auth(token)).json()["data"]

    assert data["can_register"] is True
    assert data["photo"]["rejection"] == {
        "code": "TOO_BLURRY",
        "message": "사진이 너무 흐릿해요.",
    }
    assert data["photo"]["remaining_days"] is None
    assert data["photo"]["match_viewed_at"] is None


def test_today_matched_photo_contains_partner_data() -> None:
    repository = FakeHomeRepository()
    today_photo = photo(status="MATCHED", search_expires_at=None)
    repository.today_photo = today_photo
    repository.match_card = MatchCardRow(
        uuid4(),
        today_photo.id,
        today_photo.image_url,
        "https://example.com/partner.jpg",
        "서로 다른 날의 빛",
        datetime.now(UTC),
    )
    client, token = make_client(repository)

    result = client.get("/v1/photos/today", headers=auth(token)).json()["data"]["photo"]

    assert result["match_id"] == str(repository.match_card.match_id)
    assert result["partner_image_url"] == "https://example.com/partner.jpg"
    assert result["matched_at"] is not None


@pytest.fixture
def today_match():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    engine.dialect.type_compiler_instance.visit_UUID = lambda *_args, **_kwargs: "TEXT"
    # The card query does not use the match's PostgreSQL-only JSONB column.
    engine.dialect.type_compiler_instance.visit_JSONB = (
        engine.dialect.type_compiler_instance.visit_JSON
    )
    tables = [Photo, Match, MatchParticipant, Block, Report, Postcard]
    Photo.metadata.create_all(engine, tables=[model.__table__ for model in tables])
    partner_id, photo_id, partner_photo_id, match_id = (uuid4() for _ in range(4))
    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    with engine.begin() as connection:
        connection.execute(insert(Photo), [
            {
                "id": id_, "user_id": user_id, "status": "MATCHED",
                "image_url": f"https://example.com/{id_}.jpg", "registered_date": today,
                "storage_key": f"photos/{id_}.webp",
            }
            for id_, user_id in [(photo_id, USER_ID), (partner_photo_id, partner_id)]
        ])
        connection.execute(insert(Match), {"id": match_id, "explanation": "닮은 빛"})
        connection.execute(insert(MatchParticipant), [
            {"match_id": match_id, "user_id": USER_ID, "photo_id": photo_id},
            {"match_id": match_id, "user_id": partner_id, "photo_id": partner_photo_id},
        ])

    class AsyncTestSession:
        def __init__(self, session):
            self.session = session

        async def get(self, *args, **kwargs):
            return self.session.get(*args, **kwargs)

        async def execute(self, *args, **kwargs):
            return self.session.execute(*args, **kwargs)

        async def commit(self):
            self.session.commit()

    def repository_for_request():
        with Session(engine) as session:
            yield HomeRepository(AsyncTestSession(session))

    client, token = make_client(None)
    client.app.dependency_overrides[get_home_repository] = repository_for_request
    partner_token = asyncio.run(
        client.app.state.token_service.issue_pair(str(partner_id))
    ).access_token
    try:
        yield client, token, partner_token, engine, match_id, partner_id, partner_photo_id
    finally:
        engine.dispose()


def test_today_match_viewed_at_persists_per_participant(today_match):
    client, token, partner_token, _, match_id, _, _ = today_match
    path = "/v1/photos/today"
    assert client.get(path, headers=auth(token)).json()["data"]["photo"]["match_viewed_at"] is None

    viewed_path = f"/v1/matches/{match_id}/viewed"
    response = client.patch(viewed_path, headers=auth(token))
    assert response.status_code == 200
    viewed_at = response.json()["data"]["viewed_at"]
    assert datetime.fromisoformat(viewed_at)

    photo_data = client.get(path, headers=auth(token)).json()["data"]["photo"]
    assert photo_data["match_viewed_at"] == viewed_at
    assert photo_data["partner_image_url"]
    assert client.get(path, headers=auth(partner_token)).json()["data"]["photo"]["match_viewed_at"] is None
    assert client.patch(viewed_path, headers=auth(token)).json()["data"]["viewed_at"] == viewed_at


@pytest.mark.parametrize("restriction", [
    "hidden", "blocked_by_me", "blocked_by_partner", "reported_photo", "reported_user", "deleted",
])
def test_match_restriction_hides_partner_photo_and_blocks_url_reissue(today_match, restriction):
    client, token, partner_token, engine, match_id, partner_id, partner_photo_id = today_match
    issued_keys = []

    class RecordingStorage:
        async def signed_url(self, key, expires_in):
            issued_keys.append(key)
            return "https://example.com/signed"

    client.app.dependency_overrides[get_photo_storage] = RecordingStorage
    path = f"/v1/photos/{partner_photo_id}/image"
    original = client.get(path, headers=auth(token), follow_redirects=False)
    assert original.status_code == 307
    assert original.headers["location"] == "https://example.com/signed"
    assert original.headers["cache-control"].startswith("private, max-age=")
    assert issued_keys == [f"photos/{partner_photo_id}.webp"]
    assert client.patch(f"/v1/matches/{match_id}/viewed", headers=auth(token)).status_code == 200
    with engine.begin() as connection:
        if restriction == "hidden":
            connection.execute(
                update(MatchParticipant)
                .where(MatchParticipant.user_id == USER_ID)
                .values(hidden_at=datetime.now(UTC))
            )
        elif restriction == "deleted":
            connection.execute(
                update(Photo).where(Photo.id == partner_photo_id)
                .values(status="DELETED", deleted_at=datetime.now(UTC))
            )
        elif restriction.startswith("blocked"):
            blocker, blocked = (
                (USER_ID, partner_id) if restriction == "blocked_by_me" else (partner_id, USER_ID)
            )
            connection.execute(insert(Block), {"blocker_id": blocker, "blocked_id": blocked})
        else:
            target_type, target_id = (
                ("PHOTO", partner_photo_id) if restriction == "reported_photo" else ("USER", partner_id)
            )
            connection.execute(insert(Report), {
                "reporter_id": USER_ID, "target_type": target_type,
                "target_id": target_id, "reason_code": "OTHER",
            })

    result = client.get("/v1/photos/today", headers=auth(token)).json()["data"]["photo"]
    assert result["partner_image_url"] is None
    assert result["match_viewed_at"] is None

    reissue = client.get(path, headers=auth(token), follow_redirects=False)
    assert reissue.status_code == (404 if restriction == "deleted" else 403)
    assert "location" not in reissue.headers
    assert issued_keys == [f"photos/{partner_photo_id}.webp"]

    if restriction != "deleted":
        owned = client.get(path, headers=auth(partner_token), follow_redirects=False)
        assert owned.status_code == 307


def test_get_photo_checks_owner_and_returns_detail() -> None:
    repository = FakeHomeRepository()
    item = photo(user_id=USER_ID)
    repository.photos[item.id] = item
    client, token = make_client(repository)

    response = client.get(f"/v1/photos/{item.id}", headers=auth(token))

    assert response.status_code == 200
    assert response.json()["data"]["id"] == str(item.id)


def test_get_someone_elses_photo_returns_403() -> None:
    repository = FakeHomeRepository()
    item = photo(user_id=uuid4())
    repository.photos[item.id] = item
    client, token = make_client(repository)

    response = client.get(f"/v1/photos/{item.id}", headers=auth(token))

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "PHOTO_NOT_OWNED"


def test_delete_photo_returns_204() -> None:
    repository = FakeHomeRepository()
    item = photo(user_id=USER_ID)
    repository.photos[item.id] = item
    client, token = make_client(repository)

    response = client.delete(f"/v1/photos/{item.id}", headers=auth(token))

    assert response.status_code == 204
    assert repository.deleted_photo == item.id


def test_searching_moments_exclude_today_and_paginate() -> None:
    repository = FakeHomeRepository()
    repository.searching_photos = [photo() for _ in range(3)]
    client, token = make_client(repository)

    response = client.get(
        "/v1/moments?status=SEARCHING&exclude_today=true&size=2",
        headers=auth(token),
    )
    data = response.json()["data"]

    assert response.status_code == 200
    assert len(data["items"]) == 2
    assert data["items"][0]["photo_id"]
    assert data["items"][0]["remaining_days"] == 7
    assert data["has_next"] is True
    assert data["next_cursor"] is not None
    assert data["searching_count"] == 3
    assert data["matched_count"] == 2
    assert data["total_count"] == 5
    assert data["hidden_count"] == 1
    assert data["expired_count"] == 3
    assert repository.list_args["exclude_today"] is True
    assert repository.list_args["size"] == 2
    assert repository.list_args["month"] is None
    assert repository.count_args["month"] is None
    assert repository.total_count_args["month"] is None


def test_matched_moments_include_match_and_postcard_state() -> None:
    repository = FakeHomeRepository()
    match_id = uuid4()
    matched_at = datetime.now(UTC)
    repository.searching_photos = [
        photo(
            status="MATCHED",
            search_expires_at=None,
            match_id=match_id,
            matched_at=matched_at,
            postcard_permission="WAITING_FOR_REPLY",
        )
    ]
    client, token = make_client(repository)

    response = client.get("/v1/moments?status=MATCHED", headers=auth(token))
    item = response.json()["data"]["items"][0]

    assert response.status_code == 200
    assert item["match_id"] == str(match_id)
    assert item["matched_at"] == matched_at.isoformat().replace("+00:00", "Z")
    assert item["postcard_permission"] == "WAITING_FOR_REPLY"


def test_postcard_permission_covers_send_order_and_block_state() -> None:
    user_id = uuid4()
    partner_id = uuid4()
    assert (
        resolve_postcard_permission(
            blocked=False,
            user_is_first_sender=True,
            last_sender_id=None,
            user_id=user_id,
        )
        == "CAN_SEND"
    )
    assert (
        resolve_postcard_permission(
            blocked=True,
            user_is_first_sender=True,
            last_sender_id=None,
            user_id=user_id,
        )
        == "BLOCKED"
    )
    assert (
        resolve_postcard_permission(
            blocked=False,
            user_is_first_sender=True,
            last_sender_id=user_id,
            user_id=user_id,
        )
        == "WAITING_FOR_REPLY"
    )
    assert (
        resolve_postcard_permission(
            blocked=False,
            user_is_first_sender=False,
            last_sender_id=None,
            user_id=user_id,
        )
        == "WAITING_FOR_FIRST"
    )
    assert (
        resolve_postcard_permission(
            blocked=False,
            user_is_first_sender=False,
            last_sender_id=partner_id,
            user_id=user_id,
        )
        == "CAN_SEND"
    )


def test_moment_query_with_postcard_state_compiles_for_postgresql() -> None:
    class CompilingSession:
        async def execute(self, statement):
            statement.compile(dialect=postgresql.dialect())
            return SimpleNamespace(all=list)

    rows = asyncio.run(
        HomeRepository(CompilingSession()).list_moments(  # type: ignore[arg-type]
            USER_ID,
            status="MATCHED",
            today=datetime.now(UTC).date(),
            exclude_today=False,
            size=20,
            cursor=None,
        )
    )

    assert rows == []


def test_unviewed_match_and_idempotent_view_contract() -> None:
    repository = FakeHomeRepository()
    match_id = uuid4()
    matched_at = datetime.now(UTC)
    repository.unviewed = (
        MatchCardRow(
            match_id,
            uuid4(),
            "https://example.com/mine.jpg",
            "https://example.com/partner.jpg",
            "닮은 순간",
            matched_at,
        ),
        2,
    )
    repository.viewed_at = matched_at + timedelta(minutes=1)
    client, token = make_client(repository)

    unviewed = client.get("/v1/matches/unviewed/next", headers=auth(token)).json()["data"]
    viewed = client.patch(f"/v1/matches/{match_id}/viewed", headers=auth(token)).json()["data"]

    assert unviewed["match"]["match_id"] == str(match_id)
    assert unviewed["unviewed_match_count"] == 2
    assert viewed == {
        "match_id": str(match_id),
        "viewed_at": repository.viewed_at.isoformat().replace("+00:00", "Z"),
    }


def test_viewing_unknown_match_returns_404() -> None:
    repository = FakeHomeRepository()
    client, token = make_client(repository)

    response = client.patch(f"/v1/matches/{uuid4()}/viewed", headers=auth(token))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "MATCH_NOT_FOUND"


def test_match_detail_returns_both_photos_and_partner() -> None:
    repository = FakeHomeRepository()
    now = datetime.now(UTC)
    match_id = uuid4()
    repository.match_detail = MatchDetailRow(
        match_id=match_id,
        my_photo_id=uuid4(),
        my_image_url="https://example.com/mine.jpg",
        my_registered_at=now - timedelta(days=2),
        my_deleted=False,
        partner_photo_id=uuid4(),
        partner_image_url="https://example.com/partner.jpg",
        partner_registered_at=now - timedelta(days=1),
        partner_deleted=False,
        partner_id=uuid4(),
        partner_nickname="나란",
        explanation="빛과 구도가 닮았어요.",
        matched_at=now,
        hidden=False,
        postcard_permission="CAN_SEND",
        partner_language="ja",
    )
    client, token = make_client(repository)

    response = client.get(f"/v1/matches/{match_id}", headers=auth(token))

    assert response.status_code == 200
    assert response.json()["data"]["partner"]["nickname"] == "나란"
    assert response.json()["data"]["postcard_permission"] == "CAN_SEND"
    assert response.json()["data"]["partner_language"] == "ja"


def test_match_visibility_can_hide_and_restore() -> None:
    repository = FakeHomeRepository()
    client, token = make_client(repository)
    match_id = uuid4()

    hidden = client.patch(
        f"/v1/matches/{match_id}/visibility",
        headers=auth(token),
        json={"hidden": True},
    )
    restored = client.patch(
        f"/v1/matches/{match_id}/visibility",
        headers=auth(token),
        json={"hidden": False},
    )

    assert hidden.json()["data"]["hidden"] is True
    assert restored.json()["data"]["hidden"] is False
    assert repository.visibility is False


def test_legacy_rejected_photo_returns_reason_in_today_and_detail():
    repository = FakeHomeRepository()
    rejected = photo(
        user_id=USER_ID, status="REJECTED", rejection_code=None,
        rejection_message="사진 확인이 지연됐습니다. 다시 등록해주세요.",
    )
    repository.today_photo = rejected
    repository.photos[rejected.id] = rejected
    client, token = make_client(repository)
    today = client.get("/v1/photos/today", headers=auth(token)).json()["data"]
    detail = client.get(f"/v1/photos/{rejected.id}", headers=auth(token)).json()["data"]
    expected = {"code": "VALIDATION_FAILED", "message": rejected.rejection_message}
    assert today["can_register"] is True
    assert today["photo"]["rejection"] == expected
    assert detail["rejection"] == expected


def test_current_month_applies_to_moment_list_and_counts() -> None:
    repository = FakeHomeRepository()
    client, token = make_client(repository)

    response = client.get("/v1/moments?month=current", headers=auth(token))

    assert response.status_code == 200
    assert repository.list_args["month"] == repository.count_args["month"]
    assert repository.list_args["month"] == datetime.now(ZoneInfo("Asia/Seoul")).date().replace(
        day=1
    )


@pytest.mark.parametrize("photo_status", ["SEARCHING", "MATCHED", "EXPIRED"])
def test_explicit_moment_month_applies_to_status_pages_and_counts(photo_status) -> None:
    repository = FakeHomeRepository()
    first, second = [photo(status=photo_status) for _ in range(2)]
    repository.searching_photos = [first, second]
    client, token = make_client(repository)
    params = {"month": "2026-11", "status": photo_status, "size": 1}

    response = client.get("/v1/moments", headers=auth(token), params=params)
    assert response.status_code == 200
    cursor = response.json()["data"]["next_cursor"]
    assert cursor is not None

    repository.searching_photos = [second]
    response = client.get("/v1/moments", headers=auth(token), params={**params, "cursor": cursor})
    assert response.status_code == 200
    assert response.json()["data"]["items"][0]["photo_id"] == str(second.id)
    assert repository.list_args["cursor"] == (first.registered_at, first.id)
    assert repository.list_args["status"] == repository.total_count_args["status"] == photo_status
    assert repository.list_args["month"] == date(2026, 11, 1)
    assert repository.count_args["month"] == repository.list_args["month"]
    assert repository.total_count_args["month"] == repository.list_args["month"]


def test_moment_month_uses_seoul_registration_date(today_match) -> None:
    client, token, _, engine, _, _, _ = today_match
    seoul = ZoneInfo("Asia/Seoul")
    before, first, last, after = [uuid4() for _ in range(4)]
    rows = [
        (before, datetime(2020, 10, 31, 14, 59, tzinfo=UTC)),
        (first, datetime(2020, 10, 31, 15, 0, tzinfo=UTC)),
        (last, datetime(2020, 11, 30, 14, 59, tzinfo=UTC)),
        (after, datetime(2020, 11, 30, 15, 0, tzinfo=UTC)),
    ]
    with engine.begin() as connection:
        connection.execute(insert(Photo), [
            {
                "id": photo_id, "user_id": USER_ID, "status": "EXPIRED",
                "image_url": f"https://example.com/{photo_id}.jpg",
                "storage_key": f"photos/{photo_id}.webp",
                "registered_date": registered_at.astimezone(seoul).date(),
                "registered_at": registered_at,
            }
            for photo_id, registered_at in rows
        ])

    response = client.get("/v1/moments?month=2020-11&status=EXPIRED", headers=auth(token))
    assert response.status_code == 200
    data = response.json()["data"]
    assert [item["photo_id"] for item in data["items"]] == [str(last), str(first)]
    assert data["total_count"] == data["expired_count"] == 2


@pytest.mark.parametrize("month", ["", "2026-1", "2026-00", "2026-13", "0000-11", "2026-11-01"])
def test_moments_reject_invalid_month(month) -> None:
    client, token = make_client(FakeHomeRepository())

    assert client.get("/v1/moments", headers=auth(token), params={"month": month}).status_code == 422


def test_match_rating_can_be_updated_only_for_a_participating_match() -> None:
    repository = FakeHomeRepository()
    repository.rateable_match_id = uuid4()
    client, token = make_client(repository)
    url = f"/v1/matches/{repository.rateable_match_id}/rating"

    for rating in ("LIKE", "SOMEWHAT_SIMILAR", "UNSURE", "DISLIKE"):
        response = client.put(url, headers=auth(token), json={"rating": rating})
        assert response.status_code == 200
        assert response.json()["data"] == {
            "match_id": str(repository.rateable_match_id),
            "rating": rating,
        }
        assert repository.rating == rating

    assert client.put(url, headers=auth(token), json={"rating": "OTHER"}).status_code == 422
    assert client.put(
        f"/v1/matches/{uuid4()}/rating", headers=auth(token), json={"rating": "LIKE"}
    ).status_code == 404


def test_monthly_summary_counts_actual_tags_and_seoul_hours() -> None:
    client, token = make_client(FakeHomeRepository())
    response = client.get("/v1/moments/monthly-summary?month=2026-12", headers=auth(token))

    assert response.status_code == 200
    assert response.json()["data"] == {
        "month": "2026-12",
        "summary_text": "이번 달에는 ‘창가’ 장면을 가장 많이 담았어요.",
        "photo_count": 2,
        "matched_count": 2,
        "received_postcard_count": 4,
        "analyzed_photo_count": 1,
        "registration_hours": {"21": 2},
        "peak_registration_time_range": {"start_time": "21:00", "end_time": "24:00"},
        "feature_counts": {"scene": {"창가": 1}},
        "feature_percentages": {"scene": {"창가": 100}},
        "feature_labels": {"scene": {"창가": "창가"}},
    }


def test_monthly_summary_shows_korean_names_for_ai_label_codes() -> None:
    repository = FakeHomeRepository()

    async def ai_labels(user_id, month):
        return [
            (datetime(2026, 12, 1, 12, tzinfo=UTC),
             {"scene": ["alley", "evening"], "objects": ["umbrella"], "mood": ["calm"]}),
            (datetime(2026, 12, 2, 12, tzinfo=UTC), {"scene": ["alley"], "objects": ["new_code"]}),
        ]

    repository.list_monthly_photo_features = ai_labels
    client, token = make_client(repository)
    data = client.get(
        "/v1/moments/monthly-summary?month=2026-12", headers=auth(token)
    ).json()["data"]

    assert data["summary_text"] == "이번 달에는 ‘골목’ 장면을 가장 많이 담았어요."
    assert data["feature_counts"] == {
        "scene": {"골목": 2, "저녁": 1},
        "objects": {"우산": 1, "new_code": 1},
        "mood": {"차분한": 1},
    }
    assert data["feature_percentages"]["scene"] == {"골목": 100, "저녁": 50}
