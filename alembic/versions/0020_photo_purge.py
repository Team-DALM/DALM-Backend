"""Queue storage and analysis cleanup for deleted photos."""

import sqlalchemy as sa

from alembic import op

revision = "0020_photo_purge"
down_revision = "0019_screen_signals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("photos", sa.Column("purge_available_at", sa.DateTime(timezone=True)))
    op.create_index(
        "ix_photos_purge_available_at", "photos", ["purge_available_at"],
        postgresql_where=sa.text("purge_available_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_photos_purge_available_at", table_name="photos")
    op.drop_column("photos", "purge_available_at")
