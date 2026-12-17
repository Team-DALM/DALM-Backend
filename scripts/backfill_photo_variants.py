"""이미 올라간 사진에 thumb·medium 축소본을 채운다.

기본은 확인만 한다(dry run). 실제로 만들려면 --apply를 붙인다.
마이그레이션 0023_photo_image_variants가 적용된 DB에서만 실행한다.

    python -m scripts.backfill_photo_variants                 # 대상 수만 확인
    python -m scripts.backfill_photo_variants --apply --limit 200
    python -m scripts.backfill_photo_variants --apply --set-cache-control   # 원본에 Cache-Control도 붙임

축소본은 photos/{user}/{photo}/{thumb|medium}.webp에 올리고 photos.image_variants에 기록한다.
되돌릴 때는 image_variants를 NULL로 되돌리면 API가 원본으로 돌아간다(객체는 남아도 무해).
"""

import argparse
import asyncio
import logging
import os
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.db.models import Photo
from app.photos.upload import build_variants_from_bytes, variant_storage_key

logger = logging.getLogger("backfill_photo_variants")


@dataclass
class BackfillResult:
    scanned: int = 0
    updated: int = 0
    failed: int = 0


async def backfill_batch(
    session: AsyncSession,
    storage,
    *,
    apply: bool,
    limit: int,
    set_cache_control: bool = False,
) -> BackfillResult:
    photos = (
        await session.scalars(
            select(Photo)
            .where(
                Photo.storage_key.is_not(None),
                Photo.deleted_at.is_(None),
                Photo.image_variants.is_(None),
            )
            .order_by(Photo.registered_at, Photo.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    ).all()
    result = BackfillResult(scanned=len(photos))
    if not apply:
        await session.rollback()
        return result
    for photo in photos:
        try:
            original = await storage.download(photo.storage_key)
            variants = {}
            for variant in build_variants_from_bytes(original):
                key = variant_storage_key(photo.storage_key, variant.name)
                try:
                    await storage.upload(key, variant.content, "image/webp")
                except ApiError as exc:
                    if exc.code != "PHOTO_OBJECT_CONFLICT":  # 앞선 실행에서 이미 올라간 객체
                        raise
                variants[variant.name] = {
                    "key": key, "width": variant.width, "height": variant.height
                }
            if set_cache_control:
                await storage.set_cache_control(photo.storage_key, "image/webp")
            photo.image_variants = variants
            result.updated += 1
        except Exception:  # 한 장 실패가 전체를 멈추지 않게 한다.
            logger.exception("Variant backfill failed for photo %s", photo.id)
            result.failed += 1
    await session.commit()
    return result


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="실제로 축소본을 만들고 DB에 기록")
    parser.add_argument("--limit", type=int, default=100, help="한 번에 처리할 사진 수")
    parser.add_argument("--set-cache-control", action="store_true",
                        help="원본 객체에도 Cache-Control을 붙인다")
    args = parser.parse_args()

    from app.core.config import Settings
    from app.core.database import Database
    from app.photos.storage import S3PhotoStorage

    settings = Settings.from_env()
    if not settings.s3_bucket:
        raise SystemExit("DALM_S3_BUCKET이 필요합니다.")
    storage = S3PhotoStorage(settings.s3_bucket, region=os.getenv(
        "AWS_DEFAULT_REGION", settings.aws_region
    ))
    database = Database(settings.database_url)
    try:
        total = BackfillResult()
        while True:
            async with database.session_factory() as session:
                batch = await backfill_batch(
                    session, storage, apply=args.apply, limit=args.limit,
                    set_cache_control=args.set_cache_control,
                )
            total.scanned += batch.scanned
            total.updated += batch.updated
            total.failed += batch.failed
            if not args.apply or batch.scanned < args.limit or batch.updated == 0:
                break
        mode = "apply" if args.apply else "dry-run"
        print(f"mode={mode} scanned={total.scanned} updated={total.updated} failed={total.failed}")
    finally:
        await database.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
