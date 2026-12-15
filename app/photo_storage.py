import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.errors import ApiError

# 저장 경로마다 내용이 바뀌지 않으므로(덮어쓰기 금지) 오래 캐시해도 된다. 비공개 사진이라 private.
OBJECT_CACHE_CONTROL = "private, max-age=31536000, immutable"


class PhotoStorage(Protocol):
    async def upload(self, key: str, content: bytes, content_type: str) -> None: ...

    async def delete(self, key: str) -> None: ...

    async def signed_url(self, key: str, expires_in: int) -> str: ...


class UnconfiguredPhotoStorage:
    @staticmethod
    def _error() -> ApiError:
        return ApiError(
            503,
            "PHOTO_STORAGE_NOT_CONFIGURED",
            "사진 저장소가 아직 설정되지 않았습니다.",
        )

    async def upload(self, key: str, content: bytes, content_type: str) -> None:
        del key, content, content_type
        raise self._error()

    async def delete(self, key: str) -> None:
        del key

    async def signed_url(self, key: str, expires_in: int) -> str:
        del key, expires_in
        raise self._error()


class S3PhotoStorage:
    """Private S3 objects using the EC2 instance role, without static access keys."""

    def __init__(self, bucket_name: str, *, region: str, client=None) -> None:
        self._bucket = bucket_name
        self._client = client or boto3.client(
            "s3",
            region_name=region,
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        )

    @staticmethod
    def _unavailable() -> ApiError:
        return ApiError(503, "PHOTO_STORAGE_UNAVAILABLE", "사진 저장소를 사용할 수 없습니다.")

    async def upload(self, key: str, content: bytes, content_type: str) -> None:
        try:
            await asyncio.to_thread(
                self._client.put_object,
                Bucket=self._bucket, Key=key, Body=content,
                ContentType=content_type, CacheControl=OBJECT_CACHE_CONTROL, IfNoneMatch="*",
            )
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 412:
                raise ApiError(
                    409, "PHOTO_OBJECT_CONFLICT", "사진 저장 경로가 이미 존재합니다."
                ) from exc
            raise self._unavailable() from exc
        except BotoCoreError as exc:
            raise self._unavailable() from exc

    async def delete(self, key: str) -> None:
        try:
            await asyncio.to_thread(self._client.delete_object, Bucket=self._bucket, Key=key)
        except (BotoCoreError, ClientError) as exc:
            raise self._unavailable() from exc

    async def download(self, key: str) -> bytes:
        """백필 스크립트용. API 요청 경로에서는 쓰지 않는다."""
        try:
            response = await asyncio.to_thread(
                self._client.get_object, Bucket=self._bucket, Key=key
            )
            return await asyncio.to_thread(response["Body"].read)
        except (BotoCoreError, ClientError) as exc:
            raise self._unavailable() from exc

    async def set_cache_control(self, key: str, content_type: str) -> None:
        """이미 올라간 객체에 Cache-Control을 붙인다(같은 키로 메타데이터만 교체 복사)."""
        try:
            await asyncio.to_thread(
                self._client.copy_object,
                Bucket=self._bucket, Key=key,
                CopySource={"Bucket": self._bucket, "Key": key},
                MetadataDirective="REPLACE",
                ContentType=content_type, CacheControl=OBJECT_CACHE_CONTROL,
            )
        except (BotoCoreError, ClientError) as exc:
            raise self._unavailable() from exc

    async def signed_url(self, key: str, expires_in: int) -> str:
        try:
            return await asyncio.to_thread(
                self._client.generate_presigned_url,
                "get_object", Params={"Bucket": self._bucket, "Key": key},
                ExpiresIn=expires_in,
            )
        except (BotoCoreError, ClientError) as exc:
            raise self._unavailable() from exc


class SignedUrlCache:
    """같은 객체의 서명 URL을 일정 시간 재사용해 앱·HTTP 캐시가 듣게 한다.

    서명 URL은 요청마다 바뀌면 캐시 키가 매번 달라진다. 서명 유효 시간(ttl) 안에서
    reuse_seconds 동안은 같은 URL을 돌려주므로, 돌려준 URL은 언제나 최소
    ttl - reuse_seconds 초 동안 유효하다. 권한 확인은 요청마다 그대로 한다.
    """

    def __init__(
        self,
        *,
        reuse_seconds: int,
        max_entries: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._reuse_seconds = max(0, reuse_seconds)
        self._max_entries = max_entries
        self._clock = clock
        self._entries: OrderedDict[tuple[str, int], tuple[str, float]] = OrderedDict()

    async def get(self, storage: PhotoStorage, key: str, ttl: int) -> tuple[str, int]:
        """(서명 URL, 이 URL을 캐시해도 되는 남은 초)를 돌려준다."""
        reuse = min(self._reuse_seconds, max(0, ttl - 60))
        now = self._clock()
        cache_key = (key, ttl)
        cached = self._entries.get(cache_key)
        if cached is not None and now - cached[1] < reuse:
            self._entries.move_to_end(cache_key)
            return cached[0], max(1, int(reuse - (now - cached[1])))
        url = await storage.signed_url(key, ttl)
        if reuse <= 0:
            return url, 0
        self._entries[cache_key] = (url, now)
        self._entries.move_to_end(cache_key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
        return url, reuse

    def invalidate(self, key: str) -> None:
        for cache_key in [item for item in self._entries if item[0] == key]:
            del self._entries[cache_key]
