import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from PIL import Image

from app.photo_purge import purge_next_photo
from app.photo_storage import SignedUrlCache
from app.photo_upload import process_photo, variant_storage_key
from tests.test_photo_upload import FakeRepository, FakeStorage, auth, image_bytes, make_client

PHOTO_ID = "22222222-2222-2222-2222-222222222222"


def test_process_photo_builds_thumb_and_medium_webp_for_large_photo():
    result = process_photo(
        image_bytes(1200, 1500), "image/jpeg", max_bytes=10_000_000, min_width=80, min_height=100
    )
    sizes = {variant.name: (variant.width, variant.height) for variant in result.variants}
    assert sizes == {"thumb": (320, 400), "medium": (864, 1080)}
    for variant in result.variants:
        with Image.open(BytesIO(variant.content)) as image:
            assert image.format == "WEBP"
            assert image.size == (variant.width, variant.height)
        assert len(variant.content) < len(result.content)


def test_process_photo_skips_variants_larger_than_original():
    result = process_photo(
        image_bytes(800, 1000), "image/jpeg", max_bytes=10_000_000, min_width=80, min_height=100
    )
    assert [variant.name for variant in result.variants] == ["thumb"]


def test_variant_key_sits_next_to_original():
    assert variant_storage_key("photos/u/p/original.webp", "thumb") == "photos/u/p/thumb.webp"


def test_upload_stores_variants_and_records_them():
    client, token, repository, storage = make_client()
    response = client.post(
        "/v1/photos", headers=auth(token),
        files={"image": ("moment.jpg", image_bytes(1200, 1500), "image/jpeg")},
    )
    assert response.status_code == 202
    keys = [key for key, _, _ in storage.uploads]
    assert [key.rsplit("/", 1)[1] for key in keys] == ["thumb.webp", "medium.webp", "original.webp"]
    variants = repository.created["image_variants"]
    assert variants["thumb"] == {"key": keys[0], "width": 320, "height": 400}
    assert variants["medium"]["key"] == keys[1]


def test_upload_removes_every_object_when_database_write_fails():
    from app.errors import ApiError

    repository = FakeRepository()
    repository.failure = ApiError(409, "DUPLICATE_PHOTO", "이미 등록한 사진입니다.")
    client, token, _, storage = make_client(repository)
    response = client.post(
        "/v1/photos", headers=auth(token),
        files={"image": ("moment.jpg", image_bytes(1200, 1500), "image/jpeg")},
    )
    assert response.status_code == 409
    assert sorted(storage.deleted) == sorted(key for key, _, _ in storage.uploads)


def _photo_with_variants():
    return SimpleNamespace(
        storage_key="photos/u/p/original.webp", deleted_at=None,
        image_variants={"thumb": {"key": "photos/u/p/thumb.webp", "width": 320, "height": 400}},
    )


def test_image_size_query_selects_variant_and_reports_served_size():
    repository = FakeRepository()
    repository.photo = _photo_with_variants()
    client, token, _, storage = make_client(repository)

    thumb = client.get(f"/v1/photos/{PHOTO_ID}/image?size=thumb", headers=auth(token),
                       follow_redirects=False)
    assert thumb.status_code == 307
    assert storage.signed == ("photos/u/p/thumb.webp", 900)
    assert thumb.headers["x-dalm-image-size"] == "thumb"

    medium = client.get(f"/v1/photos/{PHOTO_ID}/image?size=medium", headers=auth(token),
                        follow_redirects=False)
    assert storage.signed == ("photos/u/p/original.webp", 900)
    assert medium.headers["x-dalm-image-size"] == "full"

    default = client.get(f"/v1/photos/{PHOTO_ID}/image", headers=auth(token),
                         follow_redirects=False)
    assert default.headers["x-dalm-image-size"] == "full"


def test_image_without_variants_falls_back_to_original():
    repository = FakeRepository()
    repository.photo = SimpleNamespace(storage_key="photos/u/p/original.webp", deleted_at=None)
    client, token, _, storage = make_client(repository)
    response = client.get(f"/v1/photos/{PHOTO_ID}/image?size=thumb", headers=auth(token),
                          follow_redirects=False)
    assert response.status_code == 307
    assert storage.signed == ("photos/u/p/original.webp", 900)


def test_unknown_image_size_is_rejected():
    repository = FakeRepository()
    repository.photo = _photo_with_variants()
    client, token, _, _ = make_client(repository)
    response = client.get(f"/v1/photos/{PHOTO_ID}/image?size=huge", headers=auth(token),
                          follow_redirects=False)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_redirect_is_privately_cacheable_and_reuses_signed_url():
    repository = FakeRepository()
    repository.photo = _photo_with_variants()
    client, token, _, storage = make_client(repository)
    first = client.get(f"/v1/photos/{PHOTO_ID}/image?size=thumb", headers=auth(token),
                       follow_redirects=False)
    second = client.get(f"/v1/photos/{PHOTO_ID}/image?size=thumb", headers=auth(token),
                        follow_redirects=False)
    assert first.headers["location"] == second.headers["location"]
    assert storage.signed_calls == 1
    assert first.headers["cache-control"].startswith("private, max-age=")
    assert 0 < int(first.headers["cache-control"].rsplit("=", 1)[1]) <= 300
    assert "Authorization" in first.headers["vary"]
    assert first.headers["vary"] == "Authorization"



def test_redirect_still_checks_access_every_time():
    repository = FakeRepository()
    repository.photo = _photo_with_variants()
    client, token, _, _ = make_client(repository)
    assert client.get(f"/v1/photos/{PHOTO_ID}/image", headers=auth(token),
                      follow_redirects=False).status_code == 307
    repository.allowed = False
    response = client.get(f"/v1/photos/{PHOTO_ID}/image", headers=auth(token),
                          follow_redirects=False)
    assert response.status_code == 403


def test_signed_url_cache_rotates_after_reuse_window():
    now = [1000.0]
    storage = FakeStorage()
    cache = SignedUrlCache(reuse_seconds=300, clock=lambda: now[0])
    url, max_age = asyncio.run(cache.get(storage, "k", 900))
    assert max_age == 300
    now[0] += 200
    assert asyncio.run(cache.get(storage, "k", 900)) == (url, 100)
    assert storage.signed_calls == 1
    now[0] += 100
    asyncio.run(cache.get(storage, "k", 900))
    assert storage.signed_calls == 2


def test_signed_url_cache_never_outlives_signature():
    storage = FakeStorage()
    cache = SignedUrlCache(reuse_seconds=600, clock=lambda: 0.0)
    _, max_age = asyncio.run(cache.get(storage, "k", 120))
    assert max_age == 60  # 서명 유효 시간 - 60초 안에서만 재사용


def test_purge_deletes_variant_objects_with_original():
    photo = SimpleNamespace(
        id="p", storage_key="photos/u/p/original.webp", purge_available_at=None,
        image_variants={"thumb": {"key": "photos/u/p/thumb.webp"},
                        "medium": {"key": "photos/u/p/medium.webp"}},
    )
    session = Mock()
    session.scalar = AsyncMock(return_value=photo)
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    storage = FakeStorage()
    assert asyncio.run(purge_next_photo(session, storage)) is True
    assert storage.deleted == [
        "photos/u/p/thumb.webp", "photos/u/p/medium.webp", "photos/u/p/original.webp"
    ]
    assert photo.storage_key is None and photo.image_variants is None

