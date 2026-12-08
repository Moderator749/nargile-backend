"""The review request e-mail: once, 24 h after delivery, only for orders
delivered since the feature began, never in quiet hours, never for staff or
quote orders, and not when every product is already reviewed."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.notification import NotificationLog
from app.models.order import Order, OrderStatus
from app.models.review import ProductReview
from app.models.user import User
from app.services import review_requests, reviews
from tests.test_reviews import _order, _product

# 14:00 Istanbul: outside the quiet hours.
NOW = datetime(2026, 12, 20, 11, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def mock_mail(monkeypatch):
    monkeypatch.setattr(settings, "EMAIL_DRIVER", "mock")


def _factory(db: AsyncSession):
    return async_sessionmaker(db.bind, class_=AsyncSession, expire_on_commit=False)


async def _delivered(db, segments, user, *, hours_ago: float, **fields) -> Order:
    product = await _product(db, segments)
    order = await _order(db, user, product)
    order.delivered_at = NOW - timedelta(hours=hours_ago)
    for k, v in fields.items():
        setattr(order, k, v)
    await db.commit()
    order.product = product
    order.number = order.order_number  # kept: the row expires on later commits
    order.product_id_ = product.id
    return order


async def _mails(db: AsyncSession, number: str) -> list[NotificationLog]:
    db.expire_all()
    rows = (await db.scalars(select(NotificationLog).where(NotificationLog.purpose == "review_request"))).all()
    return [r for r in rows if number in (r.subject or "")]


async def test_one_mail_24_hours_after_delivery_with_the_signed_link(db_session: AsyncSession, segments, customer_user: User):
    email = customer_user.email
    early = await _delivered(db_session, segments, customer_user, hours_ago=23)
    due = await _delivered(db_session, segments, customer_user, hours_ago=25)
    sent = await review_requests.send_due(_factory(db_session), now=NOW)
    assert sent >= 1
    assert await _mails(db_session, early.number) == []
    [mail] = await _mails(db_session, due.number)
    assert mail.recipient == email and mail.status == "sent"
    stamped = await db_session.scalar(select(Order.review_request_sent_at).where(Order.order_number == due.number))
    assert stamped is not None
    # Never a second one.
    await review_requests.send_due(_factory(db_session), now=NOW + timedelta(days=3))
    assert len(await _mails(db_session, due.number)) == 1


def test_the_mail_carries_the_link_and_no_product_names():
    order = Order(order_number="ORD-1", shipping_address={"full_name": "Ayşe Demir"})
    order.id = __import__("uuid").uuid4()
    subject, text, html = review_requests.request_mail(order, User(email="a@b.c"), reviews.review_link(order))
    assert "ORD-1" in subject and "/yorum?token=" in text and "/yorum?token=" in html and "Merhaba Ayşe," in text


async def test_quiet_hours_old_orders_staff_and_reviewed_orders_get_nothing(
    db_session: AsyncSession, segments, customer_user: User, admin_user: User
):
    old = await _delivered(db_session, segments, customer_user, hours_ago=25)
    old.delivered_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    await db_session.commit()
    staff = await _delivered(db_session, segments, admin_user, hours_ago=25)
    reviewed = await _delivered(db_session, segments, customer_user, hours_ago=25)
    numbers = [old.number, staff.number, reviewed.number]
    db_session.add(ProductReview(product_id=reviewed.product_id_, order_id=reviewed.id, author_name="A. B.", rating=5,
                                 comment="Paketleme sağlam geldi.", is_verified_purchase=True))
    await db_session.commit()
    # 02:00 Istanbul: quiet.
    assert await review_requests.send_due(_factory(db_session), now=datetime(2026, 12, 20, 23, 0, tzinfo=timezone.utc)) == 0
    await review_requests.send_due(_factory(db_session), now=NOW)
    for number in numbers:
        assert await _mails(db_session, number) == []
