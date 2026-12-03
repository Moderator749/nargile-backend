"""Raporlar, 2026-12-03: who sees them, Stoğu Biten Ürünler, En Çok İlgi Gören.

Covers:
- Every panel admin (Süper Yönetici with or without the Sistem Yöneticisi
  flag, Yönetici) gets the same full figures from every report — no account
  is handed zeros; Personel, customers and strangers are refused (403 / 401)
- The summary counts the "Şube / Test" orders it leaves out, so a period
  whose only sales were a branch's says so instead of showing a bare 0
- Out of stock: colours on sale with nothing in the central stock (no row,
  0 or oversold), fastest sellers first by 30 then 90 days; unpublished
  products, retired colours, stocked colours and branch sales left out
- The view beacon: categories, brands, products (in any language) and the
  shop's own pages count; carts, unknown addresses, bots, prefetches and
  reloads do not; nothing but the page and the day is stored
- The two view reports: views against paid orders and stock, page titles,
  the period, the empty state, and their Excel files
"""

import itertools
import time as clock
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient
from openpyxl import load_workbook
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.analytics import PageViewCount
from app.models.brand import Brand
from app.models.catalog import Category, Inventory, Product, ProductVariant
from app.models.order import Order, OrderItem, OrderStatus, PaymentMethod
from app.models.user import CustomerSegment, SegmentType, User, UserRole
from app.services import exchange_rates, page_views
from app.services.checkout_engine import CENTRAL_STOCK
from app.services.exchange_rates import Rates
from tests.conftest import auth_header

pytestmark = pytest.mark.asyncio

TR = ZoneInfo("Europe/Istanbul")
BASE = "/api/v1/admin/reports"
TRACK = "/api/v1/track/view"
D = Decimal
BROWSER = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
_days = itertools.count(0)


@pytest.fixture(autouse=True)
def rates(monkeypatch):
    today = Rates(bulletin_date=date.today(), try_per_unit={"USD": D("40.0000"), "EUR": D("45.0000")})
    monkeypatch.setattr(exchange_rates, "_cache", (clock.monotonic(), today))


@pytest.fixture(autouse=True)
def fresh_memory():
    page_views.reset_memory()
    yield
    page_views.reset_memory()


@pytest.fixture
def view_day(monkeypatch) -> date:
    """A day of its own in 1971 for each test's views, so no other test's count reaches it."""
    day = date(1971, 1, 1) + timedelta(days=next(_days))
    monkeypatch.setattr(page_views, "today", lambda: datetime(day.year, day.month, day.day, 12, tzinfo=TR))
    return day


async def _team(db: AsyncSession, segments, role: UserRole, *, superadmin: bool = False) -> User:
    user = User(
        email=f"team-{uuid.uuid4().hex[:8]}@test.com", hashed_password="x", role=role, is_superadmin=superadmin,
        segment_id=segments[SegmentType.RETAIL].id, is_active=True, is_verified=True,
    )
    db.add(user)
    await db.commit()
    return user


@dataclass
class Shop:
    """Read every id and slug you need before a beacon: the endpoint commits
    on the test's own session, which expires these rows."""

    tag: str
    category: Category
    brand: Brand
    fast: Product  # two colours: KIRMIZI out (sold 3 in 30 days), MAVI in stock
    slow: Product  # no stock row; sold 2, 70 days ago
    idle: Product  # 0 in stock, never sold
    oversold: Product  # -2: sold 1 ten days ago
    hidden: Product  # unpublished, 0 in stock
    branch_only: Product  # 0 in stock, sold only to a branch
    buyer: User
    branch: User


@pytest.fixture
async def shop(db_session: AsyncSession, segments: dict[SegmentType, CustomerSegment]) -> Shop:
    tag = uuid.uuid4().hex[:6]
    category = Category(name=f"Kategori {tag}", slug=f"kategori-{tag}")
    brand = Brand(name=f"Marka {tag}", slug=f"marka-{tag}", search_term=f"m{tag}")
    db_session.add_all([category, brand])
    await db_session.flush()

    async def product(code, colours=(None,), *, stock=(), published=True, retired=()):
        p = Product(
            base_code=f"{code}-{tag}", name=f"Ürün {code} {tag}", slug=f"urun-{code.lower()}-{tag}", tags=[],
            category_id=category.id, brand=brand.name, is_published=published,
        )
        db_session.add(p)
        await db_session.flush()
        p.variants_by = {}
        for i, colour in enumerate(colours):
            v = ProductVariant(
                product_id=p.id, sku=f"{code}-{tag}-{i}", color_name=colour, position=i,
                is_active=colour not in retired,
            )
            db_session.add(v)
            await db_session.flush()
            if i < len(stock) and stock[i] is not None:
                db_session.add(Inventory(variant_id=v.id, warehouse_type=CENTRAL_STOCK, quantity=stock[i]))
            p.variants_by[colour] = v
        return p

    fast = await product("FAST", ("KIRMIZI", "MAVI", "ESKI"), stock=(0, 7, 0), retired=("ESKI",))
    slow = await product("SLOW")
    idle = await product("IDLE", stock=(0,))
    oversold = await product("OVER", stock=(-2,))
    hidden = await product("HIDE", stock=(0,), published=False)
    branch_only = await product("BRAN", stock=(0,))

    buyer = User(email=f"alici-{tag}@test.com", hashed_password="x", role=UserRole.CUSTOMER,
                 segment_id=segments[SegmentType.RETAIL].id, is_active=True)
    branch = User(email=f"sube-{tag}@test.com", hashed_password="x", role=UserRole.CUSTOMER,
                  segment_id=segments[SegmentType.RETAIL].id, is_active=True, exclude_from_stock_and_reports=True)
    db_session.add_all([buyer, branch])
    await db_session.flush()

    now = datetime.now(timezone.utc)

    def order(user, at, lines, *, status=OrderStatus.APPROVED, branch_order=False):
        total = sum((D("100") * qty for _, qty in lines), D(0))
        db_session.add(Order(
            order_number=f"S{uuid.uuid4().hex[:20]}", user_id=user.id, total_amount=total, discount_amount=D(0),
            shipping_cost=D(0), payment_method=PaymentMethod.CREDIT_CARD, status=status,
            segment_code=SegmentType.RETAIL, created_at=at, paid_at=at if status != OrderStatus.CANCELLED else None,
            exclude_from_stock_and_reports=branch_order,
            items=[OrderItem(variant_id=v.id, quantity=qty, unit_price=D("100"), line_total=D("100") * qty,
                             vat_rate=D("20")) for v, qty in lines],
        ))

    order(buyer, now - timedelta(days=3), [(fast.variants_by["KIRMIZI"], 2)])
    order(buyer, now - timedelta(days=12), [(fast.variants_by["KIRMIZI"], 1), (oversold.variants_by[None], 1)])
    order(buyer, now - timedelta(days=70), [(slow.variants_by[None], 2)])
    order(buyer, now - timedelta(days=5), [(idle.variants_by[None], 9)], status=OrderStatus.CANCELLED)
    order(branch, now - timedelta(days=2), [(branch_only.variants_by[None], 5)], branch_order=True)
    await db_session.commit()
    return Shop(tag, category, brand, fast, slow, idle, oversold, hidden, branch_only, buyer, branch)


# ── Who sees the reports ─────────────────────────────────────────────────────

REPORTS = [
    "summary", "trend", "segments", "top", "slow-movers", "payment-methods", "profitability", "tier-margins",
    "missing-costs", "out-of-stock", "viewed-products", "viewed-pages",
]


async def test_every_panel_admin_gets_the_same_full_reports(client: AsyncClient, db_session, segments, shop):
    """Turhan's account is a Süper Yönetici without the Sistem Yöneticisi
    flag; it, a Yönetici and the Sistem Yöneticisi get the same answer from
    every report — the real figures, not an empty fallback."""
    accounts = [
        await _team(db_session, segments, UserRole.SUPER_ADMIN),
        await _team(db_session, segments, UserRole.SUPER_ADMIN, superadmin=True),
        await _team(db_session, segments, UserRole.ADMIN),
    ]
    params = {"from": (date.today() - timedelta(days=30)).isoformat(), "to": date.today().isoformat(),
              "brand_id": shop.brand.id}
    for path in REPORTS:
        answers = []
        for user in accounts:
            resp = await client.get(f"{BASE}/{path}", headers=auth_header(user), params=params)
            assert resp.status_code == 200, (path, user.role, resp.text)
            answers.append(resp.json())
        assert answers[0] == answers[1] == answers[2], path

    summary = (await client.get(f"{BASE}/summary", headers=auth_header(accounts[0]), params=params)).json()
    assert summary["current"]["orders"] == 2 and D(summary["current"]["revenue"]) == D("400.00")
    stock = (await client.get(f"{BASE}/out-of-stock", headers=auth_header(accounts[2]), params=params)).json()
    assert stock["total"] == 5


@pytest.mark.parametrize("path", ["summary", "out-of-stock", "viewed-products", "viewed-pages", "export/out-of-stock"])
async def test_staff_customers_and_strangers_are_refused(client, db_session, segments, customer_user, path):
    staff = await _team(db_session, segments, UserRole.STAFF)
    for user in (staff, customer_user):
        resp = await client.get(f"{BASE}/{path}", headers=auth_header(user))
        assert resp.status_code == 403, (user.role, resp.text)
    assert (await client.get(f"{BASE}/{path}")).status_code in (401, 403)
    bad = await client.get(f"{BASE}/{path}", headers={"Authorization": "Bearer not-a-token"})
    assert bad.status_code == 401


async def test_the_summary_counts_the_branch_orders_it_leaves_out(client, admin_user, shop):
    day = (datetime.now(timezone.utc) - timedelta(days=2)).astimezone(TR).date().isoformat()
    params = {"from": day, "to": day, "brand_id": shop.brand.id}
    body = (await client.get(f"{BASE}/summary", headers=auth_header(admin_user), params=params)).json()
    # The day's only sale was the branch's: no sale in the figures, and the note says why.
    assert body["current"]["orders"] == 0
    assert body["excluded"] == {"orders": 1, "amount": "500.00"}


# ── Stoğu Biten Ürünler ──────────────────────────────────────────────────────


async def test_out_of_stock_fastest_sellers_first(client, admin_user, shop):
    body = (await client.get(f"{BASE}/out-of-stock", headers=auth_header(admin_user),
                             params={"brand_id": shop.brand.id})).json()
    rows = body["rows"]
    assert [(r["code"], r["variant"]) for r in rows] == [
        (shop.fast.base_code, "KIRMIZI"),  # 3 in 30 days
        (shop.oversold.base_code, None),  # 1 in 30 days
        (shop.slow.base_code, None),  # 0 in 30, 2 in 90
        # Never sold (the cancelled order and the branch's sale do not count): by name.
        (shop.branch_only.base_code, None),
        (shop.idle.base_code, None),
    ]
    assert body["total"] == 5
    fast, over, slow, branch, idle = rows
    assert (fast["sold_30d"], fast["sold_90d"], fast["orders_90d"], fast["stock"]) == (3, 3, 2, 0)
    assert fast["sku"] == f"FAST-{shop.tag}-0" and fast["category"] == shop.category.name
    assert fast["brand"] == shop.brand.name and fast["last_sold_at"] is not None
    assert over["stock"] == -2
    assert (slow["sold_30d"], slow["sold_90d"], slow["stock"]) == (0, 2, 0)
    assert branch["sold_90d"] == 0 and branch["last_sold_at"] is None
    assert idle["sold_90d"] == 0 and idle["last_sold_at"] is None


async def test_out_of_stock_limit_keeps_the_total_and_exports(client, admin_user, shop):
    body = (await client.get(f"{BASE}/out-of-stock", headers=auth_header(admin_user),
                             params={"brand_id": shop.brand.id, "limit": 2})).json()
    assert len(body["rows"]) == 2 and body["total"] == 5

    resp = await client.get(f"{BASE}/export/out-of-stock", headers=auth_header(admin_user),
                            params={"brand_id": shop.brand.id})
    assert resp.status_code == 200, resp.text
    ws = load_workbook(BytesIO(resp.content)).active
    assert ws["A1"].value == "Stoğu Biten Ürünler" and "itibarıyla" in ws["A2"].value
    assert [c.value for c in ws[4]][:4] == ["Ürün Kodu", "Stok Kodu (SKU)", "Ürün", "Renk / Varyant"]
    first = [c.value for c in ws[5]]
    assert first[0] == shop.fast.base_code and first[3] == "KIRMIZI" and first[7] == 3


# ── The view beacon ──────────────────────────────────────────────────────────


async def _beacon(client: AsyncClient, path, *, ua=BROWSER, ip="203.0.113.7", **headers):
    body = path if isinstance(path, str) and path.startswith("{") else f'{{"path": "{path}"}}'
    resp = await client.post(TRACK, content=body, headers={
        "content-type": "text/plain;charset=UTF-8", "user-agent": ua, "x-forwarded-for": ip, **headers,
    })
    assert resp.status_code == 204 and resp.content == b""


async def _counts(db: AsyncSession, day: date) -> dict[tuple[str, str], int]:
    db.expire_all()
    rows = (await db.execute(select(PageViewCount).where(PageViewCount.day == day))).scalars().all()
    return {(r.kind, r.ref): r.views for r in rows}


async def test_the_beacon_counts_what_a_page_shows(client, db_session, shop, view_day):
    category, brand, fast, tag = shop.category, shop.brand, shop.fast, shop.tag
    expected = {
        ("category", str(category.id)): 1,
        ("brand", str(brand.id)): 1,
        ("product", str(fast.id)): 2,
        ("page", "/"): 1,
        ("page", "/blog/nargile-lulesi-nedir"): 1,
    }
    category_slug, brand_slug, fast_slug = category.slug, brand.slug, fast.slug
    await _beacon(client, f"/{category_slug}")
    await _beacon(client, f"/{brand_slug}?sirala=fiyat")
    await _beacon(client, f"/{fast_slug}")
    await _beacon(client, f"/en/{fast_slug}/", ip="203.0.113.8")  # English copy, another visitor
    await _beacon(client, "/")
    await _beacon(client, "/ar/blog/nargile-lulesi-nedir")
    for ignored in ("/cart", "/checkout", "/account", f"/yok-boyle-bir-sayfa-{tag}", "/blog/../admin",
                    "https://evil.example/x", "/" + "a" * 300):
        await _beacon(client, ignored)
    await _beacon(client, "not json")
    await _beacon(client, '{"path": 42}')

    assert await _counts(db_session, view_day) == expected


async def test_bots_prefetches_and_reloads_are_not_counted(client, db_session, shop, view_day):
    path, fast_id = f"/{shop.fast.slug}", str(shop.fast.id)
    for ua in ("Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
               "Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/131.0", "curl/8.4", ""):
        await _beacon(client, path, ua=ua)
    await _beacon(client, path, **{"sec-purpose": "prefetch"})
    await _beacon(client, path)
    await _beacon(client, path)  # a reload
    await _beacon(client, path)
    assert await _counts(db_session, view_day) == {("product", fast_id): 1}


async def test_one_address_flooding_is_cut_off(client, db_session, shop, view_day, monkeypatch):
    monkeypatch.setattr(page_views, "RATE_MAX", 3)
    for slug in [p.slug for p in (shop.fast, shop.slow, shop.idle, shop.oversold, shop.branch_only)]:
        await _beacon(client, f"/{slug}")
    assert sum((await _counts(db_session, view_day)).values()) == 3


def test_reloads_count_again_after_the_window():
    assert page_views.admit("1.2.3.4", BROWSER, "page", "/", now=1000.0)
    assert not page_views.admit("1.2.3.4", BROWSER, "page", "/", now=1000.0 + 60)
    assert page_views.admit("1.2.3.4", BROWSER, "page", "/", now=1000.0 + page_views.DEDUPE_WINDOW + 1)


# ── The view reports ─────────────────────────────────────────────────────────


async def test_most_viewed_products_and_pages(client, db_session, admin_user, shop, view_day):
    db_session.add_all([
        PageViewCount(day=view_day, kind="product", ref=str(shop.fast.id), views=40),
        PageViewCount(day=view_day, kind="product", ref=str(shop.slow.id), views=10),
        PageViewCount(day=view_day + timedelta(days=400), kind="product", ref=str(shop.idle.id), views=99),
        PageViewCount(day=view_day, kind="category", ref=str(shop.category.id), views=25),
        PageViewCount(day=view_day, kind="brand", ref=str(shop.brand.id), views=7),
        PageViewCount(day=view_day, kind="page", ref="/firsat-urunleri", views=12),
        PageViewCount(day=view_day, kind="page", ref="/blog/nargile-lulesi-nedir", views=3),
        PageViewCount(day=view_day, kind="category", ref="99999999", views=50),  # a category removed since
    ])
    await db_session.commit()
    period = {"from": view_day.isoformat(), "to": view_day.isoformat()}

    products = (await client.get(f"{BASE}/viewed-products", headers=auth_header(admin_user),
                                 params={**period, "brand_id": shop.brand.id})).json()
    assert products["tracking_since"] is not None and products["total_views"] == 50
    assert [(r["code"], r["views"]) for r in products["rows"]] == [
        (shop.fast.base_code, 40), (shop.slow.base_code, 10),
    ]
    fast = products["rows"][0]
    # No paid order in that 1971 day; today's stock across its colours on sale.
    assert fast["orders"] == 0 and fast["conversion_percent"] == "0.0" and fast["stock"] == 7
    assert fast["category"] == shop.category.name and fast["slug"] == shop.fast.slug

    pages = (await client.get(f"{BASE}/viewed-pages", headers=auth_header(admin_user), params=period)).json()
    mine = [(r["kind"], r["title"], r["path"], r["views"]) for r in pages["rows"]]
    assert mine == [
        ("category", shop.category.name, f"/{shop.category.slug}", 25),
        ("page", "Fırsat Ürünleri", "/firsat-urunleri", 12),
        ("brand", shop.brand.name, f"/{shop.brand.slug}", 7),
        ("page", "Blog: Nargile lulesi nedir", "/blog/nargile-lulesi-nedir", 3),
    ]

    resp = await client.get(f"{BASE}/export/viewed-pages", headers=auth_header(admin_user),
                            params={**period, "brand_id": shop.brand.id, "segment": "DEALER"})
    ws = load_workbook(BytesIO(resp.content)).active
    assert ws["A1"].value == "En Çok Ziyaret Edilen Sayfalar"
    assert "Marka" not in ws["A2"].value and "Müşteri grubu" not in ws["A2"].value
    assert [c.value for c in ws[5]] == ["Kategori", shop.category.name, f"/{shop.category.slug}", 25]

    resp = await client.get(f"{BASE}/export/viewed-products", headers=auth_header(admin_user),
                            params={**period, "brand_id": shop.brand.id})
    ws = load_workbook(BytesIO(resp.content)).active
    assert ws["A1"].value == "En Çok Görüntülenen Ürünler" and ws["G5"].value == 40


async def test_views_set_against_the_periods_paid_orders(client, db_session, admin_user, shop):
    today = datetime.now(TR).date()
    db_session.add(PageViewCount(day=today - timedelta(days=3), kind="product", ref=str(shop.fast.id), views=4))
    await db_session.commit()
    period = {"from": (today - timedelta(days=14)).isoformat(), "to": today.isoformat(), "brand_id": shop.brand.id}
    rows = (await client.get(f"{BASE}/viewed-products", headers=auth_header(admin_user), params=period)).json()["rows"]
    fast = next(r for r in rows if r["code"] == shop.fast.base_code)
    # Two paid orders had it in those 14 days (3 units): 2 of 4 views.
    assert (fast["views"], fast["orders"], fast["quantity"], fast["conversion_percent"]) == (4, 2, 3, "50.0")


async def test_a_period_without_views_is_empty_not_an_error(client, admin_user):
    period = {"from": "1960-01-01", "to": "1960-01-31"}
    for path in ("viewed-products", "viewed-pages"):
        body = (await client.get(f"{BASE}/{path}", headers=auth_header(admin_user), params=period)).json()
        assert body["rows"] == [] and body["total_views"] == 0


async def test_nothing_about_the_visitor_is_stored(db_session):
    columns = set(PageViewCount.__table__.columns.keys())
    assert columns == {"day", "kind", "ref", "views"}
    assert await db_session.scalar(select(func.count()).select_from(PageViewCount)) is not None
