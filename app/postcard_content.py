"""Check new postcard messages locally before publication."""

import re
import unicodedata

from app.errors import ApiError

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
_PHONE = re.compile(
    r"(?<![0-9])(?:"
    r"\+?82[\s().–—-]*(?:\(0\)[\s.–—-]*)?(?:1[016789]|2|[3-6][1-5]|70)"
    r"|0(?:1[016789]|2|[3-6][1-5]|70)"
    r")[\s().–—-]*[0-9]{3,4}[\s().–—-]*[0-9]{4}(?![0-9])"
)
_EMAIL_OR_HANDLE = re.compile(
    r"[a-z0-9][a-z0-9._%+-]*\s*@\s*[a-z0-9-]+(?:\s*\.\s*[a-z0-9-]+)*\s*\.\s*[a-z]{2,}"
    r"|(?<![a-z0-9_])@[a-z0-9_][a-z0-9_.-]{1,29}"
)
_CONTACT_ID = r"(?:[a-z0-9_][a-z0-9_.-]{1,29}|[가-힣]{1,20}[0-9]{1,9})"
_MESSENGER_ID = re.compile(
    r"(?:카카오\s*톡|카카오|카톡|kakao(?:\s*talk)?|인스타(?:그램)?|instagram"
    r"|텔레그램|telegram|디스코드|discord|라인|line)\s*"
    r"(?:[:=]|(?:아이디|계정|핸들|id(?![a-z]))\s*(?:은|는)?\s*[:=]?)"
    rf"\s*@?{_CONTACT_ID}"
    rf"|(?:아이디|(?<![a-z])id(?![a-z]))\s*[:=]\s*@?{_CONTACT_ID}"
)
_MESSENGER_LINK = re.compile(
    r"(?<![a-z0-9.-])(?:open\.kakao\.com|pf\.kakao\.com|instagram\.com"
    r"|t\.me|telegram\.me|discord\.gg|discord\.com|line\.me)\s*/\s*\S"
)
_CONTACT_PATTERNS = (_PHONE, _EMAIL_OR_HANDLE, _MESSENGER_ID, _MESSENGER_LINK)


def validate_postcard_content(content: str) -> None:
    # Normalize only the comparison text, preserving the sender's original message.
    visible = "".join(char for char in content if unicodedata.category(char) != "Cf")
    normalized = unicodedata.normalize("NFKC", visible).casefold()
    if not normalized.strip():
        raise ApiError(422, "INVALID_POSTCARD_CONTENT", "엽서 내용을 입력해주세요.")
    if _KOREAN_ABUSE.search(normalized) or _ENGLISH_ABUSE.search(normalized):
        raise ApiError(
            422, "POSTCARD_PROFANITY_NOT_ALLOWED", "욕설이나 비속어를 빼고 다시 보내주세요."
        )
    if any(pattern.search(normalized) for pattern in _CONTACT_PATTERNS):
        raise ApiError(
            422, "POSTCARD_CONTACT_INFO_NOT_ALLOWED",
            "전화번호, 이메일, 메신저나 SNS 계정은 엽서에 넣을 수 없어요.",
        )
