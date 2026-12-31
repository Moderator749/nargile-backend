"""In-site notifications ("Bildirimler"): group isolation, read tracking, the
panel's publish flow, and the automatic price-change / back-in-stock / new-product
triggers with their anti-spam rules."""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, text, update

from app.models.catalog import Category, Inventory, Product, ProductCategory, ProductVariant, VariantPrice, WarehouseType
from app.models.customer_notification import CustomerNotification, NotificationWatch
from app.models.settings import ShopSetting
from app.models.user import SegmentType, User, UserRole
from app.services import customer_notifications as svc
from app.services.exchange_rates import Rates, RatesUnavailable
from tests.conftest import auth_header

NOW = datetime.now(timezone.utc)
#: The threshold of before, which a shop may still have saved.
OLD_THRESHOLD = "notify_price_drop_min_pct"
RULES = "/api/v1/admin/access-rules"


RATES = {"rates": Rates(bulletin_date=date.today(), try_per_unit={"USD": Decimal("50"), "EUR": Decimal("55")})}


@pytest.fixture(autouse=True)
def fixed_rates(monkeypatch):
    """TCMB is never asked: the scan gets RATES["rates"] (None = unreachable)."""

    async def rates():
        if RATES["rates"] is None:
            raise RatesUnavailable("test: no rates")
        return RATES["rates"]

    monkeypatch.setattr(svc, "get_rates", rates)
    saved = RATES["rates"]
    yield RATES
    RATES["rates"] = saved


@pytest.fixture(autouse=True)
async def clean(db_session):
    async def wipe():
        await db_session.execute(delete(CustomerNotification))
        await db_session.execute(delete(ShopSetting).where(ShopSetting.key.in_([svc.MODE_KEY, OLD_THRESHOLD, svc.NEW_PRODUCTS_KEY])))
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


async def _product(db, segments, prices: dict[SegmentType, str], qty: int = 10, currency: str = "TRY"):
    suffix = uuid.uuid4().hex[:6]
    product = Product(base_code=f"NTF-{suffix}", name=f"Bildirim Ürünü {suffix}", tags=[])
    db.add(product)
    await db.flush()
    variant = ProductVariant(product_id=product.id, sku=f"NTF-{suffix}")
    db.add(variant)
    await db.flush()
    for code, price in prices.items():
        db.add(VariantPrice(
            variant_id=variant.id, segment_id=segments[code].id, currency=currency,
            price_excl_tax=(Decimal(price) / Decimal("1.2")).quantize(Decimal("0.01")), price_incl_tax=Decimal(price),
            vat_rate=Decimal("20"),
        ))
    db.add(Inventory(variant_id=variant.id, warehouse_type=WarehouseType.RETAIL_STOCK, quantity=qty))
    await db.commit()
    await db.refresh(product)
    return product, variant


async def _known(db, *products):
    """Products the shop has sold for a while: scanned once, and no longer new."""
    ids = [p.id for p in products]
    await svc.scan(db, ids)
    await db.execute(update(NotificationWatch).where(NotificationWatch.product_id.in_(ids)).values(unannounced=False))
    await db.execute(delete(CustomerNotification).where(CustomerNotification.product_id.in_(ids)))
    await db.commit()


async def _set_price(db, segments, variant, code: SegmentType, price: str):
    await db.execute(
        update(VariantPrice)
        .where(VariantPrice.variant_id == variant.id, VariantPrice.segment_id == segments[code].id)
        .values(price_incl_tax=Decimal(price), price_excl_tax=(Decimal(price) / Decimal("1.2")).quantize(Decimal("0.01")))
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


async def test_no_notification_about_a_product_hidden_from_the_viewer(client, db_session, segments, admin_user):
    """ "Grup Erişim Kısıtlamaları", for one account or a whole group: the
    product is in none of their lists, so it is not in this one either."""
    herbal = await _category(db_session, "Bitkisel Ürünler")
    child = Category(name="Alt", slug=f"alt-{uuid.uuid4().hex[:6]}", parent_id=herbal.id)
    db_session.add(child)
    await db_session.commit()
    product, _ = await _product(db_session, segments, ALL_PRICES)
    await _put_in(db_session, product, child)  # a subcategory goes with its parent
    hidden = await _note(db_session, ["ALL"], product_id=product.id, title="Bitkisel ürün")
    await _note(db_session, ["ALL"], title="Herkese")
    closed, other = await _user(db_session, segments, SegmentType.DEALER), await _user(db_session, segments, SegmentType.DEALER)
    cafe, admin = await _user(db_session, segments, SegmentType.CAFE), auth_header(admin_user)
    rules = {"category_ids": [herbal.id]}

    async def titles(user):
        r = await client.get("/api/v1/notifications", headers=auth_header(user))
        return sorted(i["title"] for i in r.json()["items"])

    async def count(user):
        return (await client.get("/api/v1/notifications/unread-count", headers=auth_header(user))).json()["unread"]

    both = ["Bitkisel ürün", "Herkese"]
    try:
        assert (await client.put(f"{RULES}/customers/{closed.id}", headers=admin, json=rules)).status_code == 200
        assert (await client.put(f"{RULES}/CAFE", headers=admin, json=rules)).status_code == 200
        for user in (closed, cafe):
            assert await titles(user) == ["Herkese"] and await count(user) == 1
            r = await client.post(f"/api/v1/notifications/{hidden.id}/read", headers=auth_header(user))
            assert r.status_code == 404
            await client.post("/api/v1/notifications/read-all", headers=auth_header(user))
        # Nobody else is touched: the same group's other account, the panel.
        assert await titles(other) == both and await count(other) == 2
        assert await titles(admin_user) == both
    finally:
        await client.put(f"{RULES}/customers/{closed.id}", headers=admin, json={})
        await client.put(f"{RULES}/CAFE", headers=admin, json={})
    # Opened again: it is there, and still unread.
    for user in (closed, cafe):
        assert await titles(user) == both and await count(user) == 1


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
    assert (await client.get("/api/v1/admin/notifications/settings", headers=h)).json() == {
        "mode": "queue", "min_drop_pct": "5", "new_products": True,
    }
    saved = await client.put("/api/v1/admin/notifications/settings", headers=h, json={"mode": "publish", "new_products": False})
    assert saved.json() == {"mode": "publish", "min_drop_pct": "5", "new_products": False}
    assert (await client.put("/api/v1/admin/notifications/settings", headers=h, json={"mode": "x"})).status_code == 422
    # A panel page from before the release still sends its threshold: saved without it.
    old = await client.put("/api/v1/admin/notifications/settings", headers=h, json={"mode": "queue", "min_drop_pct": "7.5"})
    assert old.status_code == 200 and old.json() == {"mode": "queue", "min_drop_pct": "5", "new_products": False}


async def test_a_threshold_saved_before_is_kept_but_not_read(client, db_session, segments, admin_user):
    db_session.add(ShopSetting(key=OLD_THRESHOLD, value="50"))
    await db_session.commit()
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "1000"})
    await _known(db_session, product)
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "999")
    assert (await svc.scan(db_session, [product.id]))["created"] == 1
    await _settings(client, admin_user, mode="publish")
    assert await db_session.scalar(select(ShopSetting.value).where(ShopSetting.key == OLD_THRESHOLD)) == "50"


# ── Automatic triggers ────────────────────────────────────────────────────────


async def test_every_price_change_queues_one_draft_per_group(client, db_session, segments, admin_user):
    product, variant = await _product(
        db_session, segments, {SegmentType.RETAIL: "1850", SegmentType.CAFE: "1500", SegmentType.WHOLESALE: "1400"}
    )
    await _known(db_session, product)
    assert await db_session.get(NotificationWatch, product.id) is not None

    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "1690")  # −8.6 %
    await _set_price(db_session, segments, variant, SegmentType.CAFE, "1499.99")  # one kuruş
    await _set_price(db_session, segments, variant, SegmentType.WHOLESALE, "1500")  # a rise
    assert (await svc.scan(db_session, [product.id]))["created"] == 3

    n, kurus, rise = sorted(await _autos(db_session, product), key=lambda n: svc.GROUPS.index(n.target_groups[0]))
    assert (kurus.category, kurus.target_groups, kurus.new_price) == ("price_drop", ["CAFE"], Decimal("1499.99"))
    assert (rise.status, rise.source, rise.category, rise.target_groups) == ("draft", "auto_price_rise", "price_rise", ["WHOLESALE"])
    assert (rise.old_price, rise.new_price) == (Decimal("1400.00"), Decimal("1500.00"))
    assert (n.status, n.source, n.category, n.target_groups) == ("draft", "auto_price_drop", "price_drop", ["RETAIL"])
    assert (n.old_price, n.new_price) == (Decimal("1850.00"), Decimal("1690.00"))
    assert "1.850 ₺" in n.body and "1.690 ₺" in n.body and n.cta_url == f"/product/{product.slug}"

    # Waiting in the queue: no customer sees it, the panel counts it.
    retail = await _user(db_session, segments, SegmentType.RETAIL)
    assert (await client.get("/api/v1/notifications/unread-count", headers=auth_header(retail))).json()["unread"] == 0
    h = auth_header(admin_user)
    assert (await client.get("/api/v1/admin/notifications/counts", headers=h)).json()["pending"] == 3
    pending = (await client.get("/api/v1/admin/notifications?view=pending", headers=h)).json()
    assert {i["id"] for i in pending["items"]} == {n.id, kurus.id, rise.id}

    # Approved: the retail customer sees it, the wholesale one never does.
    await client.post("/api/v1/admin/notifications/publish", headers=h, json={"ids": [n.id]})
    assert (await client.get("/api/v1/notifications/unread-count", headers=auth_header(retail))).json()["unread"] == 1
    wholesale = await _user(db_session, segments, SegmentType.WHOLESALE)
    assert (await client.get("/api/v1/notifications", headers=auth_header(wholesale))).json()["items"] == []


DISCOUNT_WORDS = ("indirim", "avantaj", "fırsat", "kampanya", "düştü", "discount", "off", "deal", "save", "reduced", "خصم", "انخفض", "عرض")


async def test_the_texts_in_three_languages(client, db_session, segments, admin_user):
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "1000", SegmentType.CAFE: "900"})
    product.name = "Deneme Lülesi"
    product.translations = {"en": {"name": "Test Bowl"}}  # no Arabic name yet: the Turkish one
    await db_session.commit()
    await _known(db_session, product)
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "1250.50")
    await _set_price(db_session, segments, variant, SegmentType.CAFE, "850")
    await svc.scan(db_session, [product.id])
    rise, drop = sorted(await _autos(db_session, product), key=lambda n: n.category, reverse=True)

    assert (rise.title, rise.body) == (
        "Fiyat güncellendi: Deneme Lülesi",
        "Deneme Lülesi Perakende fiyatı 1.000 ₺ iken 1.250,50 ₺ olarak güncellendi (KDV dahil).",
    )
    assert rise.translations["en"] == {
        "title": "Price updated: Test Bowl",
        "body": "The price of Test Bowl has been updated from 1.000,00 TL to 1.250,50 TL (VAT included).",
    }
    assert rise.translations["ar"]["title"] == "تم تحديث السعر: Deneme Lülesi"
    said = " ".join([rise.title, rise.body, *(v for t in rise.translations.values() for v in t.values())]).lower()
    assert not [w for w in DISCOUNT_WORDS if w in said]

    assert (drop.title, drop.body) == (
        "Fiyat düştü: Deneme Lülesi", "Deneme Lülesi Kafe fiyatı 900 ₺ yerine artık 850 ₺ (KDV dahil).",
    )
    assert drop.translations["en"]["body"] == "The price of Test Bowl is now 850,00 TL instead of 900,00 TL (VAT included)."
    assert "850,00 TL" in drop.translations["ar"]["body"] and "%" not in drop.body

    # The customer's answer carries them; one written before has none.
    h = auth_header(admin_user)
    await client.post("/api/v1/admin/notifications/publish", headers=h, json={"ids": [rise.id]})
    await _note(db_session, ["ALL"], title="Eski")
    retail = await _user(db_session, segments, SegmentType.RETAIL)
    seen = {i["title"]: i for i in (await client.get("/api/v1/notifications", headers=auth_header(retail))).json()["items"]}
    assert seen["Eski"]["translations"] is None
    assert seen[rise.title]["translations"]["en"]["title"] == "Price updated: Test Bowl"


async def test_an_edit_never_leaves_the_translations_saying_something_else(client, db_session, segments, admin_user):
    h = auth_header(admin_user)
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "1000"})
    await _known(db_session, product)
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "1100")
    await svc.scan(db_session, [product.id])
    [n] = await _autos(db_session, product)
    same = {
        "title": n.title, "body": n.body, "category": "price_rise", "target_groups": ["RETAIL"],
        "product_id": str(product.id), "old_price": "1000", "new_price": "1100",
    }

    async def put(**changes):
        return await client.put(f"/api/v1/admin/notifications/{n.id}", headers=h, json={**same, **changes})

    assert (await put(valid_days=10)).json()["translations"]["en"]["title"].startswith("Price updated")
    own = {"en": {"title": "Our words", "body": ""}}
    assert (await put(title="Kendi başlığımız", translations=own)).json()["translations"]["en"]["title"] == "Our words"
    assert (await put(title="Bir başka başlık")).json()["translations"] is None
    # A rise's prices go up, any other kind's go down.
    assert (await put(new_price="900")).status_code == 422
    assert (await put(category="price_drop")).status_code == 422


async def test_groups_falling_by_the_same_amounts_share_one_notification(db_session, segments):
    product, variant = await _product(db_session, segments, {SegmentType.CAFE: "500", SegmentType.WHOLESALE: "500"})
    await _known(db_session, product)
    for code in (SegmentType.CAFE, SegmentType.WHOLESALE):
        await _set_price(db_session, segments, variant, code, "400")
    await svc.scan(db_session, [product.id])
    [n] = await _autos(db_session, product)
    assert n.target_groups == ["CAFE", "WHOLESALE"]


async def test_within_24_hours_a_second_drop_updates_the_waiting_draft(db_session, segments):
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "1000"})
    await _known(db_session, product)
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "900")
    await svc.scan(db_session, [product.id])
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "800")
    result = await svc.scan(db_session, [product.id])
    assert (result["created"], result["updated"]) == (0, 1)
    [n] = await _autos(db_session, product)
    assert (n.old_price, n.new_price, n.status) == (Decimal("1000.00"), Decimal("800.00"), "draft")


async def test_a_waiting_draft_follows_the_price_whichever_way_it_goes(db_session, segments):
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "1000"})
    await _known(db_session, product)

    async def to(price, hours=0):
        await _set_price(db_session, segments, variant, SegmentType.RETAIL, price)
        await svc.scan(db_session, [product.id], now=NOW + timedelta(hours=hours))
        return [(n.category, n.source, n.old_price, n.new_price) for n in await _autos(db_session, product)]

    assert await to("900") == [("price_drop", "auto_price_drop", 1000, 900)]
    assert await to("950") == [("price_drop", "auto_price_drop", 1000, 950)]
    assert await to("1200") == [("price_rise", "auto_price_rise", 1000, 1200)]
    # Still waiting days later: the one draft, with today's price in it.
    assert await to("1300", hours=80) == [("price_rise", "auto_price_rise", 1000, 1300)]
    # Back where it was: there is nothing to say.
    assert await to("1000", hours=81) == []
    assert await to("1100", hours=82) == [("price_rise", "auto_price_rise", 1000, 1100)]


async def test_one_group_of_a_shared_draft_moving_on_leaves_it(db_session, segments):
    product, variant = await _product(db_session, segments, {SegmentType.CAFE: "500", SegmentType.WHOLESALE: "500"})
    await _known(db_session, product)
    for code in (SegmentType.CAFE, SegmentType.WHOLESALE):
        await _set_price(db_session, segments, variant, code, "400")
    await svc.scan(db_session, [product.id])
    await _set_price(db_session, segments, variant, SegmentType.CAFE, "600")
    await svc.scan(db_session, [product.id])
    got = {n.target_groups[0]: (n.target_groups, n.category, n.old_price, n.new_price) for n in await _autos(db_session, product)}
    assert got == {
        "WHOLESALE": (["WHOLESALE"], "price_drop", 500, 400),
        "CAFE": (["CAFE"], "price_rise", 500, 600),
    }


async def test_a_published_one_holds_back_its_own_kind_for_24_hours(client, db_session, segments, admin_user):
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "1000"})
    await _known(db_session, product)

    async def to(price, hours=0):
        await _set_price(db_session, segments, variant, SegmentType.RETAIL, price)
        await svc.scan(db_session, [product.id], now=NOW + timedelta(hours=hours))
        return [(n.category, n.status, n.old_price, n.new_price) for n in await _autos(db_session, product)]

    await to("900")
    [n] = await _autos(db_session, product)
    await client.post("/api/v1/admin/notifications/publish", headers=auth_header(admin_user), json={"ids": [n.id]})
    out = ("price_drop", "published", 1000, 900)
    assert await to("850") == [out]
    # The other way is another kind: what is out no longer holds, and a draft says so.
    assert await to("1100") == [out, ("price_rise", "draft", 850, 1100)]
    # It turns into a second drop of the same day: held back too.
    assert await to("800") == [out]
    assert await to("700", hours=25) == [out, ("price_drop", "draft", 800, 700)]


async def test_once_out_or_turned_down_nothing_more_for_24_hours(client, db_session, segments, admin_user):
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "1000"})
    await _known(db_session, product)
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


async def test_publish_mode_is_for_stock_a_price_change_still_waits(client, db_session, segments, admin_user):
    await _settings(client, admin_user, mode="publish")
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "1000"}, qty=0)
    await _known(db_session, product)
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "800")
    await _set_stock(db_session, variant, 4)
    await svc.scan(db_session, [product.id])
    assert sorted(await _news(db_session, product)) == [("back_in_stock", "published"), ("price_drop", "draft")]
    n = next(n for n in await _autos(db_session, product) if n.category == "back_in_stock")
    assert n.expires_at - n.published_at == timedelta(days=30)
    retail = await _user(db_session, segments, SegmentType.RETAIL)
    assert (await client.get("/api/v1/notifications/unread-count", headers=auth_header(retail))).json()["unread"] == 1


async def test_back_in_stock_for_everyone_once_a_day(db_session, segments):
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "100"}, qty=0)
    await _known(db_session, product)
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
    await _known(db_session, product)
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
    await _known(db_session, *[p for p, _ in made])
    for _, variant in made:
        await _set_price(db_session, segments, variant, SegmentType.RETAIL, "800")
    result = await svc.scan(db_session, ids)
    assert result["bulk"] is True and result["created"] == svc.BULK_LIMIT + 1
    statuses = set(
        (await db_session.scalars(select(CustomerNotification.status).where(CustomerNotification.product_id.in_(ids)))).all()
    )
    assert statuses == {"draft"}


# ── Foreign-currency prices (TCMB) ────────────────────────────────────────────


async def test_a_euro_price_drop_is_announced_in_tl_at_todays_rate(db_session, segments):
    # BS18's case: €2,60 → €2,45 (−5,8 %), retail whole lira at 55 TL/€.
    product, variant = await _product(
        db_session, segments, {SegmentType.RETAIL: "2.60", SegmentType.CAFE: "2.15"}, currency="EUR"
    )
    await _known(db_session, product)
    w = await db_session.get(NotificationWatch, product.id)
    assert w.prices["RETAIL"] == {"src": "2.60", "cur": "EUR", "tl": "143.00"}  # 2.60 × 55 = 143
    assert w.prices["CAFE"] == {"src": "2.15", "cur": "EUR", "tl": "118.25"}  # a business group keeps kuruş

    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "2.45")
    await _set_price(db_session, segments, variant, SegmentType.CAFE, "2.00")
    assert (await svc.scan(db_session, [product.id]))["created"] == 2
    by_group = {n.target_groups[0]: n for n in await _autos(db_session, product)}
    assert (by_group["RETAIL"].old_price, by_group["RETAIL"].new_price) == (Decimal("143.00"), Decimal("135.00"))
    assert (by_group["CAFE"].old_price, by_group["CAFE"].new_price) == (Decimal("118.25"), Decimal("110.00"))
    assert "143 ₺" in by_group["RETAIL"].body and "135 ₺" in by_group["RETAIL"].body


async def test_a_dollar_price_drop_too(db_session, segments):
    product, variant = await _product(db_session, segments, {SegmentType.WHOLESALE: "10.00"}, currency="USD")
    await _known(db_session, product)
    await _set_price(db_session, segments, variant, SegmentType.WHOLESALE, "9.00")
    await svc.scan(db_session, [product.id])
    [n] = await _autos(db_session, product)
    assert (n.target_groups, n.old_price, n.new_price) == (["WHOLESALE"], Decimal("500.00"), Decimal("450.00"))


async def test_the_exchange_rate_alone_never_makes_a_price_drop(db_session, segments, fixed_rates):
    product, _ = await _product(db_session, segments, {SegmentType.RETAIL: "10.00"}, currency="EUR")
    await _known(db_session, product)
    # The lira strengthens 20 %: the TL price falls 550 → 440, the euro price is the same.
    fixed_rates["rates"] = Rates(bulletin_date=date.today(), try_per_unit={"USD": Decimal("40"), "EUR": Decimal("44")})
    await svc.scan(db_session, [product.id])
    assert await _autos(db_session, product) == []
    w = await db_session.get(NotificationWatch, product.id)
    await db_session.refresh(w)
    assert w.prices["RETAIL"] == {"src": "10.00", "cur": "EUR", "tl": "440.00"}  # remembered at the new rate


async def test_a_waiting_foreign_draft_is_not_moved_by_the_rate(db_session, segments, fixed_rates):
    """€10 → €11 → €10 with a new bulletin in between: back where it began, in
    euros, whatever the lira says."""
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "10.00", SegmentType.CAFE: "10.00"}, currency="EUR")
    await _known(db_session, product)
    for code in (SegmentType.RETAIL, SegmentType.CAFE):
        await _set_price(db_session, segments, variant, code, "11.00")
    await svc.scan(db_session, [product.id])
    assert [(n.category, n.old_price, n.new_price) for n in await _autos(db_session, product)] == [("price_rise", 550, 605)]
    fixed_rates["rates"] = Rates(bulletin_date=date.today(), try_per_unit={"USD": Decimal("50"), "EUR": Decimal("55.37")})
    assert (await svc.scan(db_session, [product.id]))["updated"] == 0  # the rate alone
    for code in (SegmentType.RETAIL, SegmentType.CAFE):
        await _set_price(db_session, segments, variant, code, "10.00")
    await svc.scan(db_session, [product.id])
    assert await _autos(db_session, product) == []


async def test_without_rates_foreign_products_are_skipped_and_their_watch_kept(db_session, segments, fixed_rates):
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "2.60"}, currency="EUR", qty=0)
    try_product, _ = await _product(db_session, segments, {SegmentType.RETAIL: "100"})
    await _known(db_session, product, try_product)
    before = dict((await db_session.get(NotificationWatch, product.id)).prices)

    fixed_rates["rates"] = None
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "2.00")
    await _set_stock(db_session, variant, 4)
    await svc.scan(db_session, [product.id, try_product.id])
    w = await db_session.get(NotificationWatch, product.id)
    await db_session.refresh(w)
    assert w.prices == before  # not compared, not overwritten
    # Stock needs no rate: back in stock is still noticed.
    assert [n.category for n in await _autos(db_session, product)] == ["back_in_stock"]

    # The rate is back: the drop is measured from the price kept all along.
    fixed_rates["rates"] = Rates(bulletin_date=date.today(), try_per_unit={"USD": Decimal("50"), "EUR": Decimal("55")})
    await svc.scan(db_session, [product.id])
    drop = [n for n in await _autos(db_session, product) if n.category == "price_drop"]
    assert [(n.old_price, n.new_price) for n in drop] == [(Decimal("143.00"), Decimal("110.00"))]


async def test_without_rates_a_new_foreign_product_is_not_first_seen_yet(db_session, segments, fixed_rates):
    fixed_rates["rates"] = None
    product, _ = await _product(db_session, segments, {SegmentType.RETAIL: "2.60"}, currency="EUR")
    await svc.scan(db_session, [product.id])
    assert await db_session.get(NotificationWatch, product.id) is None


async def test_a_try_only_scan_never_asks_for_rates(db_session, segments, monkeypatch):
    async def must_not_fetch():
        raise AssertionError("rates asked for TRY-only products")

    monkeypatch.setattr(svc, "get_rates", must_not_fetch)
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "100"})
    await _known(db_session, product)
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "90")
    assert (await svc.scan(db_session, [product.id]))["created"] == 1


async def test_a_change_of_currency_compares_the_tl_prices(db_session, segments):
    # Was €2.60 (143 TL); now typed in TRY at 120 → −16 % in TL.
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "2.60"}, currency="EUR")
    await _known(db_session, product)
    db_session.add(VariantPrice(
        variant_id=variant.id, segment_id=segments[SegmentType.RETAIL].id, currency="TRY",
        price_excl_tax=Decimal("100.00"), price_incl_tax=Decimal("120.00"), vat_rate=Decimal("20"),
    ))
    await db_session.commit()
    await svc.scan(db_session, [product.id])
    [n] = await _autos(db_session, product)
    assert (n.old_price, n.new_price) == (Decimal("143.00"), Decimal("120.00"))


async def test_a_watch_kept_in_the_first_format_still_compares(db_session, segments):
    product, variant = await _product(db_session, segments, {SegmentType.RETAIL: "145"})
    db_session.add(NotificationWatch(product_id=product.id, prices={"RETAIL": "145.00"}, in_stock=True))
    await db_session.commit()
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "137")
    await svc.scan(db_session, [product.id])
    [n] = await _autos(db_session, product)
    assert (n.old_price, n.new_price) == (Decimal("145.00"), Decimal("137.00"))


async def test_a_bulk_euro_repricing_is_held_for_approval(client, db_session, segments, admin_user):
    await client.put(
        "/api/v1/admin/notifications/settings", headers=auth_header(admin_user), json={"mode": "publish", "min_drop_pct": "5"}
    )
    made = [await _product(db_session, segments, {SegmentType.RETAIL: "2.60"}, currency="EUR") for _ in range(svc.BULK_LIMIT + 1)]
    ids = [p.id for p, _ in made]
    await _known(db_session, *[p for p, _ in made])
    for _, variant in made:
        await _set_price(db_session, segments, variant, SegmentType.RETAIL, "2.40")
    result = await svc.scan(db_session, ids)
    assert result["bulk"] is True
    statuses = set(
        (await db_session.scalars(select(CustomerNotification.status).where(CustomerNotification.product_id.in_(ids)))).all()
    )
    assert statuses == {"draft"}


# ── "Yeni Ürün" ───────────────────────────────────────────────────────────────

ALL_PRICES = {SegmentType.RETAIL: "1850", SegmentType.CAFE: "1500", SegmentType.WHOLESALE: "1400", SegmentType.DEALER: "1300"}


@pytest.fixture
async def shop(db_session, segments):
    """A shop the watch already knows: what comes onto the storefront now is new."""
    product, _ = await _product(db_session, segments, ALL_PRICES)
    db_session.add(NotificationWatch(product_id=product.id, prices={}, in_stock=True))
    await db_session.commit()


async def _category(db, name: str) -> Category:
    category = Category(name=name, slug=f"{name.lower().replace(' ', '-').replace('ü', 'u')}-{uuid.uuid4().hex[:6]}")
    db.add(category)
    await db.commit()
    return category


async def _put_in(db, product, category):
    product.category_id = category.id
    db.add(ProductCategory(product_id=product.id, category_id=category.id, position=0))
    await db.commit()


async def _watch(db, product) -> NotificationWatch:
    return await db.scalar(
        select(NotificationWatch).where(NotificationWatch.product_id == product.id).execution_options(populate_existing=True)
    )


async def _news(db, product) -> list[tuple[str, str]]:
    return [(n.category, n.status) for n in await _autos(db, product)]


async def _publish_product(db, product, on: bool):
    await db.execute(update(Product).where(Product.id == product.id).values(is_published=on))
    await db.commit()


async def _settings(client, admin, **changes):
    r = await client.put(
        "/api/v1/admin/notifications/settings", headers=auth_header(admin),
        json={"mode": "queue", "min_drop_pct": "5", **changes},
    )
    assert r.status_code == 200
    return r.json()


async def test_the_very_first_scan_finds_the_shop_as_it_is(db_session, segments):
    await db_session.execute(delete(NotificationWatch))
    await db_session.commit()
    stocked, _ = await _product(db_session, segments, ALL_PRICES)
    empty, variant = await _product(db_session, segments, ALL_PRICES, qty=0)
    assert (await svc.scan(db_session))["created"] == 0
    assert not (await _watch(db_session, stocked)).unannounced and not (await _watch(db_session, empty)).unannounced
    # It was sold out, not new: its stock is "Tekrar Stokta".
    await _set_stock(db_session, variant, 5)
    await svc.scan(db_session)
    assert await _news(db_session, empty) == [("back_in_stock", "draft")]
    assert await _news(db_session, stocked) == []


async def test_products_watched_before_this_rule_are_not_new(db_session, segments):
    # As the migration leaves them: a row of the old kind, the new column at its default.
    old, _ = await _product(db_session, segments, ALL_PRICES)
    sold_out, variant = await _product(db_session, segments, ALL_PRICES, qty=0)
    for product, in_stock in ((old, True), (sold_out, False)):
        await db_session.execute(
            text("INSERT INTO notification_watch (product_id, prices, in_stock) VALUES (:p, '{}'::jsonb, :s)"),
            {"p": product.id, "s": in_stock},
        )
    await db_session.commit()
    assert (await svc.scan(db_session, [old.id, sold_out.id]))["created"] == 0
    await _set_stock(db_session, variant, 3)
    await svc.scan(db_session, [old.id, sold_out.id])
    assert await _news(db_session, old) == []
    assert await _news(db_session, sold_out) == [("back_in_stock", "draft")]


@pytest.mark.parametrize("category", ["Bitkisel Ürünler", "Lüleler", None])
async def test_a_new_product_of_any_category_queues_one_draft(client, db_session, segments, admin_user, shop, category):
    product, _ = await _product(db_session, segments, ALL_PRICES)
    if category:
        await _put_in(db_session, product, await _category(db_session, category))
    assert (await svc.scan(db_session, [product.id]))["created"] == 1

    [n] = await _autos(db_session, product)
    assert (n.status, n.source, n.category, n.target_groups) == ("draft", "auto_new_product", "new_product", ["ALL"])
    assert n.title == f"Yeni ürün: {product.name}" and product.name in n.body
    assert n.cta_url == f"/product/{product.slug}" and n.valid_days == 30
    # No price, in figures or in words: each group sees its own on the page.
    assert (n.old_price, n.new_price) == (None, None)
    written = (n.title + n.body).replace(product.name, "")
    assert not any(c.isdigit() for c in written) and "₺" not in written and "TL" not in written and "fiyat" not in written.lower()

    # One, however often it is scanned.
    for _ in range(3):
        assert (await svc.scan(db_session, [product.id]))["created"] == 0
    assert len(await _autos(db_session, product)) == 1

    # In the approval queue; no customer sees it before "Onayla ve Yayınla", every group after.
    h = auth_header(admin_user)
    pending = (await client.get("/api/v1/admin/notifications?view=pending", headers=h)).json()
    assert [(i["id"], i["category"], i["product_name"]) for i in pending["items"]] == [(n.id, "new_product", product.name)]
    assert (await client.get("/api/v1/admin/notifications?view=drafts", headers=h)).json()["items"] == []
    customers = [await _user(db_session, segments, code) for code in (*SegmentType, None)]
    for user in customers:
        assert (await client.get("/api/v1/notifications", headers=auth_header(user))).json()["items"] == []
    await client.post("/api/v1/admin/notifications/publish", headers=h, json={"ids": [n.id]})
    for user in customers:
        [seen] = (await client.get("/api/v1/notifications", headers=auth_header(user))).json()["items"]
        assert (seen["category"], seen["cta_url"]) == ("new_product", f"/product/{product.slug}")


async def test_a_new_product_waits_for_approval_even_in_publish_mode(client, db_session, segments, admin_user, shop):
    await _settings(client, admin_user, mode="publish")
    product, _ = await _product(db_session, segments, ALL_PRICES)
    await svc.scan(db_session, [product.id])
    assert await _news(db_session, product) == [("new_product", "draft")]


@pytest.mark.parametrize("category", ["Bitkisel Ürünler", None])
async def test_the_first_stock_of_a_new_product_is_new_not_back(db_session, segments, shop, category):
    product, variant = await _product(db_session, segments, ALL_PRICES, qty=0)
    if category:
        await _put_in(db_session, product, await _category(db_session, category))
    assert (await svc.scan(db_session, [product.id]))["created"] == 0
    assert (await _watch(db_session, product)).unannounced
    await _set_stock(db_session, variant, 8)
    assert (await svc.scan(db_session, [product.id]))["created"] == 1
    assert await _news(db_session, product) == [("new_product", "draft")]
    assert not (await _watch(db_session, product)).unannounced

    # From then on it is a product like any other: sold out and back, days later.
    await _set_stock(db_session, variant, 0)
    await svc.scan(db_session, [product.id], now=NOW + timedelta(days=3))
    await _set_stock(db_session, variant, 4)
    await svc.scan(db_session, [product.id], now=NOW + timedelta(days=4))
    assert await _news(db_session, product) == [("new_product", "draft"), ("back_in_stock", "draft")]


async def test_a_new_product_without_a_price_waits_for_one(db_session, segments, shop):
    product, variant = await _product(db_session, segments, {})
    assert (await svc.scan(db_session, [product.id]))["created"] == 0
    db_session.add(VariantPrice(
        variant_id=variant.id, segment_id=segments[SegmentType.RETAIL].id, currency="TRY",
        price_excl_tax=Decimal("100.00"), price_incl_tax=Decimal("120.00"), vat_rate=Decimal("20"),
    ))
    await db_session.commit()
    assert (await svc.scan(db_session, [product.id]))["created"] == 1
    [n] = await _autos(db_session, product)
    # Only Perakende has a price for it: nobody else is told.
    assert (n.category, n.target_groups) == ("new_product", ["RETAIL"])


async def test_a_new_foreign_priced_product_waits_for_the_rate(db_session, segments, shop, fixed_rates):
    rates, fixed_rates["rates"] = fixed_rates["rates"], None
    product, _ = await _product(db_session, segments, {SegmentType.RETAIL: "2.60"}, currency="EUR")
    await svc.scan(db_session, [product.id])
    assert await _autos(db_session, product) == []
    fixed_rates["rates"] = rates
    await svc.scan(db_session, [product.id])
    assert await _news(db_session, product) == [("new_product", "draft")]


async def test_a_hidden_product_is_new_the_day_it_is_published(db_session, segments, shop):
    product, _ = await _product(db_session, segments, ALL_PRICES)
    await _publish_product(db_session, product, False)
    assert (await svc.scan(db_session))["created"] == 0
    assert await _watch(db_session, product) is None
    await _publish_product(db_session, product, True)
    await svc.scan(db_session)
    assert await _news(db_session, product) == [("new_product", "draft")]
    # Taken down and put back: known by now.
    await _publish_product(db_session, product, False)
    await svc.scan(db_session)
    await _publish_product(db_session, product, True)
    await svc.scan(db_session, now=NOW + timedelta(days=9))
    assert await _news(db_session, product) == [("new_product", "draft")]


async def test_the_new_product_switch(client, db_session, segments, admin_user, shop):
    assert (await _settings(client, admin_user, new_products=False))["new_products"] is False
    off, _ = await _product(db_session, segments, ALL_PRICES)
    off_empty, off_variant = await _product(db_session, segments, ALL_PRICES, qty=0)
    later, later_variant = await _product(db_session, segments, ALL_PRICES, qty=0)
    ids = [off.id, off_empty.id, later.id]
    assert (await svc.scan(db_session, ids))["created"] == 0
    # Its first stock while switched off: not "Tekrar Stokta" either.
    await _set_stock(db_session, off_variant, 5)
    assert (await svc.scan(db_session, ids))["created"] == 0

    # A page that does not know the switch saves the rest and leaves it alone.
    assert (await _settings(client, admin_user, mode="publish"))["new_products"] is False
    assert (await _settings(client, admin_user, new_products=True))["new_products"] is True

    # Switched on: nothing of the meantime is announced, what is not on sale yet will be.
    assert (await svc.scan(db_session, ids))["created"] == 0
    await _set_stock(db_session, later_variant, 2)
    fresh, _ = await _product(db_session, segments, ALL_PRICES)
    assert (await svc.scan(db_session, [*ids, fresh.id]))["created"] == 2
    assert [await _news(db_session, p) for p in (off, off_empty)] == [[], []]
    assert [await _news(db_session, p) for p in (later, fresh)] == [[("new_product", "draft")]] * 2


async def test_the_switch_leaves_the_other_triggers_alone(client, db_session, segments, admin_user):
    dropped, dropped_variant = await _product(db_session, segments, ALL_PRICES)
    back, back_variant = await _product(db_session, segments, ALL_PRICES, qty=0)
    await _known(db_session, dropped, back)
    await _settings(client, admin_user, new_products=False)
    await _set_price(db_session, segments, dropped_variant, SegmentType.RETAIL, "1500")
    await _set_stock(db_session, back_variant, 3)
    await svc.scan(db_session, [dropped.id, back.id])
    assert await _news(db_session, dropped) == [("price_drop", "draft")]
    assert await _news(db_session, back) == [("back_in_stock", "draft")]


async def test_a_new_product_stands_alone_for_24_hours(client, db_session, segments, admin_user, shop):
    product, variant = await _product(db_session, segments, ALL_PRICES)
    turned_down, other_variant = await _product(db_session, segments, ALL_PRICES)
    ids = [product.id, turned_down.id]
    await svc.scan(db_session, ids)
    [n] = await _autos(db_session, turned_down)
    await client.post("/api/v1/admin/notifications/reject", headers=auth_header(admin_user), json={"ids": [n.id]})

    # The price is corrected the same day: one draft stays one draft …
    for v in (variant, other_variant):
        await _set_price(db_session, segments, v, SegmentType.RETAIL, "1500")
    await svc.scan(db_session, ids)
    assert await _news(db_session, product) == [("new_product", "draft")]
    # … but one that was turned down holds nothing back, and never returns.
    assert await _news(db_session, turned_down) == [("new_product", "archived"), ("price_drop", "draft")]

    # The day after, a drop is news again, measured from the corrected price.
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "1200")
    await svc.scan(db_session, ids, now=NOW + timedelta(hours=25))
    [_, drop] = await _autos(db_session, product)
    assert (drop.category, drop.old_price, drop.new_price) == ("price_drop", Decimal("1500.00"), Decimal("1200.00"))


async def test_new_products_count_towards_the_bulk_limit(client, db_session, segments, admin_user, shop):
    await _settings(client, admin_user, mode="publish")
    known, variant = await _product(db_session, segments, {SegmentType.RETAIL: "1000"})
    await _known(db_session, known)
    made = [(await _product(db_session, segments, ALL_PRICES))[0] for _ in range(svc.BULK_LIMIT)]
    await _set_price(db_session, segments, variant, SegmentType.RETAIL, "800")
    result = await svc.scan(db_session, [known.id, *[p.id for p in made]])
    assert (result["bulk"], result["created"]) == (True, svc.BULK_LIMIT + 1)
    # The price drop of the same scan waits for approval with them.
    assert await _news(db_session, known) == [("price_drop", "draft")]


async def test_a_draft_is_edited_before_it_is_approved(client, db_session, segments, admin_user, shop):
    h = auth_header(admin_user)
    product, _ = await _product(db_session, segments, ALL_PRICES)
    await svc.scan(db_session, [product.id])
    [n] = await _autos(db_session, product)
    edited = await client.put(f"/api/v1/admin/notifications/{n.id}", headers=h, json={
        "title": "Kafelere yeni ürün", "body": "Kendi metnimiz.", "category": "new_product",
        "target_groups": ["CAFE", "WHOLESALE"], "product_id": str(product.id), "valid_days": 14,
    })
    assert edited.status_code == 200
    data = edited.json()
    assert (data["title"], data["body"], data["target_groups"]) == ("Kafelere yeni ürün", "Kendi metnimiz.", ["CAFE", "WHOLESALE"])
    # Still the automatic draft in the queue, still leading to the product.
    assert (data["status"], data["source"], data["cta_url"]) == ("draft", "auto_new_product", f"/product/{product.slug}")

    await client.post("/api/v1/admin/notifications/publish", headers=h, json={"ids": [n.id]})
    cafe, retail = [await _user(db_session, segments, c) for c in (SegmentType.CAFE, SegmentType.RETAIL)]
    [seen] = (await client.get("/api/v1/notifications", headers=auth_header(cafe))).json()["items"]
    assert seen["title"] == "Kafelere yeni ürün"
    assert (await client.get("/api/v1/notifications", headers=auth_header(retail))).json()["items"] == []


async def test_one_written_by_hand_is_not_repeated(client, db_session, segments, admin_user, shop):
    product, _ = await _product(db_session, segments, ALL_PRICES)
    r = await client.post("/api/v1/admin/notifications?publish=true", headers=auth_header(admin_user), json={
        "title": "Yeni geldi", "category": "new_product", "target_groups": ["ALL"], "product_id": str(product.id),
    })
    assert r.status_code == 201
    assert (await svc.scan(db_session, [product.id]))["created"] == 0
    assert await _news(db_session, product) == [("new_product", "published")]


async def test_herbal_products_take_part_in_the_other_triggers_too(db_session, segments):
    herbal = await _category(db_session, "Bitkisel Ürünler")
    dropped, dropped_variant = await _product(db_session, segments, ALL_PRICES)
    back, back_variant = await _product(db_session, segments, ALL_PRICES, qty=0)
    for product in (dropped, back):
        await _put_in(db_session, product, herbal)
    await _known(db_session, dropped, back)
    await _set_price(db_session, segments, dropped_variant, SegmentType.RETAIL, "1600")
    await _set_stock(db_session, back_variant, 6)
    await svc.scan(db_session, [dropped.id, back.id])
    assert await _news(db_session, dropped) == [("price_drop", "draft")]
    assert await _news(db_session, back) == [("back_in_stock", "draft")]
