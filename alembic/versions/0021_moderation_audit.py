"""Record access to the moderation queue and actions taken on reports."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0021_moderation_audit"
down_revision = "0020_photo_purge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "moderation_audit_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("report_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("reports.id")),
        sa.Column("operator_id", sa.String(100), nullable=False),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_moderation_audit_events_report_id", "moderation_audit_events", ["report_id"])


def downgrade() -> None:
    op.drop_table("moderation_audit_events")
