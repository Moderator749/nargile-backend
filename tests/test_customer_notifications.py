"""In-site notifications ("Bildirimler"): group isolation, read tracking, the
panel's publish flow, and the automatic price-drop / back-in-stock triggers
with their anti-spam rules."""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, update

from app.models.catalog import Inventory, Product, ProductVariant, VariantPrice, WarehouseType
from app.models.customer_notification import CustomerNotification, NotificationWatch
from app.models.settings import ShopSetting
from app.models.user import SegmentType, User, UserRole
from app.services import customer_notifications as svc
from tests.conftest import auth_header

NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
async def clean(db_session):
    async def wipe():
        await db_session.execute(delete(CustomerNotification))
        await db_session.execute(delete(ShopSetting).where(ShopSetting.key.in_([svc.MODE_KEY, svc.MIN_DROP_KEY])))
        await db_session.commit()

    await wipe()
    yield
    await wipe()


async def _user(db, segments, code: SegmentType | None, role=UserRole.CUSTOMER) -> User:
    user = User(
        email=f"n-{uuid.uuid4().hex[:8]}@test.com",
        hashed_password="x",
        role=role,
        segment_id=segments[code].id if code else None,
        is_active=True,
        is_verified=True,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _note(db, groups, *, status="published", published=NOW - timedelta(hours=1), expires=None, product_id=None, title=None):
    n = CustomerNotification(
        title=title or f"Bildirim {'/'.join(groups)}",
        body="",
        category="announcement",
        target_groups=groups,
        status=status,
        source="manual",
        published_at=published if status == "published" else None,
        expires_at=expires if expires is not None else (published + timedelta(days=30) if status == "published" else None),
        product_id=product_id,
    )
    db.add(n)
    await db.commit()
    await db.refresh(n)
    return n


async def _product(db, segments, prices: dict[SegmentType, str], qty: int = 10):
    suffix = uuid.uuid4().hex[:6]
    product = Product(base_code=f"NTF-{suffix}", name=f"Bildirim Ürünü {suffix}", tags=[])
    db.add(product)
    await db.flush()
    variant = ProductVariant(product_id=product.id, sku=f"NTF-{suffix}")
    db.add(variant)
    await db.flush()
    for code, price in prices.items():
        db.add(VariantPrice(
            variant_id=variant.id, segment_id=segments[code].id, currency="TRY",
            price_excl_tax=Decimal(price) / Decimal("1.2"), price_incl_tax=Decimal(price), vat_rate=Decimal("20"),
        ))
    db.add(Inventory(variant_id=variant.id, warehouse_type=WarehouseType.RETAIL_STOCK, quantity=qty))
    await db.commit()
    await db.refresh(product)
    return product, variant


async def _set_price(db, segments, variant, code: SegmentType, price: str):
    await db.execute(
        update(VariantPrice)
        .where(VariantPrice.variant_id == variant.id, VariantPrice.segment_id == segments[code].id)
        .values(price_incl_tax=Decimal(price), price_excl_tax=Decimal(price) / Decimal("1.2"))
    )
    await db.commit()


async def _set_stock(db, variant, qty: int):
    await db.execute(update(Inventory).where(Inventory.variant_id == variant.id).values(quantity=qty))
    await db.commit()


async def _autos(db, product):
    return (
        await db.scalars(
            select(CustomerNotification)
            .where(CustomerNotification.product_id == product.id)
            .order_by(CustomerNotification.id)
            .execution_options(populate_existing=True)
        )
    ).all()


# ── Group isolation ───────────────────────────────────────────────────────────


async def test_each_group_sees_only_its_own_and_everyones(client, db_session, segments):
    retail = await _note(db_session, ["RETAIL"])
    cafe = await _note(db_session, ["CAFE"])
    wholesale = await _note(db_session, ["WHOLESALE"])
    everyone = await _note(db_session, ["ALL"])
    both = await _note(db_session, ["CAFE", "WHOLESALE"])

    seen = {}
    for code in (SegmentType.RETAIL, SegmentType.CAFE, SegmentType.WHOLESALE, None):
        user = await _user(db_session, segments, code)
        data = (await client.get("/api/v1/notifications", headers=auth_header(user))).json()
        seen[code] = {i["id"] for i in data["items"]}
        count = (await client.get("/api/v1/notifications/unread-count", headers=auth_header(user))).json()["unread"]
        assert count == len(seen[code]) == data["unread"]

    assert seen[SegmentType.RETAIL] == {retail.id, everyone.id}
    assert seen[None] == {retail.id, everyone.id}  # no segment = Perakende
    assert seen[SegmentType.CAFE] == {cafe.id, everyone.id, both.id}
    assert seen[SegmentType.WHOLESALE] == {wholesale.id, everyone.id, both.id}


async def test_a_retail_customer_cannot_reach_a_wholesale_notification_by_id(client, db_session, segments):
    wholesale = await _note(db_session, ["WHOLESALE"])
    cafe = await _note(db_session, ["CAFE"])
    user = await _user(db_session, segments, SegmentType.RETAIL)
    for n in (wholesale, cafe):
        r = await client.post(f"/api/v1/notifications/{n.id}/read", headers=auth_header(user))
        assert r.status_code == 404
    await client.post("/api/v1/notifications/read-all", headers=auth_header(user))
    # Read-all marked nothing it could not see: the Kafe customer's is still unread for them,
    # and the retail customer has no read rows on either.
    cafe_user = await _user(db_session, segments, SegmentType.CAFE)
    assert (await client.get("/api/v1/notifications/unread-count", headers=auth_header(cafe_user))).json()["unread"] == 1
    # Nor can the admin endpoints be reached.
    assert (await client.get("/api/v1/admin/notifications", headers=auth_header(user))).status_code == 403


async def test_drafts_expired_old_archived_and_hidden_products_are_not_shown(client, db_session, segments):
    await _note(db_session, ["ALL"], status="draft")
    await _note(db_session, ["ALL"], status="archived")
    await _note(db_session, ["ALL"], expires=NOW - timedelta(minutes=1))
    await _note(db_session, ["ALL"], published=NOW - timedelta(days=31), expires=NOW + timedelta(days=5))
    await _note(db_session, ["ALL"], published=NOW + timedelta(hours=2))
    product, _ = await _product(db_session, segments, {SegmentType.RETAIL: "100"})
    product.is_published = False
    await db_session.commit()
    await _note(db_session, ["ALL"], product_id=product.id)
    live = await _note(db_session, ["ALL"])

    user = await _user(db_session, segments, SegmentType.RETAIL)
    data = (await client.get("/api/v1/notifications", headers=auth_header(user))).json()
    assert [i["id"] for i in data["items"]] == [live.id]


async def test_guests_have_no_notifications(client):
    assert (await client.get("/api/v1/notifications/unread-count")).status_code in (401, 403)
    assert (await client.get("/api/v1/notifications")).status_code in (401, 403)


# ── Read tracking ─────────────────────────────────────────────────────────────


async def test_read_one_then_all_and_unread_come_first(client, db_session, segments):
    older = await _note(db_session, ["ALL"], published=NOW - timedelta(hours=5), title="Eski")
    newer = await _note(db_session, ["ALL"], published=NOW - timedelta(hours=1), title="Yeni")
    user = await _user(db_session, segments, SegmentType.RETAIL)
    h = auth_header(user)

    r = await client.post(f"/api/v1/notifications/{newer.id}/read", headers=h)
    assert r.status_code == 200 and r.json()["unread"] == 1
    # Twice is harmless.
    assert (await client.post(f"/api/v1/notifications/{newer.id}/read", headers=h)).json()["unread"] == 1
    items = (await client.get("/api/v1/notifications", headers=h)).json()["items"]
    assert [i["id"] for i in items] == [older.id, newer.id]  # the unread one first
    assert items[0]["read_at"] is None and items[1]["read_at"] is not None

    assert (await client.post("/api/v1/notifications/read-all", headers=h)).json()["unread"] == 0
    assert (await client.get("/api/v1/notifications/unread-count", headers=h)).json()["unread"] == 0
    # Another customer's reads are their own.
    other = await _user(db_session, segments, SegmentType.RETAIL)
    assert (await client.get("/api/v1/notifications/unread-count", headers=auth_header(other))).json()["unread"] == 2


# ── Panel ─────────────────────────────────────────────────────────────────────


async def test_admin_writes_publishes_counts_reads_and_takes_down(client, db_session, segments, admin_user):
    h = auth_header(admin_user)
    product, _ = await _product(db_session, segments, {SegmentType.CAFE: "1850"})
    body = {
        "title": "Kafelere özel fiyat",
        "body": "Bu hafta kafelere özel.",
        "category": "vip_offer",
        "target_groups": ["cafe"],
        "product_id": str(product.id),
        "old_price": "1850",
        "new_price": "1690",
        "valid_days": 7,
    }
    draft = await client.post("/api/v1/admin/notifications", headers=h, json=body)
    assert draft.status_code == 201, draft.text
    d = draft.json()
    assert (d["status"], d["source"], d["target_groups"]) == ("draft", "manual", ["CAFE"])
    assert d["cta_url"] == f"/product/{product.slug}" and d["cta_label"] == "Ürüne Git"

    cafe = await _user(db_session, segments, SegmentType.CAFE)
    assert (await client.get("/api/v1/notifications/unread-count", headers=auth_header(cafe))).json()["unread"] == 0

    pub = await client.post("/api/v1/admin/notifications/publish", headers=h, json={"ids": [d["id"]]})
    p = pub.json()["items"][0]
    assert p["status"] == "published"
    published, expires = datetime.fromisoformat(p["published_at"]), datetime.fromisoformat(p["expires_at"])
    assert timedelta(days=6, hours=23) < expires - published <= timedelta(days=7)

    await client.post(f"/api/v1/notifications/{d['id']}/read", headers=auth_header(cafe))
    listed = (await client.get("/api/v1/admin/notifications?view=published", headers=h)).json()
    assert listed["items"][0]["read_count"] == 1 and listed["items"][0]["product_name"] == product.name

    await client.post("/api/v1/admin/notifications/archive", headers=h, json={"ids": [d["id"]]})
    assert (await client.get("/api/v1/notifications", headers=auth_header(cafe))).json()["items"] == []


async def test_publishing_at_once_and_the_forms_rules(client, db_session, segments, admin_user):
    h = auth_header(admin_user)
    ok = await client.post(
        "/api/v1/admin/notifications?publish=true", headers=h,
        json={"title": "Duyuru", "category": "announcement", "target_groups": ["ALL", "CAFE"], "cta_url": "/catalog/kozlukler"},
    )
    assert ok.status_code == 201 and ok.json()["status"] == "published" and ok.json()["target_groups"] == ["ALL"]
    for bad in (
        {"target_groups": ["VIP"]},
        {"target_groups": []},
        {"old_price": "100", "new_price": "120"},
        {"old_price": "100"},
        {"cta_url": "javascript:alert(1)"},
        {"category": "spam"},
    ):
        r = await client.post(
            "/api/v1/admin/notifications", headers=h,
            json={"title": "Bir", "category": "announcement", "target_groups": ["ALL"], **bad},
        )
        assert r.status_code == 422, bad


async def test_rejecting_a_manual_draft_deletes_it(client, db_session, admin_user):
    h = auth_header(admin_user)
    d = (await client.post("/api/v1/admin/notifications", headers=h, json={"title": "Taslak", "category": "announcement", "target_groups": ["ALL"]})).json()
    await client.post("/api/v1/admin/notifications/reject", headers=h, json={"ids": [d["id"]]})
    assert await db_session.get(CustomerNotification, d["id"]) is None


async def test_settings_round_trip_and_bounds(client, admin_user):
    h = auth_header(admin_user)
    assert (await client.get("/api/v1/admin/notifications/settings", headers=h)).json() == {"mode": "queue", "min_drop_pct": "5"}
    saved = await client.put("/api/v1/admin/notifications/settings", headers=h, json={"mode": "publish", "min_drop_pct": "7.5"})
    assert saved.json() == {"mode": "publish", "min_drop_pct": "7.5"}
    assert (await client.put("/api/v1/admin/notifications/settings", headers=h, json={"mode": "x", "min_drop_pct": "5"})).status_code == 422
    assert (await client.put("/api/v1/admin/notifications/settings", headers=h, json={"mode": "queue", "min_drop_pct": "0"})).status_code == 422


# ── Automatic triggers ────────────────────────────────────────────────────────


async def test_a_price_drop_over_the_threshold_queues_one_draft_per_group(client, db_session, segments, admin_user):
    product, variant = await _product(
        db_session, segments, {SegmentType.RETAIL: "1850", SegmentType.CAFE: "1500", SegmentType.WHOLESALE: "1400"}
    )
    first = await svc.scan(db_session, [product.id])
    assert first["created"] == 0  # first sight: remembered only
    assert await db_session.get(NotificationWatch, product.id) is not None

    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "1690")  # −8.6 %
    await _set_price(db_session, segments, variant, SegmentType.CAFE, "1450")  # −3.3 %: under 5 %
    await _set_price(db_session, segments, variant, SegmentType.WHOLESALE, "1500")  # a rise
    assert (await svc.scan(db_session, [product.id]))["created"] == 1

    [n] = await _autos(db_session, product)
    assert (n.status, n.source, n.category, n.target_groups) == ("draft", "auto_price_drop", "price_drop", ["RETAIL"])
    assert (n.old_price, n.new_price) == (Decimal("1850.00"), Decimal("1690.00"))
    assert "1.850 ₺" in n.body and "1.690 ₺" in n.body and n.cta_url == f"/product/{product.slug}"

    # Waiting in the queue: no customer sees it, the panel counts it.
    retail = await _user(db_session, segments, SegmentType.RETAIL)
    assert (await client.get("/api/v1/notifications/unread-count", headers=auth_header(retail))).json()["unread"] == 0
    h = auth_header(admin_user)
    assert (await client.get("/api/v1/admin/notifications/counts", headers=h)).json()["pending"] == 1
    pending = (await client.get("/api/v1/admin/notifications?view=pending", headers=h)).json()
    assert [i["id"] for i in pending["items"]] == [n.id]

    # Approved: the retail customer sees it, the wholesale one never does.
    await client.post("/api/v1/admin/notifications/publish", headers=h, json={"ids": [n.id]})
    assert (await client.get("/api/v1/notifications/unread-count", headers=auth_header(retail))).json()["unread"] == 1
    wholesale = await _user(db_session, segments, SegmentType.WHOLESALE)
    assert (await client.get("/api/v1/notifications", headers=auth_header(wholesale))).json()["items"] == []


async def test_price_rises_never_notify(db_session, segments):
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "1000"})
    await svc.scan(db_session, [product.id])
    for price in ("1100", "1300", "2000"):
        await _set_price(db_session, segments, variant, SegmentType.RETAIL, price)
        await svc.scan(db_session, [product.id])
    assert await _autos(db_session, product) == []
    # The rise was remembered: a fall back to 1900 is measured from 2000 (−5 %).
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "1900")
    await svc.scan(db_session, [product.id])
    [n] = await _autos(db_session, product)
    assert (n.old_price, n.new_price) == (Decimal("2000.00"), Decimal("1900.00"))


async def test_groups_falling_by_the_same_amounts_share_one_notification(db_session, segments):
    product, variant = await _product(db_session, segments, {SegmentType.CAFE: "500", SegmentType.WHOLESALE: "500"})
    await svc.scan(db_session, [product.id])
    for code in (SegmentType.CAFE, SegmentType.WHOLESALE):
        await _set_price(db_session, segments, variant, code, "400")
    await svc.scan(db_session, [product.id])
    [n] = await _autos(db_session, product)
    assert n.target_groups == ["CAFE", "WHOLESALE"]


async def test_within_24_hours_a_second_drop_updates_the_waiting_draft(db_session, segments):
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "1000"})
    await svc.scan(db_session, [product.id])
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "900")
    await svc.scan(db_session, [product.id])
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "800")
    result = await svc.scan(db_session, [product.id])
    assert (result["created"], result["updated"]) == (0, 1)
    [n] = await _autos(db_session, product)
    assert (n.old_price, n.new_price, n.status) == (Decimal("1000.00"), Decimal("800.00"), "draft")


async def test_once_out_or_turned_down_nothing_more_for_24_hours(client, db_session, segments, admin_user):
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "1000"})
    await svc.scan(db_session, [product.id])
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "900")
    await svc.scan(db_session, [product.id])
    [n] = await _autos(db_session, product)
    await client.post("/api/v1/admin/notifications/reject", headers=auth_header(admin_user), json={"ids": [n.id]})

    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "800")
    assert (await svc.scan(db_session, [product.id]))["created"] == 0
    [n] = await _autos(db_session, product)
    assert (n.status, n.rejected) == ("archived", True)

    # A day later, a new drop is news again.
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "700")
    assert (await svc.scan(db_session, [product.id], now=NOW + timedelta(hours=25)))["created"] == 1


async def test_publish_mode_puts_it_live_at_once(client, db_session, segments, admin_user):
    await client.put(
        "/api/v1/admin/notifications/settings", headers=auth_header(admin_user), json={"mode": "publish", "min_drop_pct": "10"}
    )
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "1000"})
    await svc.scan(db_session, [product.id])
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "920")  # −8 %: under the 10 % now set
    await svc.scan(db_session, [product.id])
    assert await _autos(db_session, product) == []
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "800")  # −13 % from 920
    await svc.scan(db_session, [product.id])
    [n] = await _autos(db_session, product)
    assert n.status == "published" and n.expires_at - n.published_at == timedelta(days=30)
    retail = await _user(db_session, segments, SegmentType.RETAIL)
    assert (await client.get("/api/v1/notifications/unread-count", headers=auth_header(retail))).json()["unread"] == 1


async def test_back_in_stock_for_everyone_once_a_day(db_session, segments):
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "100"}, qty=0)
    await svc.scan(db_session, [product.id])
    await _set_stock(db_session, variant, 5)
    assert (await svc.scan(db_session, [product.id]))["created"] == 1
    [n] = await _autos(db_session, product)
    assert (n.category, n.source, n.target_groups, n.status) == ("back_in_stock", "auto_back_in_stock", ["ALL"], "draft")
    # Sold out and back again the same day: no second one.
    await _set_stock(db_session, variant, 0)
    await svc.scan(db_session, [product.id])
    await _set_stock(db_session, variant, 3)
    assert (await svc.scan(db_session, [product.id]))["created"] == 0
    assert len(await _autos(db_session, product)) == 1


async def test_a_product_in_stock_from_the_start_is_not_news(db_session, segments):
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "100"}, qty=4)
    await svc.scan(db_session, [product.id])
    await _set_stock(db_session, variant, 9)
    await svc.scan(db_session, [product.id])
    assert await _autos(db_session, product) == []


async def test_the_scan_can_be_run_from_the_panel(client, admin_user, customer_user):
    r = await client.post("/api/v1/admin/notifications/scan", headers=auth_header(admin_user))
    assert r.status_code == 200 and r.json()["skipped"] is False
    assert (await client.post("/api/v1/admin/notifications/scan", headers=auth_header(customer_user))).status_code == 403


def test_turkish_lira_format():
    assert svc.tl(Decimal("1850")) == "1.850"
    assert svc.tl(Decimal("1690.50")) == "1.690,50"
    assert svc.tl(Decimal("15")) == "15"


async def test_a_bulk_repricing_waits_for_approval_even_in_publish_mode(client, db_session, segments, admin_user):
    await client.put(
        "/api/v1/admin/notifications/settings", headers=auth_header(admin_user), json={"mode": "publish", "min_drop_pct": "5"}
    )
    made = [await _product(db_session, segments, {SegmentType.RETAIL: "1000"}) for _ in range(svc.BULK_LIMIT + 1)]
    ids = [p.id for p, _ in made]
    await svc.scan(db_session, ids)
    for _, variant in made:
        await _set_price(db_session, segments, variant, SegmentType.RETAIL, "800")
    result = await svc.scan(db_session, ids)
    assert result["bulk"] is True and result["created"] == svc.BULK_LIMIT + 1
    statuses = set(
        (await db_session.scalars(select(CustomerNotification.status).where(CustomerNotification.product_id.in_(ids)))).all()
    )
    assert statuses == {"draft"}
