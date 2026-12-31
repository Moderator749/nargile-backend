import logging
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.api.deps import get_current_user, get_session_factory
from app.core.config import settings
from app.core.database import get_db
from app.models.bank_account import BankAccount
from app.models.order import Order, OrderStatus, PaymentMethod
from app.models.user import SegmentType, User
from app.api.v1.payments import CARD_OFF
from app.schemas.cart import CampaignPointsRead, CartCalculateResponse, CartItemBreakdown, ShippingBreakdown, VolumeTier
from app.schemas.order import CartItemInput, CheckoutRequest, OrderDetailRead, OrderLookup, OrderRead, PaymentInfo, PaymentInfoBank
from app.services import marketing_consent, order_lifecycle, order_sms, payment_info, point_campaigns, sms_settings
from app.services.contact_phone import fill_missing_phone
from app.services.delivery import check_delivery_address
from app.services.order_detail import customer_order_detail
from app.services.checkout_engine import CheckoutEngine, shows_stock_count
from app.services.perks import loyalty_perks
from app.services.wallet import get_wallet

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/orders", tags=["orders"])


def _generate_order_number() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    short = uuid.uuid4().hex[:6].upper()
    return f"ORD-{ts}-{short}"


async def _with_segment(db: AsyncSession, user: User) -> User:
    """Reload the authenticated user with its segment eager-loaded (the checkout
    engine reads user.segment, which cannot lazy-load under AsyncSession)."""
    result = await db.execute(
        select(User).where(User.id == user.id).options(selectinload(User.segment))
    )
    return result.scalar_one()


def _quantities(items: list[CartItemInput]) -> dict[uuid.UUID, int]:
    # Sum duplicate lines instead of letting the last one silently win.
    totals: dict[uuid.UUID, int] = {}
    for item in items:
        totals[item.variant_id] = totals.get(item.variant_id, 0) + item.quantity
    return totals


@router.post("/calculate-cart", response_model=CartCalculateResponse)
async def calculate_cart(
    payload: CheckoutRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Preview mode — returns a full price breakdown without saving anything."""
    user = await _with_segment(db, current_user)
    variant_quantities = _quantities(payload.items)

    engine = CheckoutEngine(db)
    # Read once for both prices below (card and transfer).
    wallet = (
        await get_wallet(db, user.id, point_campaigns.clock())
        if loyalty_perks(user, user.segment.code if user.segment else None)
        else None
    )
    try:
        cart = await engine.resolve_cart(
            user, variant_quantities, payload.payment_method,
            points_to_redeem=payload.points_to_redeem,
            shipping_method=payload.shipping_method,
            wallet=wallet,
            preview=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    # The havale figure for the payment step's card, priced by the same engine.
    transfer = cart
    if payload.payment_method != PaymentMethod.BANK_TRANSFER:
        try:
            transfer = await engine.resolve_cart(
                user, variant_quantities, PaymentMethod.BANK_TRANSFER,
                points_to_redeem=payload.points_to_redeem,
                shipping_method=payload.shipping_method,
                wallet=wallet,
                preview=True,
            )
        except ValueError:
            transfer = None
    offers_transfer = transfer is not None and transfer.discount_amount > 0

    s = cart.shipping
    params = cart.params
    # A firm's account is told its quota; a bireysel buyer only that a line is short.
    counts = shows_stock_count(user.segment.code if user.segment else None)
    subtotal_excl = sum((i.line_total_excl_tax for i in cart.items), Decimal("0.00"))
    # After each line's own discount (a bayi's havale); the same as above without one.
    net_excl = sum((i.net_line_total_excl_tax for i in cart.items), Decimal("0.00"))
    net_lines = sum((i.net_line_total for i in cart.items), Decimal("0.00"))
    # A Perakende cart's discounts are cart-wide (ciro, havale, Sultan Puan): for
    # its invoice view each is stated before VAT, at the lines' own blend of
    # rates, and the VAT is what is left inside the merchandise after them all,
    # so the rows add up to the total to the kuruş.
    volume_excl = discount_excl = points_excl = Decimal("0.00")
    vat_total = net_lines - net_excl
    if cart.perks_eligible and cart.subtotal > 0:
        share = subtotal_excl / cart.subtotal
        volume_excl = (cart.volume_discount_amount * share).quantize(Decimal("0.01"))
        discount_excl = (cart.discount_amount * share).quantize(Decimal("0.01"))
        points_excl = (cart.points_discount * share).quantize(Decimal("0.01"))
        merchandise = cart.subtotal - cart.volume_discount_amount - cart.discount_amount - cart.points_discount
        vat_total = merchandise - (subtotal_excl - volume_excl - discount_excl - points_excl)
    next_tier = params.next_volume_tier(cart.volume_base)
    return CartCalculateResponse(
        subtotal=cart.subtotal,
        perks_eligible=cart.perks_eligible,
        loyalty_eligible=cart.loyalty_eligible,
        cargo_cost=cart.cargo_cost,
        shipping=ShippingBreakdown(
            free=s.free,
            receiver_pays=s.receiver_pays,
            reason=s.reason,
            free_threshold=params.free_shipping_threshold,
            cart_rule_min_quantity=s.cart_rule.minimum if s.cart_rule else None,
            cart_rule_quantity=s.cart_rule.quantity if s.cart_rule else None,
        ),
        volume_discount_rate=cart.volume_discount_rate,
        volume_discount_amount=cart.volume_discount_amount,
        volume_base=cart.volume_base,
        points_base=cart.points_base,
        points_spend_cap=cart.points_spend_cap,
        points_usable=cart.points_usable,
        campaign_points=[
            CampaignPointsRead(
                code=c.code, points=c.points, min_cart=c.min_cart, expires_at=c.expires_at,
                missing=c.missing, phone_used=c.phone_used,
            )
            for c in cart.campaign_points
        ],
        volume_next_tier=(
            VolumeTier(threshold=next_tier.threshold, rate=next_tier.rate) if next_tier else None
        ),
        discount_rate=cart.discount_rate,
        discount_amount=cart.discount_amount,
        points_discount=cart.points_discount,
        net_total=cart.net_total,
        subtotal_excl_tax=subtotal_excl,
        line_discount_excl_tax=subtotal_excl - net_excl,
        volume_discount_excl_tax=volume_excl,
        discount_excl_tax=discount_excl,
        points_discount_excl_tax=points_excl,
        vat_total=vat_total,
        vat_rates=sorted({i.vat_rate for i in cart.items}),
        loyalty_points_to_earn=cart.loyalty_points_to_earn,
        payment_method=cart.payment_method,
        transfer_net_total=transfer.net_total if offers_transfer else None,
        transfer_discount_rate=transfer.discount_rate if offers_transfer else None,
        transfer_discount_amount=transfer.discount_amount if offers_transfer else None,
        items=[
            CartItemBreakdown(
                variant_id=i.variant.id,
                product_id=i.product.id,
                product_slug=i.product.slug,
                sku=i.variant.sku,
                product_name=i.product.name,
                color_name=i.variant.color_name,
                quantity=i.quantity,
                unit_price=i.unit_price,
                line_total=i.line_total,
                tags=i.tags,
                image_url=i.product.image_url,
                vat_rate=i.vat_rate,
                havale_eligible=i.havale_eligible,
                havale_discount=i.havale_discount,
                available_quantity=i.available if counts else None,
                # A branch or test account ("Şube / Test") is not held to the online stock.
                stock_short=i.quantity > i.available and not user.exclude_from_stock_and_reports,
            )
            for i in cart.items
        ],
    )


@router.post("/checkout", response_model=OrderRead, status_code=status.HTTP_201_CREATED)
async def checkout(
    payload: CheckoutRequest,
    background: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    factory: async_sessionmaker = Depends(get_session_factory),
):
    """Execute the full checkout: validate, calculate, persist order, deduct inventory."""
    if payload.shipping_address is None:
        raise HTTPException(status_code=422, detail="Teslimat adresi gerekli")
    # A card order is paid on PayTR's page; without the gateway it could only
    # sit holding stock, so it is not taken at all.
    if payload.payment_method == PaymentMethod.CREDIT_CARD and not settings.paytr_configured:
        raise HTTPException(status_code=422, detail=CARD_OFF)
    user = await _with_segment(db, current_user)
    variant_quantities = _quantities(payload.items)

    # Points are spent by one checkout at a time, per account and per phone
    # number. Before any other lock below, so two of them never wait on each other.
    if payload.points_to_redeem > 0:
        await point_campaigns.lock_spending(
            db, user.id, point_campaigns.phone_keys(user.phone, payload.shipping_address.phone)
        )

    # A card order of theirs still waiting on PayTR's page is one they have
    # left — a reload, the browser's back button, another tab — and this order
    # replaces it: its stock and points come back first, in this transaction,
    # so the new order can have them (the last one in stock included). Undone
    # with everything else if this checkout fails.
    await _supersede_open_card_orders(db, user)

    # A guest who gave only an e-mail and a phone up front is named by the
    # delivery address (which asks for the name anyway): the order list, the
    # e-mails and the SMS greet them by it. Saved with the order, or not at all.
    if user.is_guest and not (user.full_name or "").strip():
        user.full_name = " ".join(payload.shipping_address.full_name.split())[:150]

    engine = CheckoutEngine(db)
    try:
        # A firm ships to the address it registered; the details are editable,
        # the place is not — unless it has named a branch of its own.
        await check_delivery_address(
            db, user, payload.shipping_address, payload.shipping_branch_name
        )
        order = await engine.execute_checkout(
            user=user,
            variant_quantities=variant_quantities,
            payment_method=payload.payment_method,
            order_number=_generate_order_number(),
            points_to_redeem=payload.points_to_redeem,
            shipping_method=payload.shipping_method,
            shipping_address=payload.shipping_address.model_dump(),
            shipping_consent=payload.shipping_consent,
            receiver_name=payload.receiver_name,
            receiver_phone=payload.receiver_phone,
            shipping_contract_no=payload.shipping_contract_no,
            freight_company_name=payload.freight_company_name,
            freight_phone=payload.freight_phone,
            shipping_branch_name=payload.shipping_branch_name,
            invoice_to_company=payload.invoice_to_company,
            invoice_company_title=payload.invoice_company_title,
            invoice_trade_name=payload.invoice_trade_name,
            invoice_tax_office=payload.invoice_tax_office,
            invoice_tax_number=payload.invoice_tax_number,
            invoice_address=(
                payload.invoice_address.model_dump() if payload.invoice_address else None
            ),
            # A guest has no account to keep a card in.
            save_card=payload.save_card and not current_user.is_guest,
            order_note=payload.order_note,
            transport_mode=payload.transport_mode,
            distance_sales_accepted=payload.distance_sales_accepted,
            terms_accepted=payload.terms_accepted,
            preliminary_info_accepted=payload.preliminary_info_accepted,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    # The number the order was placed with goes on an account that has none,
    # so the next order, and an SMS reset, have it; a ticked campaign box is
    # recorded. In a session of its own: the order stands, and is answered,
    # whatever happens to this.
    try:
        async with factory() as session:
            account = await session.get(User, user.id)
            if account is not None:
                await fill_missing_phone(session, account, payload.shipping_address.phone)
                if payload.marketing_consent:
                    marketing_consent.grant(account, email=True, sms=True)
                await session.commit()
    except Exception:
        logger.exception("Order %s: the account's phone could not be filled in", order.id)

    # "Siparişiniz alınmıştır": now for a transfer or a quote; a card order is
    # placed once PayTR reports it paid (payments.paytr_callback).
    if order.payment_method != PaymentMethod.CREDIT_CARD:
        background.add_task(order_sms.notify, factory, order.id, sms_settings.ORDER_PLACED)
    return order


async def _supersede_open_card_orders(db: AsyncSession, user: User) -> None:
    open_orders = (
        await db.scalars(
            select(Order)
            .where(
                Order.user_id == user.id,
                Order.payment_method == PaymentMethod.CREDIT_CARD,
                Order.status == OrderStatus.AWAITING_PAYMENT,
            )
            .options(selectinload(Order.items))
            .with_for_update()
        )
    ).all()
    now = datetime.now(timezone.utc)
    for order in open_orders:
        await order_lifecycle.release_card_order(db, order, user, order_lifecycle.SUPERSEDED, now)
        logger.info("Order %s superseded by a new checkout", order.order_number)
    if open_orders:
        await db.flush()


@router.post("/{order_id}/release-payment", response_model=OrderRead)
async def release_payment(
    order_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """"Ödeme yöntemini değiştir": the customer leaves PayTR's page of an
    unpaid card order — to pay another way, or change the cart. Its stock and
    points go back now (CANCELLED), not when the page times out half an hour
    later; the cart is still in the browser, and the next checkout is a new
    order. Answers the order as it now stands: one PayTR has meanwhile paid is
    left as it is (the page then shows its confirmation). Repeating it changes
    nothing."""
    order = await db.scalar(
        select(Order)
        .where(Order.id == order_id, Order.user_id == current_user.id)
        .options(selectinload(Order.items))
        .with_for_update()
    )
    if order is None:
        raise HTTPException(status_code=404, detail="Sipariş bulunamadı")
    if order.payment_method == PaymentMethod.CREDIT_CARD and order.status == OrderStatus.AWAITING_PAYMENT:
        user = await _with_segment(db, current_user)
        await order_lifecycle.release_card_order(
            db, order, user, order_lifecycle.RELEASED_BY_CUSTOMER, datetime.now(timezone.utc)
        )
        await db.commit()
        await db.refresh(order, attribute_names=["items"])
    return order


# How long after a card order its page may still finish it by havale/EFT: the
# visit straight after the failure, or the customer coming back to it later.
TRANSFER_AFTER_FAILURE_HOURS = 72
_ISTANBUL = ZoneInfo("Europe/Istanbul")


@router.post("/{order_id}/pay-by-transfer", response_model=OrderRead)
async def pay_by_transfer(
    order_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """"Havale/EFT ile tamamla" on a failed card payment's page: the same order,
    its own goods, as a bank transfer at the havale rate (Perakende 5%, 7% from
    30,000 TL; B2B a fixed 5% — `order_lifecycle.recovery_rate`), waiting 48 hours for the money.
    What "WhatsApp ile Kurtar" does from the panel (recover_to_transfer), done
    by the customer: its stock taken again (409 naming the lines when sold
    since, and the order left as it was).

    Only the customer's own order (another's is a 404, as on GET), only a
    retail one (a firm's list has its own havale terms), only a card payment
    that failed (PAYMENT_FAILED) within TRANSFER_AFTER_FAILURE_HOURS of being
    placed. Asked again once it is done, it answers the order unchanged, so a
    double tap never gives the discount twice."""
    order = await db.scalar(
        select(Order)
        .where(Order.id == order_id, Order.user_id == current_user.id)
        .options(selectinload(Order.items))
        .with_for_update()
    )
    if order is None:
        raise HTTPException(status_code=404, detail="Sipariş bulunamadı")
    if order.status == OrderStatus.AWAITING_TRANSFER and order.recovery_discount > 0:
        return order  # already done (a second tap, another tab)
    if order.status != OrderStatus.PAYMENT_FAILED or order.payment_method != PaymentMethod.CREDIT_CARD:
        raise HTTPException(status_code=409, detail="Yalnızca kartla ödemesi başarısız olan bir sipariş havaleye çevrilebilir.")
    if order.is_quote or order.segment_code not in (None, SegmentType.RETAIL):
        raise HTTPException(status_code=409, detail="Bu sipariş havaleye çevrilemez; lütfen bizimle iletişime geçin.")
    now = datetime.now(timezone.utc)
    if now - order.created_at > timedelta(hours=TRANSFER_AFTER_FAILURE_HOURS):
        raise HTTPException(
            status_code=409,
            detail="Bu siparişin havaleye çevrilme süresi doldu; sepetinizden yeni bir sipariş verebilirsiniz.",
        )
    try:
        await order_lifecycle.recover_to_transfer(db, order, now)
    except order_lifecycle.StockShortage as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"Stok yetersiz, sipariş havaleye çevrilemedi — {exc}") from exc
    # For the staff: this one was not a "WhatsApp ile Kurtar".
    stamp = now.astimezone(_ISTANBUL).strftime("%d.%m.%Y %H:%M")
    note = f"Müşteri ödeme hatası sayfasından havaleye çevirdi ({stamp})."
    order.internal_note = f"{order.internal_note}\n{note}" if order.internal_note else note
    await db.commit()
    await db.refresh(order, attribute_names=["items"])
    logger.info("Order %s switched to bank transfer by the customer", order.order_number)
    return order


@router.get("", response_model=list[OrderRead])
async def list_orders(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The authenticated user's own orders, newest first."""
    result = await db.execute(
        select(Order)
        .where(Order.user_id == current_user.id)
        .options(selectinload(Order.items))
        .order_by(Order.created_at.desc())
        .offset(skip)
        .limit(limit)
    )
    return result.scalars().all()


# Lookups per order number per window: a number and an address are needed
# together, and guessing either stays slow. In-process, as the login's.
LOOKUPS, LOOKUP_WINDOW = 10, 15 * 60
_lookups: dict[str, deque[float]] = defaultdict(deque)


@router.get("/lookup", response_model=OrderLookup)
async def lookup_order(
    order_number: str = Query(min_length=6, max_length=30),
    email: str = Query(min_length=3, max_length=255),
    db: AsyncSession = Depends(get_db),
):
    """"Kargo Takip" without signing in — what a guest has once its session is
    over: the order with this number, if it was placed under this address."""
    number = order_number.strip().upper()
    now = time.monotonic()
    tries = _lookups[number]
    while tries and now - tries[0] > LOOKUP_WINDOW:
        tries.popleft()
    if len(tries) >= LOOKUPS:
        raise HTTPException(status_code=429, detail="Çok fazla deneme. Lütfen 15 dakika sonra tekrar deneyin.")
    tries.append(now)
    order = await db.scalar(
        select(Order)
        .join(User, User.id == Order.user_id)
        .where(func.upper(Order.order_number) == number, func.lower(User.email) == email.strip().lower())
    )
    if order is None:
        raise HTTPException(status_code=404, detail="Bu sipariş numarası ve e-posta ile eşleşen bir sipariş bulunamadı.")
    return order


@router.get("/payment-info", response_model=PaymentInfo)
async def guest_payment_info(
    token: str = Query(min_length=20, max_length=120),
    db: AsyncSession = Depends(get_db),
):
    """A havale order's payment summary without signing in, for the signed
    link in a guest's reminder (app.services.payment_info). One order per
    token, read only, and no personal detail: not the address, the phone, the
    identity number or the invoice."""
    order_id = payment_info.order_id_from(token)
    order = await db.get(Order, order_id) if order_id else None
    if order is None or not payment_info.is_transfer(order):
        raise HTTPException(status_code=404, detail="Bu bağlantı geçersiz ya da süresi dolmuş.")
    state = payment_info.state(order)
    banks: list[PaymentInfoBank] = []
    if state == "awaiting":
        rows = await db.scalars(
            select(BankAccount).where(BankAccount.is_active.is_(True)).order_by(BankAccount.sort_order, BankAccount.id)
        )
        banks = [PaymentInfoBank.model_validate(a, from_attributes=True) for a in rows]
    return PaymentInfo(
        order_number=order.order_number,
        state=state,
        amount=payment_info.payable(order),
        deadline=payment_info.deadline(order) if state == "awaiting" else None,
        banks=banks,
    )


@router.get("/{order_ref}", response_model=OrderDetailRead)
async def get_order(
    order_ref: str,
    lang: str | None = Query(None, description="en | ar — product names in that language; Turkish when absent"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """One of the caller's own orders in full, by its id or its order number:
    the lines with their products, delivery, invoice, carriage and the amounts
    broken down ("Siparişlerim" › Detay, the confirmation page)."""
    try:
        match = Order.id == uuid.UUID(order_ref)
    except ValueError:
        number = order_ref.strip().upper()
        if not 6 <= len(number) <= 30:
            raise HTTPException(status_code=404, detail="Order not found") from None
        match = func.upper(Order.order_number) == number
    # Another user's order is reported as 404, not 403, to avoid confirming it exists.
    order = await db.scalar(
        select(Order).where(match, Order.user_id == current_user.id).options(selectinload(Order.items))
    )
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return await customer_order_detail(db, order, lang)
