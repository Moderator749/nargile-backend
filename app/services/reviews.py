"""Müşteri yorumları: who may write one, how it is shown, how it is counted.

- **Signed link** (`review_link`): for a delivered order, an HMAC of the
  order's id under SECRET_KEY (its own purpose, as app.services.payment_info),
  opening /yorum?token=… without signing in — the guest's way in. Its reviews
  are verified purchases, one per product of that order.
- **Signed-in member** on a product page: a verified purchase when one of
  their delivered orders holds the product, otherwise a plain review. One per
  member and product.
- Every review waits for the panel ("Yorumlar"): only an approved one is
  shown, and only approved ones count toward the stars (`summaries`), so the
  product's AggregateRating is never stated without a real approved review.
- The name is shown masked: "Ahmet Yılmaz" → "Ahmet Y.".
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import uuid
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.catalog import Product, ProductVariant
from app.models.order import Order, OrderItem, OrderStatus
from app.models.review import APPROVED, ProductReview
from app.models.user import User

_PURPOSE = b"nm-review:v1:"
_SIG_BYTES = 16


class ReviewError(ValueError):
    """A review the shop cannot take; the message is for the visitor."""


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sig(order_id: uuid.UUID) -> bytes:
    return hmac.new(settings.SECRET_KEY.encode(), _PURPOSE + order_id.bytes, hashlib.sha256).digest()[:_SIG_BYTES]


def token_for(order_id: uuid.UUID) -> str:
    return f"{_b64(order_id.bytes)}.{_b64(_sig(order_id))}"


def order_id_from(token: str) -> uuid.UUID | None:
    try:
        head, sig = token.split(".", 1)
        order_id = uuid.UUID(bytes=_unb64(head))
        given = _unb64(sig)
    except (ValueError, binascii.Error):
        return None
    return order_id if hmac.compare_digest(given, _sig(order_id)) else None


def review_link(order: Order) -> str:
    return f"{settings.SHOP_URL.rstrip('/')}/yorum?token={token_for(order.id)}"


def mask_name(full: str | None) -> str:
    """'Ahmet Yılmaz' → 'Ahmet Y.'; one word stays as it is; nothing → 'Müşteri'."""
    words = [w for w in (full or "").split() if w]
    if not words:
        return "Müşteri"
    first = words[0][:30]
    return f"{first} {words[-1][0].upper()}." if len(words) > 1 else first


async def order_for_token(db: AsyncSession, token: str) -> Order | None:
    """The delivered order a token names; None for anything else."""
    order_id = order_id_from(token)
    if order_id is None:
        return None
    order = await db.get(Order, order_id)
    if order is None or order.status != OrderStatus.DELIVERED:
        return None
    return order


async def order_products(db: AsyncSession, order: Order) -> list[Product]:
    """The products of an order (each once, in line order)."""
    rows = (
        await db.execute(
            select(Product)
            .join(ProductVariant, ProductVariant.product_id == Product.id)
            .join(OrderItem, OrderItem.variant_id == ProductVariant.id)
            .where(OrderItem.order_id == order.id, Product.is_deleted.is_(False))
            .order_by(OrderItem.id)
        )
    ).scalars().all()
    seen, out = set(), []
    for p in rows:
        if p.id not in seen:
            seen.add(p.id)
            out.append(p)
    return out


async def delivered_order_with(db: AsyncSession, user_id: uuid.UUID, product_id: uuid.UUID) -> Order | None:
    """A delivered order of this member that holds the product (the newest)."""
    return await db.scalar(
        select(Order)
        .join(OrderItem, OrderItem.order_id == Order.id)
        .join(ProductVariant, ProductVariant.id == OrderItem.variant_id)
        .where(Order.user_id == user_id, Order.status == OrderStatus.DELIVERED, ProductVariant.product_id == product_id)
        .order_by(Order.created_at.desc())
        .limit(1)
    )


def receiver_name(order: Order) -> str | None:
    address = order.shipping_address or {}
    return (address.get("full_name") if isinstance(address, dict) else None) or order.receiver_name


async def submit_for_order(
    db: AsyncSession, order: Order, *, product_id: uuid.UUID, rating: int, comment: str, author_name: str | None, locale: str
) -> ProductReview:
    """A verified review from the signed link. The caller commits."""
    if product_id not in {p.id for p in await order_products(db, order)}:
        raise ReviewError("Bu ürün bu siparişte yok.")
    if await db.scalar(select(ProductReview.id).where(ProductReview.order_id == order.id, ProductReview.product_id == product_id)):
        raise ReviewError("Bu ürün için bu siparişten zaten yorum yazdınız.")
    review = ProductReview(
        product_id=product_id,
        user_id=order.user_id if order.user_id and not await _is_guest(db, order.user_id) else None,
        order_id=order.id,
        author_name=mask_name(author_name or receiver_name(order)),
        rating=rating,
        comment=comment,
        is_verified_purchase=True,
        locale=locale,
    )
    db.add(review)
    await db.flush()
    return review


async def _is_guest(db: AsyncSession, user_id: uuid.UUID) -> bool:
    return bool(await db.scalar(select(User.is_guest).where(User.id == user_id)))


async def submit_as_member(
    db: AsyncSession, user: User, *, product_id: uuid.UUID, rating: int, comment: str, author_name: str | None, locale: str
) -> ProductReview:
    """A signed-in member's review from the product page. The caller commits."""
    product = await db.get(Product, product_id)
    if product is None or product.is_deleted or not product.is_published:
        raise ReviewError("Ürün bulunamadı.")
    if await db.scalar(select(ProductReview.id).where(ProductReview.user_id == user.id, ProductReview.product_id == product_id)):
        raise ReviewError("Bu ürün için zaten yorum yazdınız.")
    order = await delivered_order_with(db, user.id, product_id)
    if order and await db.scalar(select(ProductReview.id).where(ProductReview.order_id == order.id, ProductReview.product_id == product_id)):
        raise ReviewError("Bu ürün için zaten yorum yazdınız.")
    review = ProductReview(
        product_id=product_id,
        user_id=user.id,
        order_id=order.id if order else None,
        author_name=mask_name(author_name or user.full_name),
        rating=rating,
        comment=comment,
        is_verified_purchase=order is not None,
        locale=locale,
    )
    db.add(review)
    await db.flush()
    return review


def _average(total: int | Decimal, count: int) -> Decimal:
    return (Decimal(total) / count).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


async def summaries(db: AsyncSession, product_ids) -> dict[uuid.UUID, tuple[Decimal, int]]:
    """{product id: (average rating to one decimal, approved count)} — approved reviews only."""
    ids = list(product_ids)
    if not ids:
        return {}
    rows = await db.execute(
        select(ProductReview.product_id, func.sum(ProductReview.rating), func.count())
        .where(ProductReview.product_id.in_(ids), ProductReview.status == APPROVED)
        .group_by(ProductReview.product_id)
    )
    return {pid: (_average(total, n), n) for pid, total, n in rows.all()}
