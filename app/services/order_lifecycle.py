"""Order state changes shared by the admin API and the SLA job."""

from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Inventory, Product, ProductVariant
from app.models.order import Carrier, Order, OrderStatus, PaymentMethod
from app.models.user import SegmentType, User
from app.services.checkout_engine import CENTRAL_STOCK, stock_on_hand
from app.services.store_parameters import StoreParameters, load_parameters
from app.services.wallet import award_for_paid_order
from app.services import admin_seen, havale, stock_alerts


async def mark_paid(db: AsyncSession, order: Order, now: datetime) -> tuple[int, int]:
    """Approve / mark paid, then grant Sultan Puan. Returns (standard, annual bonus)."""
    order.status = OrderStatus.APPROVED
    order.paid_at = now
    await db.flush()
    return await award_for_paid_order(db, order, now)


async def mark_shipped(
    db: AsyncSession,
    order: Order,
    tracking_code: str | None,
    *,
    carrier: Carrier | None = None,
    carrier_name: str | None = None,
    tracking_url: str | None = None,
    now: datetime | None = None,
) -> None:
    """Hand the order to the carrier. `tracking_code` is optional (the shop's
    own van has none, and a web-service shipment gets one once it is scanned).
    The dispatch e-mail is sent by the caller."""
    order.status = OrderStatus.SHIPPED
    order.shipped_at = now or datetime.now(timezone.utc)
    if carrier is not None:
        order.carrier = carrier
    order.carrier_name = (carrier_name or "").strip()[:100] or None
    if tracking_code:
        order.tracking_code = tracking_code[:100]
    order.tracking_url = tracking_url[:300] if tracking_url else None
    await db.flush()


async def cancel(db: AsyncSession, order: Order, user: User, reason: str, now: datetime) -> None:
    """Cancel and release the reserved stock to the warehouse it came from.

    Points settle themselves: the wallet ignores both the SPENT rows of a
    cancelled order (so spent points come back) and its EARNED rows (so points
    granted when it was paid go away). `order.items` and `user.segment` must be
    loaded.
    """
    await _release(db, order, user, reason, now, OrderStatus.CANCELLED)


async def fail_payment(db: AsyncSession, order: Order, user: User, reason: str, now: datetime) -> None:
    """A card payment that failed or was never completed: everything the order
    held goes back, as on a cancellation, but the order says why
    (PAYMENT_FAILED) so nobody mistakes it for one the shop turned down."""
    await _release(db, order, user, reason, now, OrderStatus.PAYMENT_FAILED)


async def deliver_in_store(db: AsyncSession, order: Order, now: datetime) -> None:
    """"Mağazadan Teslim": the customer collected it at the shop. Delivered
    there and then, with no carrier and nothing to track."""
    order.status = OrderStatus.DELIVERED
    order.carrier = Carrier.STORE
    order.carrier_name = None
    order.tracking_code = order.tracking_url = order.cargo_key = None
    order.carrier_status = order.carrier_status_text = order.carrier_synced_at = None
    order.shipped_at = order.delivered_at = now
    await db.flush()


async def return_order(
    db: AsyncSession, order: Order, reason: str, now: datetime, *, restock: bool
) -> None:
    """İade: an order that had left came back. Its points settle as on a
    cancellation (RETURNED is void in the wallet); the goods go back on the
    shelf unless `restock` is off (damaged, kept by the carrier). `order.items`
    must be loaded."""
    if restock:
        await _put_back(db, order)
    order.status = OrderStatus.RETURNED
    order.returned_at = now
    order.return_reason = reason[:300]
    await db.flush()


class StockShortage(Exception):
    """A closed order's goods have been sold since: it cannot take them back."""


# An unpaid card order the customer walked away from, released at once rather
# than held until PayTR's page times out half an hour later (and then logged
# as a failed payment it never was):
#: "Ödeme yöntemini değiştir" on the payment page (POST /orders/{id}/release-payment).
RELEASED_BY_CUSTOMER = "Ödeme yöntemi değiştirildi (müşteri)"
#: A new checkout by the same customer while it was still open (a reload, the
#: browser's back button, another tab): the new order replaces it.
SUPERSEDED = "Yeni siparişle değiştirildi (müşteri)"
#: The hourly job's, for a payment page left open past its time (order_tasks).
TIMED_OUT = "Kart ödemesi tamamlanmadı (otomatik)"


async def release_card_order(db: AsyncSession, order: Order, user: User, reason: str, now: datetime) -> None:
    """An unpaid card order (AWAITING_PAYMENT) the customer left: its stock and
    points back now, the order CANCELLED with `reason` — not PAYMENT_FAILED, as
    no payment failed. Nothing is sent to the customer, who is still at
    checkout with the same cart. `order.items` must be loaded."""
    await _release(db, order, user, reason, now, OrderStatus.CANCELLED)


def revives_on_payment(order: Order) -> bool:
    """Whether PayTR's word that an order was paid, arriving after the shop
    released it on its own (the customer left the page, a new checkout replaced
    it, or its time ran out), brings it back paid. An order a person cancelled
    stays theirs to decide."""
    if order.payment_method != PaymentMethod.CREDIT_CARD or order.paid_at is not None:
        return False
    if order.status == OrderStatus.PAYMENT_FAILED:
        return True
    return order.status == OrderStatus.CANCELLED and order.cancel_reason in (RELEASED_BY_CUSTOMER, SUPERSEDED)


def add_internal_note(order: Order, note: str, now: datetime) -> None:
    """A line on the order's "Gizli Mağaza Notu", dated, after any already there."""
    stamped = f"[{now.strftime('%d.%m.%Y %H:%M')} UTC] {note}"
    order.internal_note = f"{order.internal_note}\n{stamped}" if order.internal_note else stamped


def recovered_status(order: Order) -> OrderStatus:
    """Where "Siparişi Kurtar" puts an unpaid order: waiting for the transfer it
    is waiting for, or for an admin (a card order, whose payment page is long
    closed, and a quote request)."""
    if order.payment_method == PaymentMethod.BANK_TRANSFER and not order.is_quote:
        return OrderStatus.AWAITING_TRANSFER
    return OrderStatus.PENDING_APPROVAL


async def recover(db: AsyncSession, order: Order, now: datetime, *, paid: bool) -> tuple[int, int]:
    """"Siparişi Kurtar": bring a cancelled order back — paid (APPROVED, the
    money arrived after it was cancelled) or waiting for payment again.

    Its stock is taken again first (see `_take_stock_again`). The wallet counts
    its points again by itself (the order is no longer void). The 48-hour
    transfer clock starts again from now (see order_tasks). Returns the points
    granted, as `mark_paid` does. `order.items` must be loaded.
    """
    await _take_stock_again(db, order)
    order.recovered_at = now
    if not paid:
        order.status = recovered_status(order)
        await db.flush()
        return 0, 0
    if order.paid_at is not None:
        # Paid before it was cancelled: its points come back with it.
        order.status = OrderStatus.APPROVED
        await db.flush()
        return 0, 0
    return await mark_paid(db, order, now)


# "WhatsApp ile Kurtar": what the shop gives up of a failed card payment's
# total — the virtual POS commission it no longer pays — to have it by transfer.
# The havale rule decides it (app.services.havale): a Perakende order the
# store's tiers (by default 5%, 7% from ₺30,000), a Kafe / Toptan / Bayi order
# a fixed 5% at any total. This is the rate when no tier is reached (no tiers set).
RECOVERY_DISCOUNT_RATE = Decimal("0.05")


def recovery_rate(params: StoreParameters, order: Order) -> Decimal:
    """The havale discount "WhatsApp ile Kurtar" offers this order, by the havale
    rule checkout uses (havale.transfer_rate): for Perakende the store's tier
    its goods subtotal reaches; for a Kafe, Toptan or Bayi order a fixed 5%,
    never the 7% step. On the whole order (it stands for the card commission)."""
    segment = SegmentType(order.segment_code) if order.segment_code else None
    return havale.transfer_rate(segment, order.total_amount, params) or RECOVERY_DISCOUNT_RATE


def recovery_discount_for(order: Order, rate: Decimal) -> Decimal:
    """That rate of what the customer was to pay, rounded half up to the kuruş."""
    return (payable(order) * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def payable(order: Order) -> Decimal:
    """What the customer pays for the order: its goods, less its discounts, plus carriage."""
    return (order.total_amount + order.shipping_cost - order.discount_amount).quantize(Decimal("0.01"))


async def recover_to_transfer(db: AsyncSession, order: Order, now: datetime) -> Decimal:
    """"WhatsApp ile Kurtar": a failed card order (PAYMENT_FAILED) back as a
    bank transfer at the store's havale rate (`recovery_rate`) — the "Kurtarma
    İndirimi" — waiting for the money (AWAITING_TRANSFER) with a fresh 48 hours.

    Its stock is taken again first; when a line's goods have been sold since,
    nothing changes and StockShortage says which. The discount is that rate of
    what the customer was to pay, rounded half up to the kuruş, and goes into
    `discount_amount` (which every total reads) as well as `recovery_discount`.
    Its points count again by themselves, as on "Siparişi Kurtar". Returns the
    discount. `order.items` must be loaded; the caller checks the status.
    """
    await _take_stock_again(db, order)
    discount = recovery_discount_for(order, recovery_rate(await load_parameters(db), order))
    order.discount_amount += discount
    order.recovery_discount = discount
    order.payment_method = PaymentMethod.BANK_TRANSFER
    order.status = OrderStatus.AWAITING_TRANSFER
    order.recovered_at = now
    await db.flush()
    return discount


def can_revert_recovery(order: Order) -> str | None:
    """Why "Kurtarmayı Geri Al" cannot undo this order's recovery, or None when it can."""
    if order.status != OrderStatus.AWAITING_TRANSFER or not order.recovery_discount:
        return "Yalnızca WhatsApp ile kurtarılmış ve havale bekleyen bir siparişin kurtarması geri alınabilir"
    if order.paid_at is not None:
        return "Sipariş ödenmiş; kurtarma geri alınamaz"
    if order.store_approved_at is not None:
        return "Mağaza onayı verilmiş; önce mağaza onayını geri alın"
    return None


async def revert_recovery(db: AsyncSession, order: Order) -> None:
    """"Kurtarmayı Geri Al": undo "WhatsApp ile Kurtar" — the customer turned
    the transfer down, or the message was never sent. Back to the failed card
    payment it was: its goods on the shelf again, the "Kurtarma İndirimi" off
    `discount_amount`, CREDIT_CARD, PAYMENT_FAILED, and no recovery on record
    (so it can be recovered again). Why the card failed was kept all along.
    The caller checks `can_revert_recovery`; `order.items` must be loaded.
    """
    await _put_back(db, order)
    order.discount_amount -= order.recovery_discount
    order.recovery_discount = Decimal("0.00")
    order.payment_method = PaymentMethod.CREDIT_CARD
    order.status = OrderStatus.PAYMENT_FAILED
    order.recovered_at = None
    await db.flush()


async def recover_paid(db: AsyncSession, order: Order, now: datetime) -> str:
    """A failed card order PayTR did collect for: back as paid, whatever the
    stock says, since the money is in. Each line whose goods have been sold
    since takes nothing (`stock_warehouse` None, so a later cancellation puts
    nothing back for it); those lines are named in the answer, "" when every
    line was covered. `order.items` must be loaded."""
    short = await _take_stock_again(db, order, short_ok=True)
    order.recovered_at = now
    await mark_paid(db, order, now)
    return "; ".join(short)


async def _take_stock_again(db: AsyncSession, order: Order, *, short_ok: bool = False) -> list[str]:
    """The goods of an order that came to nothing, taken out of stock again,
    under the same lock as checkout. When any line's goods have been sold
    since, StockShortage names every such line, and the caller rolls back
    whatever the lines before it took — or, with `short_ok`, those lines are
    left out of stock (never below zero) and named in the answer."""
    short: list[str] = []
    for item in order.items:
        # A request, or a branch's / test account's order, never took stock.
        if item.stock_warehouse is None and (order.is_quote or order.exclude_from_stock_and_reports):
            continue
        rows = (
            await db.scalars(
                select(Inventory)
                .where(Inventory.variant_id == item.variant_id, Inventory.warehouse_type == CENTRAL_STOCK)
                .with_for_update()
            )
        ).all()
        available = stock_on_hand(rows)
        if available < item.quantity:
            short.append(f"{await _line_name(db, item.variant_id)}: {item.quantity} adet gerekli, stokta {available}")
            item.stock_warehouse = None
            continue
        rows[0].quantity -= item.quantity
        item.stock_warehouse = CENTRAL_STOCK
        stock_alerts.note_stock_change(db, item.variant_id, available, available - item.quantity)
    if short and not short_ok:
        raise StockShortage("; ".join(short))
    return short


async def _line_name(db: AsyncSession, variant_id) -> str:
    row = (
        await db.execute(
            select(Product.name, ProductVariant.color_name)
            .join(ProductVariant, ProductVariant.product_id == Product.id)
            .where(ProductVariant.id == variant_id)
        )
    ).first()
    if row is None:
        return "Katalogdan kaldırılmış ürün"
    return row.name + (f" ({row.color_name})" if row.color_name else "")


async def _put_back(db: AsyncSession, order: Order) -> None:
    """Every line's goods back to the central pool."""
    for item in order.items:
        # A request, a branch's or test account's order ("Şube / Test"), and a
        # line paid for when its goods were gone (`recover_paid`) took nothing
        # out of stock, so put nothing back. Every other line goes
        # back to the central pool — one taken from a since-retired segment
        # quota included, as the shop now has a single stock.
        # (Every line a recovery did take says from where, so None after one is
        # a line that took nothing.)
        if item.stock_warehouse is None and (
            order.is_quote or order.exclude_from_stock_and_reports or order.recovered_at is not None
        ):
            continue
        # Locked like checkout's read, so a sale at the same moment cannot
        # overwrite what is put back.
        inv = await db.scalar(
            select(Inventory)
            .where(Inventory.variant_id == item.variant_id, Inventory.warehouse_type == CENTRAL_STOCK)
            .with_for_update()
        )
        before = inv.quantity if inv is not None else 0
        if inv is not None:
            inv.quantity += item.quantity
        else:  # inventory row was deleted: recreate it
            db.add(Inventory(variant_id=item.variant_id, warehouse_type=CENTRAL_STOCK, quantity=item.quantity))
        # "Gelince Haber Ver": goods put back may end a colour's sold-out spell.
        stock_alerts.note_stock_change(db, item.variant_id, before, before + item.quantity)


async def _release(
    db: AsyncSession, order: Order, user: User, reason: str, now: datetime, status: OrderStatus
) -> None:
    await _put_back(db, order)
    order.status = status
    if status == OrderStatus.PAYMENT_FAILED:
        # A new failure: on the "Ödeme başarısız" badge until an admin sees
        # it — every admin's own badge (app.services.admin_seen).
        order.payment_failed_seen_at = None
        await admin_seen.forget_failed(db, order.id)
    order.cancelled_at = now
    order.cancel_reason = reason[:300]
