import json
import os
from dataclasses import dataclass

DEFAULT_PHOTO_MAX_BYTES = 30 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Settings:
    jwt_secret: str
    database_url: str = "postgresql+asyncpg://dalm:dalm@localhost:5433/dalm"
    redis_url: str = "redis://localhost:6380/0"
    kakao_user_info_url: str = "https://kapi.kakao.com/v2/user/me"
    kakao_timeout_seconds: float = 5.0
    apple_client_ids: tuple[str, ...] = ()
    apple_jwks_url: str = "https://appleid.apple.com/auth/keys"
    apple_issuer: str = "https://appleid.apple.com"
    apple_timeout_seconds: float = 5.0
    access_token_ttl_seconds: int = 1_800
    refresh_token_ttl_seconds: int = 2_592_000
    jwt_algorithm: str = "HS256"
    s3_bucket: str | None = None
    aws_region: str = "ap-northeast-2"
    photo_max_bytes: int = DEFAULT_PHOTO_MAX_BYTES
    photo_min_width: int = 800
    photo_min_height: int = 1000
    photo_signed_url_ttl_seconds: int = 900
    photo_signed_url_reuse_seconds: int = 300
    internal_api_key: str | None = None
    user_stats_api_key: str | None = None
    moderation_api_key: str | None = None
    moderation_operator_keys: tuple[tuple[str, str], ...] = ()
    mock_validation_on_upload: bool = False
    validation_max_attempts: int = 3
    validation_retry_base_seconds: int = 30
    validation_lease_seconds: int = 300
    enforce_ip_rate_limits: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        secret = os.getenv("DALM_JWT_SECRET", "")
        if len(secret) < 32:
            raise RuntimeError("DALM_JWT_SECRET must contain at least 32 characters")
        operator_keys = json.loads(os.getenv("DALM_MODERATION_OPERATOR_KEYS_JSON", "") or "{}")
        if not isinstance(operator_keys, dict) or any(
            not name or len(name) > 100 or not isinstance(key, str) or not key
            for name, key in operator_keys.items()
        ) or len(set(operator_keys.values())) != len(operator_keys):
            raise RuntimeError("DALM_MODERATION_OPERATOR_KEYS_JSON must map operator IDs to distinct keys")
        return cls(
            jwt_secret=secret,
            database_url=os.getenv(
                "DALM_DATABASE_URL",
                "postgresql+asyncpg://dalm:dalm@localhost:5433/dalm",
            ),
            redis_url=os.getenv("DALM_REDIS_URL", "redis://localhost:6380/0"),
            kakao_user_info_url=os.getenv(
                "DALM_KAKAO_USER_INFO_URL",
                "https://kapi.kakao.com/v2/user/me",
            ),
            kakao_timeout_seconds=float(os.getenv("DALM_KAKAO_TIMEOUT_SECONDS", "5")),
            apple_client_ids=tuple(
                value.strip()
                for value in os.getenv("DALM_APPLE_CLIENT_IDS", "").split(",")
                if value.strip()
            ),
            apple_jwks_url=os.getenv("DALM_APPLE_JWKS_URL", "https://appleid.apple.com/auth/keys"),
            apple_issuer=os.getenv("DALM_APPLE_ISSUER", "https://appleid.apple.com"),
            apple_timeout_seconds=float(os.getenv("DALM_APPLE_TIMEOUT_SECONDS", "5")),
            access_token_ttl_seconds=int(os.getenv("DALM_ACCESS_TOKEN_TTL_SECONDS", "1800")),
            refresh_token_ttl_seconds=int(os.getenv("DALM_REFRESH_TOKEN_TTL_SECONDS", "2592000")),
            s3_bucket=os.getenv("DALM_S3_BUCKET") or None,
            aws_region=os.getenv("AWS_DEFAULT_REGION", "ap-northeast-2"),
            photo_max_bytes=int(os.getenv("DALM_PHOTO_MAX_BYTES", str(DEFAULT_PHOTO_MAX_BYTES))),
            photo_min_width=int(os.getenv("DALM_PHOTO_MIN_WIDTH", "800")),
            photo_min_height=int(os.getenv("DALM_PHOTO_MIN_HEIGHT", "1000")),
            photo_signed_url_ttl_seconds=int(os.getenv("DALM_PHOTO_SIGNED_URL_TTL_SECONDS", "900")),
            photo_signed_url_reuse_seconds=int(
                os.getenv("DALM_PHOTO_SIGNED_URL_REUSE_SECONDS", "300")
            ),
            user_stats_api_key=os.getenv("DALM_USER_STATS_API_KEY", "").strip() or None,
            internal_api_key=os.getenv("DALM_INTERNAL_API_KEY", "").strip() or None,
            moderation_api_key=os.getenv("DALM_MODERATION_API_KEY", "").strip() or None,
            moderation_operator_keys=tuple(operator_keys.items()),
            mock_validation_on_upload=os.getenv("DALM_MOCK_VALIDATION_ON_UPLOAD", "false").lower() == "true",
            validation_max_attempts=int(os.getenv("DALM_VALIDATION_MAX_ATTEMPTS", "3")),
            validation_retry_base_seconds=int(
                os.getenv("DALM_VALIDATION_RETRY_BASE_SECONDS", "30")
            ),
            validation_lease_seconds=int(os.getenv("DALM_VALIDATION_LEASE_SECONDS", "300")),
            enforce_ip_rate_limits=os.getenv("DALM_ENFORCE_IP_RATE_LIMITS", "false").lower() == "true",
        )
