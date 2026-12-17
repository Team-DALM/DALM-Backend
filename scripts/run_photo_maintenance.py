"""Expire searches and process queued photo deletions on the AWS backend."""

import asyncio
import logging

from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.core.database import Database
from app.photos.expiration import SqlExpirationStore, expire_searching_photos
from app.photos.purge import purge_next_photo
from app.photos.storage import S3PhotoStorage, UnconfiguredPhotoStorage

logger = logging.getLogger(__name__)


async def run() -> None:
    settings = Settings.from_env()
    database = Database(settings.database_url)
    storage = (
        S3PhotoStorage(settings.s3_bucket, region=settings.aws_region)
        if settings.s3_bucket
        else UnconfiguredPhotoStorage()
    )
    try:
        while True:
            try:
                async with database.session_factory() as session:
                    await expire_searching_photos(SqlExpirationStore(session))
                    for _ in range(50):
                        if not await purge_next_photo(session, storage):
                            break
            except SQLAlchemyError as exc:
                logger.warning("Photo maintenance will retry (%s)", type(exc).__name__)
            await asyncio.sleep(30)
    finally:
        await database.close()


if __name__ == "__main__":
    asyncio.run(run())
