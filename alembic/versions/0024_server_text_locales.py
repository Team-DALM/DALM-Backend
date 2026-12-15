"""Store per-language AI texts and per-device push locale.

Revision ID: 0024_server_text_locales
Revises: 0023_photo_image_variants
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0024_server_text_locales"
down_revision: str | None = "0023_photo_image_variants"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # {"en": ..., "ja": ...}. 기존 행은 NULL이라 한국어 원문이 그대로 나간다(백필 없음).
    op.add_column("photos", sa.Column("ai_title_translations", postgresql.JSONB(), nullable=True))
    op.add_column(
        "matches", sa.Column("explanation_translations", postgresql.JSONB(), nullable=True)
    )
    op.add_column(
        "device_tokens",
        sa.Column("locale", sa.String(5), nullable=False, server_default="ko"),
    )


def downgrade() -> None:
    op.drop_column("device_tokens", "locale")
    op.drop_column("matches", "explanation_translations")
    op.drop_column("photos", "ai_title_translations")
