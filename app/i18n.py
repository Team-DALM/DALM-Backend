"""서버 문구 다국어(ko·en·ja).

- 요청 언어: Accept-Language를 q값 순서로 읽어 ko·en·ja 중 첫 번째. 없거나 모르는 언어뿐이면 ko.
- 고정 문구(오류, 사진 거절, 알림, 시선 태그, 월별 요약)는 이 파일의 표 한 곳에서 번역한다.
  한국어 원문을 키로 쓰므로 이미 DB에 저장된 한국어 알림·거절 사유도 요청 언어로 바뀐다.
- AI가 만든 문구(사진 제목, 매칭 설명)는 작업자가 보낸 언어별 문구를 저장해 두고 pick_text로 고른다.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from fastapi import Request

Locale = Literal["ko", "en", "ja"]
SUPPORTED_LOCALES: tuple[Locale, ...] = ("ko", "en", "ja")
DEFAULT_LOCALE: Locale = "ko"
TRANSLATION_LOCALES: tuple[Locale, ...] = ("en", "ja")


def parse_accept_language(header: str | None) -> Locale:
    """'en, ko;q=0.5' → 'en'. q=0인 언어는 건너뛰고, 같은 q면 앞에 적힌 것을 고른다."""
    if not header:
        return DEFAULT_LOCALE
    candidates: list[tuple[float, int, str]] = []
    for index, part in enumerate(header.split(",")):
        pieces = [piece.strip() for piece in part.split(";")]
        tag = pieces[0].lower()
        if not tag:
            continue
        quality = 1.0
        for parameter in pieces[1:]:
            name, _, value = parameter.partition("=")
            if name.strip().lower() == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        if quality <= 0:
            continue
        candidates.append((-quality, index, tag.split("-")[0]))
    for _, _, language in sorted(candidates):
        if language in SUPPORTED_LOCALES:
            return language  # type: ignore[return-value]
    return DEFAULT_LOCALE


def resolve_locale(request: Request) -> Locale:
    cached = getattr(request.state, "locale", None)
    if cached is not None:
        return cached
    locale = parse_accept_language(request.headers.get("accept-language"))
    request.state.locale = locale
    return locale


def request_locale(request: Request) -> Locale:
    """FastAPI 의존성: 요청 언어."""
    return resolve_locale(request)


def normalize_locale(value: str | None) -> Locale | None:
    if value is None:
        return None
    language = value.strip().lower().replace("_", "-").split("-")[0]
    return language if language in SUPPORTED_LOCALES else None  # type: ignore[return-value]


def clean_translations(
    value: object, *, max_length: int, locales: tuple[str, ...] = TRANSLATION_LOCALES
) -> dict[str, str] | None:
    """작업자가 보낸 {언어: 문구}에서 locales(기본 en·ja)만 남긴다.

    모르는 키·빈 문자열·너무 긴 값은 버린다. 엽서 번역처럼 원문이 한국어가 아닐 수 있으면
    locales에 원문 언어를 뺀 언어를 넘긴다(ko 포함 가능).
    """
    if not isinstance(value, Mapping):
        return None
    cleaned = {}
    for locale in locales:
        text = value.get(locale)
        if isinstance(text, str) and text.strip() and len(text.strip()) <= max_length:
            cleaned[locale] = text.strip()
    return cleaned or None


def pick_text(original: str | None, translations: Mapping | None, locale: str) -> str | None:
    """요청 언어 문구가 있으면 그것을, 없으면 한국어 원문을 돌려준다."""
    if original is None or locale == DEFAULT_LOCALE or not isinstance(translations, Mapping):
        return original
    text = translations.get(locale)
    return text if isinstance(text, str) and text.strip() else original


# ---------------------------------------------------------------------------
# 고정 문구: 한국어 원문 → (영어, 일본어)
# ---------------------------------------------------------------------------

# 오류 응답 error.message. 코드는 같아도 문구가 다른 경우가 있어 원문으로 찾는다.
ERROR_MESSAGES: dict[str, tuple[str, str]] = {
    "액세스 토큰이 만료되었습니다.": ("Your session has expired.", "アクセストークンの有効期限が切れました。"),
    "활성 상태의 사용자만 사진을 등록할 수 있습니다.": (
        "Only active accounts can post photos.", "有効なアカウントのみ写真を登録できます。"),
    "이용이 제한된 계정입니다.": ("This account is restricted.", "利用が制限されたアカウントです。"),
    "탈퇴한 계정에는 제재를 적용할 수 없습니다.": (
        "Sanctions can't be applied to a deleted account.", "退会したアカウントには制裁を適用できません。"),
    "탈퇴한 계정입니다.": ("This account has been deleted.", "退会したアカウントです。"),
    "Apple 인증 서버에 연결할 수 없습니다.": (
        "Couldn't connect to Apple's sign-in server.", "Appleの認証サーバーに接続できません。"),
    "Apple 로그인이 설정되지 않았습니다.": (
        "Sign in with Apple isn't set up.", "Appleでのログインが設定されていません。"),
    "Apple 인증에 실패했습니다.": ("Apple sign-in failed.", "Apple認証に失敗しました。"),
    "인증 토큰이 유효하지 않거나 만료되었습니다.": (
        "Your sign-in token is invalid or has expired.", "認証トークンが無効か、有効期限が切れています。"),
    "카카오 인증에 실패했습니다.": ("Kakao sign-in failed.", "カカオ認証に失敗しました。"),
    "인증이 필요합니다.": ("Please sign in.", "ログインが必要です。"),
    "본인은 차단할 수 없습니다.": ("You can't block yourself.", "自分をブロックすることはできません。"),
    "본인은 신고할 수 없습니다.": ("You can't report yourself.", "自分を通報することはできません。"),
    "사진 또는 엽서 신고에만 콘텐츠를 제한할 수 있습니다.": (
        "Content can only be restricted for photo or postcard reports.",
        "コンテンツの制限は写真またはポストカードの通報にのみ適用できます。"),
    "이미 등록한 사진입니다.": ("You've already posted this photo.", "すでに登録した写真です。"),
    "이미 완료된 임베딩 작업입니다.": ("This embedding job is already complete.", "この埋め込みジョブはすでに完了しています。"),
    "임베딩 작업을 찾을 수 없습니다.": ("Embedding job not found.", "埋め込みジョブが見つかりません。"),
    "임베딩 작업의 실행 권한이 만료되었습니다.": (
        "The lease on this embedding job has expired.", "埋め込みジョブの実行権限が期限切れです。"),
    "변경할 알림 설정을 입력해주세요.": (
        "Choose at least one notification setting to change.", "変更する通知設定を入力してください。"),
    "수정할 프로필 정보를 입력해주세요.": (
        "Enter the profile details you want to change.", "変更するプロフィール情報を入力してください。"),
    "이미 완료된 매칭 설명 작업입니다.": (
        "This match explanation job is already complete.", "このマッチ説明ジョブはすでに完了しています。"),
    "매칭 설명 작업을 찾을 수 없습니다.": ("Match explanation job not found.", "マッチ説明ジョブが見つかりません。"),
    "매칭 설명 작업의 실행 권한이 만료되었습니다.": (
        "The lease on this match explanation job has expired.", "マッチ説明ジョブの実行権限が期限切れです。"),
    "이미 완료된 엽서 번역 작업입니다.": (
        "This postcard translation job is already complete.",
        "このポストカード翻訳ジョブはすでに完了しています。"),
    "엽서 번역 작업을 찾을 수 없습니다.": (
        "Postcard translation job not found.", "ポストカード翻訳ジョブが見つかりません。"),
    "엽서 번역 작업의 실행 권한이 만료되었습니다.": (
        "The lease on this postcard translation job has expired.",
        "ポストカード翻訳ジョブの実行権限が期限切れです。"),
    "파일 내용과 이미지 형식이 일치하지 않습니다.": (
        "The file contents don't match the image format.", "ファイルの内容と画像形式が一致しません。"),
    "위도와 경도를 함께 전달해주세요.": (
        "Send latitude and longitude together.", "緯度と経度を一緒に送ってください。"),
    "내부 API 인증이 설정되지 않았습니다.": (
        "Internal API authentication isn't configured.", "内部API認証が設定されていません。"),
    "유효하지 않은 인증 정보입니다.": ("Invalid credentials.", "認証情報が無効です。"),
    "한 줄 소개는 100자 이하로 입력해주세요.": (
        "Keep your bio to 100 characters or fewer.", "ひとことは100文字以内で入力してください。"),
    "cursor 형식이 올바르지 않습니다.": ("The cursor is invalid.", "cursorの形式が正しくありません。"),
    "기기 토큰을 입력해주세요.": ("Enter a device token.", "デバイストークンを入力してください。"),
    "올바른 이미지 파일이 아닙니다.": ("This isn't a valid image file.", "有効な画像ファイルではありません。"),
    "사진 비율은 4:5여야 합니다.": ("Photos must have a 4:5 aspect ratio.", "写真の比率は4:5である必要があります。"),
    "통계 API 키 인증에 실패했습니다.": (
        "User statistics API key authentication failed.",
        "ユーザー統計APIキーの認証に失敗しました。",
    ),
    "내부 API 인증에 실패했습니다.": ("Internal API authentication failed.", "内部API認証に失敗しました。"),
    "신고 처리 인증에 실패했습니다.": ("Moderation authentication failed.", "通報処理の認証に失敗しました。"),
    "유효한 조회 월을 입력해주세요.": ("Enter a valid month.", "有効な月を入力してください。"),
    "닉네임은 2~20자로 입력해주세요.": (
        "Nicknames must be 2–20 characters.", "ニックネームは2〜20文字で入力してください。"),
    "닉네임에 쓸 수 없는 문자가 있어요.": (
        "Your nickname contains characters that aren't allowed.",
        "ニックネームに使えない文字が含まれています。"),
    "엽서 내용을 입력해주세요.": ("Write something on your postcard.", "ポストカードの内容を入力してください。"),
    "서로 다른 시작·종료 시각을 모두 지정해주세요.": (
        "Set both a start and an end time, and make them different.",
        "異なる開始時刻と終了時刻を両方指定してください。"),
    "신고를 현재 상태에서 변경할 수 없습니다.": (
        "This report can't be changed in its current state.", "現在の状態では通報を変更できません。"),
    "카카오 인증 서버 요청에 실패했습니다.": (
        "The request to Kakao's sign-in server failed.", "カカオ認証サーバーへのリクエストに失敗しました。"),
    "카카오 인증 서버에 연결할 수 없습니다.": (
        "Couldn't connect to Kakao's sign-in server.", "カカオ認証サーバーに接続できません。"),
    "카카오 인증 응답을 처리할 수 없습니다.": (
        "Couldn't process Kakao's sign-in response.", "カカオ認証の応答を処理できません。"),
    "연결된 로그인 제공자가 없습니다.": (
        "No sign-in provider is linked to this account.", "連携しているログイン方法がありません。"),
    "사진이 더 이상 매칭 대기 상태가 아닙니다.": (
        "This photo is no longer waiting for a match.", "この写真はマッチング待ちの状態ではありません。"),
    "매칭할 수 없는 계정입니다.": ("This account can't be matched.", "マッチングできないアカウントです。"),
    "매칭 설명이 필요합니다.": ("A match explanation is required.", "マッチの説明が必要です。"),
    "매칭을 찾을 수 없습니다.": ("Match not found.", "マッチが見つかりません。"),
    "매칭할 사진을 찾을 수 없습니다.": ("Photo to match not found.", "マッチングする写真が見つかりません。"),
    "신고 처리 인증이 설정되지 않았습니다.": (
        "Moderation authentication isn't configured.", "通報処理の認証が設定されていません。"),
    "이미 사용 중인 닉네임입니다.": ("That nickname is already taken.", "このニックネームはすでに使われています。"),
    "알림을 찾을 수 없습니다.": ("Notification not found.", "通知が見つかりません。"),
    "이미 온보딩을 완료했습니다.": ("You've already finished setting up.", "初期設定はすでに完了しています。"),
    "온보딩을 먼저 완료해주세요.": ("Please finish setting up first.", "先に初期設定を完了してください。"),
    "사진에 접근할 권한이 없습니다.": (
        "You don't have permission to view this photo.", "この写真にアクセスする権限がありません。"),
    "사진을 등록할 수 없습니다. 다시 확인해주세요.": (
        "Couldn't post the photo. Please check and try again.", "写真を登録できません。もう一度確認してください。"),
    "사진을 찾을 수 없습니다.": ("Photo not found.", "写真が見つかりません。"),
    "본인의 사진만 조회할 수 있습니다.": ("You can only view your own photos.", "自分の写真のみ閲覧できます。"),
    "본인의 사진만 삭제할 수 있습니다.": ("You can only delete your own photos.", "自分の写真のみ削除できます。"),
    "매칭 탐색 중인 사진이 아닙니다.": (
        "This photo isn't searching for a match.", "マッチングを探している写真ではありません。"),
    "사진이 검증 대기 상태가 아닙니다.": (
        "This photo isn't waiting for review.", "この写真は確認待ちの状態ではありません。"),
    "사진 저장 경로가 이미 존재합니다.": (
        "A photo already exists at this storage path.", "写真の保存先がすでに存在します。"),
    "사진 저장소가 아직 설정되지 않았습니다.": (
        "Photo storage isn't set up yet.", "写真ストレージがまだ設定されていません。"),
    "사진 저장소를 사용할 수 없습니다.": (
        "Photo storage is unavailable.", "写真ストレージを利用できません。"),
    "이미 엽서를 보냈습니다.": ("You've already sent a postcard.", "ポストカードはすでに送りました。"),
    "엽서를 찾을 수 없습니다.": ("Postcard not found.", "ポストカードが見つかりません。"),
    "첫 엽서를 기다리고 있습니다.": (
        "Waiting for the first postcard.", "最初のポストカードを待っています。"),
    "욕설이나 비속어를 빼고 다시 보내주세요.": (
        "Please remove any offensive language and send it again.", "暴言や卑語を取り除いてもう一度送ってください。"),
    "상대의 답 엽서를 기다리고 있습니다.": (
        "Waiting for their reply postcard.", "相手からの返信ポストカードを待っています。"),
    "프로필 이미지 저장소가 아직 준비되지 않았습니다.": (
        "Profile image storage isn't ready yet.", "プロフィール画像のストレージはまだ準備できていません。"),
    "요청이 너무 많아요. 잠시 후 다시 시도해주세요.": (
        "Too many requests. Please try again in a moment.",
        "リクエストが多すぎます。しばらくしてからもう一度お試しください。"),
    "리프레시 토큰이 만료되었습니다.": ("Your sign-in has expired.", "リフレッシュトークンの有効期限が切れました。"),
    "이미 접수한 신고입니다.": ("You've already reported this.", "すでに通報済みです。"),
    "신고를 찾을 수 없습니다.": ("Report not found.", "通報が見つかりません。"),
    "검토 중이거나 조치 완료한 신고에서만 제재할 수 있습니다.": (
        "Sanctions can only be applied to reports under review or resolved.",
        "制裁は確認中または対応済みの通報にのみ適用できます。"),
    "신고 대상을 찾을 수 없습니다.": ("The reported item wasn't found.", "通報対象が見つかりません。"),
    "필수 약관에 동의해야 합니다.": (
        "You need to agree to the required terms.", "必須の規約に同意する必要があります。"),
    "같은 사진끼리는 매칭할 수 없습니다.": ("A photo can't match itself.", "同じ写真同士はマッチングできません。"),
    "같은 사용자의 사진은 매칭할 수 없습니다.": (
        "Photos from the same user can't be matched.", "同じユーザーの写真同士はマッチングできません。"),
    "사진의 탐색 기간이 종료되었습니다.": (
        "This photo's search period has ended.", "写真の探索期間が終了しました。"),
    "오늘 등록한 사진이 이미 있습니다.": (
        "You've already posted a photo today.", "今日はすでに写真を登録しています。"),
    "JPEG, PNG 또는 WEBP 사진만 등록할 수 있습니다.": (
        "Only JPEG, PNG, or WEBP photos can be posted.", "JPEG、PNG、WEBPの写真のみ登録できます。"),
    "이미 차단한 사용자입니다.": ("You've already blocked this user.", "すでにブロックしたユーザーです。"),
    "차단 관계의 사용자는 매칭할 수 없습니다.": (
        "Blocked users can't be matched.", "ブロック関係にあるユーザーとはマッチングできません。"),
    "차단 관계에서는 엽서를 보낼 수 없습니다.": (
        "You can't send postcards to someone you've blocked or who blocked you.",
        "ブロック関係にある相手にはポストカードを送れません。"),
    "사용자를 찾을 수 없습니다.": ("User not found.", "ユーザーが見つかりません。"),
    "이미 완료된 사진 검증 작업입니다.": (
        "This photo review job is already complete.", "この写真確認ジョブはすでに完了しています。"),
    "사진 검증 작업을 찾을 수 없습니다.": ("Photo review job not found.", "写真確認ジョブが見つかりません。"),
    "사진 검증 작업의 실행 권한이 만료되었습니다.": (
        "The lease on this photo review job has expired.", "写真確認ジョブの実行権限が期限切れです。"),
    "실행 중인 사진 검증 작업이 아닙니다.": (
        "This photo review job isn't running.", "実行中の写真確認ジョブではありません。"),
    "현재 상태에서는 사진을 삭제할 수 없습니다.": (
        "This photo can't be deleted right now.", "現在の状態では写真を削除できません。"),
    # 공통 처리기
    "요청값이 올바르지 않습니다.": ("The request is invalid.", "リクエストの値が正しくありません。"),
    "일시적으로 서비스를 이용할 수 없습니다.": (
        "The service is temporarily unavailable.", "一時的にサービスを利用できません。"),
}

# 값이 들어가는 오류 문구. ApiError(params=...)로 값을 넘긴다.
ERROR_TEMPLATES: dict[str, dict[str, str]] = {
    "IMAGE_TOO_LARGE": {
        "ko": "사진 파일은 {limit} 이하여야 합니다. 크기를 줄여 다시 등록해 주세요.",
        "en": "Photos must be {limit} or smaller. Please reduce the size and try again.",
        "ja": "写真ファイルは{limit}以下にしてください。サイズを小さくしてもう一度登録してください。",
    },
    "IMAGE_RESOLUTION_TOO_SMALL": {
        "ko": "사진은 최소 {width}x{height} 픽셀이어야 합니다.",
        "en": "Photos must be at least {width}x{height} pixels.",
        "ja": "写真は{width}x{height}ピクセル以上である必要があります。",
    },
}

# 사진 거절 사유(rejection_code → 문구). 한국어는 DB에 저장되는 원문과 같다.
REJECTION_MESSAGES: dict[str, dict[str, str]] = {
    "TOO_BLURRY": {"ko": "사진이 너무 흐립니다.", "en": "The photo is too blurry.",
                   "ja": "写真がぼやけすぎています。"},
    "TOO_DARK": {"ko": "사진이 너무 어둡습니다.", "en": "The photo is too dark.", "ja": "写真が暗すぎます。"},
    "SCREENSHOT": {"ko": "스크린샷이나 메신저 캡처는 등록할 수 없습니다.",
                   "en": "Screenshots and chat captures can't be posted.",
                   "ja": "スクリーンショットやメッセンジャーのキャプチャは登録できません。"},
    "TEXT_DOMINANT": {"ko": "문자 위주의 사진은 등록할 수 없습니다.",
                      "en": "Photos that are mostly text can't be posted.",
                      "ja": "文字が中心の写真は登録できません。"},
    "QR_OR_BARCODE": {"ko": "QR 코드나 바코드가 포함된 사진은 등록할 수 없습니다.",
                      "en": "Photos with QR codes or barcodes can't be posted.",
                      "ja": "QRコードやバーコードが写った写真は登録できません。"},
    "SENSITIVE_INFORMATION": {"ko": "민감한 개인정보가 포함된 사진은 등록할 수 없습니다.",
                              "en": "Photos showing sensitive personal information can't be posted.",
                              "ja": "機密性の高い個人情報が写った写真は登録できません。"},
    "SEXUAL_OR_VIOLENT": {"ko": "안전 정책에 맞지 않는 사진입니다.",
                          "en": "This photo doesn't meet our safety policy.",
                          "ja": "安全ポリシーに適合しない写真です。"},
    "ADVERTISEMENT": {"ko": "광고 또는 홍보성 사진은 등록할 수 없습니다.",
                      "en": "Ads and promotional photos can't be posted.",
                      "ja": "広告や宣伝目的の写真は登録できません。"},
    "DUPLICATE_PHOTO": {"ko": "이미 등록한 사진입니다.", "en": "You've already posted this photo.",
                        "ja": "すでに登録した写真です。"},
    "VALIDATION_TIMEOUT": {"ko": "사진 확인이 지연됐습니다. 다시 등록해주세요.",
                           "en": "Checking your photo took too long. Please post it again.",
                           "ja": "写真の確認が遅れています。もう一度登録してください。"},
    "VALIDATION_FAILED": {"ko": "사진을 확인하지 못했습니다. 잠시 후 다시 등록해주세요.",
                          "en": "We couldn't check your photo. Please try again in a moment.",
                          "ja": "写真を確認できませんでした。しばらくしてからもう一度登録してください。"},
}
REJECTION_DEFAULT = {"ko": "사진 검증을 통과하지 못했습니다.", "en": "Your photo didn't pass review.",
                     "ja": "写真の確認を通過できませんでした。"}

# 알림 제목·본문: 한국어 원문 → (영어, 일본어)
NOTIFICATION_TEXTS: dict[str, tuple[str, str]] = {
    "탐색을 시작했어요": ("Search started", "探索を始めました"),
    "오늘의 순간이 닮은 장면을 찾고 있어요.": (
        "Your moment is looking for a scene like it.", "今日の瞬間が似た場面を探しています。"),
    "다른 사진이 필요해요": ("Try another photo", "別の写真が必要です"),
    "사진을 확인하고 새로운 순간을 등록해주세요.": (
        "Check your photo and post a new moment.", "写真を確認して、新しい瞬間を登録してください。"),
    "닮은 순간을 발견했어요": ("We found a matching moment", "似た瞬間が見つかりました"),
    "당신과 나란한 순간을 확인해보세요.": (
        "See the moment that runs alongside yours.", "あなたと並んだ瞬間を確かめてみましょう。"),
    "엽서가 도착했어요": ("A postcard arrived", "ポストカードが届きました"),
    "평행한 순간으로부터 온 메시지를 확인해보세요.": (
        "Read the message from your parallel moment.", "平行な瞬間から届いたメッセージを確かめてみましょう。"),
    "탐색이 끝났어요": ("Search ended", "探索が終わりました"),
    "7일간의 순간 탐색이 종료되었습니다.": (
        "The 7-day search for your moment has ended.", "7日間の瞬間の探索が終了しました。"),
    "DALM 안내": ("DALM notice", "DALMからのお知らせ"),
    "새로운 운영 안내가 있습니다.": ("There's a new service notice.", "新しい運営のお知らせがあります。"),
    "오늘의 장면을 남겨보세요": ("Capture today's scene", "今日の場面を残しましょう"),
    "오늘 기억하고 싶은 사진 한 장을 기록해 보세요.": (
        "Record one photo from today that you want to remember.",
        "今日覚えておきたい写真を一枚記録してみましょう。"),
    "신고 검토가 완료됐어요": ("Report review complete", "通報の確認が完了しました"),
    "신고 내역에서 처리 결과를 확인해 주세요.": (
        "Check the result in your report history.", "通報履歴で処理結果を確認してください。"),
    "사진 확인이 지연됐어요": ("Photo check delayed", "写真の確認が遅れています"),
    "잠시 후 새로운 순간을 등록해주세요.": (
        "Please post a new moment in a little while.", "しばらくしてから新しい瞬間を登録してください。"),
}

# 시선 분석 태그(AI 어휘의 한국어 표시 이름) → (영어, 일본어). 앱은 짧은 명사·형용사로 그대로 쓴다.
FEATURE_LABELS: dict[str, tuple[str, str]] = {
    # 장소
    "골목": ("alley", "路地"), "거리": ("street", "街並み"), "카페": ("café", "カフェ"),
    "식당": ("restaurant", "食堂"), "방": ("room", "部屋"), "부엌": ("kitchen", "キッチン"),
    "사무실": ("office", "オフィス"), "강의실": ("classroom", "講義室"), "도서관": ("library", "図書館"),
    "캠퍼스": ("campus", "キャンパス"), "공원": ("park", "公園"), "놀이터": ("playground", "遊び場"),
    "숲": ("forest", "森"), "산": ("mountain", "山"), "들판": ("field", "野原"),
    "바닷가": ("beach", "海辺"), "강가": ("riverside", "川辺"), "다리 위": ("on a bridge", "橋の上"),
    "지하철": ("subway", "地下鉄"), "버스 안": ("on a bus", "バスの中"), "옥상": ("rooftop", "屋上"),
    "시장": ("market", "市場"), "가게": ("shop", "お店"), "계단": ("stairs", "階段"),
    "창가": ("by the window", "窓辺"), "하늘": ("sky", "空"),
    # 시간·날씨
    "아침": ("morning", "朝"), "한낮": ("midday", "真昼"), "저녁": ("evening", "夕方"),
    "밤": ("night", "夜"), "실내": ("indoors", "室内"), "맑은 날": ("clear day", "晴れの日"),
    "흐린 날": ("cloudy day", "曇りの日"), "비 오는 날": ("rainy day", "雨の日"),
    "눈 오는 날": ("snowy day", "雪の日"), "안개 낀 날": ("foggy day", "霧の日"),
    # 사물·동물·행동
    "우산": ("umbrella", "傘"), "커피": ("coffee", "コーヒー"), "음료": ("drink", "飲み物"),
    "음식": ("food", "料理"), "디저트": ("dessert", "デザート"), "책": ("book", "本"),
    "노트북": ("laptop", "ノートパソコン"), "휴대폰": ("phone", "スマホ"), "고양이": ("cat", "猫"),
    "강아지": ("dog", "犬"), "새": ("bird", "鳥"), "물새": ("waterbird", "水鳥"),
    "물고기": ("fish", "魚"), "말": ("horse", "馬"), "가축": ("livestock", "家畜"),
    "사슴": ("deer", "鹿"), "작은 동물": ("small animal", "小動物"),
    "야생 동물": ("wild animal", "野生動物"), "곤충": ("insect", "昆虫"), "꽃": ("flower", "花"),
    "나무": ("tree", "木"), "화분": ("potted plant", "鉢植え"), "낙엽": ("fallen leaves", "落ち葉"),
    "구름": ("clouds", "雲"), "해": ("sun", "太陽"), "달": ("moon", "月"),
    "가로등": ("streetlight", "街灯"), "네온사인": ("neon sign", "ネオンサイン"),
    "불빛": ("lights", "灯り"), "촛불": ("candlelight", "ろうそくの灯"), "창문": ("window", "窓"),
    "문": ("door", "ドア"), "의자": ("chair", "椅子"), "벤치": ("bench", "ベンチ"),
    "테이블": ("table", "テーブル"), "침대": ("bed", "ベッド"), "자전거": ("bicycle", "自転車"),
    "자동차": ("car", "車"), "버스": ("bus", "バス"), "열차": ("train", "電車"),
    "도로": ("road", "道路"), "건물": ("building", "建物"), "다리": ("bridge", "橋"),
    "물": ("water", "水"), "파도": ("waves", "波"), "물웅덩이": ("puddle", "水たまり"),
    "눈": ("snow", "雪"), "신발": ("shoes", "靴"), "가방": ("bag", "かばん"), "손": ("hands", "手"),
    "그림자": ("shadow", "影"), "거울": ("mirror", "鏡"), "사람": ("person", "人"),
    "사람들": ("people", "人々"), "걷는 사람": ("someone walking", "歩く人"),
    "앉아 있는 사람": ("someone sitting", "座っている人"),
    "달리는 사람": ("someone running", "走る人"), "식사하는 모습": ("a meal", "食事の様子"),
    "책 읽는 모습": ("reading", "読書の様子"), "자전거 타는 사람": ("cyclist", "自転車に乗る人"),
    "잠든 모습": ("sleeping", "眠る姿"),
    # 묶음
    "동물": ("animals", "動物"), "먹을거리": ("food & sweets", "食べ物"), "탈것": ("vehicles", "乗り物"),
    # 분위기
    "차분한": ("calm", "穏やか"), "따뜻한": ("warm", "温かい"), "쓸쓸한": ("lonely", "寂しげ"),
    "활기찬": ("lively", "にぎやか"), "그리운": ("nostalgic", "懐かしい"), "몽환적인": ("dreamy", "幻想的"),
    "즐거운": ("cheerful", "楽しい"), "우울한": ("gloomy", "憂うつ"), "상쾌한": ("fresh", "爽やか"),
    "낭만적인": ("romantic", "ロマンチック"),
}

# 서버가 채워 넣는 표시 문구(탈퇴한 상대의 이름, 탈퇴로 지워진 엽서 본문)
DISPLAY_TEXTS: dict[str, tuple[str, str]] = {
    "알 수 없는 사용자": ("Unknown user", "不明なユーザー"),
    "삭제된 엽서": ("Deleted postcard", "削除されたポストカード"),
}

MONTHLY_SUMMARY_TEMPLATES: dict[str, dict[str, str]] = {
    "top_scene": {
        "ko": "이번 달에는 ‘{scene}’ 장면을 가장 많이 담았어요.",
        "en": "This month, you captured ‘{scene}’ scenes the most.",
        "ja": "今月は「{scene}」の場面をいちばん多く撮りました。",
    },
    "analyzed": {
        "ko": "이번 달에 담은 장면의 특징을 분석했어요.",
        "en": "We analyzed the scenes you captured this month.",
        "ja": "今月撮った場面の特徴を分析しました。",
    },
}

_INDEX = {"en": 0, "ja": 1}


def _lookup(table: Mapping[str, tuple[str, str]], text: str, locale: str) -> str:
    if locale == DEFAULT_LOCALE:
        return text
    pair = table.get(text)
    return pair[_INDEX[locale]] if pair and locale in _INDEX else text


def error_message(code: str, message: str, locale: str, params: Mapping | None = None) -> str:
    """한국어는 원문 그대로, 영어·일본어는 표에서 찾는다. 없으면 원문(한국어)."""
    if locale == DEFAULT_LOCALE:
        return message
    template = ERROR_TEMPLATES.get(code)
    if params is not None and template and locale in template:
        try:
            return template[locale].format(**params)
        except (KeyError, IndexError):
            return message
    return _lookup(ERROR_MESSAGES, message, locale)


def rejection_message(code: str | None, stored: str | None, locale: str) -> str:
    entry = REJECTION_MESSAGES.get(code or "")
    if locale == DEFAULT_LOCALE:
        return stored or (entry or REJECTION_MESSAGES["VALIDATION_FAILED"])["ko"]
    if entry is not None:
        return entry[locale]
    if stored == REJECTION_DEFAULT["ko"]:
        return REJECTION_DEFAULT[locale]
    return stored or REJECTION_MESSAGES["VALIDATION_FAILED"][locale]


def notification_text(text: str, locale: str) -> str:
    return _lookup(NOTIFICATION_TEXTS, text, locale)


def display_text(text: str, locale: str) -> str:
    return _lookup(DISPLAY_TEXTS, text, locale)


def feature_label(tag: str, locale: str) -> str:
    return _lookup(FEATURE_LABELS, tag, locale)


def monthly_summary(kind: str, locale: str, **values: str) -> str:
    return MONTHLY_SUMMARY_TEMPLATES[kind][locale].format(**values)
