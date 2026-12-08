"""Customer reviews (product_reviews) and buying guides (guides)

Revision ID: b8e4d1f7a203
Revises: a7d3c9e1f402
Create Date: 2026-12-08 16:00:00.000000

Two new, empty tables: no existing row is read, changed or locked.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b8e4d1f7a203"
down_revision: Union[str, None] = "a7d3c9e1f402"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "product_reviews",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("product_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("author_name", sa.String(length=60), nullable=False),
        sa.Column("rating", sa.SmallInteger(), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False),
        sa.Column("is_verified_purchase", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("status", sa.String(length=10), server_default="pending", nullable=False),
        sa.Column("admin_reply", sa.Text(), nullable=True),
        sa.Column("admin_reply_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("locale", sa.String(length=5), server_default="tr", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.CheckConstraint("rating BETWEEN 1 AND 5", name="ck_product_reviews_rating"),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["decided_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("uq_product_reviews_order_product", "product_reviews", ["order_id", "product_id"], unique=True,
                    postgresql_where=sa.text("order_id IS NOT NULL"))
    op.create_index("uq_product_reviews_user_product", "product_reviews", ["user_id", "product_id"], unique=True,
                    postgresql_where=sa.text("user_id IS NOT NULL"))
    op.create_index("ix_product_reviews_product_status", "product_reviews", ["product_id", "status"])
    op.create_index("ix_product_reviews_status_created", "product_reviews", ["status", "created_at"])
    op.create_table(
        "guides",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("slug", sa.String(length=160), nullable=False),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("meta_title", sa.String(length=70), nullable=True),
        sa.Column("meta_description", sa.String(length=160), nullable=True),
        sa.Column("excerpt", sa.String(length=300), nullable=True),
        sa.Column("body_html", sa.Text(), server_default="", nullable=False),
        sa.Column("faq_json", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("target_category_slug", sa.String(length=180), nullable=True),
        sa.Column("featured_product_skus", sa.Text(), nullable=True),
        sa.Column("is_published", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_guides_slug", "guides", ["slug"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_guides_slug", table_name="guides")
    op.drop_table("guides")
    for name in ("ix_product_reviews_status_created", "ix_product_reviews_product_status",
                 "uq_product_reviews_user_product", "uq_product_reviews_order_product"):
        op.drop_index(name, table_name="product_reviews")
    op.drop_table("product_reviews")
