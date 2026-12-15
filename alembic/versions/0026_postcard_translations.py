"""Add postcard translation columns and retryable translation jobs for the AI worker.

Revision ID: 0026_postcard_translations
Revises: 0025_nickname_length
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0026_postcard_translations"
down_revision: str | None = "0025_nickname_length"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # null 허용 열만 더하므로 기존 행을 다시 쓰지 않는다. 옛 엽서는 세 열 모두 null이다.
    op.add_column("postcards", sa.Column("sender_locale", sa.String(5)))
    op.add_column("postcards", sa.Column("source_language", sa.String(5)))
    op.add_column("postcards", sa.Column("content_translations", postgresql.JSONB()))
    op.create_table(
        "postcard_translation_jobs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("postcard_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("worker_id", sa.String(100)),
        sa.Column("error_code", sa.String(50)),
        sa.Column("error_message", sa.String(500)),
        sa.Column("llm_model", sa.String(100)),
        sa.Column("model_name", sa.String(100)),
        sa.Column("model_version", sa.String(50)),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'COMPLETED', 'FAILED')",
            name="postcard_translation_jobs_status_ck",
        ),
        sa.ForeignKeyConstraint(["postcard_id"], ["postcards.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("postcard_id"),
    )
    op.create_index(
        "postcard_translation_jobs_postcard_id_ix", "postcard_translation_jobs", ["postcard_id"]
    )
    op.create_index("postcard_translation_jobs_status_ix", "postcard_translation_jobs", ["status"])
    op.create_index(
        "postcard_translation_jobs_queue_ix",
        "postcard_translation_jobs",
        ["status", "next_attempt_at", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("postcard_translation_jobs_queue_ix", table_name="postcard_translation_jobs")
    op.drop_index("postcard_translation_jobs_status_ix", table_name="postcard_translation_jobs")
    op.drop_index(
        "postcard_translation_jobs_postcard_id_ix", table_name="postcard_translation_jobs"
    )
    op.drop_table("postcard_translation_jobs")
    op.drop_column("postcards", "content_translations")
    op.drop_column("postcards", "source_language")
    op.drop_column("postcards", "sender_locale")
