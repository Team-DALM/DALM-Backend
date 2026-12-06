"""Store postcard visibility and support four match rating values."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0018_postcard_visibility"
down_revision = "0017_match_ratings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("matches", sa.Column("similarity_scores", postgresql.JSONB()))
    op.add_column("postcards", sa.Column("sender_hidden_at", sa.DateTime(timezone=True)))
    op.add_column("postcards", sa.Column("receiver_hidden_at", sa.DateTime(timezone=True)))
    op.drop_constraint("match_participants_rating_check", "match_participants", type_="check")
    op.alter_column("match_participants", "rating", type_=sa.String(16))
    op.create_check_constraint(
        "match_participants_rating_check",
        "match_participants",
        "rating IN ('LIKE', 'SOMEWHAT_SIMILAR', 'UNSURE', 'DISLIKE')",
    )


def downgrade() -> None:
    op.drop_column("matches", "similarity_scores")
    op.drop_constraint("match_participants_rating_check", "match_participants", type_="check")
    op.execute(
        "UPDATE match_participants SET rating = NULL "
        "WHERE rating IN ('SOMEWHAT_SIMILAR', 'UNSURE')"
    )
    op.alter_column("match_participants", "rating", type_=sa.String(7))
    op.create_check_constraint(
        "match_participants_rating_check",
        "match_participants",
        "rating IN ('LIKE', 'DISLIKE')",
    )
    op.drop_column("postcards", "receiver_hidden_at")
    op.drop_column("postcards", "sender_hidden_at")
