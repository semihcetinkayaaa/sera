"""yz kaynakları (sağlayıcı hesapları, katalog, telaffuz sözlüğü) ve agent yedek sesi

Revision ID: 9e3a4f6c2d52
Revises: 8d2f3e5b1c41
Create Date: 2026-12-27 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9e3a4f6c2d52"
down_revision: str | None = "8d2f3e5b1c41"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "yz_kaynaklari",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ad", sa.String(length=80), nullable=False),
        sa.Column("tur", sa.String(length=30), nullable=False),
        sa.Column("ayarlar", sa.JSON(), nullable=True),
        sa.Column("gizli", sa.Text(), nullable=True),
        sa.Column("katalog", sa.JSON(), nullable=True),
        sa.Column("sozluk", sa.JSON(), nullable=True),
        sa.Column("terimler", sa.JSON(), nullable=True),
        sa.Column("aktif", sa.Boolean(), nullable=False),
        sa.Column("anahtar", sa.String(length=30), nullable=True),
        sa.Column("durum", sa.String(length=12), nullable=False),
        sa.Column("hata", sa.String(length=500), nullable=True),
        sa.Column("son_test", sa.DateTime(timezone=True), nullable=True),
        sa.Column("olusturma", sa.DateTime(timezone=True), nullable=False),
        sa.Column("guncelleme", sa.DateTime(timezone=True), nullable=False),
        sa.Column("guncelleyen_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["guncelleyen_id"], ["kullanicilar.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("ad"),
    )
    with op.batch_alter_table("agentlar") as b:
        b.alter_column("ses", type_=sa.String(length=120), existing_type=sa.String(length=80))
        b.alter_column("stt", type_=sa.String(length=120), existing_type=sa.String(length=20))
        b.add_column(sa.Column("ses_yedek", sa.String(length=120), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("agentlar") as b:
        b.drop_column("ses_yedek")
    op.drop_table("yz_kaynaklari")
