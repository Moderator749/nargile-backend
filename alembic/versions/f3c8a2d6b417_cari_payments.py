"""cari_payments: Toptan / Bayi card payments towards the account balance

A new table only; nothing existing is altered or read. Downgrade drops it.

Revision ID: f3c8a2d6b417
Revises: e7c4a1f9b302
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f3c8a2d6b417"
down_revision: Union[str, None] = "e7c4a1f9b302"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The foreign key to users takes a SHARE ROW EXCLUSIVE lock on it: never
    # wait behind a long query for that.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "cari_payments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("reference_code", sa.String(40), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("segment_code", sa.String(12), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="TRY"),
        sa.Column("description", sa.String(200)),
        sa.Column("status", sa.String(10), nullable=False, server_default="pending"),
        sa.Column("pos_provider", sa.String(20), nullable=False, server_default="PAYTR"),
        sa.Column("merchant_oid", sa.String(64), nullable=False),
        sa.Column("pos_transaction_id", sa.String(64)),
        sa.Column("failure_reason", sa.String(300)),
        sa.Column("test_mode", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("collected_amount", sa.Numeric(12, 2)),
        sa.Column("callback_payload", postgresql.JSONB()),
        sa.Column("admin_seen_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("paid_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('pending', 'paid', 'failed')", name="ck_cari_payments_status"),
        sa.CheckConstraint("amount > 0", name="ck_cari_payments_amount_positive"),
        sa.UniqueConstraint("reference_code", name="uq_cari_payments_reference_code"),
        sa.UniqueConstraint("merchant_oid", name="uq_cari_payments_merchant_oid"),
    )
    op.create_index("ix_cari_payments_user_id", "cari_payments", ["user_id"])
    op.create_index("ix_cari_payments_created_at", "cari_payments", ["created_at"])
    op.create_index(
        "ix_cari_payments_unseen", "cari_payments", ["status"], postgresql_where=sa.text("admin_seen_at IS NULL")
    )


def downgrade() -> None:
    op.drop_index("ix_cari_payments_unseen", table_name="cari_payments")
    op.drop_index("ix_cari_payments_created_at", table_name="cari_payments")
    op.drop_index("ix_cari_payments_user_id", table_name="cari_payments")
    op.drop_table("cari_payments")
