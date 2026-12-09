import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.dependencies import get_postcard_repository
from app.main import create_app
from app.models import Notification, Postcard
from app.repositories import PostcardRepository, PostcardRow
from app.token_store import InMemoryRefreshTokenStore

SETTINGS = Settings(jwt_secret="test-secret-that-is-long-enough-for-postcard-tests")
USER_ID = UUID("11111111-1111-1111-1111-111111111111")


class FakeDependency:
    async def ping(self):
        pass

    async def close(self):
        pass


def row(index=0, read=False):
    return PostcardRow(
        uuid4(),
        uuid4(),
        USER_ID,
        "달음",
        uuid4(),
        "나란",
        "반가워요",
        datetime.now(UTC) if read else None,
        datetime.now(UTC) - timedelta(minutes=index),
        "https://example.com/moment.jpg",
    )


class FakePostcardRepository:
    def __init__(self):
        self.rows = []
        self.sent = None
        self.deleted = None
        self.hidden_ids = set()

    async def send(self, user_id, match_id, content, idempotency_key):
        self.sent = (user_id, match_id, content, idempotency_key)
        item = row()
        self.rows = [item]
        return item

    async def list(self, user_id, **kwargs):
        assert user_id == USER_ID
        return [
            item for item in self.rows
            if (item.id in self.hidden_ids) == kwargs["hidden"]
            and (kwargs.get("match_id") is None or item.match_id == kwargs["match_id"])
        ]

    async def count(self, user_id, *, mailbox, hidden, match_id=None):
        return len(await self.list(user_id, mailbox=mailbox, hidden=hidden, match_id=match_id))

    async def set_visibility(self, user_id, postcard_id, *, hidden):
        assert user_id == USER_ID
        if hidden:
            self.hidden_ids.add(postcard_id)
        else:
            self.hidden_ids.discard(postcard_id)

    async def get(self, user_id, postcard_id):
        return self.rows[0]

    async def mark_read(self, user_id, postcard_id):
        item = self.rows[0]
        return (
            PostcardRow(*item.__dict__.values())
            if item.read_at
            else PostcardRow(
                item.id,
                item.match_id,
                item.sender_id,
                item.sender_nickname,
                item.receiver_id,
                item.receiver_nickname,
                item.content,
                datetime.now(UTC),
                item.sent_at,
                item.moment_thumbnail_url,
            )
        )

    async def delete(self, user_id, postcard_id):
        self.deleted = postcard_id


def make_client(repository=None):
    dependency = FakeDependency()
    repository = repository or FakePostcardRepository()
    app = create_app(
        SETTINGS,
        database=dependency,
        cache=dependency,
        refresh_store=InMemoryRefreshTokenStore(),
    )
    app.dependency_overrides[get_postcard_repository] = lambda: repository
    client = TestClient(app)
    token = asyncio.run(client.app.state.token_service.issue_pair(str(USER_ID))).access_token
    return client, {"Authorization": f"Bearer {token}"}, repository


def test_send_postcard_trims_content():
    client, headers, repository = make_client()
    match_id = uuid4()
    idempotency_key = uuid4()

    response = client.post(
        f"/v1/matches/{match_id}/postcards",
        headers={**headers, "Idempotency-Key": str(idempotency_key)},
        json={"content": "  반가워요  "},
    )

    assert response.status_code == 201
    assert repository.sent == (USER_ID, match_id, "반가워요", idempotency_key)


def test_send_postcard_rejects_blank_content():
    client, headers, repository = make_client()

    response = client.post(
        f"/v1/matches/{uuid4()}/postcards", headers=headers, json={"content": "   "}
    )

    assert response.status_code == 422
    assert repository.sent is None


@pytest.mark.parametrize(
    ("content", "code"),
    [
        ("씨발 다시 연락하지 마", "POSTCARD_PROFANITY_NOT_ALLOWED"),
        ("씨\u200b발!", "POSTCARD_PROFANITY_NOT_ALLOWED"),
        ("이 개*새*끼야", "POSTCARD_PROFANITY_NOT_ALLOWED"),
        ("정말 시.발!", "POSTCARD_PROFANITY_NOT_ALLOWED"),
        ("ㅅㅂ", "POSTCARD_PROFANITY_NOT_ALLOWED"),
        ("ＦＵＣＫ you", "POSTCARD_PROFANITY_NOT_ALLOWED"),
        ("０１０－１２３４－５６７８로 연락해", "POSTCARD_CONTACT_INFO_NOT_ALLOWED"),
        ("+82 (0)10 1234 5678", "POSTCARD_CONTACT_INFO_NOT_ALLOWED"),
        ("02-123-4567", "POSTCARD_CONTACT_INFO_NOT_ALLOWED"),
        ("연락은 01012345678", "POSTCARD_CONTACT_INFO_NOT_ALLOWED"),
        ("010\u200b-1234-5678", "POSTCARD_CONTACT_INFO_NOT_ALLOWED"),
        ("카카오 톡 아이디는 test.user_12", "POSTCARD_CONTACT_INFO_NOT_ALLOWED"),
        ("KakaoTalk ID: wave12", "POSTCARD_CONTACT_INFO_NOT_ALLOWED"),
        ("카톡: 물결12", "POSTCARD_CONTACT_INFO_NOT_ALLOWED"),
        ("user @ example . com", "POSTCARD_CONTACT_INFO_NOT_ALLOWED"),
        ("인스타 @wave12", "POSTCARD_CONTACT_INFO_NOT_ALLOWED"),
        ("open.kakao.com/o/demo", "POSTCARD_CONTACT_INFO_NOT_ALLOWED"),
        ("\u200b\u200d", "INVALID_POSTCARD_CONTENT"),
    ],
)
def test_send_postcard_filters_before_writing_or_notifying(content, code):
    session = Mock()
    session.execute = AsyncMock(side_effect=AssertionError("Blocked text reached the database"))
    session.commit = AsyncMock()
    client, headers, _ = make_client(PostcardRepository(session))

    response = client.post(
        f"/v1/matches/{uuid4()}/postcards", headers=headers, json={"content": content}
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == code
    session.execute.assert_not_awaited()
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


@pytest.mark.parametrize(
    "content",
    [
        "시발점에서 본 하늘이 정말 예뻤어요!",
        "나는 당시 발자국을 따라 걸었어요.",
        "2026-12-09 오후 3시 사진이에요.",
        "카카오톡 앱에서 찍은 사진처럼 따뜻하네요.",
        "A class assignment about the old town",
        "  ＤＡＬＭ에서 본 구름 ☁️  ",
    ],
)
def test_send_postcard_preserves_allowed_text(content):
    match_id = uuid4()
    session = Mock()
    session.execute = AsyncMock(side_effect=[
        Mock(all=Mock(return_value=[
            (SimpleNamespace(user_id=USER_ID), None),
            (SimpleNamespace(user_id=uuid4()), None),
        ])),
        Mock(first=Mock(return_value=None)),
        Mock(scalar_one_or_none=Mock(return_value=None)),
    ])
    session.commit = AsyncMock()
    repository = PostcardRepository(session)
    repository.get = AsyncMock(return_value=row())
    client, headers, _ = make_client(repository)

    response = client.post(f"/v1/matches/{match_id}/postcards", headers=headers, json={"content": content})

    assert response.status_code == 201
    postcard, notification = [call.args[0] for call in session.add.call_args_list]
    assert isinstance(postcard, Postcard)
    assert postcard.content == content.strip()
    assert isinstance(notification, Notification)
    assert notification.type == "POSTCARD_RECEIVED"
    session.commit.assert_awaited_once()


def test_send_postcard_preserves_accepted_idempotent_replays():
    session = Mock()
    existing = row()
    session.execute = AsyncMock(return_value=Mock(scalar_one_or_none=Mock(return_value=existing.id)))
    session.commit = AsyncMock()
    repository = PostcardRepository(session)
    repository.get = AsyncMock(return_value=existing)
    client, headers, _ = make_client(repository)

    response = client.post(
        f"/v1/matches/{existing.match_id}/postcards",
        headers={**headers, "Idempotency-Key": str(uuid4())},
        json={"content": "기존에 발송한 엽서 010-1234-5678"},
    )

    assert response.status_code == 201
    assert response.json()["data"]["id"] == str(existing.id)
    repository.get.assert_awaited_once_with(USER_ID, existing.id)
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


def test_list_postcards_uses_cursor_pagination():
    repository = FakePostcardRepository()
    repository.rows = [row(i) for i in range(3)]
    client, headers, _ = make_client(repository)

    response = client.get("/v1/postcards/received?size=2", headers=headers)

    data = response.json()["data"]
    assert len(data["items"]) == 2
    assert data["total_count"] == 3
    assert data["has_next"] is True
    assert data["next_cursor"]


def test_list_postcards_for_one_match_counts_only_that_match():
    repository = FakePostcardRepository()
    wanted, other = row(), row(1)
    repository.rows = [wanted, other]
    client, headers, _ = make_client(repository)

    for folder in ("received", "sent"):
        response = client.get(
            f"/v1/postcards/{folder}", headers=headers,
            params={"match_id": str(wanted.match_id)},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert [item["id"] for item in data["items"]] == [str(wanted.id)]
        assert data["total_count"] == 1


def test_read_and_delete_postcard():
    repository = FakePostcardRepository()
    item = row()
    repository.rows = [item]
    client, headers, _ = make_client(repository)

    read = client.patch(f"/v1/postcards/{item.id}/read", headers=headers)
    deleted = client.delete(f"/v1/postcards/{item.id}", headers=headers)

    assert read.status_code == 200
    assert read.json()["data"]["is_read"] is True
    assert deleted.status_code == 204
    assert repository.deleted == item.id


def test_hidden_postcard_can_be_listed_and_restored():
    client, headers, repository = make_client()
    item = row()
    repository.rows = [item]
    url = f"/v1/postcards/{item.id}/visibility"

    assert client.patch(url, headers=headers, json={"hidden": True}).json()["data"]["hidden"]
    assert client.get("/v1/postcards/received", headers=headers).json()["data"]["items"] == []
    hidden = client.get("/v1/postcards/received?hidden=true", headers=headers).json()["data"]
    assert hidden["items"][0]["id"] == str(item.id)

    assert client.patch(url, headers=headers, json={"hidden": False}).status_code == 200
    restored = client.get("/v1/postcards/received", headers=headers).json()["data"]
    assert restored["items"][0]["id"] == str(item.id)
