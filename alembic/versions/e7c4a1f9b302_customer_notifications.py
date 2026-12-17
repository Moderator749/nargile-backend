"""customer_notifications, customer_notification_reads, notification_watch

In-site "Bildirimler" for signed-in customers: the notifications (manual and
automatic), who read which, and what the automatic triggers last saw of each
product. Three new tables; nothing existing is altered or read.

Revision ID: e7c4a1f9b302
Revises: d5a7e3b9c120
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e7c4a1f9b302"
down_revision: Union[str, None] = "d5a7e3b9c120"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # New tables only, but their foreign keys take a SHARE ROW EXCLUSIVE lock on
    # users and products: never wait behind a long query for it.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "customer_notifications",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("category", sa.String(20), nullable=False),
        sa.Column("target_groups", postgresql.ARRAY(sa.String(12)), nullable=False),
        sa.Column("product_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("products.id", ondelete="SET NULL")),
        sa.Column("cta_label", sa.String(40)),
        sa.Column("cta_url", sa.String(500)),
        sa.Column("old_price", sa.Numeric(12, 2)),
        sa.Column("new_price", sa.Numeric(12, 2)),
        sa.Column("status", sa.String(10), nullable=False, server_default="draft"),
        sa.Column("source", sa.String(20), nullable=False, server_default="manual"),
        sa.Column("rejected", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("valid_days", sa.Integer(), nullable=False, server_default="30"),
        sa.CheckConstraint("category IN ('price_drop','back_in_stock','vip_offer','announcement')", name="ck_customer_notifications_category"),
        sa.CheckConstraint("status IN ('draft','published','archived')", name="ck_customer_notifications_status"),
        sa.CheckConstraint("source IN ('manual','auto_price_drop','auto_back_in_stock')", name="ck_customer_notifications_source"),
        sa.CheckConstraint("cardinality(target_groups) > 0", name="ck_customer_notifications_targets"),
    )
    op.create_index("ix_customer_notifications_live", "customer_notifications", ["status", "expires_at"])
    op.create_index("ix_customer_notifications_auto", "customer_notifications", ["product_id", "category", "created_at"])
    op.create_table(
        "customer_notification_reads",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column(
            "notification_id", sa.Integer(), sa.ForeignKey("customer_notifications.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_customer_notification_reads_notification_id", "customer_notification_reads", ["notification_id"])
    op.create_table(
        "notification_watch",
        sa.Column("product_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("products.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("prices", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("in_stock", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("notification_watch")
    op.drop_index("ix_customer_notification_reads_notification_id", table_name="customer_notification_reads")
    op.drop_table("customer_notification_reads")
    op.drop_index("ix_customer_notifications_auto", table_name="customer_notifications")
    op.drop_index("ix_customer_notifications_live", table_name="customer_notifications")
    op.drop_table("customer_notifications")
