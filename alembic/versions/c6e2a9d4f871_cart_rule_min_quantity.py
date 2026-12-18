"""products: the "%50 Kuralı" back, with its own "Adet Şartı" per product

The old "Sepet Kuralı" switch (``is_cart_rule_applied``) was kept in the table
when the coal rule was retired on 2026-12-07. This adds the product's own
minimum for it, and the same pair for the "Fırsat" block:

- ``cart_rule_min_quantity``: null = no condition (the product stays out of
  the rule);
- ``opp_is_cart_rule_applied`` (false) and ``opp_cart_rule_min_quantity``.

Nothing is backfilled: every product's minimum starts empty, so no cart ships
differently until the admin enters one. A nullable column, and a boolean with
a constant default, are catalogue changes only on PostgreSQL 11+ — no table
rewrite. Downgrade drops the three columns (``is_cart_rule_applied`` stays).

Revision ID: c6e2a9d4f871
Revises: b5e1c9a7d203
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c6e2a9d4f871"
down_revision: Union[str, None] = "b5e1c9a7d203"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ADD COLUMN takes an ACCESS EXCLUSIVE lock on products, the hottest table:
    # never queue behind a long query and stall the storefront while waiting.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("products", sa.Column("cart_rule_min_quantity", sa.Integer(), nullable=True))
    op.add_column(
        "products",
        sa.Column("opp_is_cart_rule_applied", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("products", sa.Column("opp_cart_rule_min_quantity", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("products", "opp_cart_rule_min_quantity")
    op.drop_column("products", "opp_is_cart_rule_applied")
    op.drop_column("products", "cart_rule_min_quantity")
