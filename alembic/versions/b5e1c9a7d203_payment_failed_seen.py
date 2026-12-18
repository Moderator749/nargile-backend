"""orders.payment_failed_seen_at: the "Ödeme başarısız" tab's unseen badge

One nullable column and a small partial index. Every order already failed is
marked seen at once, so the badge starts at zero rather than at the whole
history. Downgrade drops both.

Revision ID: b5e1c9a7d203
Revises: f3c8a2d6b417
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b5e1c9a7d203"
down_revision: Union[str, None] = "f3c8a2d6b417"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ADD COLUMN takes an ACCESS EXCLUSIVE lock on orders (a nullable column
    # without a default is a catalogue change only): never queue behind a long
    # query and stall checkout while waiting.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("orders", sa.Column("payment_failed_seen_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(
        "UPDATE orders SET payment_failed_seen_at = COALESCE(cancelled_at, updated_at, now()) "
        "WHERE status = 'PAYMENT_FAILED'"
    )
    op.create_index(
        "ix_orders_payment_failed_unseen",
        "orders",
        ["created_at"],
        postgresql_where=sa.text("status = 'PAYMENT_FAILED' AND payment_failed_seen_at IS NULL"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index("ix_orders_payment_failed_unseen", table_name="orders")
    op.drop_column("orders", "payment_failed_seen_at")
