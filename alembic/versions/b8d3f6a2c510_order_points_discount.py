"""Orders: the Sultan Puan spent on them, in TRY, apart from the other discounts

Revision ID: b8d3f6a2c510
Revises: a7c4e2b9d013
Create Date: 2026-12-02 12:00:00.000000

- orders.points_discount: what the Sultan Puan redeemed at checkout took off,
  in TRY, at the conversion rate of that moment. Already counted in
  `discount_amount` (which every total reads); kept apart because Sultan Puan
  is earned on the goods less this alone (`wallet.earning_base`), not less the
  havale or ciro discount.

No backfill: no order on production had spent points when this was added
(loyalty_ledger held no SPENT row), so 0.00 is every existing order's true
value. A numeric with a constant default is a catalogue-only change in
PostgreSQL 11+ (no table rewrite); lock_timeout keeps a busy table from
queueing reads behind the ALTER.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b8d3f6a2c510"
down_revision: Union[str, None] = "a7c4e2b9d013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "orders",
        sa.Column("points_discount", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
    )


def downgrade() -> None:
    op.drop_column("orders", "points_discount")
