"""Remove storage objects and AI artifacts for photos marked deleted."""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.db.models import Photo, PhotoEmbedding, PhotoEmbeddingJob, PhotoValidation
from app.photos.storage import PhotoStorage

logger = logging.getLogger(__name__)


async def purge_next_photo(session: AsyncSession, storage: PhotoStorage) -> bool:
    now = datetime.now(UTC)
    photo = await session.scalar(
        select(Photo)
        .where(Photo.status == "DELETED", Photo.purge_available_at <= now)
        .order_by(Photo.purge_available_at, Photo.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if photo is None:
        await session.rollback()
        return False

    for table in (PhotoEmbedding, PhotoEmbeddingJob, PhotoValidation):
        await session.execute(delete(table).where(table.photo_id == photo.id))

    if photo.storage_key is not None:
        keys = [
            entry["key"] for entry in (photo.image_variants or {}).values()
            if isinstance(entry, dict) and entry.get("key")
        ] + [photo.storage_key]
        try:
            for key in keys:
                await storage.delete(key)
        except ApiError:
            logger.warning("Photo object cleanup will retry")
            photo.purge_available_at = now + timedelta(minutes=5)
            await session.commit()
            return True

    photo.storage_key = None
    photo.image_variants = None
    photo.purge_available_at = None
    await session.commit()
    return True
