"""Store each match participant's rating."""

import sqlalchemy as sa

from alembic import op

revision = "0017_match_ratings"
down_revision = "0016_fcm_delivery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("match_participants", sa.Column("rating", sa.String(7)))
    op.create_check_constraint(
        "match_participants_rating_check",
        "match_participants",
        "rating IN ('LIKE', 'DISLIKE')",
    )


def downgrade() -> None:
    op.drop_constraint("match_participants_rating_check", "match_participants", type_="check")
    op.drop_column("match_participants", "rating")
