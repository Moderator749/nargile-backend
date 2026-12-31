"""Every price change among the automatic notifications ("Bildirimler")

customer_notifications: the category "price_rise" ("Fiyat Güncellendi") and the
source "auto_price_rise" are allowed; `translations` holds the English and
Arabic texts of an automatic price notification, NULL on every existing row
(shown as written, in Turkish).

shop_settings keeps "notify_price_drop_min_pct" where it was ever saved: it is
no longer read, and an older release finds it as it left it.

Downgrade keeps the notifications: a "Fiyat Güncellendi" becomes an
announcement, an automatic draft of that kind a manual one.

Revision ID: f3b7d1a8c264
Revises: e5c2a9d7f416
Create Date: 2026-12-31
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "f3b7d1a8c264"
down_revision: Union[str, None] = "e5c2a9d7f416"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "customer_notifications"
CATEGORIES = ("price_drop", "back_in_stock", "vip_offer", "announcement", "new_product")
SOURCES = ("manual", "auto_price_drop", "auto_back_in_stock", "auto_new_product")


def _allow(column: str, values: tuple[str, ...]) -> None:
    name = f"ck_{TABLE}_{column}"
    op.drop_constraint(name, TABLE, type_="check")
    op.create_check_constraint(name, TABLE, f"{column} IN ({', '.join(repr(v) for v in values)})")


def upgrade() -> None:
    # A small table; but never wait behind a long query for its lock.
    op.execute("SET LOCAL lock_timeout = '5s'")
    _allow("category", (*CATEGORIES, "price_rise"))
    _allow("source", (*SOURCES, "auto_price_rise"))
    op.add_column(TABLE, sa.Column("translations", JSONB(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column(TABLE, "translations")
    op.execute(f"UPDATE {TABLE} SET category = 'announcement' WHERE category = 'price_rise'")
    op.execute(f"UPDATE {TABLE} SET source = 'manual' WHERE source = 'auto_price_rise'")
    _allow("category", CATEGORIES)
    _allow("source", SOURCES)
