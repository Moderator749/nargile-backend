"""Admin-only order management and approval endpoints."""

import re
import uuid
from typing import Literal
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import case, func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.api.deps import get_current_admin_user, get_session_factory
from app.core.database import get_db
from app.models.catalog import Product, ProductVariant, VariantPrice
from app.core.config import settings
from app.models.order import (
    PENDING_STATUSES,
    VOID_STATUSES,
    Carrier,
    Order,
    OrderItem,
    OrderStatus,
    PaymentMethod,
    ShippingMethod,
)
from app.models.payment import PaymentStatus, PaymentTransaction
from app.models.user import AddressKind, CustomerSegment, SegmentType, User
from app.core.countries import TURKEY, country_name
from app.schemas.address import address_line, international_line
from app.schemas.admin import AdminOrderItemDetail, AdminOrderListItem, OrderApproveResponse, PaymentFailureRead
from app.schemas.order import OrderItemRead, OrderRead
from app.services import (
    admin_seen,
    mailer,
    order_emails,
    order_lifecycle,
    order_sms,
    payment_failures,
    shipping,
    sms_settings,
    wallet,
)
from app.services.perks import loyalty_perks
from app.services.pricing_engine import CURRENCY_PREFERENCE
from app.services.store_parameters import LoyaltyParameters, StoreParameters, load_parameters

router = APIRouter(prefix="/admin", tags=["admin-orders"])


# The six characters an order number ends in ("ORD-20261103084112-A1B2C3"):
# what the team quotes as "#A1B2C3".
ORDER_SUFFIX = re.compile(r"[0-9A-F]{6}")


def order_number_matches(reference: str):
    """The orders a reference names: a whole number, case aside, or the last
    six characters of one, with or without its "#"."""
    ref = reference.strip().lstrip("#").upper()
    if ORDER_SUFFIX.fullmatch(ref):
        return func.upper(Order.order_number).like(f"%-{ref}")
    return func.upper(Order.order_number) == ref


# "Normal Siparişler" / "Şube / Test" / "Tümü" on the order list: a branch's or
# test account's orders stay listed (Order.exclude_from_stock_and_reports).
OrderKind = Literal["all", "normal", "internal"]


def _kind_filter(kind: str) -> list:
    if kind == "normal":
        return [Order.exclude_from_stock_and_reports.is_(False)]
    if kind == "internal":
        return [Order.exclude_from_stock_and_reports.is_(True)]
    return []


@router.get("/orders", response_model=list[AdminOrderListItem])
async def list_orders(
    response: Response,
    status_filter: OrderStatus | None = Query(None, alias="status"),
    shipping_method: ShippingMethod | None = Query(None),
    date_from: datetime | None = Query(None),
    date_to: datetime | None = Query(None),
    number: str | None = Query(
        None,
        max_length=40,
        description="An order number, or its last six characters (\"#A1B2C3\"), as Ekip Kanalı links them",
    ),
    kind: OrderKind = Query("all", description="all | normal | internal (Şube / Test)"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    me: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(Order, User)
        .join(User, Order.user_id == User.id)
        .options(
            selectinload(Order.items),
            selectinload(User.segment),
            selectinload(User.profile),
            selectinload(User.addresses),
        )
    )
    filters = []

    if status_filter is not None:
        filters.append(Order.status == status_filter)
    if shipping_method is not None:
        filters.append(Order.shipping_method == shipping_method)
    if date_from is not None:
        filters.append(Order.created_at >= date_from)
    if date_to is not None:
        filters.append(Order.created_at <= date_to)
    if number is not None:
        filters.append(order_number_matches(number))
    filters.extend(_kind_filter(kind))
    stmt = stmt.where(*filters)
    # Total matches, for page controls.
    response.headers["X-Total-Count"] = str(await db.scalar(select(func.count()).select_from(Order).where(*filters)))

    stmt = stmt.order_by(Order.created_at.desc()).offset(skip).limit(limit)
    rows = (await db.execute(stmt)).all()
    orders = [order for order, _ in rows]
    catalog = await _line_catalog(db, orders)
    failures = await _payment_failures(db, orders)
    auth_codes = await _auth_codes(db, orders)
    params = await load_parameters(db)
    seen = await admin_seen.failed_seen_map(db, me, [o.id for o in orders])
    return [_with_seen(_list_item(order, user, catalog, failures, params, auth_codes), seen) for order, user in rows]


def _with_seen(item: AdminOrderListItem, seen: dict) -> AdminOrderListItem:
    """The signed-in admin's own "seen" on a failed order (None on any other)."""
    return item.model_copy(update={"failed_seen_by_me": seen.get(item.id)})


@router.get("/orders/status-counts", response_model=dict[OrderStatus, int])
async def order_status_counts(
    shipping_method: ShippingMethod | None = Query(None),
    kind: OrderKind = Query("all", description="all | normal | internal (Şube / Test)"),
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """How many orders each status tab holds (every status, zeros included),
    under the same İstanbul filter as the list. Declared before
    ``/orders/{order_id}``, which would otherwise take "status-counts" for an id."""
    stmt = select(Order.status, func.count()).where(*_kind_filter(kind)).group_by(Order.status)
    if shipping_method is not None:
        stmt = stmt.where(Order.shipping_method == shipping_method)
    counts = dict((await db.execute(stmt)).all())
    return {status: counts.get(status, 0) for status in OrderStatus}


class FailedSeen(BaseModel):
    """The "Ödeme başarısız" tab's badge: failed card payments the signed-in
    admin has not seen yet (another admin looking never lowers it)."""

    unseen_failed_count: int
    #: Only on mark-seen: how many it has just marked.
    marked: int | None = None


def _tab_filters(shipping_method: ShippingMethod | None, kind: str) -> list:
    """The tab's İstanbul / kind filters, as the badge reads them."""
    where = list(_kind_filter(kind))
    if shipping_method is not None:
        where.append(Order.shipping_method == shipping_method)
    return where


@router.get("/orders/failed/unseen-count", response_model=FailedSeen)
async def unseen_failed_count(
    shipping_method: ShippingMethod | None = Query(None),
    kind: OrderKind = Query("all", description="all | normal | internal (Şube / Test)"),
    me: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """How many failed card payments the signed-in admin has not seen on the
    "Ödeme başarısız" tab (the tab's own count, `status-counts`, is every
    failure ever). Declared before ``/orders/{order_id}``."""
    return FailedSeen(unseen_failed_count=await admin_seen.failed_unseen_count(db, me, _tab_filters(shipping_method, kind)))


@router.post("/orders/failed/mark-seen", response_model=FailedSeen)
async def mark_failed_seen(
    shipping_method: ShippingMethod | None = Query(None),
    kind: OrderKind = Query("all", description="all | normal | internal (Şube / Test)"),
    me: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """The tab has been looked at by the signed-in admin: their new failures
    (under the filters it was looked at with) are seen — by them alone. The
    panel calls this once the list is on screen, and for "Tümünü okundu
    işaretle"."""
    filters = _tab_filters(shipping_method, kind)
    marked = await admin_seen.mark_failed_seen(db, me, filters)
    await db.commit()
    return FailedSeen(unseen_failed_count=await admin_seen.failed_unseen_count(db, me, filters), marked=marked)


#: How far back a poll looks past its cursor: an order is stamped when its
#: transaction starts, and may commit after a poll that ran in between.
LATEST_OVERLAP = timedelta(minutes=2)
LATEST_LIMIT = 20


class PlacedOrder(BaseModel):
    id: uuid.UUID
    order_number: str
    total_amount: Decimal
    customer_name: str
    placed_at: datetime


class PlacedOrders(BaseModel):
    #: The server's clock: the next poll's `since`.
    now: datetime
    orders: list[PlacedOrder]


@router.get("/orders/latest", response_model=PlacedOrders)
async def latest_orders(
    since: AwareDatetime | None = Query(None),
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """The orders placed since `since`, oldest first, for the panel's new-order
    chime. Placed as the customer's "Sipariş alındı" SMS is: at checkout for a
    transfer or a quote, a card order once it is paid. Each poll looks
    LATEST_OVERLAP further back, so an order may come twice: the panel keeps
    the ids it has announced. Without `since`, none — only the clock to start
    from, so opening the panel never chimes for old orders. Declared before
    ``/orders/{order_id}``."""
    now = datetime.now(timezone.utc)
    if since is None:
        return PlacedOrders(now=now, orders=[])
    placed_at = case((Order.payment_method == PaymentMethod.CREDIT_CARD, Order.paid_at), else_=Order.created_at)
    rows = (
        await db.execute(
            select(Order, User, placed_at.label("placed_at"))
            .join(User, User.id == Order.user_id)
            .where(placed_at > since - LATEST_OVERLAP)
            .order_by(placed_at)
            .limit(LATEST_LIMIT)
        )
    ).all()
    return PlacedOrders(
        now=now,
        orders=[
            PlacedOrder(
                id=order.id,
                order_number=order.order_number,
                total_amount=order.total_amount,
                customer_name=(
                    user.full_name
                    or order.invoice_company_title
                    or (order.shipping_address or {}).get("full_name")
                    or user.email
                ),
                placed_at=at,
            )
            for order, user, at in rows
        ],
    )


async def _payment_failures(db: AsyncSession, orders: Sequence[Order]) -> dict[uuid.UUID, PaymentFailureRead]:
    """"Ödeme Hata Kaydı" for each PAYMENT_FAILED order among these."""
    failed = [o for o in orders if o.status == OrderStatus.PAYMENT_FAILED]
    if not failed:
        return {}
    attempts: dict[uuid.UUID, list[PaymentTransaction]] = {o.id: [] for o in failed}
    for tx in await db.scalars(select(PaymentTransaction).where(PaymentTransaction.order_id.in_(attempts))):
        attempts[tx.order_id].append(tx)
    out = {}
    for order in failed:
        failure = payment_failures.for_order(order, attempts[order.id])
        if failure is not None:
            out[order.id] = PaymentFailureRead(**{**failure.__dict__, "source": failure.source.value})
    return out


async def _auth_codes(db: AsyncSession, orders: Sequence[Order]) -> dict[uuid.UUID, str]:
    """"Banka Onay Kodu": the bank's approval code of each order's collected card payment."""
    rows = await db.execute(
        select(PaymentTransaction.order_id, PaymentTransaction.bank_auth_code)
        .where(
            PaymentTransaction.order_id.in_([o.id for o in orders]),
            PaymentTransaction.status == PaymentStatus.SUCCESS,
            PaymentTransaction.bank_auth_code.is_not(None),
        )
        .order_by(PaymentTransaction.completed_at)
    )
    return {order_id: code for order_id, code in rows}


# Per ordered variant: (sku, product code, product name, colour, VAT rate).
LineCatalog = dict[uuid.UUID, tuple[str, str, str, str | None, Decimal | None]]


async def _line_catalog(db: AsyncSession, orders: Sequence[Order]) -> LineCatalog:
    """Catalogue data for the ordered variants, in one query, for the detail sheet.

    The order lines store ids, prices and (since checkout freezes it) the VAT
    rate, but the sheet also prints the product code, the name and the colour.
    The rate here is the fallback for a line from before it was frozen: the
    product's own, from the row the pricing engine charges — TRY, else USD,
    else EUR — so a product sold in dollars or euros has one too.
    """
    variant_ids = {item.variant_id for order in orders for item in order.items}
    if not variant_ids:
        return {}
    stmt = (
        select(
            ProductVariant.id,
            ProductVariant.sku,
            Product.base_code,
            Product.name,
            ProductVariant.color_name,
            # The rate belongs to the product, so it is the same in every
            # segment's row of a currency; max() collapses them to one, and
            # the first currency in the engine's order that has one wins.
            func.coalesce(
                *(func.max(case((VariantPrice.currency == currency, VariantPrice.vat_rate))) for currency in CURRENCY_PREFERENCE)
            ),
        )
        .join(Product, ProductVariant.product_id == Product.id)
        .outerjoin(VariantPrice, VariantPrice.variant_id == ProductVariant.id)
        .where(ProductVariant.id.in_(variant_ids))
        .group_by(
            ProductVariant.id,
            ProductVariant.sku,
            Product.base_code,
            Product.name,
            ProductVariant.color_name,
        )
    )
    return {row[0]: tuple(row[1:]) for row in (await db.execute(stmt)).all()}


def _line(item: OrderItem, catalog: LineCatalog) -> AdminOrderItemDetail:
    sku, product_code, product_name, color_name, catalog_vat = catalog.get(
        item.variant_id, (None, None, None, None, None)
    )
    # The rate the line was sold at, frozen at checkout; the catalogue's for an older line.
    vat_rate = item.vat_rate if item.vat_rate is not None else catalog_vat
    return AdminOrderItemDetail(
        **OrderItemRead.model_validate(item).model_dump(),
        sku=sku,
        product_code=product_code,
        product_name=product_name,
        color_name=color_name,
        vat_rate=vat_rate,
    )


def _billing_address(order: Order, user: User) -> dict | None:
    """Where this order's invoice goes, in the shape the order sheet prints —
    the same five fields as the delivery address it sits beside, plus the
    country when it is not this one.

    The order's own snapshot wins when it has one: a buyer who asked for the
    invoice to be made out to a firm gave that firm's registered address at
    checkout, and the invoice has to show the address as it was then, not as the
    account looks later.

    Otherwise it is the customer's standing invoice address, and None when they
    never gave one: a retail buyer is invoiced where they are delivered, and the
    sheet says so.
    """
    if order.invoice_address:
        snapshot: dict = order.invoice_address
        return {
            "full_name": order.invoice_company_title or user.full_name,
            "phone": user.phone,
            "city": snapshot.get("city"),
            "district": snapshot.get("district"),
            "line": snapshot.get("line"),
        }
    # The firm's address when the invoice is made out to one, the customer's own
    # otherwise: an invoice goes where it is addressed.
    by_kind = {a.kind: a for a in user.addresses}
    row = by_kind.get(AddressKind.CORPORATE_BILLING) or by_kind.get(AddressKind.BILLING)
    if row is None:
        return None
    profile = user.profile
    domestic = row.country == TURKEY
    return {
        "full_name": (profile.company_title if profile else None) or user.full_name,
        "phone": user.phone,
        "city": row.city,
        "district": row.district,
        "line": address_line(
            neighbourhood=row.neighbourhood,
            street=row.street,
            building_no=row.building_no,
            building_name=row.building_name,
            door_no=row.door_no,
        )
        if domestic
        else international_line(
            address_line1=row.address_line1,
            address_line2=row.address_line2,
            postal_code=row.postal_code,
        ),
        **({} if domestic else {"country": country_name(row.country)}),
    }


def _percent(rate: Decimal) -> Decimal:
    """A 0..1 rate as a plain percent: 0.05 → 5, 0.10 → 10, 0.025 → 2.5."""
    return Decimal(f"{rate * 100:.2f}".rstrip("0").rstrip("."))


def _recovery_discount_percent(order: Order, params: StoreParameters | None) -> Decimal:
    """The havale discount of "WhatsApp ile Kurtar", in percent. A recovered
    order says the rate its saved discount is (so the message's percent and
    its amounts always agree, whatever the tiers say since); one not yet
    recovered, the store's tier it would get (`order_lifecycle.recovery_rate`)."""
    if order.recovery_discount:
        base = order_lifecycle.payable(order) + order.recovery_discount
        if base > 0:
            return Decimal(f"{order.recovery_discount / base * 100:.1f}".rstrip("0").rstrip("."))
    if params is None:
        return _percent(order_lifecycle.RECOVERY_DISCOUNT_RATE)
    return _percent(order_lifecycle.recovery_rate(params, order))


def _loyalty_percent(order: Order, user: User, loyalty: LoyaltyParameters | None) -> Decimal | None:
    """The Sultan Puan rate this buyer has, in percent — by the rule `wallet`
    grants points by: Sultan Puan on, a retail (Perakende) buyer, not a test
    or export order. A guest is asked as the retail member they would become.
    `user.segment` must be loaded."""
    if loyalty is None or not loyalty.enabled or order.exclude_from_stock_and_reports or order.is_quote:
        return None
    segment = SegmentType(user.segment.code) if user.segment else None
    if not loyalty_perks(user, segment) or not loyalty.base_rate:
        return None
    return _percent(loyalty.base_rate)


def _recovery_earns_points(order: Order, params: StoreParameters) -> bool:
    """Whether the order, paid by transfer after "WhatsApp ile Kurtar", earns
    Sultan Puan: what `wallet` grants on — its goods less the points spent (the
    recovery's havale discount does not reduce it) — inside the band."""
    return params.loyalty.points_for(wallet.earning_base(order)) > 0


def _list_item(
    order: Order,
    user: User,
    catalog: LineCatalog,
    failures: dict[uuid.UUID, PaymentFailureRead] | None = None,
    params: StoreParameters | None = None,
    auth_codes: dict[uuid.UUID, str] | None = None,
) -> AdminOrderListItem:
    """`params` (the live store parameters, with `user.segment` loaded) only
    where the "WhatsApp ile Kurtar" message is written from the answer."""
    loyalty = params.loyalty if params else None
    rate = _loyalty_percent(order, user, loyalty)
    return AdminOrderListItem(
        **OrderRead.model_validate(order).model_dump(exclude={"items"}),
        customer_email=user.email,
        customer_name=user.full_name,
        customer_phone=user.phone,
        customer_is_guest=user.is_guest,
        recovery_discount_percent=_recovery_discount_percent(order, params),
        loyalty_percent=rate,
        recovery_earns_points=rate is not None and params is not None and _recovery_earns_points(order, params),
        company_title=user.profile.company_title if user.profile else None,
        billing_address=_billing_address(order, user),
        internal_note=order.internal_note,
        store_approved_at=order.store_approved_at,
        store_approved_by_name=order.store_approved_by_name,
        items=[_line(item, catalog) for item in order.items],
        payment_failure=(failures or {}).get(order.id),
        bank_auth_code=(auth_codes or {}).get(order.id),
        payment_failed_seen_at=order.payment_failed_seen_at,
        exclude_from_stock_and_reports=order.exclude_from_stock_and_reports,
        customer_segment=_order_segment(order, user),
    )


def _order_segment(order: Order, user: User) -> SegmentType:
    """The order's group: the price list it was charged from (kept on the order),
    else the account's group as loaded with it, else Perakende. Never a query:
    `user.segment` is read only when it is already loaded."""
    if order.segment_code:
        return SegmentType(order.segment_code)
    segment = inspect(user).attrs.segment.loaded_value
    if isinstance(segment, CustomerSegment) and segment.code:
        return SegmentType(segment.code)
    return SegmentType.RETAIL


@router.get("/orders/{order_id}", response_model=AdminOrderListItem)
async def get_order(
    order_id: uuid.UUID,
    me: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """One order as the sheet prints it.

    The listing above is a page of orders, read when the page is read; this is
    the order as it stands right now. The sheet asks for it when it opens, so
    what an admin reads is never a row the panel happened to fetch earlier —
    before the customer's note was written, before an address was corrected.
    """
    order, user = await _order_with_user(db, order_id)
    item = _list_item(
        order,
        user,
        await _line_catalog(db, [order]),
        await _payment_failures(db, [order]),
        await load_parameters(db),
        await _auth_codes(db, [order]),
    )
    return _with_seen(item, await admin_seen.failed_seen_map(db, me, [order.id]))


# Pending orders, plus a paid one the shop decides not to ship after all.
CANCELLABLE_STATUSES = (*PENDING_STATUSES, OrderStatus.APPROVED)


class CancelOrderRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


# Orders that left the shop, and so can come back (İade).
RETURNABLE_STATUSES = (OrderStatus.SHIPPED, OrderStatus.DELIVERED)


class ReturnOrderRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=300)
    # Off when the goods cannot be sold again (damaged, kept by the carrier).
    restock: bool = True


class RecoverOrderRequest(BaseModel):
    """"Siparişi Kurtar": `paid` when the money has arrived (the order is
    approved at once), else it waits for payment again."""

    paid: bool = False


class StoreApprovalRequest(BaseModel):
    """"Mağaza Onayı": true gives it, false takes it back."""

    approved: bool


class InternalNoteRequest(BaseModel):
    internal_note: str | None = Field(default=None, max_length=5000)


class ShipOrderRequest(BaseModel):
    """"Kargola": who takes the parcel, and how it is tracked.

    Everything is optional, so an empty body still ships the order: the carrier
    then follows from the delivery the customer chose (see
    ``shipping.default_carrier``) and there is no tracking code — the shop's own
    van has none. ``use_api`` registers the shipment with the carrier's web
    service instead of taking a code (Yurtiçi only); its tracking number
    arrives once the branch scans the label.
    """

    tracking_code: str | None = Field(default=None, max_length=100)
    carrier: Carrier | None = None
    # The carrier's or the nakliye ambarı's name, for OTHER.
    carrier_name: str | None = Field(default=None, max_length=100)
    use_api: bool = False


class ShippingIntegrationRead(BaseModel):
    """What "Kargola" can offer: a web service per carrier, and in which mode."""

    yurtici_api: bool
    # The alıcı ödemeli account too: karşı ödemeli orders go through the web service.
    yurtici_api_receiver: bool
    yurtici_test_mode: bool
    yurtici_customer_code: str | None


async def _order_with_user(db: AsyncSession, order_id: uuid.UUID, *, lock: bool = False) -> tuple[Order, User]:
    """The order, its lines and who placed it. `lock` holds the order's row
    until the commit, so a second request for the same change (a double
    click, two admins) waits and then finds it already made."""
    query = select(Order).where(Order.id == order_id).options(selectinload(Order.items))
    if lock:
        query = query.with_for_update(of=Order)
    order = await db.scalar(query)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    user = await db.scalar(
        select(User)
        .where(User.id == order.user_id)
        .options(selectinload(User.segment), selectinload(User.profile), selectinload(User.addresses))
    )
    return order, user


@router.post(
    "/orders/{order_id}/approve",
    response_model=OrderApproveResponse,
)
async def approve_order(
    order_id: uuid.UUID,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Approve / mark paid a pending order (incl. "Havale Bekliyor" once the money
    has arrived). Sultan Puan is granted here, never at checkout, by the live
    loyalty parameters: the standard award for an order inside the band, and
    the annual bonus when this order brings the rolling spend to the target."""
    order, _user = await _order_with_user(db, order_id)
    if order.status not in PENDING_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"Order cannot be approved — current status is {order.status.value}",
        )

    standard, bonus = await order_lifecycle.mark_paid(db, order, datetime.now(timezone.utc))
    await db.commit()

    parts = [
        f"{standard} Sultan Puan" if standard else "",
        f"{bonus} Sultan Puan annual bonus" if bonus else "",
    ]
    awarded = " + ".join(p for p in parts if p)
    return OrderApproveResponse(
        order_id=order.id,
        order_number=order.order_number,
        new_status=OrderStatus.APPROVED.value,
        loyalty_points_awarded=standard + bonus,
        message=f"Order approved. {awarded} awarded." if awarded else "Order approved. No points earned for this order.",
        paid_at=order.paid_at,
    )


@router.post("/orders/{order_id}/ship", response_model=AdminOrderListItem)
async def ship_order(
    order_id: uuid.UUID,
    payload: ShipOrderRequest,
    background: BackgroundTasks,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
    factory: async_sessionmaker = Depends(get_session_factory),
):
    """Hand a paid order to the carrier and tell the customer it is on its way.

    The dispatch e-mail and SMS are best-effort: with no SMTP server or SMS
    account configured they are only logged, and a send failure never undoes
    the dispatch.
    """
    order, user = await _order_with_user(db, order_id)
    if order.status != OrderStatus.APPROVED:
        raise HTTPException(
            status_code=409,
            detail=f"Only approved orders can be shipped — current status is {order.status.value}",
        )
    if payload.carrier == Carrier.STORE:
        raise HTTPException(status_code=422, detail="Mağazadan teslim kargolanmaz: \"Mağazadan Teslim\" ile işaretleyin")
    now = datetime.now(timezone.utc)
    carrier = payload.carrier or shipping.default_carrier(order)
    code = (payload.tracking_code or "").strip() or None
    link = None
    if payload.use_api:
        provider = shipping.provider(carrier, order.shipping_payer)
        if provider is None:
            raise HTTPException(status_code=409, detail="Bu kargo firması için web servis bağlantısı yok; takip numarasını elle girin.")
        key = shipping.next_cargo_key(order)
        try:
            await provider.create(shipping.shipment_request(order, key, user.email))
        except shipping.ShippingError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        order.cargo_key = key
        order.carrier_status, order.carrier_status_text = "NOP", "Gönderi kaydı açıldı; kargoya verilmesi bekleniyor."
        order.carrier_synced_at = now
        code = None  # Yurtiçi's own number comes with the sync, once the label is scanned.
        order.carrier = carrier
        # Until then the customer follows it by our reference.
        link = shipping.reference_tracking_url(order)
    elif order.carrier_status:
        # Shipped by hand after a web-service shipment was withdrawn: its status is not this one's.
        order.carrier_status = order.carrier_status_text = order.carrier_synced_at = None
    name = payload.carrier_name if carrier == Carrier.OTHER else None
    if carrier == Carrier.OTHER and not (name or "").strip():
        name = order.freight_company_name
    await order_lifecycle.mark_shipped(
        db, order, code, carrier=carrier, carrier_name=name, tracking_url=link or shipping.tracking_url(carrier, code), now=now,
    )
    await db.commit()
    await db.refresh(order, attribute_names=["items"])

    catalog = await _line_catalog(db, [order])
    lines = [
        (catalog.get(item.variant_id, (None, None, None, None))[2] or "Ürün", item.quantity)
        for item in order.items
    ]
    if not order.exclude_from_stock_and_reports:
        # A branch's or test account's order tells nobody it shipped (order_sms does the same).
        await mailer.send(order_emails.order_shipped(order, user.full_name, user.email, lines))
    background.add_task(order_sms.notify, factory, order.id, sms_settings.ORDER_SHIPPED)
    return _list_item(order, user, catalog, auth_codes=await _auth_codes(db, [order]))


@router.get("/shipping/integrations", response_model=ShippingIntegrationRead)
async def shipping_integrations(_admin: User = Depends(get_current_admin_user)):
    return ShippingIntegrationRead(
        yurtici_api=settings.yurtici_configured,
        yurtici_api_receiver=settings.yurtici_receiver_configured,
        yurtici_test_mode=settings.YURTICI_TEST_MODE,
        yurtici_customer_code=settings.yurtici_customer_code or None,
    )


async def _web_shipment(db: AsyncSession, order_id: uuid.UUID) -> tuple[Order, User, shipping.ShippingProvider]:
    order, user = await _order_with_user(db, order_id)
    if order.status != OrderStatus.SHIPPED or not order.cargo_key:
        raise HTTPException(status_code=409, detail="Bu sipariş web servis üzerinden kargolanmadı")
    provider = shipping.provider(order.carrier, order.shipping_payer)
    if provider is None:
        raise HTTPException(status_code=409, detail="Kargo firmasının web servis bağlantısı kapalı")
    return order, user, provider


@router.post("/orders/{order_id}/shipment/refresh", response_model=AdminOrderListItem)
async def refresh_shipment(
    order_id: uuid.UUID,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Ask the carrier now, rather than waiting for the hourly sync."""
    order, user, provider = await _web_shipment(db, order_id)
    try:
        [status] = await provider.query([order.cargo_key])
    except (shipping.ShippingError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc) or "Kargo firması yanıt vermedi") from exc
    shipping.apply_status(order, status, datetime.now(timezone.utc))
    await db.commit()
    await db.refresh(order, attribute_names=["items"])
    return _list_item(order, user, await _line_catalog(db, [order]), auth_codes=await _auth_codes(db, [order]))


@router.post("/orders/{order_id}/shipment/cancel", response_model=AdminOrderListItem)
async def cancel_shipment(
    order_id: uuid.UUID,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """"Kargo kaydını geri al": withdraw a web-service shipment the carrier has
    not collected yet, and put the order back to APPROVED to be shipped again.
    Once the parcel has been scanned it is the carrier's to return, not ours."""
    order, user, provider = await _web_shipment(db, order_id)
    if order.carrier_status != "NOP":
        raise HTTPException(status_code=409, detail="Kargo şubeye teslim edildi; kayıt artık geri alınamaz")
    try:
        status = await provider.cancel(order.cargo_key)
    except shipping.ShippingError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    shipping.apply_status(order, status, datetime.now(timezone.utc))
    order.status = OrderStatus.APPROVED
    order.shipped_at = order.tracking_code = order.tracking_url = None
    await db.commit()
    await db.refresh(order, attribute_names=["items"])
    return _list_item(order, user, await _line_catalog(db, [order]), auth_codes=await _auth_codes(db, [order]))


@router.post("/orders/{order_id}/cancel", response_model=AdminOrderListItem)
async def cancel_order(
    order_id: uuid.UUID,
    payload: CancelOrderRequest,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Reject / cancel an order that has not shipped: stock goes back, spent
    points return and points earned on it (if it was already paid) are void."""
    order, user = await _order_with_user(db, order_id)
    if order.status not in CANCELLABLE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"Only orders that have not shipped can be cancelled — current status is {order.status.value}",
        )
    await order_lifecycle.cancel(db, order, user, payload.reason.strip(), datetime.now(timezone.utc))
    await db.commit()
    await db.refresh(order, attribute_names=["items"])
    # Same shape as the list, so the admin's open order sheet can replace the row.
    return _list_item(order, user, await _line_catalog(db, [order]), auth_codes=await _auth_codes(db, [order]))


@router.post("/orders/{order_id}/deliver-in-store", response_model=AdminOrderListItem)
async def deliver_in_store(
    order_id: uuid.UUID,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """"Mağazadan Teslim": a paid order the customer collected at the shop —
    delivered at once, with no carrier and no tracking code."""
    order, user = await _order_with_user(db, order_id)
    if order.status != OrderStatus.APPROVED:
        raise HTTPException(
            status_code=409,
            detail=f"Only approved orders can be handed over — current status is {order.status.value}",
        )
    await order_lifecycle.deliver_in_store(db, order, datetime.now(timezone.utc))
    await db.commit()
    await db.refresh(order, attribute_names=["items"])
    return _list_item(order, user, await _line_catalog(db, [order]), auth_codes=await _auth_codes(db, [order]))


@router.post("/orders/{order_id}/return", response_model=AdminOrderListItem)
async def return_order(
    order_id: uuid.UUID,
    payload: ReturnOrderRequest,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """İade: an order that had left came back. Not a cancellation, which is for
    an order that never left: this one was shipped or delivered. Its points
    settle as on a cancellation; its goods go back to stock unless `restock`
    is off."""
    order, user = await _order_with_user(db, order_id)
    if order.status not in RETURNABLE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"Only shipped or delivered orders can be returned — current status is {order.status.value}",
        )
    await order_lifecycle.return_order(
        db, order, payload.reason.strip(), datetime.now(timezone.utc), restock=payload.restock
    )
    await db.commit()
    await db.refresh(order, attribute_names=["items"])
    return _list_item(order, user, await _line_catalog(db, [order]), auth_codes=await _auth_codes(db, [order]))


@router.post("/orders/{order_id}/recover", response_model=AdminOrderListItem)
async def recover_order(
    order_id: uuid.UUID,
    payload: RecoverOrderRequest,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """"Siparişi Kurtar": bring back a cancelled order — for a transfer that
    arrived after the 48-hour cancellation, say. Its stock is taken again (409,
    naming the lines, when it has been sold since) and its points count again.
    `paid` approves it at once; otherwise it waits for payment again, with a
    fresh 48 hours for a transfer."""
    order, user = await _order_with_user(db, order_id)
    if order.status != OrderStatus.CANCELLED:
        raise HTTPException(
            status_code=409,
            detail=f"Only cancelled orders can be recovered — current status is {order.status.value}",
        )
    try:
        await order_lifecycle.recover(db, order, datetime.now(timezone.utc), paid=payload.paid)
    except order_lifecycle.StockShortage as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"Stok yetersiz, sipariş kurtarılamadı — {exc}") from exc
    await db.commit()
    await db.refresh(order, attribute_names=["items"])
    return _list_item(order, user, await _line_catalog(db, [order]), auth_codes=await _auth_codes(db, [order]))


@router.post("/orders/{order_id}/recover-to-transfer", response_model=AdminOrderListItem)
async def recover_to_transfer(
    order_id: uuid.UUID,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """"WhatsApp ile Kurtar": a failed card payment (PAYMENT_FAILED) back as a
    bank transfer at 5% off, waiting for the money for 48 hours. Its stock is
    taken again first — 409 naming the lines when it has been sold since, and
    nothing about the order changes. 409 too for any other status, so the
    discount is never given twice."""
    order, user = await _order_with_user(db, order_id, lock=True)
    if order.status != OrderStatus.PAYMENT_FAILED:
        raise HTTPException(
            status_code=409,
            detail="Yalnızca ödemesi başarısız olan bir sipariş havaleye çevrilerek kurtarılabilir",
        )
    try:
        await order_lifecycle.recover_to_transfer(db, order, datetime.now(timezone.utc))
    except order_lifecycle.StockShortage as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"Stok yetersiz, bu sipariş kurtarılamaz — {exc}") from exc
    await db.commit()
    await db.refresh(order, attribute_names=["items"])
    return _list_item(order, user, await _line_catalog(db, [order]), params=await load_parameters(db), auth_codes=await _auth_codes(db, [order]))


@router.post("/orders/{order_id}/revert-recovery", response_model=AdminOrderListItem)
async def revert_recovery(
    order_id: uuid.UUID,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """"Kurtarmayı Geri Al": a "WhatsApp ile Kurtar" order back to the failed
    card payment it was — stock released, the 5% off the total, PAYMENT_FAILED.
    Only while it waits for the transfer, unpaid and without the store's
    approval (409 otherwise, saying which)."""
    order, user = await _order_with_user(db, order_id, lock=True)
    refusal = order_lifecycle.can_revert_recovery(order)
    if refusal:
        raise HTTPException(status_code=409, detail=refusal)
    await order_lifecycle.revert_recovery(db, order)
    await db.commit()
    await db.refresh(order, attribute_names=["items"])
    # A failed payment again: with its PayTR record, as the list shows one.
    return _list_item(order, user, await _line_catalog(db, [order]), await _payment_failures(db, [order]), auth_codes=await _auth_codes(db, [order]))


@router.put("/orders/{order_id}/internal-note", response_model=AdminOrderListItem)
async def set_internal_note(
    order_id: uuid.UUID,
    payload: InternalNoteRequest,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """"Gizli Mağaza Notu": the shop's own note on the order, never shown to
    the customer. Empty clears it."""
    order, user = await _order_with_user(db, order_id)
    order.internal_note = (payload.internal_note or "").strip() or None
    await db.commit()
    await db.refresh(order, attribute_names=["items"])
    return _list_item(order, user, await _line_catalog(db, [order]), auth_codes=await _auth_codes(db, [order]))


@router.post("/orders/{order_id}/store-approval", response_model=AdminOrderListItem)
async def set_store_approval(
    order_id: uuid.UUID,
    payload: StoreApprovalRequest,
    admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """"Mağaza Onayı": the shop has checked the stock and released the order for
    packing — its own decision, apart from the payment status, which it never
    changes. Not for an order that came to nothing (cancelled, failed, returned);
    given and taken back only until the order has left."""
    order, user = await _order_with_user(db, order_id)
    if order.status in VOID_STATUSES:
        raise HTTPException(status_code=409, detail="Kapanmış bir sipariş mağaza onayı almaz")
    left = order.status in (OrderStatus.SHIPPED, OrderStatus.DELIVERED)
    if payload.approved:
        if order.store_approved_at is None:
            if left:
                raise HTTPException(status_code=409, detail="Sipariş yola çıktı; mağaza onayı artık verilemez")
            order.store_approved_at = datetime.now(timezone.utc)
            order.store_approved_by = admin.id
            order.store_approved_by_name = (admin.username or admin.full_name or admin.email)[:150]
    else:
        if left:
            raise HTTPException(status_code=409, detail="Sipariş yola çıktı; mağaza onayı artık geri alınamaz")
        order.store_approved_at = order.store_approved_by = order.store_approved_by_name = None
    await db.commit()
    await db.refresh(order, attribute_names=["items"])
    return _list_item(order, user, await _line_catalog(db, [order]), auth_codes=await _auth_codes(db, [order]))
