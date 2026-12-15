"""Store resized WebP variants (thumb, medium) per photo.

Revision ID: 0023_photo_image_variants
Revises: 0022_match_explanation_jobs
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0023_photo_image_variants"
down_revision: str | None = "0022_match_explanation_jobs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # NULL이면 아직 축소본을 만들지 않은 사진이다(scripts/backfill_photo_variants.py 대상).
    op.add_column("photos", sa.Column("image_variants", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("photos", "image_variants")
