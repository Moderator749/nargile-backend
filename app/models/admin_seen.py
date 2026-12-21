"""What each admin has seen of the panel's two "new" badges.

"Ödeme başarısız" (failed card payments) and "Cari Ödemeler" (paid account
payments) used to have one shared stamp each (`orders.payment_failed_seen_at`,
`cari_payments.admin_seen_at`): one admin opening the tab cleared the badge
for the whole team. A row here is one admin having seen one item, so Admin A
looking leaves Admin B's badge and "Yeni" marks as they were — the same rule
as `admin_notification_reads` for "Bildirimler".

The shared stamps stay and are still written (the first admin to look sets
them); the badges read these rows (`app.services.admin_seen`).
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Index, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class AdminFailedPaymentSeen(Base):
    """One admin has seen one failed card payment (an order in PAYMENT_FAILED).
    A new failure of the same order deletes its rows: it is news to everyone again."""

    __tablename__ = "admin_failed_payment_seen"
    __table_args__ = (
        UniqueConstraint("order_id", "admin_user_id", name="uq_admin_failed_payment_seen_pair"),
        Index("ix_admin_failed_payment_seen_admin", "admin_user_id", "order_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False
    )
    admin_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )


class AdminCariPaymentSeen(Base):
    """One admin has seen one finished cari payment (paid or failed)."""

    __tablename__ = "admin_cari_payment_seen"
    __table_args__ = (
        UniqueConstraint("cari_payment_id", "admin_user_id", name="uq_admin_cari_payment_seen_pair"),
        Index("ix_admin_cari_payment_seen_admin", "admin_user_id", "cari_payment_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    cari_payment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("cari_payments.id", ondelete="CASCADE"), nullable=False
    )
    admin_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
