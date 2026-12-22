"""arama: görüşme teknik logu ve kalite analizi

Revision ID: 8d2f3e5b1c41
Revises: 7c1e2d4a9b30
Create Date: 2026-12-23 00:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8d2f3e5b1c41"
down_revision: str | None = "7c1e2d4a9b30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("aramalar") as b:
        b.add_column(sa.Column("teknik_log", sa.JSON(), nullable=True))
        b.add_column(sa.Column("kalite", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("aramalar") as b:
        b.drop_column("kalite")
        b.drop_column("teknik_log")
