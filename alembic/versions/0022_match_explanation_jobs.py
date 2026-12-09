"""Add retryable match explanation jobs for the AI worker.

Revision ID: 0022_match_explanation_jobs
Revises: 0021_moderation_audit
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0022_match_explanation_jobs"
down_revision: str | None = "0021_moderation_audit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "match_explanation_jobs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("match_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("worker_id", sa.String(100)),
        sa.Column("error_code", sa.String(50)),
        sa.Column("error_message", sa.String(500)),
        sa.Column("result_source", sa.String(10)),
        sa.Column("model_name", sa.String(100)),
        sa.Column("model_version", sa.String(50)),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'COMPLETED', 'FAILED')",
            name="match_explanation_jobs_status_ck",
        ),
        sa.ForeignKeyConstraint(["match_id"], ["matches.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("match_id"),
    )
    op.create_index("match_explanation_jobs_match_id_ix", "match_explanation_jobs", ["match_id"])
    op.create_index("match_explanation_jobs_status_ix", "match_explanation_jobs", ["status"])
    op.create_index(
        "match_explanation_jobs_queue_ix",
        "match_explanation_jobs",
        ["status", "next_attempt_at", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("match_explanation_jobs_queue_ix", table_name="match_explanation_jobs")
    op.drop_index("match_explanation_jobs_status_ix", table_name="match_explanation_jobs")
    op.drop_index("match_explanation_jobs_match_id_ix", table_name="match_explanation_jobs")
    op.drop_table("match_explanation_jobs")
