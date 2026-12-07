"""Unpaid havale/EFT reminders: how many an order has been sent

Revision ID: e1a7c3d5b209
Revises: c9e4a7d2f815
Create Date: 2026-12-07 12:00:00.000000

- orders.transfer_reminders_sent: 0, 1 (the 2nd-hour reminder went) or 2 (the
  24th-hour one went). The scheduled job raises it before it sends, so a
  reminder never goes twice. A constant server default: PostgreSQL adds the
  column without rewriting the table, and no existing row's data changes
  (orders already paid or cancelled are never looked at by the job).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e1a7c3d5b209"
down_revision: Union[str, None] = "c9e4a7d2f815"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "orders",
        sa.Column("transfer_reminders_sent", sa.SmallInteger(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("orders", "transfer_reminders_sent")
