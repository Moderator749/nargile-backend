"""Storefront views per day ("En Çok İlgi Gören Sayfa ve Ürünler")

Revision ID: c9e4a7d2f815
Revises: b8d3f6a2c510
Create Date: 2026-12-03 12:00:00.000000

- page_view_counts: one row per Turkey day, kind (product / category / brand /
  page) and ref, holding how many times that storefront page was opened. No
  visitor data at all. A new, empty table: no existing row is read or locked.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c9e4a7d2f815"
down_revision: Union[str, None] = "b8d3f6a2c510"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "page_view_counts",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("kind", sa.String(length=12), nullable=False),
        sa.Column("ref", sa.String(length=160), nullable=False),
        sa.Column("views", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("day", "kind", "ref"),
    )
    op.create_index("ix_page_view_counts_kind_day", "page_view_counts", ["kind", "day"])


def downgrade() -> None:
    op.drop_index("ix_page_view_counts_kind_day", table_name="page_view_counts")
    op.drop_table("page_view_counts")
