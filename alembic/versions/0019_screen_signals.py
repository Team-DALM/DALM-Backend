"""Store optional location, search metrics, report milestones, and reminder settings."""

import sqlalchemy as sa

from alembic import op

revision = "0019_screen_signals"
down_revision = "0018_postcard_visibility"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("photos", sa.Column("latitude_cell", sa.Integer()))
    op.add_column("photos", sa.Column("longitude_cell", sa.Integer()))
    op.add_column("photos", sa.Column("search_candidate_count", sa.Integer()))
    op.add_column("reports", sa.Column("review_started_at", sa.DateTime(timezone=True)))
    op.add_column("reports", sa.Column("resolved_at", sa.DateTime(timezone=True)))
    op.add_column("notification_settings", sa.Column("reminder_time", sa.String(5)))
    op.add_column("notification_settings", sa.Column("quiet_start", sa.String(5)))
    op.add_column("notification_settings", sa.Column("quiet_end", sa.String(5)))
    op.add_column("notification_settings", sa.Column("last_reminder_date", sa.Date()))


def downgrade() -> None:
    for table, columns in (
        ("notification_settings", ("last_reminder_date", "quiet_end", "quiet_start", "reminder_time")),
        ("reports", ("resolved_at", "review_started_at")),
        ("photos", ("search_candidate_count", "longitude_cell", "latitude_cell")),
    ):
        for column in columns:
            op.drop_column(table, column)
