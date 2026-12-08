"""Müşteri yorumları: a customer's rating (1–5) and comment on a product.

Shown on the storefront, and counted in the product's Google stars
(AggregateRating), only once approved in the panel ("Yorumlar"). A review
from a delivered order (the signed link, or a member who received the
product) is a verified purchase. One review per order and product, and one
per member and product.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, SmallInteger, String, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
STATUSES = (PENDING, APPROVED, REJECTED)


class ProductReview(Base):
    __tablename__ = "product_reviews"
    __table_args__ = (
        CheckConstraint("rating BETWEEN 1 AND 5", name="ck_product_reviews_rating"),
        Index("uq_product_reviews_order_product", "order_id", "product_id", unique=True,
              postgresql_where=text("order_id IS NOT NULL")),
        Index("uq_product_reviews_user_product", "user_id", "product_id", unique=True,
              postgresql_where=text("user_id IS NOT NULL")),
        Index("ix_product_reviews_product_status", "product_id", "status"),
        Index("ix_product_reviews_status_created", "status", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    order_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("orders.id", ondelete="SET NULL"))
    # As shown: "Ahmet Y." (app.services.reviews.mask_name).
    author_name: Mapped[str] = mapped_column(String(60), nullable=False)
    rating: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    comment: Mapped[str] = mapped_column(Text, nullable=False)
    is_verified_purchase: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=PENDING, server_default=PENDING)
    admin_reply: Mapped[str | None] = mapped_column(Text)
    admin_reply_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locale: Mapped[str] = mapped_column(String(5), nullable=False, default="tr", server_default="tr")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
