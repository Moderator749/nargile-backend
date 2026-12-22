"""Card payments through PayTR's iFrame API.

The order comes first: checkout creates it as AWAITING_PAYMENT, with its stock
and any Sultan Puan spent on it held, and priced by the checkout engine — so
every discount, shipping rule and point redemption is already in the total the
customer is asked to pay. Then:

1. ``POST /payments/paytr/token`` opens a payment page for that order: it signs
   the request, asks PayTR for a token, and hands back the iframe address.
2. PayTR posts the outcome to ``POST /payments/paytr/callback`` (the
   "Bildirim URL" set in the PayTR panel). That notification — signed, and
   checked here — is the only thing that marks an order paid; the page the
   customer is sent back to only shows what the notification decided.

A payment that fails releases the order (PAYMENT_FAILED); one that is never
completed is released by the hourly job once its page has long expired.
"""

import logging
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

import uuid

from app.api.deps import get_current_user, get_session_factory
from app.core.config import settings
from app.core.database import get_db
from app.models.catalog import Product, ProductVariant
from app.models.order import Order, OrderItem, OrderStatus, PaymentMethod
from app.models.payment import PaymentStatus, PaymentTransaction
from app.models.user import User
from app.services import cari_payments, order_lifecycle, order_sms, sms_settings
from app.services.paytr_service import (
    IFRAME_URL,
    PaytrCredentials,
    PaytrError,
    TokenRequest,
    asked_amount_matches,
    kurus,
    log_notification,
    merchant_oid,
    query_status,
    request_token,
    verify_notification,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/payments", tags=["payments"])

CARD_OFF = "Kart ile ödeme şu anda kullanılamıyor; Havale / EFT ile devam edebilirsiniz."


def credentials() -> PaytrCredentials:
    return PaytrCredentials(settings.PAYTR_MERCHANT_ID, settings.PAYTR_MERCHANT_KEY, settings.PAYTR_MERCHANT_SALT)


def client_ip(request: Request) -> str:
    """The customer's address, which PayTR checks: the first hop a proxy saw."""
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return forwarded or request.headers.get("x-real-ip", "") or (request.client.host if request.client else "")


def amount_due(order: Order) -> Decimal:
    """What the customer pays: the subtotal, less every discount, plus carriage."""
    return (order.total_amount - order.discount_amount + order.shipping_cost).quantize(Decimal("0.01"))


class PaytrStatusRead(BaseModel):
    enabled: bool
    test_mode: bool


class PaytrTokenRequest(BaseModel):
    order_id: uuid.UUID


class PaytrTokenRead(BaseModel):
    token: str
    iframe_url: str
    merchant_oid: str
    amount: Decimal
    test_mode: bool


@router.get("/paytr/status", response_model=PaytrStatusRead)
async def paytr_status():
    """Whether card payment is open, so checkout can offer it or say why not."""
    return PaytrStatusRead(enabled=settings.paytr_configured, test_mode=settings.PAYTR_TEST_MODE)


@router.post("/paytr/token", response_model=PaytrTokenRead)
async def paytr_token(
    payload: PaytrTokenRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Open a PayTR payment page for one of the caller's unpaid card orders."""
    if not settings.paytr_configured:
        raise HTTPException(status_code=503, detail=CARD_OFF)
    order = await db.scalar(
        select(Order)
        .where(Order.id == payload.order_id, Order.user_id == current_user.id)
        .options(selectinload(Order.items))
    )
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.payment_method != PaymentMethod.CREDIT_CARD or order.status != OrderStatus.AWAITING_PAYMENT:
        raise HTTPException(status_code=409, detail="Bu sipariş için kartla ödeme beklenmiyor")

    lines = [
        (f"{name}{f' ({color})' if color else ''}", unit_price, quantity)
        for name, color, unit_price, quantity in (
            await db.execute(
                select(Product.name, ProductVariant.color_name, OrderItem.unit_price, OrderItem.quantity)
                .join(ProductVariant, OrderItem.variant_id == ProductVariant.id)
                .join(Product, ProductVariant.product_id == Product.id)
                .where(OrderItem.order_id == order.id)
            )
        ).all()
    ]
    attempts = await db.scalar(
        select(func.count()).select_from(PaymentTransaction).where(PaymentTransaction.order_id == order.id)
    )
    oid = merchant_oid(order.order_number, attempts + 1)
    amount = amount_due(order)
    address = order.shipping_address or {}
    req = TokenRequest(
        user_ip=client_ip(request),
        merchant_oid=oid,
        email=current_user.email,
        amount=amount,
        lines=lines,
        user_name=address.get("full_name") or current_user.email,
        user_address=" ".join(
            str(address[k]) for k in ("line", "district", "city", "country") if address.get(k)
        ) or "-",
        user_phone=address.get("phone") or "-",
        ok_url=settings.PAYTR_OK_URL.format(order_id=order.id),
        fail_url=settings.PAYTR_FAIL_URL.format(order_id=order.id),
        test_mode=settings.PAYTR_TEST_MODE,
        timeout_minutes=settings.PAYTR_TIMEOUT_MINUTES,
        no_installment=settings.PAYTR_NO_INSTALLMENT,
        max_installment=settings.PAYTR_MAX_INSTALLMENT,
    )
    try:
        token = await request_token(credentials(), req)
    except PaytrError as exc:
        # The page cannot open, so the order cannot be paid: give back what it
        # held now rather than in an hour, and let the customer choose again.
        logger.warning("PayTR token refused for %s: %s", order.order_number, exc)
        user = await db.scalar(select(User).where(User.id == order.user_id).options(selectinload(User.segment)))
        await order_lifecycle.fail_payment(db, order, user, f"Ödeme sayfası açılamadı: {exc}", datetime.now(timezone.utc))
        await db.commit()
        raise HTTPException(status_code=502, detail=f"Ödeme sayfası açılamadı: {exc}")

    db.add(PaymentTransaction(
        order_id=order.id, merchant_oid=oid, amount=amount, test_mode=settings.PAYTR_TEST_MODE,
    ))
    await db.commit()
    return PaytrTokenRead(
        token=token, iframe_url=IFRAME_URL.format(token=token), merchant_oid=oid,
        amount=amount, test_mode=settings.PAYTR_TEST_MODE,
    )


async def _revive_paid(db: AsyncSession, order: Order, tx: PaymentTransaction, now: datetime) -> str:
    """PayTR's word that an order was paid after the shop had let it go: the
    card went through on a second try on the same page, its time ran out, or
    the customer left the page or checked out again. The money is in, so the
    order comes back paid with its stock taken again, and says so on itself:
    the customer may also have paid a newer order for the same cart.

    A failed order (PAYMENT_FAILED) comes back paid even when its goods have
    been sold since: the lines without stock take none, and the note says
    which, for a person to settle. One the customer left themselves
    (CANCELLED: often replaced by the very order that took the goods) then
    stays as it is, with the note. Answers what was done, for the log."""
    oid = tx.merchant_oid
    was_failed = order.status == OrderStatus.PAYMENT_FAILED
    was = f"{getattr(order.status, 'value', order.status)}: {order.cancel_reason or '-'}"
    if was_failed:
        short = await order_lifecycle.recover_paid(db, order, now)
        if short:
            order_lifecycle.add_internal_note(
                order, f"KRİTİK — STOK KONTROLÜ: PayTR ödemesi ({oid}) alındı ve sipariş ödenmiş olarak geri "
                f"alındı ({was}), ancak stok yetmedi: {short}. Bu satırlar stoktan DÜŞÜLMEDİ; göndermeden önce "
                "stoğu elle kontrol edin, ürün yoksa iade ya da başka ürün için müşteriyle görüşün.", now,
            )
            logger.error("PayTR payment %s revived order %s without stock: %s", oid, order.order_number, short)
            return "revived_from_failed_stock_short"
    else:
        try:
            async with db.begin_nested():
                await order_lifecycle.recover(db, order, now, paid=True)
        except order_lifecycle.StockShortage as exc:
            # The savepoint's rollback expired the order: read it again before writing on it.
            await db.refresh(order)
            order_lifecycle.add_internal_note(
                order, f"PayTR ödemesi ({oid}) sipariş bırakıldıktan sonra geldi ({was}), ancak stok "
                f"artık yok: {exc}. Para alındı — iade ya da başka ürün için müşteriyle görüşün.", now,
            )
            logger.error("PayTR payment %s for released order %s: stock gone (%s)", oid, order.order_number, exc)
            return "paid_after_release_stock_gone_review"
    order_lifecycle.add_internal_note(
        order, f"PayTR ödemesi ({oid}) sipariş bırakıldıktan sonra geldi ({was}); sipariş ödenmiş "
        "olarak geri alındı. Müşterinin aynı sepetle yeni bir siparişi de olabilir: mükerrer ödemeyi kontrol edin.", now,
    )
    logger.warning("PayTR payment %s revived released order %s", oid, order.order_number)
    return "revived_from_failed" if was_failed else "revived_from_released"


#: What an order's customer is texted "Siparişiniz alınmıştır" for.
PLACED = ("paid", "revived_from_failed", "revived_from_failed_stock_short", "revived_from_released")


async def _apply_to_order(db: AsyncSession, form: dict[str, str]) -> tuple[str, PaymentTransaction | None]:
    """An order's (verified) notification: what was done, for the log, and the
    attempt it was about. The caller commits.

    Only SUCCESS is final. PayTR's page lets the customer try another card (or
    3D Secure again) under the same merchant_oid, and notifies each try: a
    FAILED may be followed by the success that counts (order
    ORD-20261221182122-32CC91, 2026-12-21: collected, and dropped here)."""
    oid = form.get("merchant_oid", "")
    order_id = await db.scalar(select(PaymentTransaction.order_id).where(PaymentTransaction.merchant_oid == oid))
    if order_id is None:
        # Signed by PayTR but not ours to match: say OK so it stops retrying.
        logger.error("PayTR notification for unknown merchant_oid %s", oid)
        return "ignored_unknown_oid", None

    # Locked, always the order first and then the attempt: two notifications,
    # the customer releasing the order ("Ödeme yöntemini değiştir", a new
    # checkout) and the hourly job each wait for the other. Read again under
    # the lock, never from the session.
    order = await db.scalar(
        select(Order).where(Order.id == order_id).options(selectinload(Order.items))
        .with_for_update(of=Order).execution_options(populate_existing=True)
    )
    tx = await db.scalar(
        select(PaymentTransaction).where(PaymentTransaction.merchant_oid == oid)
        .with_for_update().execution_options(populate_existing=True)
    )
    success = form.get("status") == "success"
    if tx.status == PaymentStatus.SUCCESS:
        return ("ignored_duplicate_success" if success else "ignored_failed_after_success"), tx
    if tx.status == PaymentStatus.FAILED and not success:
        return "ignored_repeat_failed", tx

    now = datetime.now(timezone.utc)
    total = form.get("total_amount", "")
    tx.status = PaymentStatus.SUCCESS if success else PaymentStatus.FAILED
    tx.completed_at = now
    tx.callback_payload = form
    tx.payment_type = form.get("payment_type") or None
    tx.failed_reason_code = form.get("failed_reason_code") or None
    tx.failed_reason_msg = (form.get("failed_reason_msg") or "")[:300] or None
    if total.isdigit():
        tx.total_amount = Decimal(total) / 100

    if not success:
        if order.status != OrderStatus.AWAITING_PAYMENT:
            return "failed_order_already_closed", tx
        other_open = await db.scalar(
            select(PaymentTransaction.id).where(
                PaymentTransaction.order_id == order.id,
                PaymentTransaction.id != tx.id,
                PaymentTransaction.status == PaymentStatus.PENDING,
            ).limit(1)
        )
        if other_open is not None:
            # Another page is still open: the order keeps its stock for it (the
            # hourly job releases it if that one comes to nothing either).
            return "failed_other_attempt_pending", tx
        user = await db.scalar(select(User).where(User.id == order.user_id).options(selectinload(User.segment)))
        reason = tx.failed_reason_msg or "Ödeme tamamlanamadı"
        await order_lifecycle.fail_payment(db, order, user, f"Kart ödemesi başarısız: {reason}", now)
        return "failed", tx

    collected = int(total) if total.isdigit() else 0
    if collected < kurus(tx.amount) or not asked_amount_matches(form, tx.amount):
        # Never expected (installment interest only adds): leave it for a person.
        order_lifecycle.add_internal_note(
            order, f"İNCELEME GEREKLİ: PayTR ödemesi ({tx.merchant_oid}) {total or '-'} kuruş tahsil etti, beklenen "
            f"{kurus(tx.amount)} kuruş. Sipariş ödenmiş sayılmadı; PayTR panelinden kontrol edin.", now,
        )
        logger.error("PayTR collected %s kuruş for %s, expected %s", collected, tx.merchant_oid, kurus(tx.amount))
        return "amount_mismatch_review", tx
    if order.status == OrderStatus.AWAITING_PAYMENT:
        await order_lifecycle.mark_paid(db, order, now)
        return "paid", tx
    if order_lifecycle.revives_on_payment(order):
        return await _revive_paid(db, order, tx, now), tx
    # Cancelled by a person, already paid another way, or turned into a bank
    # transfer meanwhile: the money is in, and a person has to decide.
    status = getattr(order.status, "value", order.status)
    order_lifecycle.add_internal_note(
        order, f"İNCELEME GEREKLİ: PayTR kart ödemesi ({tx.merchant_oid}, {tx.total_amount} TL) alındı, ancak sipariş "
        f"o sırada {status} durumundaydı. Müşteriden tekrar ödeme istemeyin; gerekirse iade edin.", now,
    )
    logger.error(
        "PayTR payment %s succeeded but order %s is %s; needs manual review", tx.merchant_oid, order.order_number, status,
    )
    return "paid_order_closed_review", tx


async def _record_auth_code(factory: async_sessionmaker, oid: str) -> None:
    """The bank's approval code, which the notification does not carry, asked
    of PayTR once the payment is recorded. Only for the panel to show: when it
    cannot be had, the payment stands without it."""
    try:
        code = str((await query_status(credentials(), oid)).get("auth_code") or "").strip()[:20]
        if not code:
            return
        async with factory() as db:
            await db.execute(
                update(PaymentTransaction)
                .where(PaymentTransaction.merchant_oid == oid, PaymentTransaction.bank_auth_code.is_(None))
                .values(bank_auth_code=code)
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001 — never an error of the payment itself
        logger.warning("No bank approval code for %s: %s", oid, exc)


@router.post("/paytr/callback", response_class=PlainTextResponse)
async def paytr_callback(
    request: Request,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    factory: async_sessionmaker = Depends(get_session_factory),
):
    """PayTR's notification. Answers exactly "OK" once it is recorded — PayTR
    keeps retrying until it gets that — and refuses anything whose hash does not
    check out, so a forged request changes nothing. Each one leaves a
    PAYTR_CALLBACK line in the log saying what was done with it."""
    form = {k: str(v) for k, v in (await request.form()).items()}
    if not settings.paytr_configured or not verify_notification(credentials(), form):
        log_notification(form, "rejected_bad_hash", level=logging.WARNING)
        raise HTTPException(status_code=400, detail="PAYTR notification failed: bad hash")

    tx = None
    try:
        # One notification URL serves both: a Cari Ödeme's reference starts with
        # "CARI", an order's with "ORD". The hash above was checked for either.
        if cari_payments.is_cari_oid(form.get("merchant_oid", "")):
            action = await cari_payments.apply_notification(db, form)
        else:
            action, tx = await _apply_to_order(db, form)
        order_id = tx.order_id if tx is not None else None
        await db.commit()
    except Exception:
        # Not recorded, so not "OK": the 500 makes PayTR send it again.
        log_notification(form, "error_not_recorded", level=logging.ERROR)
        raise
    log_notification(form, action, level=logging.WARNING if action.endswith("_review") else logging.INFO)

    if order_id is not None and action in PLACED:
        # A card order is placed now that it is paid: "Siparişiniz alınmıştır".
        background.add_task(order_sms.notify, factory, order_id, sms_settings.ORDER_PLACED)
    if order_id is not None and form.get("status") == "success" and not action.startswith("ignored"):
        background.add_task(_record_auth_code, factory, form["merchant_oid"])
    return "OK"
