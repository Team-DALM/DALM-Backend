"""Check new postcard messages locally before publication."""

import re
import unicodedata

from app.core.errors import ApiError

# Keep common legitimate words such as "시발점" valid and avoid substring
# checks for English words that also appear inside ordinary vocabulary.
_KOREAN_ABUSE = re.compile(
    r"(?:씨|씹)[\s._*~-]{0,3}(?:발|팔)"
    r"|(?<![가-힣])시[\s._*~-]{0,3}발(?!점|역|지|편|차|하|했)"
    r"|개[\s._*~-]{0,3}새[\s._*~-]{0,3}(?:끼|기)"
    r"|병[\s._*~-]{0,3}신(?!년)"
    r"|존[\s._*~-]{0,3}나"
    r"|꺼[\s._*~-]{0,3}져"
    r"|(?<!\w)(?:ᄉ[\s._*~-]{0,3}ᄇ|ᄇ[\s._*~-]{0,3}ᄉ)(?!\w)"
)
_ENGLISH_ABUSE = re.compile(
    r"(?<![a-z0-9])(?:fuck(?:ed|er|ers|ing|s)?|shit(?:ty)?|bitch(?:es)?|assholes?)(?![a-z0-9])"
)


def _normalize(content: str) -> str:
    # Normalize only the comparison text, preserving the sender's original message.
    visible = "".join(char for char in content if unicodedata.category(char) != "Cf")
    return unicodedata.normalize("NFKC", visible).casefold()


def contains_profanity(content: str) -> bool:
    """보낼 때 원문 검사와 같은 규칙. AI 번역 결과(한국어)를 거를 때도 쓴다."""
    normalized = _normalize(content)
    return bool(_KOREAN_ABUSE.search(normalized) or _ENGLISH_ABUSE.search(normalized))


def validate_postcard_content(content: str) -> None:
    if not _normalize(content).strip():
        raise ApiError(422, "INVALID_POSTCARD_CONTENT", "엽서 내용을 입력해주세요.")
    if contains_profanity(content):
        raise ApiError(
            422, "POSTCARD_PROFANITY_NOT_ALLOWED", "욕설이나 비속어를 빼고 다시 보내주세요."
        )
