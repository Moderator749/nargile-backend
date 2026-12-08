"""The review request: one e-mail, 24 hours after an order is delivered,
with the signed link to /yorum (app.services.reviews.review_link).

- Once per order, ever: `orders.review_request_sent_at` is set and committed
  before anything leaves, so a crash afterwards misses a mail rather than
  repeating it.
- Only orders delivered since REVIEW_REQUESTS_SINCE (this feature's start):
  nobody who bought before it gets a sudden mail about an old order.
- Left out: quotes, "Şube / Test" orders and orders placed from a staff
  account (Order.counts_as_sale), orders without an e-mail address, and
  orders whose every product already has a review from that order.
- Quiet hours 22:00–09:00 Istanbul, as the havale reminders: a mail that
  falls due overnight goes after 09:00.
- Plain and short; no product names (Law 4207: the mail is about the order).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.order import Order, OrderStatus
from app.models.review import ProductReview
from app.models.user import User
from app.services import reviews
from app.services.notify import dispatch

logger = logging.getLogger("notify")

TR = ZoneInfo("Europe/Istanbul")
AFTER = timedelta(hours=24)
REVIEW_REQUESTS_SINCE = datetime(2026, 12, 8, tzinfo=TR)
QUIET_FROM, QUIET_UNTIL = 22, 9
PURPOSE = "review_request"


def quiet(now: datetime) -> bool:
    hour = now.astimezone(TR).hour
    return hour >= QUIET_FROM or hour < QUIET_UNTIL


def request_mail(order: Order, user: User, link: str) -> tuple[str, str, str]:
    """(subject, text, html) of the one mail."""
    name = (reviews.receiver_name(order) or user.full_name or "").split()
    greeting = f"Merhaba {name[0]}," if name else "Merhaba,"
    subject = f"Siparişinizi değerlendirir misiniz? · {order.order_number}"
    lead = (
        f"{order.order_number} numaralı siparişiniz teslim edildi. Ürünleri değerlendirmek isterseniz "
        "aşağıdaki bağlantıdan birkaç dakikada yorum bırakabilirsiniz; giriş yapmanız gerekmez."
    )
    note = "Yorumlarınız incelendikten sonra ürün sayfasında \"Doğrulanmış alıcı\" etiketiyle yayınlanır."
    text = "\n\n".join([greeting, lead, f"Değerlendirme bağlantısı: {link}", note, settings.SHOP_NAME])
    html = f"""\
<div style="font-family:Arial,Helvetica,sans-serif;color:#1d1d1f;line-height:1.6;max-width:600px">
  <p>{escape(greeting)}</p>
  <p>{escape(lead)}</p>
  <p><a href="{escape(link)}" style="display:inline-block;background:#1d1d1f;color:#ffffff;text-decoration:none;padding:10px 18px;border-radius:999px;font-weight:bold">Siparişimi değerlendir</a></p>
  <p style="color:#6e6e73;font-size:13px">{escape(note)}</p>
  <p><strong>{escape(settings.SHOP_NAME)}</strong></p>
</div>"""
    return subject, text, html


def _due(now: datetime):
    return (
        select(Order)
        .where(
            Order.status == OrderStatus.DELIVERED,
            Order.counts_as_sale(),
            Order.review_request_sent_at.is_(None),
            Order.delivered_at.is_not(None),
            Order.delivered_at >= REVIEW_REQUESTS_SINCE,
            Order.delivered_at <= now - AFTER,
        )
        .order_by(Order.delivered_at)
    )


async def _all_reviewed(db: AsyncSession, order: Order) -> bool:
    products = {p.id for p in await reviews.order_products(db, order)}
    done = set((await db.scalars(select(ProductReview.product_id).where(ProductReview.order_id == order.id))).all())
    return bool(products) and products <= done


async def send_due(factory: async_sessionmaker, now: datetime | None = None) -> int:
    """Send every review request due now; how many went out."""
    now = now or datetime.now(timezone.utc)
    if quiet(now):
        return 0
    sent = 0
    async with factory() as db:
        for order in (await db.scalars(_due(now))).all():
            # Claim it first, committed: never twice, even if sending fails.
            claimed = await db.execute(
                Order.__table__.update()
                .where(Order.id == order.id, Order.review_request_sent_at.is_(None))
                .values(review_request_sent_at=now)
            )
            await db.commit()
            if claimed.rowcount != 1:
                continue
            user = await db.get(User, order.user_id) if order.user_id else None
            if user is None or not (user.email or "").strip() or "@" not in user.email:
                continue
            if await _all_reviewed(db, order):
                continue
            subject, text, html = request_mail(order, user, reviews.review_link(order))
            try:
                await dispatch.send_email(db, to=user.email, subject=subject, text=text, html=html, purpose=PURPOSE, user_id=user.id)
                await db.commit()
                sent += 1
            except Exception:  # noqa: BLE001 — one failed mail never stops the others
                logger.exception("Review request for order %s failed", order.order_number)
    if sent:
        logger.info("Review requests: %d sent.", sent)
    return sent
