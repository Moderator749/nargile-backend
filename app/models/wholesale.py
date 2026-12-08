"""Toptan Satış başvurusu: a café, shop, wholesaler or dealer asking for
trade terms from the public /toptan-satis page (app.api.v1.wholesale).

No account is needed, unlike `b2b_applications` (opened at sign-up for a
user): this is a lead the team calls back, reviews and, once the business is
checked, gives an account with its price group. The row keeps what the form
said, where the visitor came from (the UTM tags, for the sultannargile.com
links) and the KVKK notice's acknowledgement with its moment.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

#: The admin's steps: Yeni → İnceleniyor → Onaylandı / Reddedildi.
NEW = "NEW"
REVIEWING = "REVIEWING"
APPROVED = "APPROVED"
REJECTED = "REJECTED"
STATUSES = (NEW, REVIEWING, APPROVED, REJECTED)


class WholesaleApplication(Base):
    __tablename__ = "wholesale_applications"
    __table_args__ = (Index("ix_wholesale_applications_status_created", "status", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_name: Mapped[str] = mapped_column(String(200), nullable=False)
    contact_name: Mapped[str] = mapped_column(String(120), nullable=False)
    phone: Mapped[str] = mapped_column(String(20), nullable=False)
    email: Mapped[str] = mapped_column(String(254), nullable=False)
    city: Mapped[str] = mapped_column(String(60), nullable=False)
    district: Mapped[str | None] = mapped_column(String(60))
    # CAFE | RETAIL | WHOLESALE | ECOMMERCE | OTHER (app.schemas.wholesale).
    business_type: Mapped[str] = mapped_column(String(20), nullable=False)
    # Product group keys the business is interested in (app.schemas.wholesale.PRODUCT_GROUPS).
    # The page stopped asking on 2026-12-08: [] for later applications.
    product_groups: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    # An estimated monthly volume band (app.schemas.wholesale.VOLUME_BANDS); optional since 2026-12-08.
    monthly_volume: Mapped[str | None] = mapped_column(String(20))
    tax_number: Mapped[str | None] = mapped_column(String(11))
    tax_office: Mapped[str | None] = mapped_column(String(80))
    note: Mapped[str | None] = mapped_column(Text)
    consent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    locale: Mapped[str] = mapped_column(String(5), nullable=False, default="tr", server_default="tr")
    utm_source: Mapped[str | None] = mapped_column(String(100))
    utm_medium: Mapped[str | None] = mapped_column(String(100))
    utm_campaign: Mapped[str | None] = mapped_column(String(100))
    # The page that sent the visitor (document.referrer), for leads without tags.
    referrer: Mapped[str | None] = mapped_column(String(300))

    status: Mapped[str] = mapped_column(String(12), nullable=False, default=NEW, server_default=NEW)
    admin_note: Mapped[str | None] = mapped_column(Text)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
