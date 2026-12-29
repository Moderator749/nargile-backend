""""Yeni Ürün" among the automatic notifications ("Bildirimler")

customer_notifications: the category "new_product" and the source
"auto_new_product" are allowed.

notification_watch.unannounced ("henüz duyurulmadı"): true for a product first
met on the storefront after this, until it is published, priced and in stock
for the first time. Every row already there — the products the shop sells
today — starts as false: known, never "new".

Downgrade keeps the notifications: a "Yeni Ürün" becomes an announcement, an
automatic draft of that kind a manual one.

Revision ID: d8b1f6a3e5c7
Revises: a6d2f8b4c1e7
Create Date: 2026-12-29
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d8b1f6a3e5c7"
down_revision: Union[str, None] = "a6d2f8b4c1e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "customer_notifications"
CATEGORIES = ("price_drop", "back_in_stock", "vip_offer", "announcement")
SOURCES = ("manual", "auto_price_drop", "auto_back_in_stock")


def _allow(column: str, values: tuple[str, ...]) -> None:
    name = f"ck_{TABLE}_{column}"
    op.drop_constraint(name, TABLE, type_="check")
    op.create_check_constraint(name, TABLE, f"{column} IN ({', '.join(repr(v) for v in values)})")


def upgrade() -> None:
    # Small tables; but never wait behind a long query for their locks.
    op.execute("SET LOCAL lock_timeout = '5s'")
    _allow("category", (*CATEGORIES, "new_product"))
    _allow("source", (*SOURCES, "auto_new_product"))
    op.add_column("notification_watch", sa.Column("unannounced", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("notification_watch", "unannounced")
    op.execute(f"UPDATE {TABLE} SET category = 'announcement' WHERE category = 'new_product'")
    op.execute(f"UPDATE {TABLE} SET source = 'manual' WHERE source = 'auto_new_product'")
    _allow("category", CATEGORIES)
    _allow("source", SOURCES)
