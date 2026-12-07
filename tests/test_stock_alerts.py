""""Gelince Haber Ver": a sold-out colour's alert is taken once per contact,
and sent once — by the hook on a stock write or by the scheduled job."""

import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1 import stock_alerts as stock_alerts_api
from app.core.config import settings
from app.models.catalog import Inventory, Product, ProductVariant, VariantPrice, WarehouseType
from app.models.notification import NotificationLog
from app.models.stock_alert import StockAlert
from app.models.user import SegmentType
from app.schemas.product_sheet import SheetStock
from app.services import product_blueprint, stock_alerts


@pytest.fixture(autouse=True)
def quiet_mail_and_fresh_limit(monkeypatch):
    monkeypatch.setattr(settings, "EMAIL_DRIVER", "mock")
    monkeypatch.setattr(settings, "BACKGROUND_JOBS", True)
    stock_alerts_api._recent.clear()
    yield
    stock_alerts_api._recent.clear()


async def _product(db: AsyncSession, segments, *, stock: int | None, published: bool = True):
    suffix = uuid.uuid4().hex[:6]
    product = Product(base_code=f"SA-{suffix}", name=f"Lüle Seti {suffix}", slug=f"lule-seti-{suffix}", tags=[],
                      is_published=published)
    db.add(product)
    await db.flush()
    variant = ProductVariant(product_id=product.id, sku=f"SA-{suffix}-1")
    db.add(variant)
    await db.flush()
    db.add(VariantPrice(
        variant_id=variant.id, segment_id=segments[SegmentType.RETAIL].id, currency="TRY",
        price_excl_tax=Decimal("100.00"), price_incl_tax=Decimal("120.00"), vat_rate=Decimal("20.00"),
    ))
    if stock is not None:
        db.add(Inventory(variant_id=variant.id, warehouse_type=WarehouseType.RETAIL_STOCK, quantity=stock))
    await db.commit()
    return product, variant


def _factory(db: AsyncSession):
    return async_sessionmaker(db.bind, class_=AsyncSession, expire_on_commit=False)


async def _logs(db: AsyncSession, *recipients: str) -> list[NotificationLog]:
    db.expire_all()
    return list((await db.scalars(select(NotificationLog).where(
        NotificationLog.purpose == "stock_alert", NotificationLog.recipient.in_(recipients)
    ))).all())


async def test_signup_for_a_sold_out_colour_is_taken_once(client: AsyncClient, db_session, segments):
    _, variant = await _product(db_session, segments, stock=0)
    body = {"variant_id": str(variant.id), "contact": " Ali@Example.com ", "consent": True, "locale": "tr"}
    first = await client.post("/api/v1/stock-alerts", json=body)
    assert first.status_code == 200 and first.json() == {"created": True, "channel": "email"}
    again = await client.post("/api/v1/stock-alerts", json=body)
    assert again.status_code == 200 and again.json()["created"] is False
    rows = (await db_session.scalars(select(StockAlert).where(StockAlert.variant_id == variant.id))).all()
    assert len(rows) == 1 and rows[0].email == "ali@example.com" and rows[0].consent is True


async def test_a_mobile_is_normalised_and_no_stock_row_counts_as_sold_out(client, db_session, segments):
    _, variant = await _product(db_session, segments, stock=None)
    res = await client.post("/api/v1/stock-alerts", json={
        "variant_id": str(variant.id), "contact": "0532 123 45 67", "consent": True, "locale": "en"})
    assert res.status_code == 200 and res.json()["channel"] == "sms"
    row = await db_session.scalar(select(StockAlert).where(StockAlert.variant_id == variant.id))
    assert row.phone == "905321234567" and row.locale == "en"


@pytest.mark.parametrize(
    ("contact", "consent", "status"),
    [("ali@example.com", False, 422), ("not-a-contact", True, 422), ("123", True, 422)],
)
async def test_consent_and_a_real_contact_are_required(client, db_session, segments, contact, consent, status):
    _, variant = await _product(db_session, segments, stock=0)
    res = await client.post("/api/v1/stock-alerts", json={
        "variant_id": str(variant.id), "contact": contact, "consent": consent})
    assert res.status_code == status


async def test_an_in_stock_or_unpublished_colour_takes_no_alert(client, db_session, segments):
    _, in_stock = await _product(db_session, segments, stock=3)
    res = await client.post("/api/v1/stock-alerts", json={
        "variant_id": str(in_stock.id), "contact": "a@b.co", "consent": True})
    assert res.status_code == 422
    _, hidden = await _product(db_session, segments, stock=0, published=False)
    res = await client.post("/api/v1/stock-alerts", json={
        "variant_id": str(hidden.id), "contact": "a@b.co", "consent": True})
    assert res.status_code == 404


async def test_too_many_requests_from_one_address_are_refused(client, db_session, segments):
    _, variant = await _product(db_session, segments, stock=0)
    codes = [
        (await client.post("/api/v1/stock-alerts", json={
            "variant_id": str(variant.id), "contact": f"u{i}@example.com", "consent": True})).status_code
        for i in range(stock_alerts_api.RATE_LIMIT + 1)
    ]
    assert codes[:-1] == [200] * stock_alerts_api.RATE_LIMIT and codes[-1] == 429


async def test_a_restock_sends_once_and_closes_the_alert(client, db_session, segments):
    product, variant = await _product(db_session, segments, stock=0)
    name, variant_id = product.name, variant.id
    email, phone = f"r{uuid.uuid4().hex[:8]}@example.com", "905329876543"
    for contact in (email, "05329876543"):
        await client.post("/api/v1/stock-alerts", json={
            "variant_id": str(variant.id), "contact": contact, "consent": True})

    # The product sheet / stock list write: 0 → 5, then the commit starts the send.
    await product_blueprint.sync_stock(db_session, variant, SheetStock(quantity=5))
    await db_session.commit()
    await stock_alerts.drain()

    logs = await _logs(db_session, email, phone)
    assert sorted(log.channel for log in logs) == ["email", "sms"]
    assert [log.subject for log in logs if log.channel == "email"] == [f"Yeniden stokta: {name}"]
    alerts = (await db_session.scalars(select(StockAlert).where(StockAlert.variant_id == variant_id))).all()
    assert all(a.notified_at is not None for a in alerts)

    # Sold out and back again: nothing pending, nothing sent.
    variant = await db_session.get(ProductVariant, variant_id)
    await product_blueprint.sync_stock(db_session, variant, SheetStock(quantity=0))
    await db_session.commit()
    await product_blueprint.sync_stock(db_session, variant, SheetStock(quantity=2))
    await db_session.commit()
    await stock_alerts.drain()
    assert len(await _logs(db_session, email, phone)) == 2


async def test_a_raise_that_was_already_in_stock_sends_nothing(db_session, segments):
    _, variant = await _product(db_session, segments, stock=0)
    db_session.add(StockAlert(variant_id=variant.id, product_id=variant.product_id, email="still-out@example.com",
                              consent=True, consent_at=datetime.now(timezone.utc)))
    await db_session.commit()
    # A rise from 0 is a restock — but a write of 0 → 0 is not.
    await product_blueprint.sync_stock(db_session, variant, SheetStock(quantity=0))
    await db_session.commit()
    await stock_alerts.drain()
    assert await _logs(db_session, "still-out@example.com") == []


async def test_the_scheduled_job_catches_what_no_hook_saw(db_session, segments):
    _, variant = await _product(db_session, segments, stock=0)
    db_session.add(StockAlert(variant_id=variant.id, product_id=variant.product_id, phone="905551112233",
                              consent=True, consent_at=datetime.now(timezone.utc), locale="tr"))
    await db_session.commit()
    # A write path without the hook (a direct row update).
    row = await db_session.scalar(select(Inventory).where(Inventory.variant_id == variant.id))
    row.quantity = 4
    await db_session.commit()
    await stock_alerts.drain()
    assert await _logs(db_session, "905551112233") == []

    assert await stock_alerts.notify_back_in_stock(_factory(db_session)) == 1
    assert await stock_alerts.notify_back_in_stock(_factory(db_session)) == 0
    assert len(await _logs(db_session, "905551112233")) == 1


async def test_the_message_is_the_product_and_its_address_only():
    at = datetime(2026, 12, 7, 11, 32, tzinfo=timezone.utc)  # 14:32 Istanbul
    subject, text = stock_alerts.message("Caos Cam Lüle Seti", "https://www.nargilemalzemesi.com/caos", "tr", at)
    assert subject == "Yeniden stokta: Caos Cam Lüle Seti"
    assert text == ("Nargile Malzemesi: Haber vermemizi istediğiniz Caos Cam Lüle Seti 07.12.2026 14:32 itibarıyla "
                    "yeniden stokta: https://www.nargilemalzemesi.com/caos")
    # Two notices for the same product never read word for word the same
    # (Netgsm drops a repeat to the same number: report status 13).
    later = stock_alerts.message("Caos Cam Lüle Seti", "https://www.nargilemalzemesi.com/caos", "tr",
                                 at.replace(minute=47))[1]
    assert later != text
    assert "https://www.nargilemalzemesi.com/caos" in stock_alerts.message("X", "https://www.nargilemalzemesi.com/caos", "en")[1]


def test_parse_contact():
    assert stock_alerts.parse_contact("Ali@Example.COM") == ("ali@example.com", None)
    assert stock_alerts.parse_contact("+90 532 123 45 67") == (None, "905321234567")
    for bad in ("", "  ", "ali@", "12345"):
        with pytest.raises(stock_alerts.AlertError):
            stock_alerts.parse_contact(bad)


def test_a_crossing_of_zero_either_way_drops_the_storefront_cache():
    class Db:
        info: dict = {}
        bind = object()

    db = Db()
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    stock_alerts.note_stock_change(db, a, 1, 0)  # the last one sold
    stock_alerts.note_stock_change(db, b, 0, 3)  # back in stock
    stock_alerts.note_stock_change(db, c, 5, 2)  # still in stock: nothing
    assert db.info["stock_alert_crossed"] == {a, b}
    assert db.info["stock_alert_restocked"] == {b}


async def test_the_cache_is_dropped_before_the_notice_goes(db_session, segments, monkeypatch):
    calls: list[str] = []

    async def fake_refresh():
        calls.append("refresh")

    real_notify = stock_alerts.notify_back_in_stock

    async def spy_notify(factory, variant_ids=None):
        calls.append("notify")
        return await real_notify(factory, variant_ids)

    monkeypatch.setattr(stock_alerts.storefront_cache, "refresh_now", fake_refresh)
    monkeypatch.setattr(stock_alerts, "notify_back_in_stock", spy_notify)
    _, variant = await _product(db_session, segments, stock=0)
    db_session.add(StockAlert(variant_id=variant.id, product_id=variant.product_id, phone="905551110000",
                              consent=True, consent_at=datetime.now(timezone.utc)))
    await db_session.commit()
    await product_blueprint.sync_stock(db_session, variant, SheetStock(quantity=1))
    await db_session.commit()
    await stock_alerts.drain()
    assert calls == ["refresh", "notify"]

    # Sold out again: the cache is dropped, nobody is written to.
    calls.clear()
    variant = await db_session.get(ProductVariant, variant.id)
    await product_blueprint.sync_stock(db_session, variant, SheetStock(quantity=0))
    await db_session.commit()
    await stock_alerts.drain()
    assert calls == ["refresh"]


async def test_sign_up_again_after_a_notice_and_hear_again(client, db_session, segments):
    """The MR.02-02 cycle: 0 → sign-up → 1 (notice) → 0 → the same number signs
    up again → 1 (a second notice, worded differently from the first)."""
    product, variant = await _product(db_session, segments, stock=0)
    variant_id, phone = variant.id, "905453950000"

    async def sign_up():
        r = await client.post("/api/v1/stock-alerts", json={
            "variant_id": str(variant_id), "contact": "0545 395 00 00", "consent": True})
        assert r.status_code == 200, r.text

    async def set_stock(quantity: int):
        v = await db_session.get(ProductVariant, variant_id)
        await product_blueprint.sync_stock(db_session, v, SheetStock(quantity=quantity))
        await db_session.commit()
        await stock_alerts.drain()

    await sign_up()
    await sign_up()  # a double tap: still one pending alert
    await set_stock(1)
    first = await _logs(db_session, phone)
    assert len(first) == 1

    await set_stock(0)
    await sign_up()  # the earlier alert is closed: this is a new, pending one
    pending = (await db_session.scalars(select(StockAlert).where(
        StockAlert.variant_id == variant_id, StockAlert.notified_at.is_(None)))).all()
    assert len(pending) == 1
    await set_stock(1)
    logs = await _logs(db_session, phone)
    assert len(logs) == 2
    alerts = (await db_session.scalars(select(StockAlert).where(StockAlert.variant_id == variant_id))).all()
    assert len(alerts) == 2 and all(a.notified_at is not None for a in alerts)


def test_only_a_rise_from_nothing_is_noted():
    class Db:
        info: dict = {}  # noqa: RUF012
        bind = object()

    db = Db()
    vid = uuid.uuid4()
    stock_alerts.note_stock_change(db, vid, 3, 9)
    stock_alerts.note_stock_change(db, vid, 0, 0)
    assert "stock_alert_restocked" not in db.info
    stock_alerts.note_stock_change(db, vid, -2, 1)
    stock_alerts.note_stock_change(db, vid, None, 4)
    assert db.info["stock_alert_restocked"] == {vid}
