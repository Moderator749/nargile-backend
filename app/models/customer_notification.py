"""In-site notifications for signed-in customers ("Bildirimler").

A notification is written once and shown to every account in its target
groups — the customer segments (RETAIL / CAFE / WHOLESALE / DEALER), or "ALL"
— while it is published and not past `expires_at`. Who read it is one row per
account in `customer_notification_reads`; nothing is copied per recipient.

Two sources: the admin's own ("manual"), and the automatic triggers of
`app.services.customer_notifications` ("auto_price_drop", "auto_price_rise", "auto_back_in_stock",
"auto_new_product"), which compare the catalogue with `notification_watch`, the
last prices and stock state they saw.

Not the e-mail / SMS tables of `app.models.notification` (campaigns, logs):
those are messages sent out; these are read inside the site.
"""

import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy import false as sa_false
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

# Categories, as stored.
PRICE_DROP, BACK_IN_STOCK, VIP_OFFER, ANNOUNCEMENT = "price_drop", "back_in_stock", "vip_offer", "announcement"
NEW_PRODUCT = "new_product"
PRICE_RISE = "price_rise"  # "Fiyat Güncellendi"
CATEGORIES = (PRICE_DROP, PRICE_RISE, BACK_IN_STOCK, NEW_PRODUCT, VIP_OFFER, ANNOUNCEMENT)
# Statuses.
DRAFT, PUBLISHED, ARCHIVED = "draft", "published", "archived"
STATUSES = (DRAFT, PUBLISHED, ARCHIVED)
# Sources.
MANUAL, AUTO_PRICE_DROP, AUTO_BACK_IN_STOCK = "manual", "auto_price_drop", "auto_back_in_stock"
AUTO_NEW_PRODUCT, AUTO_PRICE_RISE = "auto_new_product", "auto_price_rise"
SOURCES = (MANUAL, AUTO_PRICE_DROP, AUTO_PRICE_RISE, AUTO_BACK_IN_STOCK, AUTO_NEW_PRODUCT)
#: Every group at once.
ALL = "ALL"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class CustomerNotification(Base):
    __tablename__ = "customer_notifications"
    __table_args__ = (
        Index("ix_customer_notifications_live", "status", "expires_at"),
        Index("ix_customer_notifications_auto", "product_id", "category", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # {"en": {"title", "body"}, "ar": {…}}: an automatic price notification's text
    # for the English and Arabic pages. None: shown there as written above.
    translations: Mapped[dict | None] = mapped_column(JSONB)
    category: Mapped[str] = mapped_column(String(20), nullable=False)
    # ["ALL"] or segment codes (["CAFE", "WHOLESALE"]).
    target_groups: Mapped[list[str]] = mapped_column(ARRAY(String(12)), nullable=False)
    # Null once the product is deleted for good; the notification stays readable.
    product_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("products.id", ondelete="SET NULL")
    )
    cta_label: Mapped[str | None] = mapped_column(String(40))
    cta_url: Mapped[str | None] = mapped_column(String(500))
    # The price anchor ("1.850 ₺ → 1.690 ₺"), KDV dahil TL.
    old_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    new_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=DRAFT)
    source: Mapped[str] = mapped_column(String(20), nullable=False, default=MANUAL)
    # Set when an automatic draft is turned down ("Reddet"): it is archived,
    # never shown, and still holds its product's 24-hour slot.
    rejected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now, onupdate=_now)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # How long it stays up once published, in days (default 30).
    valid_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30)


class CustomerNotificationRead(Base):
    __tablename__ = "customer_notification_reads"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    notification_id: Mapped[int] = mapped_column(
        ForeignKey("customer_notifications.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)


class AdminNotificationRead(Base):
    """One admin's own "okundu" on a notification in the panel's "Bildirimler".

    The panel team shares the notifications themselves (one queue, one list)
    but not what each of them has looked at: a row here is one admin having
    read one notification, so Admin A reading it — or "Tümünü okundu
    işaretle" — leaves Admin B's badge and highlight exactly as they were. No
    row = unread for that admin (within `admin_notification_reads.INBOX`).
    Kept apart from `customer_notification_reads`, which counts customers.
    """

    __tablename__ = "admin_notification_reads"
    __table_args__ = (
        UniqueConstraint("notification_id", "admin_user_id", name="uq_admin_notification_reads_pair"),
        # The badge's count: "this admin's rows", probed per notification.
        Index("ix_admin_notification_reads_admin", "admin_user_id", "notification_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    notification_id: Mapped[int] = mapped_column(
        ForeignKey("customer_notifications.id", ondelete="CASCADE"), nullable=False
    )
    admin_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    read_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )


class NotificationWatch(Base):
    """What the automatic triggers last saw of a product: its lowest TL price
    (KDV dahil) per segment code, and whether any colour was in stock."""

    __tablename__ = "notification_watch"

    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), primary_key=True
    )
    # {"RETAIL": "1850.00", "CAFE": "1500.00"}
    prices: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    in_stock: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # "Henüz duyurulmadı": new on the storefront, and not yet priced and in stock
    # there. The first time it is both, it is a "Yeni Ürün", and this is cleared.
    unannounced: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=sa_false())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now, onupdate=_now)
