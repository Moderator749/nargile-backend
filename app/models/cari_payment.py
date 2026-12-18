"""Cari Ödeme: a Toptan or Bayi customer paying towards their account balance
by card, through the same PayTR merchant as checkout.

It is not an order. There is no basket, no stock, no shipping and no address:
one amount, an optional note ("Aralık cari kapama", an invoice number), and
the payment's outcome. One row per payment page opened, so a customer who
gives up and tries again leaves a failed row and a new one.

PayTR's notification finds the row by `merchant_oid` (the reference code with
its dashes taken out; PayTR takes letters and digits only) and is the only
thing that marks it paid.
"""

import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Numeric, String, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

PENDING = "pending"  # payment page opened, no notification yet
PAID = "paid"
FAILED = "failed"
STATUSES = (PENDING, PAID, FAILED)


class CariPayment(Base):
    __tablename__ = "cari_payments"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'paid', 'failed')", name="ck_cari_payments_status"),
        CheckConstraint("amount > 0", name="ck_cari_payments_amount_positive"),
        # The badge's question: paid and not yet seen in the panel.
        Index("ix_cari_payments_unseen", "status", postgresql_where=text("admin_seen_at IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # "CARI-20261218143012-7F3A2C": what the customer and the accountant quote.
    reference_code: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    # The group the account was in when it paid (WHOLESALE = Toptan, DEALER =
    # Bayi): a later change of group does not rewrite the books.
    segment_code: Mapped[str] = mapped_column(String(12), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="TRY", server_default="TRY")
    description: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=PENDING, server_default=PENDING)
    pos_provider: Mapped[str] = mapped_column(String(20), nullable=False, default="PAYTR", server_default="PAYTR")
    # PayTR's reference for the attempt (letters and digits of reference_code).
    merchant_oid: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    # PayTR's own id for the transaction, when its notification carries one.
    pos_transaction_id: Mapped[str | None] = mapped_column(String(64))
    failure_reason: Mapped[str | None] = mapped_column(String(300))
    # PayTR's test mode: test cards, nothing charged; left out of the totals.
    test_mode: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    # What PayTR says it collected, in TRY, and the notification as posted
    # (it carries nothing secret).
    collected_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    callback_payload: Mapped[dict | None] = mapped_column(JSONB)
    # NULL = not yet seen in the panel ("Cari Ödemeler" tab's badge).
    admin_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), index=True
    )
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
