"""Müşteri yorumları (app.services.reviews).

Public:
- GET  /reviews/product/{product_id}: approved reviews and their summary.
- POST /reviews: a signed-in member's review from the product page.
- GET  /reviews/order?token=…: the delivered order's products for the signed link (/yorum).
- POST /reviews/order?token=…: a verified review from that link.
Every new review is pending until approved in the panel; the honeypot field,
a per-address rate limit and the one-per-order/member rule keep spam out.

Admin: GET /admin/reviews (by status), PATCH /admin/reviews/{id} (approve,
reject, the shop's reply) — which drops the storefront's cache, so a product's
stars and list follow at once.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin_user, get_current_user
from app.api.v1.payments import client_ip
from app.core.database import get_db
from app.models.catalog import Product
from app.models.order import Order
from app.models.review import APPROVED, PENDING, STATUSES, ProductReview
from app.models.user import User
from app.schemas.review import (
    AdminReviewPage,
    AdminReviewRead,
    AdminReviewUpdate,
    OrderReviewInfo,
    OrderReviewProduct,
    ReviewAck,
    ReviewCreate,
    ReviewPublic,
    ReviewSummary,
)
from app.services import reviews, storefront_cache

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/reviews", tags=["reviews"])
admin_router = APIRouter(prefix="/admin/reviews", tags=["admin-reviews"])

RATE_LIMIT = 10
RATE_WINDOW = 3600.0
_recent: dict[str, deque[float]] = defaultdict(deque)
TOO_MANY = "Çok fazla yorum gönderildi. Lütfen daha sonra tekrar deneyin."
INVALID_LINK = "Bu yorum bağlantısı geçersiz ya da sipariş henüz teslim edilmedi."
#: The newest approved reviews a product page shows (and its markup lists).
SHOWN = 20


def _limited(address: str) -> bool:
    now = time.monotonic()
    hits = _recent[address]
    while hits and now - hits[0] > RATE_WINDOW:
        hits.popleft()
    if len(hits) >= RATE_LIMIT:
        return True
    hits.append(now)
    return False


def _guard(request: Request, payload: ReviewCreate) -> bool:
    """False for the honeypot (answered as a success, kept nowhere); 429 when over the limit."""
    if _limited(client_ip(request) or "?"):
        raise HTTPException(status_code=429, detail=TOO_MANY)
    if payload.website:
        logger.info("Review honeypot hit from %s", client_ip(request) or "?")
        return False
    return True


@router.get("/product/{product_id}", response_model=ReviewSummary)
async def product_reviews(product_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    rows = (
        await db.scalars(
            select(ProductReview)
            .where(ProductReview.product_id == product_id, ProductReview.status == APPROVED)
            .order_by(ProductReview.approved_at.desc().nulls_last(), ProductReview.id.desc())
            .limit(SHOWN)
        )
    ).all()
    average, count = (await reviews.summaries(db, [product_id])).get(product_id, (None, 0))
    return ReviewSummary(
        product_id=product_id,
        average=average,
        count=count,
        reviews=[
            ReviewPublic(
                id=r.id, author_name=r.author_name, rating=r.rating, comment=r.comment,
                is_verified_purchase=r.is_verified_purchase, admin_reply=r.admin_reply, created_at=r.created_at,
            )
            for r in rows
        ],
    )


async def _commit(db: AsyncSession) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:  # the unique indexes: a double tap
        await db.rollback()
        raise HTTPException(status_code=409, detail="Bu ürün için zaten yorum yazdınız.") from exc


@router.post("", response_model=ReviewAck, status_code=status.HTTP_201_CREATED)
async def create_review(
    payload: ReviewCreate, request: Request, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    if not _guard(request, payload):
        return ReviewAck()
    try:
        await reviews.submit_as_member(
            db, user, product_id=payload.product_id, rating=payload.rating, comment=payload.comment,
            author_name=payload.author_name, locale=payload.locale,
        )
    except reviews.ReviewError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await _commit(db)
    return ReviewAck()


@router.get("/order", response_model=OrderReviewInfo)
async def order_for_review(token: str = Query(min_length=20, max_length=120), db: AsyncSession = Depends(get_db)):
    order = await reviews.order_for_token(db, token)
    if order is None:
        raise HTTPException(status_code=404, detail=INVALID_LINK)
    products = await reviews.order_products(db, order)
    done = set(
        (await db.scalars(select(ProductReview.product_id).where(ProductReview.order_id == order.id))).all()
    )
    return OrderReviewInfo(
        order_number=order.order_number,
        author_name=reviews.mask_name(reviews.receiver_name(order)),
        products=[
            OrderReviewProduct(product_id=p.id, name=p.name, slug=p.slug, image_url=p.image_url, reviewed=p.id in done)
            for p in products
        ],
    )


@router.post("/order", response_model=ReviewAck, status_code=status.HTTP_201_CREATED)
async def create_order_review(
    payload: ReviewCreate,
    request: Request,
    token: str = Query(min_length=20, max_length=120),
    db: AsyncSession = Depends(get_db),
):
    if not _guard(request, payload):
        return ReviewAck()
    order = await reviews.order_for_token(db, token)
    if order is None:
        raise HTTPException(status_code=404, detail=INVALID_LINK)
    try:
        await reviews.submit_for_order(
            db, order, product_id=payload.product_id, rating=payload.rating, comment=payload.comment,
            author_name=payload.author_name, locale=payload.locale,
        )
    except reviews.ReviewError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await _commit(db)
    return ReviewAck()


async def _admin_read(db: AsyncSession, review: ProductReview) -> AdminReviewRead:
    product = await db.get(Product, review.product_id)
    number = await db.scalar(select(Order.order_number).where(Order.id == review.order_id)) if review.order_id else None
    return AdminReviewRead(
        id=review.id, product_id=review.product_id, product_name=product.name if product else "—",
        product_slug=product.slug if product else "", author_name=review.author_name, rating=review.rating,
        comment=review.comment, is_verified_purchase=review.is_verified_purchase, status=review.status,
        admin_reply=review.admin_reply, order_number=number, created_at=review.created_at, approved_at=review.approved_at,
    )


@admin_router.get("", response_model=AdminReviewPage)
async def list_reviews(
    status_: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, ge=1, le=500),
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    if status_ is not None and status_ not in STATUSES:
        raise HTTPException(status_code=422, detail="Bilinmeyen durum")
    where = [ProductReview.status == status_] if status_ else []
    total = await db.scalar(select(func.count()).select_from(ProductReview).where(*where)) or 0
    pending = await db.scalar(select(func.count()).select_from(ProductReview).where(ProductReview.status == PENDING)) or 0
    rows = (await db.scalars(select(ProductReview).where(*where).order_by(ProductReview.created_at.desc()).limit(limit))).all()
    return AdminReviewPage(items=[await _admin_read(db, r) for r in rows], total=total, pending_count=pending)


@admin_router.patch("/{review_id}", response_model=AdminReviewRead)
async def update_review(
    review_id: int,
    payload: AdminReviewUpdate,
    background: BackgroundTasks,
    admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    review = await db.get(ProductReview, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="Yorum bulunamadı")
    shown_before = (review.status == APPROVED, review.admin_reply)
    now = datetime.now(timezone.utc)
    if "status" in payload.model_fields_set and payload.status:
        review.status = payload.status
        review.approved_at = now if payload.status == APPROVED else None
        review.decided_by = admin.id
    if "admin_reply" in payload.model_fields_set:
        review.admin_reply = payload.admin_reply or None
        review.admin_reply_at = now if payload.admin_reply else None
    await db.commit()
    await db.refresh(review)
    # The product's stars, list and markup follow at once — not after the
    # batching quiet time other edits wait for: an approval is rare, and the
    # admin who made it goes to look at the product page next. A change no
    # visitor can see (rejecting a pending review) drops nothing.
    approved = review.status == APPROVED
    if approved != shown_before[0] or (approved and review.admin_reply != shown_before[1]):
        background.add_task(storefront_cache.refresh_now)
    return await _admin_read(db, review)
