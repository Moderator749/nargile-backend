import enum
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import Boolean, SmallInteger, and_, DateTime, select, Enum, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.catalog import WarehouseType
from app.models.user import SegmentType, User, UserRole


class PaymentMethod(str, enum.Enum):
    CREDIT_CARD = "CREDIT_CARD"
    BANK_TRANSFER = "BANK_TRANSFER"
    # An export order is not paid for at checkout: the freight, the customs and
    # the total are agreed afterwards, so there is no gateway to choose and this
    # is what the order records instead. Only an INTERNATIONAL account may send
    # it, and an order carrying it is a quote (see ``Order.is_quote``).
    QUOTE = "QUOTE"


class TransportMode(str, enum.Enum):
    """How an export shipment leaves the country, as the customer asks for it.

    The carriage is priced against this once the packages and the weight are
    known, which is why it is asked at the order rather than costed at it.
    """

    ROAD = "ROAD"
    AIR = "AIR"
    SEA = "SEA"


class OrderStatus(str, enum.Enum):
    PENDING_APPROVAL = "PENDING_APPROVAL"
    # Bank transfer placed; waiting for the money ("Havale Bekliyor").
    AWAITING_TRANSFER = "AWAITING_TRANSFER"
    # Card order placed; waiting for PayTR to confirm the payment ("Ödeme Bekliyor").
    AWAITING_PAYMENT = "AWAITING_PAYMENT"
    # Paid / approved by an admin.
    APPROVED = "APPROVED"
    SHIPPED = "SHIPPED"
    # In the customer's hands: the carrier reported it delivered, or it was
    # handed over at the shop ("Mağazadan Teslim").
    DELIVERED = "DELIVERED"
    # Came back after it left (İade): unlike a cancellation, the goods had
    # already gone out. Its points are void, as on a cancellation.
    RETURNED = "RETURNED"
    CANCELLED = "CANCELLED"
    # PayTR reported the card payment failed (or it was never completed): the
    # reserved stock and points went back, as on a cancellation.
    PAYMENT_FAILED = "PAYMENT_FAILED"


# Statuses an admin can approve (mark paid) or cancel. A card order waiting for
# PayTR is among them: if the notification never arrives, an admin who sees the
# payment in the PayTR panel can still mark it paid.
PENDING_STATUSES = (OrderStatus.PENDING_APPROVAL, OrderStatus.AWAITING_TRANSFER, OrderStatus.AWAITING_PAYMENT)
# Orders that came to nothing: their stock went back, the points spent on them
# returned and the points earned on them are void.
VOID_STATUSES = (OrderStatus.CANCELLED, OrderStatus.PAYMENT_FAILED, OrderStatus.RETURNED)
# Paid for and not given back: what counts as a sale (revenue, best sellers,
# the spending toward the annual bonus).
PAID_STATUSES = (OrderStatus.APPROVED, OrderStatus.SHIPPED, OrderStatus.DELIVERED)


class ShippingMethod(str, enum.Enum):
    """How the order travels. Which of these a customer may pick depends on what
    kind of account they have — see ``METHODS_BY_ACCOUNT_TYPE`` in
    ``app.services.checkout_engine``."""

    # Yurtiçi Kargo ile adrese teslim. Offered to everyone domestic; a firm may
    # add its own Yurtiçi contract number (``shipping_contract_no``).
    YURTICI_DOOR = "YURTICI_DOOR"
    # Yurtiçi Kargo şube teslimatı — bireysel only. The parcel is addressed to
    # the customer ("adınıza gönderilir") unless somebody else is named.
    YURTICI_BRANCH = "YURTICI_BRANCH"
    # Nakliye ambarı: a freight depot delivers and collects its fee there. The
    # firm may name the depot (``freight_company_name`` / ``freight_phone``).
    NAKLIYE_AMBARI = "NAKLIYE_AMBARI"
    # The shop's own İstanbul run: free, and offered only to a firm whose
    # registered address is in İstanbul.
    ISTANBUL_FREE = "ISTANBUL_FREE"
    # Export: freight and customs are quoted after the order, not at checkout.
    INTERNATIONAL_FREIGHT = "INTERNATIONAL_FREIGHT"


class Carrier(str, enum.Enum):
    """Who took the parcel, as recorded when it was shipped ("Kargola").

    Not the same as ``ShippingMethod``, which is what the customer chose: a
    Yurtiçi order can still leave with another carrier if the admin says so.
    """

    # Yurtiçi Kargo: by hand (a tracking code typed in) or through its web
    # service (``cargo_key`` set, tracking filled in by the sync job).
    YURTICI = "YURTICI"
    # Any other carrier or a nakliye ambarı, named in ``carrier_name``.
    OTHER = "OTHER"
    # The shop's own van (the İstanbul run): nothing to track.
    OWN = "OWN"
    # Collected at the shop ("Mağazadan Teslim"): never shipped at all.
    STORE = "STORE"


class ShippingPayer(str, enum.Enum):
    """Who pays the carriage. The shop never charges it on the order either way.

    SHOP: the free-shipping rules were met, so the shop pays the carrier.
    RECEIVER: "karşı ödemeli" — the buyer pays the carrier on delivery, which is
    why the order's shipping_cost is always 0.00.
    """

    SHOP = "SHOP"
    RECEIVER = "RECEIVER"


class Order(Base):
    __tablename__ = "orders"

    @classmethod
    def counts_as_sale(cls):
        """An order the shop counts in its sales — the dashboard, the reports,
        the bestsellers, the loyalty sums: not an export request (a quote) and
        not a branch's or test account's ("Şube / Test"). Status is the
        caller's to add (paid, placed…). Nor an order placed from a staff
        account (`placed_by_staff`): the admins' own early test orders."""
        return and_(
            cls.is_quote.is_(False),
            cls.exclude_from_stock_and_reports.is_(False),
            ~cls.placed_by_staff(),
        )

    @classmethod
    def placed_by_staff(cls):
        """Placed from an admin/staff account (any role but CUSTOMER). Those
        accounts were used for the system's own test orders before a test
        account existed, and are never a customer's: the reports leave their
        orders out like a "Şube / Test" account's (2026-12-07). Read live
        from the account's role, so nothing is written on the orders."""
        return cls.user_id.in_(select(User.id).where(User.role != UserRole.CUSTOMER))

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    order_number: Mapped[str] = mapped_column(
        String(30), unique=True, nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True
    )
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    shipping_cost: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00")
    )
    discount_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00")
    )
    payment_method: Mapped[str] = mapped_column(Enum(PaymentMethod), nullable=False)
    status: Mapped[str] = mapped_column(
        Enum(OrderStatus), default=OrderStatus.PENDING_APPROVAL, nullable=False
    )
    tracking_code: Mapped[str | None] = mapped_column(String(100))
    # ── The shipment, once it leaves ("Kargola") ────────────────────────────
    carrier: Mapped[str | None] = mapped_column(Enum(Carrier), nullable=True)
    carrier_name: Mapped[str | None] = mapped_column(String(100))
    # Where the customer follows the parcel: the carrier's own page for
    # `tracking_code` (Yurtiçi's, from its web service when it sent one).
    tracking_url: Mapped[str | None] = mapped_column(String(300))
    shipped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Yurtiçi web service: our reference for the shipment (the label's
    # barcode), and the last status it reported ("NOP" not yet collected,
    # "IND" on its way, "DLV" delivered, "CNL" cancelled…) in its own words.
    cargo_key: Mapped[str | None] = mapped_column(String(30), index=True)
    carrier_status: Mapped[str | None] = mapped_column(String(10))
    carrier_status_text: Mapped[str | None] = mapped_column(String(200))
    carrier_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    shipping_method: Mapped[str] = mapped_column(
        Enum(ShippingMethod),
        nullable=False,
        default=ShippingMethod.YURTICI_DOOR,
        server_default="YURTICI_DOOR",
    )
    shipping_payer: Mapped[str] = mapped_column(
        Enum(ShippingPayer), nullable=False, default=ShippingPayer.SHOP, server_default="SHOP"
    )
    # When the buyer ticked "gönderim ücreti alıcı tarafından ödenecektir"; null
    # on orders that ship free and on orders placed before the box existed.
    shipping_consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # {full_name, phone, country, city, district, line, postal_code}; null on
    # orders from before addresses existed.
    shipping_address: Mapped[dict | None] = mapped_column(JSONB)
    # "Başka biri teslim alacak": who signs for the parcel, when it is not the
    # customer. Both or neither.
    receiver_name: Mapped[str | None] = mapped_column(String(150))
    receiver_phone: Mapped[str | None] = mapped_column(String(30))
    # The buyer's own Yurtiçi Kargo agreement, so the carriage is billed to it
    # ("size ait anlaşma varsa kodunuzu girebilirsiniz"). Optional, and only on
    # the two Yurtiçi methods.
    shipping_contract_no: Mapped[str | None] = mapped_column(String(50))
    # The nakliye ambarı the firm wants the goods handed to, when it has one in
    # mind. Optional, NAKLIYE_AMBARI only.
    freight_company_name: Mapped[str | None] = mapped_column(String(150))
    freight_phone: Mapped[str | None] = mapped_column(String(30))
    # "Şubeme istiyorum": the firm's own branch this order goes to, by the name
    # the firm calls it ("Kadıköy Şubesi"). Set only when the delivery address
    # is a branch rather than the registered invoice address, and it is what
    # allows that address to be somewhere else.
    shipping_branch_name: Mapped[str | None] = mapped_column(String(150))
    # "Faturayı firmaya/şirkete istiyorum": a personal order invoiced to a firm.
    # The three fields below are filled only then, and are what the invoice is
    # made out to — the account's own registered details are not touched.
    invoice_to_company: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    invoice_company_title: Mapped[str | None] = mapped_column(String(200))
    # "Firma Adı": the name the firm trades under, when it differs from the
    # registered ünvan above. Printed beside it, never instead of it.
    invoice_trade_name: Mapped[str | None] = mapped_column(String(200))
    invoice_tax_office: Mapped[str | None] = mapped_column(String(100))
    invoice_tax_number: Mapped[str | None] = mapped_column(String(11))
    # The firm's official billing address, frozen onto the order the way
    # `shipping_address` is: {city, district, line}. The invoice is a document
    # about the day it was issued, so it does not follow the account afterwards.
    invoice_address: Mapped[dict | None] = mapped_column(JSONB)
    # "Kart bilgilerimi sonraki alışverişlerim için güvenle kaydet": the buyer's
    # wish, recorded here. No card data is ever stored by us — the payment
    # provider keeps the token.
    save_card: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # An order request rather than an order: an export customer builds a cart
    # at export prices and asks for it to be confirmed. Nothing is charged and
    # no stock moves — the quantities are what is being quoted, not what is
    # being taken out of the warehouse — so these never reach the sales
    # figures as a sale until an admin turns one into one.
    is_quote: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # A branch's or a test account's order ("Şube / Test"): the buyer's
    # User.exclude_from_stock_and_reports when it was placed, kept here so the
    # order stays what it was if the account's flag changes. It took no
    # online stock (its lines have no stock_warehouse), puts none back, and
    # is not a sale anywhere the shop counts sales (`counts_as_sale`).
    exclude_from_stock_and_reports: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # "Delivery information": road, air or sea, on an export request only.
    transport_mode: Mapped[str | None] = mapped_column(
        Enum(TransportMode), nullable=True
    )
    # "Sipariş Notu": whatever the customer wanted to tell us when they
    # ordered — a delivery window, a missing invoice detail, a request. Free
    # text, kept as typed (line breaks and all) and never acted on by code.
    order_note: Mapped[str | None] = mapped_column(Text)
    # When both agreements (mesafeli satış, şartlar ve kurallar) were accepted.
    # Null only on orders placed before the gate existed; no order can be
    # placed without them now.
    agreements_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When the buyer confirmed the "Ön Bilgilendirme Formu" — the seller, the
    # goods, the total, the carriage and the right of withdrawal, shown before
    # paying (Mesafeli Sözleşmeler Yönetmeliği md. 5–7). Null on a request, on
    # orders from before the form existed (December 2026) and on one placed from
    # a page opened before it.
    preliminary_info_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When an admin approved / marked it paid (loyalty is granted then).
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str | None] = mapped_column(String(300))
    # "Siparişi Kurtar": when a cancelled order was brought back (the transfer
    # came in after the 48-hour cancellation, say). The cancellation's own
    # time and reason are kept, for the order's history.
    recovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # "WhatsApp ile Kurtar": the 5% "Kurtarma İndirimi" a failed card order
    # took when it was turned into a bank transfer. Already counted in
    # `discount_amount`; kept apart so the order can say what it was.
    recovery_discount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), server_default="0.00"
    )
    # What the Sultan Puan redeemed at checkout took off, in TRY. Already
    # counted in `discount_amount`; kept apart because Sultan Puan is earned on
    # the goods less this alone (`wallet.earning_base`).
    points_discount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), server_default="0.00"
    )
    # What the order earns Sultan Puan on, fixed at checkout (2026-12-18): the
    # lines whose product has "Sultan Puan Kazandırır" on (the Fırsat block's
    # at the deal price), less their share of the points spent; 0 on an order
    # that took the ciro discount (since 2026-12-23). Null on older
    # orders, which earn on `total_amount - points_discount` (wallet.earning_base).
    points_base: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    # The unpaid havale/EFT reminders sent (app.services.transfer_reminders):
    # 0 none, 1 the 2nd-hour one, 2 the 24th-hour one too. Raised before sending.
    transfer_reminders_sent: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )
    # When it reached the customer: the carrier's delivery, or the hand-over at the shop.
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    returned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    return_reason: Mapped[str | None] = mapped_column(String(300))
    # "Gizli Mağaza Notu": the shop's own note on the order. Admin-only: no
    # customer-facing schema carries it.
    internal_note: Mapped[str | None] = mapped_column(Text)
    # "Mağaza Onayı": the shop has checked the stock and released the order for
    # packing. Separate from its payment status (`status`), and from each other:
    # a paid order may wait for it, an approved one may still await payment.
    store_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    store_approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    # Who it was, as named then: the panel shows it without another lookup.
    store_approved_by_name: Mapped[str | None] = mapped_column(String(150))
    # The price list it was charged from (Perakende, Kafe, Toptan, Bayi), as it
    # was then: the account may move to another group later, and the reports
    # count the sale where it was made.
    segment_code: Mapped[str | None] = mapped_column(Enum(SegmentType), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    # "Ödeme başarısız" tab's badge: when an admin saw this failed card payment
    # on that tab. NULL while it is new (the badge counts those); a fresh
    # failure clears it (order_lifecycle._release). Older failures were marked
    # seen by the migration that added it, so the badge started at zero.
    payment_failed_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The one review request e-mail (app.services.review_requests), 24 h after
    # delivery; set before it is sent, so it is never sent twice.
    review_request_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    items: Mapped[list["OrderItem"]] = relationship(back_populates="order")


class OrderItem(Base):
    __tablename__ = "order_items"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id"), nullable=False
    )
    variant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("product_variants.id"), nullable=False
    )
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    line_total: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    # The stock the line was taken from: the central pool (RETAIL_STOCK) since
    # the shop has one; a per-segment quota on older lines. A cancellation puts
    # it back into the central pool either way. None on a request (nothing
    # taken) and on lines from before it was kept.
    stock_warehouse: Mapped[WarehouseType | None] = mapped_column(Enum(WarehouseType), nullable=True)
    # Frozen at checkout for the reports, so a later price or cost change does
    # not rewrite past margins: the VAT rate the unit price includes, and what
    # one unit cost in TRY before VAT on the day. The cost is None when the
    # product had none, or its currency's rate was not at hand.
    vat_rate: Mapped[Decimal | None] = mapped_column(Numeric(4, 2))
    unit_cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))

    order: Mapped[Order] = relationship(back_populates="items")
