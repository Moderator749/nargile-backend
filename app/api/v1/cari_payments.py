"""Cari Ödeme (Sanal POS tahsilat) for Toptan and Bayi accounts.

Customer (`/cari-payments`, Toptan / Bayi only — anyone else 403, no token 401):
- ``POST /cari-payments/initiate``: a pending row and a PayTR payment page for
  it (single charge, 3D Secure as PayTR runs it).
- ``GET /cari-payments``: the account's own payments, newest first.
- ``GET /cari-payments/{reference_code}``: one of them (the result banner).

PayTR's notification arrives at ``POST /payments/paytr/callback`` with
checkout's, and is handed to ``services.cari_payments.apply_notification``.

Admin (`/admin/cari-payments`): the list with filters, totals and the unseen
count; ``mark-seen`` (the panel's tab was opened) — both the signed-in
admin's own (app.services.admin_seen); the export for accounting.
"""

import csv
import io
import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin_user, get_current_user
from app.api.v1 import payments as payments_api
from app.api.v1.payments import CARD_OFF, client_ip, credentials
from app.core.config import settings
from app.core.database import get_db
from app.models.cari_payment import FAILED, PAID, PENDING, CariPayment
from app.models.user import CustomerProfile, User
from app.services import admin_seen
from app.services import cari_payments as cari
from app.services.paytr_service import IFRAME_URL, PaytrError
from app.services.report_export import Column, workbook

logger = logging.getLogger(__name__)

ISTANBUL = ZoneInfo("Europe/Istanbul")

router = APIRouter(prefix="/cari-payments", tags=["cari-payments"])
admin_router = APIRouter(prefix="/admin/cari-payments", tags=["admin-cari-payments"])


# ── Schemas ──────────────────────────────────────────────────────────────────


class CariInitiateRequest(BaseModel):
    # A string or a number: "1.250,50" is parsed by the service, not by Pydantic.
    amount: str | int | float | Decimal
    description: str | None = Field(None, max_length=500)
    # The storefront's language, for the page PayTR sends the customer back to.
    locale: Literal["tr", "en", "ar"] = "tr"


class CariInitiateRead(BaseModel):
    reference_code: str
    merchant_oid: str
    amount: Decimal
    token: str
    iframe_url: str
    test_mode: bool


class CariPaymentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    reference_code: str
    amount: Decimal
    currency: str
    description: str | None
    status: str
    segment_code: str
    failure_reason: str | None
    test_mode: bool
    created_at: datetime
    paid_at: datetime | None


class CariListRead(BaseModel):
    items: list[CariPaymentRead]
    min_amount: Decimal = cari.MIN_AMOUNT
    max_amount: Decimal = cari.MAX_AMOUNT


class AdminCariPaymentRead(CariPaymentRead):
    user_id: uuid.UUID
    customer_name: str | None
    customer_email: str
    customer_phone: str | None
    merchant_oid: str
    pos_provider: str
    pos_transaction_id: str | None
    collected_amount: Decimal | None
    # When an admin (the first to look) saw it; shared by the team.
    admin_seen_at: datetime | None
    completed_at: datetime | None
    # Whether the signed-in admin has seen it: the "Yeni" mark is theirs alone.
    seen_by_me: bool = True


class CariSummary(BaseModel):
    # Every paid, non-test payment.
    paid_total: Decimal
    paid_count: int
    # The same, this calendar month (İstanbul).
    month_paid_total: Decimal
    month_paid_count: int
    # Under the filters in view.
    filtered_count: int
    filtered_paid_total: Decimal


class AdminCariListRead(BaseModel):
    items: list[AdminCariPaymentRead]
    total: int
    summary: CariSummary
    unseen_count: int


class UnseenRead(BaseModel):
    unseen_count: int


class MarkSeenRead(BaseModel):
    marked: int
    unseen_count: int


# ── Customer ─────────────────────────────────────────────────────────────────


async def get_cari_user(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)) -> User:
    """A signed-in Toptan or Bayi account; anyone else is refused (403)."""
    if await cari.allowed_segment(db, user) is None:
        raise HTTPException(status_code=403, detail=cari.NOT_ALLOWED)
    return user


@router.post("/initiate", response_model=CariInitiateRead, status_code=201)
async def initiate(
    payload: CariInitiateRequest,
    request: Request,
    user: User = Depends(get_cari_user),
    db: AsyncSession = Depends(get_db),
):
    """Open a single-charge PayTR payment page for an amount the customer typed."""
    if not settings.paytr_configured:
        raise HTTPException(status_code=503, detail=CARD_OFF)
    try:
        amount = cari.parse_amount(payload.amount)
    except cari.AmountError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    description = cari.clean_description(payload.description)

    now = datetime.now(timezone.utc)
    recent = await db.scalar(
        select(func.count()).select_from(CariPayment)
        .where(CariPayment.user_id == user.id, CariPayment.created_at >= now - timedelta(hours=1))
    )
    if recent >= cari.MAX_ATTEMPTS_PER_HOUR:
        raise HTTPException(
            status_code=429, detail="Kısa sürede çok fazla ödeme denemesi yapıldı. Lütfen biraz sonra tekrar deneyin."
        )

    segment = await cari.allowed_segment(db, user)
    reference = cari.new_reference(now)
    payment = CariPayment(
        reference_code=reference,
        merchant_oid=cari.merchant_oid_for(reference),
        user_id=user.id,
        segment_code=segment.value,
        amount=amount,
        currency="TRY",
        description=description,
        status=PENDING,
        pos_provider="PAYTR",
        test_mode=settings.PAYTR_TEST_MODE,
        created_at=now,
    )
    db.add(payment)
    await db.flush()

    name, address, phone = await cari.payer_details(db, user)
    req = cari.token_request(
        payment, user_ip=client_ip(request), email=user.email, name=name, address=address, phone=phone,
        locale=payload.locale,
    )
    try:
        # Through the payments module, so the tests' stand-in for PayTR applies here too.
        token = await payments_api.request_token(credentials(), req)
    except PaytrError as exc:
        logger.warning("PayTR token refused for cari %s: %s", reference, exc)
        payment.status = FAILED
        payment.failure_reason = f"Ödeme sayfası açılamadı: {exc}"[:300]
        payment.completed_at = now
        await db.commit()
        raise HTTPException(status_code=502, detail=f"Ödeme sayfası açılamadı: {exc}") from exc

    await db.commit()
    return CariInitiateRead(
        reference_code=reference, merchant_oid=payment.merchant_oid, amount=amount, token=token,
        iframe_url=IFRAME_URL.format(token=token), test_mode=payment.test_mode,
    )


@router.get("", response_model=CariListRead)
async def my_payments(
    user: User = Depends(get_cari_user),
    db: AsyncSession = Depends(get_db),
    limit: int = Query(50, ge=1, le=200),
):
    """The account's own cari payments, newest first."""
    rows = (
        await db.scalars(
            select(CariPayment).where(CariPayment.user_id == user.id)
            .order_by(CariPayment.created_at.desc()).limit(limit)
        )
    ).all()
    return CariListRead(items=[CariPaymentRead.model_validate(r) for r in rows])


@router.get("/{reference_code}", response_model=CariPaymentRead)
async def my_payment(reference_code: str, user: User = Depends(get_cari_user), db: AsyncSession = Depends(get_db)):
    """One of the account's own payments; someone else's is not found (404)."""
    row = await db.scalar(
        select(CariPayment).where(CariPayment.reference_code == reference_code, CariPayment.user_id == user.id)
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Ödeme bulunamadı")
    return CariPaymentRead.model_validate(row)


# ── Admin ────────────────────────────────────────────────────────────────────

StatusFilter = Literal["pending", "paid", "failed"]
SegmentFilter = Literal["WHOLESALE", "DEALER"]


def _filters(
    status: str | None, segment: str | None, q: str | None, date_from: date | None, date_to: date | None
) -> list:
    conds: list = []
    if status:
        conds.append(CariPayment.status == status)
    if segment:
        conds.append(CariPayment.segment_code == segment)
    if date_from:
        conds.append(CariPayment.created_at >= datetime.combine(date_from, time.min, ISTANBUL))
    if date_to:
        conds.append(CariPayment.created_at < datetime.combine(date_to + timedelta(days=1), time.min, ISTANBUL))
    text = (q or "").strip()
    if text:
        escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        conds.append(or_(
            CariPayment.reference_code.ilike(like),
            CariPayment.merchant_oid.ilike(like),
            CariPayment.description.ilike(like),
            User.full_name.ilike(like),
            User.email.ilike(like),
            User.phone.ilike(like),
            CustomerProfile.company_title.ilike(like),
            CustomerProfile.trade_name.ilike(like),
        ))
    return conds


def _base(conds: list) -> Select:
    return (
        select(CariPayment, User, CustomerProfile)
        .join(User, User.id == CariPayment.user_id)
        .outerjoin(CustomerProfile, CustomerProfile.user_id == User.id)
        .where(*conds)
    )


def _customer_name(user: User, profile: CustomerProfile | None) -> str | None:
    firm = profile and (profile.company_title or profile.trade_name)
    if firm and user.full_name and firm != user.full_name:
        return f"{firm} ({user.full_name})"
    return firm or user.full_name


def _admin_read(payment: CariPayment, user: User, profile: CustomerProfile | None) -> AdminCariPaymentRead:
    return AdminCariPaymentRead(
        **CariPaymentRead.model_validate(payment).model_dump(),
        user_id=payment.user_id,
        customer_name=_customer_name(user, profile),
        customer_email=user.email,
        customer_phone=user.phone,
        merchant_oid=payment.merchant_oid,
        pos_provider=payment.pos_provider,
        pos_transaction_id=payment.pos_transaction_id,
        collected_amount=payment.collected_amount,
        admin_seen_at=payment.admin_seen_at,
        completed_at=payment.completed_at,
    )


def _paid_sum(*conds):
    return select(func.coalesce(func.sum(CariPayment.amount), 0), func.count()).where(
        CariPayment.status == PAID, CariPayment.test_mode.is_(False), *conds
    )


@admin_router.get("", response_model=AdminCariListRead)
async def admin_list(
    status: StatusFilter | None = None,
    segment: SegmentFilter | None = None,
    q: str | None = Query(None, max_length=100),
    date_from: date | None = Query(None, description="From this day (İstanbul), inclusive"),
    date_to: date | None = Query(None, description="Up to this day (İstanbul), inclusive"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    me: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    conds = _filters(status, segment, q, date_from, date_to)
    rows = (
        await db.execute(_base(conds).order_by(CariPayment.created_at.desc()).offset(skip).limit(limit))
    ).all()
    filtered = _base(conds).subquery()
    total = await db.scalar(select(func.count()).select_from(filtered))
    filtered_paid = await db.scalar(
        select(func.coalesce(func.sum(filtered.c.amount), 0))
        .where(filtered.c.status == PAID, filtered.c.test_mode.is_(False))
    )
    paid_total, paid_count = (await db.execute(_paid_sum())).one()
    month_start = datetime.now(ISTANBUL).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_total, month_count = (await db.execute(_paid_sum(CariPayment.paid_at >= month_start))).one()
    seen = await admin_seen.cari_seen_map(db, me, [p.id for p, _, _ in rows])
    return AdminCariListRead(
        items=[_admin_read(p, u, pr).model_copy(update={"seen_by_me": seen.get(p.id, True)}) for p, u, pr in rows],
        total=total,
        summary=CariSummary(
            paid_total=Decimal(paid_total), paid_count=paid_count,
            month_paid_total=Decimal(month_total), month_paid_count=month_count,
            filtered_count=total, filtered_paid_total=Decimal(filtered_paid),
        ),
        unseen_count=await admin_seen.cari_unseen_count(db, me),
    )


@admin_router.get("/unseen-count", response_model=UnseenRead)
async def admin_unseen_count(me: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    """The "Cari Ödemeler" tab's badge: paid payments the signed-in admin has
    not looked at (another admin looking never lowers it)."""
    return UnseenRead(unseen_count=await admin_seen.cari_unseen_count(db, me))


@admin_router.post("/mark-seen", response_model=MarkSeenRead)
async def admin_mark_seen(me: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    """The tab was opened by the signed-in admin: every finished payment is
    now seen — by them alone. A page still open (pending) stays unseen until
    its outcome arrives."""
    marked = await admin_seen.mark_cari_seen(db, me)
    await db.commit()
    return MarkSeenRead(marked=marked, unseen_count=await admin_seen.cari_unseen_count(db, me))


STATUS_LABELS = {PAID: "Başarılı", PENDING: "Bekliyor", FAILED: "Başarısız"}
EXPORT_LIMIT = 20000

EXPORT_COLUMNS = (
    Column("Tarih", lambda r: r.created_at, "datetime"),
    Column("Ödeme Tarihi", lambda r: r.paid_at, "datetime"),
    Column("Referans No", lambda r: r.reference_code),
    Column("Müşteri", lambda r: r.customer_name or ""),
    Column("E-posta", lambda r: r.customer_email),
    Column("Telefon", lambda r: r.customer_phone or ""),
    Column("Grup", lambda r: cari.SEGMENT_LABELS.get(r.segment_code, r.segment_code)),
    Column("Tutar (TL)", lambda r: r.amount, "money"),
    Column("Açıklama", lambda r: r.description or ""),
    Column("Durum", lambda r: STATUS_LABELS.get(r.status, r.status)),
    Column("POS", lambda r: r.pos_provider),
    Column("POS İşlem No", lambda r: r.pos_transaction_id or r.merchant_oid),
    Column("Hata Nedeni", lambda r: r.failure_reason or ""),
    Column("Test", lambda r: r.test_mode, "bool"),
)


def _csv_value(value, kind: str) -> str:
    if value is None:
        return ""
    if kind == "datetime":
        return value.astimezone(ISTANBUL).strftime("%d.%m.%Y %H:%M")
    if kind == "money":
        return f"{value:.2f}".replace(".", ",")  # Excel in Turkish reads the comma
    if kind == "bool":
        return "Evet" if value else "Hayır"
    return str(value)


@admin_router.get("/export")
async def admin_export(
    format: Literal["xlsx", "csv"] = "xlsx",
    status: StatusFilter | None = None,
    segment: SegmentFilter | None = None,
    q: str | None = Query(None, max_length=100),
    date_from: date | None = None,
    date_to: date | None = None,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """The list under the same filters, for accounting: Excel (default) or CSV
    (semicolon-separated, UTF-8 with BOM, decimal comma — as Excel in Turkish
    opens it)."""
    conds = _filters(status, segment, q, date_from, date_to)
    rows = [
        _admin_read(p, u, pr)
        for p, u, pr in (
            await db.execute(_base(conds).order_by(CariPayment.created_at.desc()).limit(EXPORT_LIMIT))
        ).all()
    ]
    stamp = datetime.now(ISTANBUL).strftime("%Y%m%d-%H%M")
    if format == "csv":
        out = io.StringIO()
        writer = csv.writer(out, delimiter=";")
        writer.writerow([c.header for c in EXPORT_COLUMNS])
        for r in rows:
            writer.writerow([_csv_value(c.value(r), c.kind) for c in EXPORT_COLUMNS])
        return Response(
            content="﻿" + out.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="cari-odemeler-{stamp}.csv"'},
        )
    parts = [STATUS_LABELS[status]] if status else []
    if segment:
        parts.append(cari.SEGMENT_LABELS[segment])
    if date_from or date_to:
        parts.append(f"{date_from or '…'} – {date_to or '…'}")
    if q:
        parts.append(f"Arama: {q}")
    subtitle = " · ".join(parts) or "Tüm cari ödemeler"
    content = workbook("Cari Ödemeler", subtitle, EXPORT_COLUMNS, rows)
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="cari-odemeler-{stamp}.xlsx"'},
    )

