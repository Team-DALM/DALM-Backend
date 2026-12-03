"""Track delivery of new push notifications."""

import sqlalchemy as sa

from alembic import op

revision = "0016_fcm_delivery"
down_revision = "0015_photo_embedding_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notifications", sa.Column("push_available_at", sa.DateTime(timezone=True)))
    op.add_column("notifications", sa.Column("push_finished_at", sa.DateTime(timezone=True)))
    op.alter_column("notifications", "push_available_at", server_default=sa.func.now())
    op.create_index(
        "notifications_push_pending_ix",
        "notifications",
        ["push_available_at", "id"],
        postgresql_where=sa.text("push_finished_at IS NULL AND push_available_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("notifications_push_pending_ix", table_name="notifications")
    op.drop_column("notifications", "push_finished_at")
    op.drop_column("notifications", "push_available_at")
