"""orders.points_base: what an order earns Sultan Puan on, fixed at checkout

Since 2026-12-18 only the lines whose product has "Sultan Puan Kazandırır" on
earn, less their share of the points spent; checkout writes the result here so
the award at payment does not depend on the product's switch by then. Older
orders keep null and earn on total_amount - points_discount, as before
(wallet.earning_base). One nullable column: a catalogue change only, no
rewrite of orders. Downgrade drops it.

Revision ID: d7f3b1e5a092
Revises: c6e2a9d4f871
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d7f3b1e5a092"
down_revision: Union[str, None] = "c6e2a9d4f871"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ADD COLUMN takes an ACCESS EXCLUSIVE lock on orders: never queue behind a
    # long query and stall checkout while waiting.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("orders", sa.Column("points_base", sa.Numeric(12, 2), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("orders", "points_base")
