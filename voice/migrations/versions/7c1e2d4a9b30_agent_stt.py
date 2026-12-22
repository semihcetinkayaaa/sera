"""agent başına konuşma tanıma servisi (deepgram | azure_mai)

Revision ID: 7c1e2d4a9b30
Revises: 69013392ccd1
Create Date: 2026-12-22 22:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7c1e2d4a9b30"
down_revision: str | None = "69013392ccd1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Mevcut agent'lar Deepgram'da kalır
    with op.batch_alter_table("agentlar") as b:
        b.add_column(sa.Column("stt", sa.String(length=20), nullable=False, server_default="deepgram"))


def downgrade() -> None:
    with op.batch_alter_table("agentlar") as b:
        b.drop_column("stt")
