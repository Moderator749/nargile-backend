"""loyalty_ledger: campaign points (code, least cart, phone numbers)

"Yılbaşı 2027": points given by a campaign are rows of their own terms. Only
adds columns, NULL or 0 on every existing row, so today's points keep having no
least cart and no campaign. One grant per account and campaign is the partial
unique index's to hold. A short lock_timeout, as the shop is open.

Revision ID: e5c2a9d7f416
Revises: d8b1f6a3e5c7
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e5c2a9d7f416"
down_revision: Union[str, None] = "d8b1f6a3e5c7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("loyalty_ledger", sa.Column("campaign_code", sa.String(length=40), nullable=True))
    op.add_column(
        "loyalty_ledger",
        sa.Column("min_cart", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
    )
    op.add_column("loyalty_ledger", sa.Column("phone_keys", postgresql.ARRAY(sa.String(length=10)), nullable=True))
    op.create_index(
        "uq_loyalty_ledger_campaign_grant",
        "loyalty_ledger",
        ["user_id", "campaign_code"],
        unique=True,
        postgresql_where=sa.text("campaign_code IS NOT NULL AND transaction_type = 'EARNED'"),
    )
    op.create_index(
        "ix_loyalty_ledger_campaign_spent",
        "loyalty_ledger",
        ["campaign_code"],
        postgresql_where=sa.text("campaign_code IS NOT NULL AND transaction_type = 'SPENT'"),
    )


def downgrade() -> None:
    op.drop_index("ix_loyalty_ledger_campaign_spent", table_name="loyalty_ledger")
    op.drop_index("uq_loyalty_ledger_campaign_grant", table_name="loyalty_ledger")
    op.drop_column("loyalty_ledger", "phone_keys")
    op.drop_column("loyalty_ledger", "min_cart")
    op.drop_column("loyalty_ledger", "campaign_code")
