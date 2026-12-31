import enum
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import DateTime, Enum, ForeignKey, Index, Integer, Numeric, String, text
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class TransactionType(str, enum.Enum):
    EARNED = "EARNED"
    SPENT = "SPENT"
    EXPIRED = "EXPIRED"
    ADJUSTMENT = "ADJUSTMENT"


class PointSource(str, enum.Enum):
    # Names kept from before the "Sultan Puan" rename, so old rows read the same.
    PARAPUAN = "PARAPUAN"  # standard Sultan Puan on a single paid order inside the band
    KUMBARA = "KUMBARA"  # annual Sultan Puan bonus (formerly Kumbarapuan)
    CHECKOUT = "CHECKOUT"  # redeemed in the cart
    ADMIN = "ADMIN"  # manual adjustment by an admin


# What a campaign gave, and what was spent of it (see the partial indexes below).
_CAMPAIGN_GRANT = "campaign_code IS NOT NULL AND transaction_type = 'EARNED'"
_CAMPAIGN_SPENT = "campaign_code IS NOT NULL AND transaction_type = 'SPENT'"


class LoyaltyLedger(Base):
    """Append-only point ledger. Balance = unexpired earned lots minus spending,
    consumed first-expiring-first (see app.services.wallet). A SPENT row whose
    order was cancelled no longer counts, so the points return automatically.

    Campaign points (app.services.point_campaigns) are lots of their own: the
    grant and whatever is spent of it carry the same `campaign_code`. An order
    that spends both kinds writes a SPENT row for each."""

    __tablename__ = "loyalty_ledger"
    __table_args__ = (
        # A campaign gives an account its points once.
        Index(
            "uq_loyalty_ledger_campaign_grant", "user_id", "campaign_code",
            unique=True, postgresql_where=text(_CAMPAIGN_GRANT),
        ),
        # "Has this phone number spent them on another account?"
        Index("ix_loyalty_ledger_campaign_spent", "campaign_code", postgresql_where=text(_CAMPAIGN_SPENT)),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True
    )
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id")
    )
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    transaction_type: Mapped[str] = mapped_column(
        Enum(TransactionType), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source: Mapped[str | None] = mapped_column(Enum(PointSource))
    note: Mapped[str | None] = mapped_column(String(300))
    # Admin who made a manual adjustment.
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    # The campaign the points came from; NULL = standard Sultan Puan.
    campaign_code: Mapped[str | None] = mapped_column(String(40))
    # The least cart (goods, carriage excluded) the points may be spent on; 0 = any.
    min_cart: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0"), server_default=text("0")
    )
    # On campaign points spent: the numbers the order was placed under, as
    # `point_campaigns.phone_key` writes them.
    phone_keys: Mapped[list[str] | None] = mapped_column(ARRAY(String(10)))

    @staticmethod
    def campaign_grant():
        """The unique index's own condition, for ON CONFLICT to name it."""
        return text(_CAMPAIGN_GRANT)
