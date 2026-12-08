"""orders.review_request_sent_at: the one review request e-mail

Revision ID: c3f9a2e6d814
Revises: b8e4d1f7a203
Create Date: 2026-12-08 18:00:00.000000

A nullable column without a default: a catalogue change, no row rewritten.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c3f9a2e6d814"
down_revision: Union[str, None] = "b8e4d1f7a203"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("orders", sa.Column("review_request_sent_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("orders", "review_request_sent_at")
