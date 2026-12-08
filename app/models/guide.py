"""Satın alma rehberleri (/rehber): buying guides edited in the panel.

Each guide is an article (HTML from the panel's editor, cleaned), its FAQ
(question/answer pairs, also its FAQPage markup), the money category it leads
to, and the products it shows as live cards (SKUs or base codes, in order:
priced and stocked as the storefront does at the time of the visit).
"""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Guide(Base):
    __tablename__ = "guides"
    __table_args__ = (Index("ix_guides_slug", "slug", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slug: Mapped[str] = mapped_column(String(160), nullable=False)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    meta_title: Mapped[str | None] = mapped_column(String(70))
    meta_description: Mapped[str | None] = mapped_column(String(160))
    excerpt: Mapped[str | None] = mapped_column(String(300))
    body_html: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    # [{"q": "...", "a": "..."}]
    faq_json: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    target_category_slug: Mapped[str | None] = mapped_column(String(180))
    # "SKU1, SKU2, BASECODE3": the live product cards, in this order.
    featured_product_skus: Mapped[str | None] = mapped_column(Text)
    is_published: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
