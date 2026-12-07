"""Back-in-stock alerts ("Gelince Haber Ver")

Revision ID: f2b8d4e6c310
Revises: e1a7c3d5b209
Create Date: 2026-12-07 12:00:00.000000

- stock_alerts: a visitor's one-time request to hear that a sold-out colour is
  back (e-mail or mobile, with an explicit consent tick). A new, empty table:
  no existing row is read, changed or locked.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f2b8d4e6c310"
down_revision: Union[str, None] = "e1a7c3d5b209"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "stock_alerts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("variant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("product_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=True),
        sa.Column("phone", sa.String(length=20), nullable=True),
        sa.Column("consent", sa.Boolean(), nullable=False),
        sa.Column("consent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("locale", sa.String(length=5), server_default="tr", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["variant_id"], ["product_variants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_stock_alerts_pending_email", "stock_alerts", ["variant_id", "email"], unique=True,
        postgresql_where=sa.text("notified_at IS NULL AND email IS NOT NULL"),
    )
    op.create_index(
        "uq_stock_alerts_pending_phone", "stock_alerts", ["variant_id", "phone"], unique=True,
        postgresql_where=sa.text("notified_at IS NULL AND phone IS NOT NULL"),
    )
    op.create_index(
        "ix_stock_alerts_pending", "stock_alerts", ["variant_id"],
        postgresql_where=sa.text("notified_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_stock_alerts_pending", table_name="stock_alerts")
    op.drop_index("uq_stock_alerts_pending_phone", table_name="stock_alerts")
    op.drop_index("uq_stock_alerts_pending_email", table_name="stock_alerts")
    op.drop_table("stock_alerts")
