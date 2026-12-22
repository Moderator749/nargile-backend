"""payment_transactions.bank_auth_code: the bank's approval code of a collected card payment

PayTR's notification does not carry it; it is read from PayTR's status query
once a payment is in. The order sheet's "Banka Onay Kodu". One nullable
column, no backfill, on a small table; a short lock_timeout all the same.

Revision ID: c9d4e1f7a2b5
Revises: b8e2f4a6c193
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c9d4e1f7a2b5"
down_revision: Union[str, None] = "b8e2f4a6c193"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("payment_transactions", sa.Column("bank_auth_code", sa.String(length=20), nullable=True))


def downgrade() -> None:
    op.drop_column("payment_transactions", "bank_auth_code")
