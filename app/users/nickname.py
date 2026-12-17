"""닉네임 규칙.

- 앞뒤 공백을 지우고 유니코드 NFC로 정규화한 뒤 검사·저장한다(같은 글자가 다른 코드로 들어와
  중복 검사를 피하지 못하게 함).
- 길이는 바이트가 아니라 문자(코드 포인트) 수로 2~20자. PostgreSQL varchar(20)도 문자 수로 센다.
- 한글·영문·일본어(히라가나·가타카나·한자)·숫자·공백·기호를 쓸 수 있다. 줄바꿈·탭 같은 제어 문자,
  보이지 않는 서식 문자(Cf), 사용자 정의·미할당 문자, 줄·문단 구분자는 쓸 수 없다.
- 중복은 DB 유니크 제약(users.nickname)으로 막고 409 NICKNAME_CONFLICT를 준다. 대소문자는 구분한다.
"""

import unicodedata

NICKNAME_MIN_LENGTH = 2
NICKNAME_MAX_LENGTH = 20
NICKNAME_RULE_DESCRIPTION = (
    "앞뒤 공백을 지운 뒤 2~20자(바이트가 아닌 문자 수, 유니코드 NFC 기준). "
    "한글·영문·일본어(히라가나·가타카나·한자)·숫자·공백·기호를 쓸 수 있고, 제어 문자(줄바꿈·탭 등)와 "
    "보이지 않는 서식 문자는 쓸 수 없다. 길이를 어기면 422 INVALID_NICKNAME, 이미 쓰는 닉네임이면 "
    "409 NICKNAME_CONFLICT"
)
_FORBIDDEN_CATEGORIES = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}


def normalize_nickname(value: str) -> str:
    return unicodedata.normalize("NFC", value).strip()


def nickname_characters_allowed(nickname: str) -> bool:
    return all(unicodedata.category(char) not in _FORBIDDEN_CATEGORIES for char in nickname)
