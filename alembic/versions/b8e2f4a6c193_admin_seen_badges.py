"""admin_failed_payment_seen + admin_cari_payment_seen: the two badges, per admin

"Ödeme başarısız" and "Cari Ödemeler" kept one shared stamp each
(`orders.payment_failed_seen_at`, `cari_payments.admin_seen_at`): one admin
opening the tab cleared the badge for everyone. One row per admin and item
seen now (`app.services.admin_seen`), as `admin_notification_reads` does for
"Bildirimler". The shared stamps are left exactly as they are, and are still
written by the first admin to look.

Backfill, so every badge carries on from the same number after the deploy:
for every active admin account (SUPER_ADMIN / ADMIN), whatever the shared
stamp says was already seen is seen by them (at that stamp's time); what was
still new stays new for all of them.

New tables only: `orders` and `cari_payments` are read, never altered or
locked beyond a plain read. Downgrade drops both tables.

Revision ID: b8e2f4a6c193
Revises: a4d9c2f7e815
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b8e2f4a6c193"
down_revision: Union[str, None] = "a4d9c2f7e815"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ADMINS = "u.role IN ('SUPER_ADMIN', 'ADMIN') AND u.is_active IS TRUE AND u.is_guest IS FALSE"


def _table(name: str, item_col: str, item_table: str, pair: str, index: str) -> None:
    op.create_table(
        name,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column(item_col, postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("admin_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint([item_col], [f"{item_table}.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["admin_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(item_col, "admin_user_id", name=pair),
    )
    op.create_index(index, name, ["admin_user_id", item_col])


def upgrade() -> None:
    _table(
        "admin_failed_payment_seen", "order_id", "orders",
        "uq_admin_failed_payment_seen_pair", "ix_admin_failed_payment_seen_admin",
    )
    _table(
        "admin_cari_payment_seen", "cari_payment_id", "cari_payments",
        "uq_admin_cari_payment_seen_pair", "ix_admin_cari_payment_seen_admin",
    )
    op.execute(
        f"""
        INSERT INTO admin_failed_payment_seen (order_id, admin_user_id, seen_at)
        SELECT o.id, u.id, o.payment_failed_seen_at
        FROM orders o CROSS JOIN users u
        WHERE o.status = 'PAYMENT_FAILED' AND o.payment_failed_seen_at IS NOT NULL AND {ADMINS}
        ON CONFLICT (order_id, admin_user_id) DO NOTHING
        """
    )
    op.execute(
        f"""
        INSERT INTO admin_cari_payment_seen (cari_payment_id, admin_user_id, seen_at)
        SELECT c.id, u.id, c.admin_seen_at
        FROM cari_payments c CROSS JOIN users u
        WHERE c.status <> 'pending' AND c.admin_seen_at IS NOT NULL AND {ADMINS}
        ON CONFLICT (cari_payment_id, admin_user_id) DO NOTHING
        """
    )


def downgrade() -> None:
    op.drop_index("ix_admin_cari_payment_seen_admin", table_name="admin_cari_payment_seen")
    op.drop_table("admin_cari_payment_seen")
    op.drop_index("ix_admin_failed_payment_seen_admin", table_name="admin_failed_payment_seen")
    op.drop_table("admin_failed_payment_seen")
