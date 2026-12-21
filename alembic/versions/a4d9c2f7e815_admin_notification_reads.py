"""admin_notification_reads: the panel's "Bildirimler" read state, per admin

Until now the panel had no read state of its own: the menu badge counted the
automatic drafts waiting for approval, so one admin clearing the queue cleared
it for everyone. This adds one row per admin and notification they have read
(`app.services.admin_notification_reads`); the notifications themselves are
not copied.

Backfill, so no admin opens the panel after the deploy to a pile of "new"
history: for every active admin account (SUPER_ADMIN / ADMIN), every
notification that exists now is marked read — except the automatic drafts
still waiting for approval, which are exactly what the badge showed before
the deploy, so each admin's badge carries on from the same number.

A new table only: no lock on a hot table. Downgrade drops it.

Revision ID: a4d9c2f7e815
Revises: d7f3b1e5a092
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a4d9c2f7e815"
down_revision: Union[str, None] = "d7f3b1e5a092"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "admin_notification_reads",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("notification_id", sa.Integer(), nullable=False),
        sa.Column("admin_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["notification_id"], ["customer_notifications.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["admin_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("notification_id", "admin_user_id", name="uq_admin_notification_reads_pair"),
    )
    op.create_index(
        "ix_admin_notification_reads_admin", "admin_notification_reads", ["admin_user_id", "notification_id"]
    )
    op.execute(
        """
        INSERT INTO admin_notification_reads (notification_id, admin_user_id, read_at)
        SELECT n.id, u.id, now()
        FROM customer_notifications n
        CROSS JOIN users u
        WHERE u.role IN ('SUPER_ADMIN', 'ADMIN')
          AND u.is_active IS TRUE
          AND u.is_guest IS FALSE
          AND NOT (n.status = 'draft' AND n.source <> 'manual' AND n.rejected IS FALSE)
        ON CONFLICT (notification_id, admin_user_id) DO NOTHING
        """
    )


def downgrade() -> None:
    op.drop_index("ix_admin_notification_reads_admin", table_name="admin_notification_reads")
    op.drop_table("admin_notification_reads")
