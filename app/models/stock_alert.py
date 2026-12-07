""""Gelince Haber Ver": a visitor's request to hear, once, that a sold-out
colour is back in stock (app.services.stock_alerts).

One row per colour and contact: an e-mail or a mobile number, never both,
given with an explicit consent tick (kept with its moment). The row is the
whole record — no account, no visitor data beyond the contact itself — and
`notified_at` closes it: a sent alert is never sent again, and the same
contact may ask again only after that (the partial unique indexes allow a new
row once the old one is notified).
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class StockAlert(Base):
    __tablename__ = "stock_alerts"
    __table_args__ = (
        Index(
            "uq_stock_alerts_pending_email", "variant_id", "email", unique=True,
            postgresql_where=text("notified_at IS NULL AND email IS NOT NULL"),
        ),
        Index(
            "uq_stock_alerts_pending_phone", "variant_id", "phone", unique=True,
            postgresql_where=text("notified_at IS NULL AND phone IS NOT NULL"),
        ),
        Index("ix_stock_alerts_pending", "variant_id", postgresql_where=text("notified_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    variant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("product_variants.id", ondelete="CASCADE"), nullable=False
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    email: Mapped[str | None] = mapped_column(String(254))
    phone: Mapped[str | None] = mapped_column(String(20))
    consent: Mapped[bool] = mapped_column(Boolean, nullable=False)
    consent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    locale: Mapped[str] = mapped_column(String(5), nullable=False, default="tr", server_default="tr")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
