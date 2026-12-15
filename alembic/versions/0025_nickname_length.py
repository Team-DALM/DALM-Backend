"""Allow nicknames up to 20 characters for English and Japanese names.

Revision ID: 0025_nickname_length
Revises: 0024_server_text_locales
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0025_nickname_length"
down_revision: str | None = "0024_server_text_locales"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # varchar 길이만 늘리므로 테이블을 다시 쓰지 않는다. 유니크 제약은 그대로 남는다.
    op.alter_column(
        "users", "nickname", existing_type=sa.String(12), type_=sa.String(20), existing_nullable=True
    )


def downgrade() -> None:
    # 12자를 넘는 닉네임이 있으면 실패한다. 먼저 그런 사용자를 확인해야 한다.
    op.alter_column(
        "users", "nickname", existing_type=sa.String(20), type_=sa.String(12), existing_nullable=True
    )
