import asyncio
import unicodedata
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.errors import ApiError
from app.db.models import User
from app.db.repositories import UserRepository
from tests.test_users import USER_ID, auth, make_client

TERMS = {"service_terms_agreed": "true", "privacy_policy_agreed": "true", "age_14_confirmed": "true"}


def onboard(nickname, headers=None):
    client, token, repository = make_client()
    response = client.post(
        "/v1/users/onboarding", headers={**auth(token), **(headers or {})},
        data={"nickname": nickname, **TERMS},
    )
    return response, repository


@pytest.mark.parametrize("nickname", [
    "노을빛여행자", "노을빛여행자27",               # 한국어: 붙여 씀
    "Dusk Walker", "Dusk Walker 27",              # 영어: 공백 1개, 숫자 앞 공백
    "夕焼けの旅人", "夕焼けの旅人27",               # 일본어: 한자·히라가나 'の'
    "カタカナのタビビト", "ひらがなのたびびと",
    "Twilight Wanderer 27",                       # 영어 최장 예시 20자
    "ab",
])
def test_app_generated_nicknames_pass(nickname):
    response, repository = onboard(nickname)
    assert response.status_code == 201, response.json()
    assert repository.onboarding_values["nickname"] == nickname


def test_nickname_is_trimmed_and_nfc_normalized():
    decomposed = unicodedata.normalize("NFD", "がぎ")  # 'が'를 'か'+결합 탁점으로 보냄
    response, repository = onboard(f"  {decomposed}의 旅人 ")
    assert response.status_code == 201
    assert repository.onboarding_values["nickname"] == "がぎ의 旅人"


@pytest.mark.parametrize(("nickname", "message"), [
    ("a", "닉네임은 2~20자로 입력해주세요."),
    ("   가   ", "닉네임은 2~20자로 입력해주세요."),
    ("Twilight Wanderers 27", "닉네임은 2~20자로 입력해주세요."),  # 21자
    ("노을\n여행자", "닉네임에 쓸 수 없는 문자가 있어요."),
    ("노을\u200b여행자", "닉네임에 쓸 수 없는 문자가 있어요."),  # 보이지 않는 공백
])
def test_invalid_nicknames_are_rejected(nickname, message):
    response, _ = onboard(nickname)
    assert response.status_code == 422
    assert response.json()["error"] == {
        **response.json()["error"], "code": "INVALID_NICKNAME", "message": message
    }


def test_length_is_counted_in_characters_not_bytes():
    nickname = "夕" * 20  # UTF-8로 60바이트
    assert onboard(nickname)[0].status_code == 201
    assert onboard("夕" * 21)[0].status_code == 422


def test_invalid_nickname_message_follows_language():
    response, _ = onboard("a", {"Accept-Language": "en"})
    assert response.json()["error"]["message"] == "Nicknames must be 2–20 characters."


def test_database_column_fits_maximum_length():
    assert User.__table__.c.nickname.type.length == 20


def _repository_with_conflict(user):
    session = Mock()
    session.get = AsyncMock(return_value=user)
    session.execute = AsyncMock(return_value=Mock(scalar_one_or_none=Mock(return_value=user)))
    session.add_all = Mock()
    session.commit = AsyncMock(side_effect=IntegrityError("insert", {}, Exception("users_nickname_key")))
    session.rollback = AsyncMock()
    return UserRepository(session), session


def test_duplicate_nickname_on_onboarding_is_409_conflict():
    user = SimpleNamespace(status="ACTIVE", onboarding_required=True, nickname=None)
    repository, session = _repository_with_conflict(user)
    with pytest.raises(ApiError) as error:
        asyncio.run(repository.complete_onboarding(
            USER_ID, nickname="노을빛여행자", bio=None, marketing_agreed=False,
            service_terms_version="1.0", privacy_policy_version="1.0",
        ))
    assert (error.value.status_code, error.value.code) == (409, "NICKNAME_CONFLICT")
    session.rollback.assert_awaited_once()


def test_duplicate_nickname_on_profile_update_is_409_conflict():
    user = SimpleNamespace(status="ACTIVE", onboarding_required=False, nickname="달음")
    repository, _ = _repository_with_conflict(user)
    with pytest.raises(ApiError) as error:
        asyncio.run(repository.update_profile(
            USER_ID, nickname="Dusk Walker", bio=None, update_bio=False
        ))
    assert (error.value.status_code, error.value.code) == (409, "NICKNAME_CONFLICT")


def test_nickname_rules_are_in_openapi():
    client, _, _ = make_client()
    schema = client.get("/openapi.json").json()["components"]["schemas"]
    field = schema["Body_complete_onboarding_v1_users_onboarding_post"]["properties"]["nickname"]
    assert (field["minLength"], field["maxLength"]) == (2, 20)
    assert "문자 수" in field["description"]
