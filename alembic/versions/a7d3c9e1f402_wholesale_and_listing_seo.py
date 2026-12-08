"""Wholesale applications; SEO fields for categories and brands

Revision ID: a7d3c9e1f402
Revises: f2b8d4e6c310
Create Date: 2026-12-08 10:00:00.000000

- wholesale_applications: the public /toptan-satis form's leads. A new, empty table.
- categories: meta_title, meta_description, h1, summary (all nullable).
- brands: meta_title, meta_description, seo_title, seo_text (all nullable).
  Adding nullable columns without defaults rewrites no row.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a7d3c9e1f402"
down_revision: Union[str, None] = "f2b8d4e6c310"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "wholesale_applications",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("company_name", sa.String(length=200), nullable=False),
        sa.Column("contact_name", sa.String(length=120), nullable=False),
        sa.Column("phone", sa.String(length=20), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("city", sa.String(length=60), nullable=False),
        sa.Column("district", sa.String(length=60), nullable=True),
        sa.Column("business_type", sa.String(length=20), nullable=False),
        sa.Column("product_groups", postgresql.JSONB(), nullable=False),
        sa.Column("monthly_volume", sa.String(length=20), nullable=False),
        sa.Column("tax_number", sa.String(length=11), nullable=True),
        sa.Column("tax_office", sa.String(length=80), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("consent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("locale", sa.String(length=5), server_default="tr", nullable=False),
        sa.Column("utm_source", sa.String(length=100), nullable=True),
        sa.Column("utm_medium", sa.String(length=100), nullable=True),
        sa.Column("utm_campaign", sa.String(length=100), nullable=True),
        sa.Column("referrer", sa.String(length=300), nullable=True),
        sa.Column("status", sa.String(length=12), server_default="NEW", nullable=False),
        sa.Column("admin_note", sa.Text(), nullable=True),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["updated_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_wholesale_applications_status_created", "wholesale_applications", ["status", "created_at"]
    )
    op.add_column("categories", sa.Column("meta_title", sa.String(length=70), nullable=True))
    op.add_column("categories", sa.Column("meta_description", sa.String(length=160), nullable=True))
    op.add_column("categories", sa.Column("h1", sa.String(length=120), nullable=True))
    op.add_column("categories", sa.Column("summary", sa.String(length=300), nullable=True))
    op.add_column("brands", sa.Column("meta_title", sa.String(length=70), nullable=True))
    op.add_column("brands", sa.Column("meta_description", sa.String(length=160), nullable=True))
    op.add_column("brands", sa.Column("seo_title", sa.String(length=160), nullable=True))
    op.add_column("brands", sa.Column("seo_text", sa.Text(), nullable=True))


def downgrade() -> None:
    for column in ("seo_text", "seo_title", "meta_description", "meta_title"):
        op.drop_column("brands", column)
    for column in ("summary", "h1", "meta_description", "meta_title"):
        op.drop_column("categories", column)
    op.drop_index("ix_wholesale_applications_status_created", table_name="wholesale_applications")
    op.drop_table("wholesale_applications")
