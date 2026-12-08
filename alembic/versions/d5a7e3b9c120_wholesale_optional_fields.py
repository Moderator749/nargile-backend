"""wholesale_applications: monthly volume optional, product groups default []

The /toptan-satis form asks six fields since 2026-12-08: the volume band moved
to an optional panel and the product groups left the page. Old rows keep both.

Revision ID: d5a7e3b9c120
Revises: c3f9a2e6d814
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d5a7e3b9c120"
down_revision: Union[str, None] = "c3f9a2e6d814"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column("wholesale_applications", "monthly_volume", existing_type=sa.String(20), nullable=True)
    op.alter_column("wholesale_applications", "product_groups", server_default=sa.text("'[]'::jsonb"))


def downgrade() -> None:
    op.alter_column("wholesale_applications", "product_groups", server_default=None)
    op.execute("UPDATE wholesale_applications SET monthly_volume = 'lt10k' WHERE monthly_volume IS NULL")
    op.alter_column("wholesale_applications", "monthly_volume", existing_type=sa.String(20), nullable=False)
