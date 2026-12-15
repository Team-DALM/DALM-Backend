import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from tests.test_photo_upload import FakeStorage, image_bytes


def _backfill_session(photos):
    session = Mock()
    session.scalars = AsyncMock(return_value=Mock(all=Mock(return_value=photos)))
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    return session


class DownloadStorage(FakeStorage):
    def __init__(self, content):
        super().__init__()
        self.content = content
        self.cache_control = []

    async def download(self, key):
        return self.content

    async def set_cache_control(self, key, content_type):
        self.cache_control.append(key)


def test_backfill_dry_run_changes_nothing():
    from scripts.backfill_photo_variants import backfill_batch

    photo = SimpleNamespace(id="p", storage_key="photos/u/p/original.webp", image_variants=None)
    session = _backfill_session([photo])
    storage = DownloadStorage(image_bytes(1200, 1500))
    result = asyncio.run(backfill_batch(session, storage, apply=False, limit=10))
    assert (result.scanned, result.updated) == (1, 0)
    assert storage.uploads == [] and photo.image_variants is None
    session.rollback.assert_awaited_once()


def test_backfill_apply_uploads_variants_and_records_them():
    from scripts.backfill_photo_variants import backfill_batch

    photo = SimpleNamespace(id="p", storage_key="photos/u/p/original.webp", image_variants=None)
    session = _backfill_session([photo])
    storage = DownloadStorage(image_bytes(1200, 1500))
    result = asyncio.run(backfill_batch(
        session, storage, apply=True, limit=10, set_cache_control=True
    ))
    assert (result.updated, result.failed) == (1, 0)
    assert set(photo.image_variants) == {"thumb", "medium"}
    assert [key for key, _, _ in storage.uploads] == [
        "photos/u/p/thumb.webp", "photos/u/p/medium.webp"
    ]
    assert storage.cache_control == ["photos/u/p/original.webp"]
    session.commit.assert_awaited_once()
