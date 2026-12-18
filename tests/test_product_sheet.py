"""The admin product sheet: one save across five tables, and foreign-currency prices.

Covers:
- a sheet create writes info, colour, the stock, the price matrix, the
  rule flags and the Fırsat block, and reads back exactly as saved
- an update clears a price cell and keeps a running sale's start time
- an opportunity needs a price and a future deadline
- every segment buys from the one stock; a form sending the old four quotas
  still saves its Perakende box as that stock
- a price entered in USD is shown as both currencies and charged in TRY
"""

import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.catalog import Inventory, Product, ProductVariant, SlugRedirect, VariantPrice, WarehouseType
from app.models.promotion import FlashSale
from app.models.user import CustomerSegment, SegmentType, User, UserRole
from app.services import exchange_rates
from app.services.exchange_rates import Rates
from tests.conftest import ADDRESS, CONSENTS, auth_header

USD_PER_TRY = Decimal("40.0000")


def _sheet(**overrides) -> dict:
    """A complete sheet, as the admin form posts it."""
    code = f"SHEET-{uuid.uuid4().hex[:6].upper()}"
    body = {
        "base_code": code,
        "name": "Elmas Kesim Nargile",
        "brand": "Nargile Co",
        "color_names": ["Antrasit", "Bakır", " antrasit "],
        "stock": {"quantity": 10},
        "prices": [
            {
                "currency": "TRY",
                "cells": {
                    "DEALER": {"price_excl_tax": "800.00", "price_incl_tax": "960.00"},
                    "WHOLESALE": {"price_excl_tax": "900.00", "price_incl_tax": "1080.00"},
                    "CAFE": {"price_incl_tax": "1100.00"},
                    "RETAIL": {"price_excl_tax": "1000.00", "price_incl_tax": "1200.00"},
                },
            }
        ],
        "rules": {
            "is_free_shipping": True,
            "free_shipping_min_quantity": 3,
            "has_havale_discount": False,
            "has_dealer_havale_discount": True,
            "has_volume_discount": False,
            "gives_points": True,
            "can_use_points": False,
        },
        "image_urls": ["https://cdn.example.com/a.jpg", "https://cdn.example.com/b.jpg"],
        "youtube_video_url": "https://youtu.be/dQw4w9WgXcQ",
    }
    return body | overrides


async def _post(client: AsyncClient, admin: User, body: dict):
    return await client.post("/api/v1/admin/products/sheet", headers=auth_header(admin), json=body)


@pytest.fixture
def tcmb_rates():
    """Pin the rate cache so nothing reaches out to TCMB during a test."""
    previous = exchange_rates._cache
    exchange_rates._cache = (
        time.monotonic(),
        Rates(bulletin_date=date(2026, 10, 7), try_per_unit={"USD": USD_PER_TRY, "EUR": Decimal("45.0000")}),
    )
    yield
    exchange_rates._cache = previous


# ── The sheet round-trips ────────────────────────────────────────────────────


async def test_sheet_save_writes_every_section(client: AsyncClient, admin_user: User, db_session: AsyncSession):
    ends = datetime.now(timezone.utc) + timedelta(days=3)
    body = _sheet(
        opportunity={
            "is_opportunity": True,
            "opportunity_price": "899.00",
            "opportunity_stock": 25,
            "opportunity_end_date": ends.isoformat(),
            "opportunity_color": "#FFD400",
            "opp_is_free_shipping": True,
            "opp_free_shipping_min_quantity": 5,
            "opp_has_havale_discount": False,
            "opp_has_volume_discount": False,
            "opp_gives_points": False,
            "opp_can_use_points": True,
        }
    )
    created = await _post(client, admin_user, body)
    assert created.status_code == 201, created.text
    sheet = created.json()

    # Trimmed, de-duplicated (case-insensitively), in the admin's order.
    assert sheet["color_names"] == ["Antrasit", "Bakır"]
    # The gallery keeps its order and the cover is mirrored for one-photo readers.
    assert sheet["image_urls"] == ["https://cdn.example.com/a.jpg", "https://cdn.example.com/b.jpg"]
    assert sheet["youtube_video_url"] == "https://youtu.be/dQw4w9WgXcQ"
    # One variant per colour, in the admin's order, each with a stock code of its
    # own derived from the product code.
    assert [v["color"] for v in sheet["variants"]] == ["Antrasit", "Bakır"]
    assert [v["sku"] for v in sheet["variants"]] == [
        f"{body['base_code']}-ANTRASIT",
        f"{body['base_code']}-BAKIR",
    ]
    # `sku` is the stem the codes come from, so the sheet can be sent straight back.
    assert sheet["sku"] == body["base_code"]
    # `stock` reads back as the total across the colours; this sheet sent no
    # per-colour block, so all of it opened on the first colour.
    assert sheet["stock"] == {"quantity": 10}
    assert sheet["stock_total"] == 10
    assert sheet["variants"][0]["stock"] == {"quantity": 10}
    assert sheet["variants"][1]["stock"] == {"quantity": 0}
    # The "%50 Kuralı" is back (2026-12-18): off and without a minimum unless sent.
    assert sheet["rules"]["is_cart_rule_applied"] is False
    assert sheet["rules"]["cart_rule_min_quantity"] is None
    assert sheet["opportunity"]["opp_is_cart_rule_applied"] is False
    assert sheet["rules"]["has_havale_discount"] is False
    assert sheet["rules"]["has_dealer_havale_discount"] is True
    assert sheet["rules"]["has_volume_discount"] is False
    assert sheet["rules"]["free_shipping_min_quantity"] == 3

    # The matrix comes back per currency, with the blank side of a pair filled in.
    try_row = next(r for r in sheet["prices"] if r["currency"] == "TRY")
    assert Decimal(try_row["cells"]["RETAIL"]["price_incl_tax"]) == Decimal("1200.00")
    assert Decimal(try_row["cells"]["CAFE"]["price_excl_tax"]) == Decimal("916.67")  # 1100 at 20%

    # One stock row, the central one: nothing per segment.
    variant_id = uuid.UUID(sheet["variant_id"])
    rows = {
        i.warehouse_type: i.quantity
        for i in (await db_session.execute(select(Inventory).where(Inventory.variant_id == variant_id))).scalars()
    }
    assert rows == {WarehouseType.RETAIL_STOCK: 10}

    # The Fırsat block drives a live flash sale.
    sale = await db_session.scalar(select(FlashSale).where(FlashSale.variant_id == variant_id))
    assert sale is not None and sale.is_active
    assert sale.sale_price_incl_tax == Decimal("899.00")
    assert sheet["opportunity"]["opportunity_stock"] == 25
    assert sheet["opportunity"]["opportunity_color"] == "#FFD400"
    # The Fırsat block keeps its own copy of the rules, independent of the general ones.
    assert sheet["opportunity"]["opp_has_volume_discount"] is False
    assert sheet["opportunity"]["opp_free_shipping_min_quantity"] == 5


async def test_dealer_havale_discount_is_off_unless_switched_on(client: AsyncClient, admin_user: User):
    """"Bayide Havale / EFT İndirimi" is a separate switch, off when not sent."""
    body = _sheet()
    body["rules"] = {k: v for k, v in body["rules"].items() if k != "has_dealer_havale_discount"}
    created = await _post(client, admin_user, body)
    assert created.status_code == 201, created.text
    assert created.json()["rules"]["has_dealer_havale_discount"] is False
    assert created.json()["rules"]["has_havale_discount"] is False  # the retail switch is its own


async def test_sheet_update_clears_a_price_and_keeps_the_sale_running(
    client: AsyncClient, admin_user: User, db_session: AsyncSession
):
    ends = datetime.now(timezone.utc) + timedelta(days=2)
    opportunity = {
        "is_opportunity": True,
        "opportunity_price": "899.00",
        "opportunity_end_date": ends.isoformat(),
    }
    created = (await _post(client, admin_user, _sheet(opportunity=opportunity))).json()
    variant_id = uuid.UUID(created["variant_id"])
    started = (await db_session.scalar(select(FlashSale).where(FlashSale.variant_id == variant_id))).starts_at

    # Resave with the cafe cell emptied and a cheaper deal.
    body = _sheet(base_code=created["base_code"], opportunity=opportunity | {"opportunity_price": "849.00"})
    body["prices"][0]["cells"]["CAFE"] = {}
    updated = await client.put(
        f"/api/v1/admin/products/{created['id']}/sheet", headers=auth_header(admin_user), json=body
    )
    assert updated.status_code == 200, updated.text
    try_row = next(r for r in updated.json()["prices"] if r["currency"] == "TRY")
    assert "CAFE" not in try_row["cells"]

    rows = (await db_session.execute(select(VariantPrice).where(VariantPrice.variant_id == variant_id))).scalars()
    assert len(list(rows)) == 3  # the cafe price row is gone

    db_session.expire_all()
    sale = await db_session.scalar(select(FlashSale).where(FlashSale.variant_id == variant_id))
    assert sale.sale_price_incl_tax == Decimal("849.00")
    assert sale.starts_at == started  # the countdown did not restart


async def test_brand_and_category_saved_together_list_the_product_in_the_sidebar(
    client: AsyncClient, admin_user: User
):
    """The sidebar's brand entries search for the brand's term and its category
    entries open the category page: one save of both puts the product under each."""
    h = auth_header(admin_user)
    tag = uuid.uuid4().hex[:8]
    brand = (await client.post("/api/v1/admin/brands", headers=h, json={"name": f"Marka {tag}"})).json()
    luleler = next(c for c in (await client.get("/api/v1/categories/")).json() if c["slug"] == "luleler")
    try:
        created = (await _post(client, admin_user, _sheet(brand=None))).json()
        assert created["id"] not in [p["id"] for p in (await client.get("/api/v1/products/", params={"q": brand["search_term"]})).json()]

        # What the form sends: the picked brand's name and the category's id, in one PUT.
        body = _sheet(base_code=created["base_code"], brand=brand["name"], category_id=luleler["id"])
        saved = await client.put(f"/api/v1/admin/products/{created['id']}/sheet", headers=h, json=body)
        assert saved.status_code == 200, saved.text
        assert (saved.json()["brand"], saved.json()["category_id"]) == (brand["name"], luleler["id"])

        by_brand = (await client.get("/api/v1/products/", params={"q": brand["search_term"]})).json()
        by_category = (await client.get("/api/v1/products/", params={"category": "luleler", "limit": 100})).json()
        assert created["id"] in {p["id"] for p in by_brand}
        assert created["id"] in {p["id"] for p in by_category}
    finally:
        await client.delete(f"/api/v1/admin/brands/{brand['id']}", headers=h)


async def test_opportunity_needs_a_price(client: AsyncClient, admin_user: User):
    opportunity = {"is_opportunity": True, "opportunity_end_date": "2030-01-01T00:00:00Z"}
    assert (await _post(client, admin_user, _sheet(opportunity=opportunity))).status_code == 422


async def test_opportunity_may_run_without_a_deadline(
    client: AsyncClient, admin_user: User, db_session: AsyncSession
):
    """No "Fırsat süresi": the offer runs until its stock or the admin stops it."""
    sheet = (
        await _post(
            client,
            admin_user,
            _sheet(opportunity={"is_opportunity": True, "opportunity_price": "10.00", "opportunity_stock": 3}),
        )
    ).json()
    assert sheet["opportunity"]["opportunity_end_date"] is None
    sale = await db_session.scalar(
        select(FlashSale).where(FlashSale.variant_id == uuid.UUID(sheet["variant_id"]))
    )
    assert sale is not None and sale.is_active and sale.ends_at is None


async def test_opportunity_deadline_must_be_in_the_future(client: AsyncClient, admin_user: User):
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    resp = await _post(
        client,
        admin_user,
        _sheet(opportunity={"is_opportunity": True, "opportunity_price": "10.00", "opportunity_end_date": past.isoformat()}),
    )
    assert resp.status_code == 422
    assert "gelecekte" in resp.json()["detail"]


async def test_sheet_rejects_a_code_another_product_owns(client: AsyncClient, admin_user: User):
    first = (await _post(client, admin_user, _sheet())).json()
    resp = await _post(client, admin_user, _sheet(base_code=first["base_code"]))
    assert resp.status_code == 422 and "başka bir ürüne ait" in resp.json()["detail"]


async def test_a_deleted_products_code_can_be_used_again(
    client: AsyncClient, admin_user: User, db_session: AsyncSession
):
    """Deleting a product frees its code: the same code (any case) and name make
    a new product, which takes the old address; the deleted row and its retired
    colour stay for their order lines. (MLZ-162-1, 2026-11-24.)"""
    code = f"MLZ-{uuid.uuid4().hex[:5].upper()}-1"
    first = (await _post(client, admin_user, _sheet(base_code=code, color_names=[]))).json()
    deleted = await client.post(
        "/api/v1/admin/products/delete", headers=auth_header(admin_user), json={"product_ids": [first["id"]]}
    )
    assert deleted.status_code == 200 and deleted.json()["deleted"] == [first["id"]]

    again = await _post(client, admin_user, _sheet(base_code=code.lower(), color_names=[]))
    assert again.status_code in (200, 201), again.text
    second = again.json()
    assert second["id"] != first["id"] and second["slug"] == first["slug"]

    old = await db_session.scalar(
        select(Product).where(Product.id == uuid.UUID(first["id"])).execution_options(populate_existing=True)
    )
    assert old.is_deleted and old.slug.startswith(f"{first['slug']}-silindi-")
    rows = (
        await db_session.execute(
            select(ProductVariant.product_id, ProductVariant.is_active)
            .where(ProductVariant.sku.ilike(code))
            .execution_options(populate_existing=True)
        )
    ).all()
    assert sorted((str(pid), active) for pid, active in rows) == sorted(
        [(first["id"], False), (second["id"], True)]
    )


async def test_a_new_products_address_is_nobodys_redirect(
    client: AsyncClient, admin_user: User, db_session: AsyncSession
):
    """An old slug left by another product's rename gives way when a new product
    is given that address (MLZ162-1's, 2026-11-24)."""
    other = (await _post(client, admin_user, _sheet(color_names=[]))).json()
    code = f"MLZ{uuid.uuid4().hex[:5].upper()}-1"
    body = _sheet(base_code=code, color_names=[])
    created = (await _post(client, admin_user, body)).json()
    # Pretend the address was the other product's before a rename, then free it.
    taken = created["slug"]
    await client.post("/api/v1/admin/products/delete", headers=auth_header(admin_user), json={"product_ids": [created["id"]]})
    db_session.add(SlugRedirect(kind="product", old_slug=taken, product_id=uuid.UUID(other["id"])))
    await db_session.commit()

    again = (await _post(client, admin_user, body)).json()
    assert again["slug"] == taken
    left = await db_session.scalar(
        select(SlugRedirect.id).where(SlugRedirect.kind == "product", SlugRedirect.old_slug == taken)
    )
    assert left is None


async def test_a_live_products_code_is_refused_whatever_its_case(client: AsyncClient, admin_user: User):
    first = (await _post(client, admin_user, _sheet(color_names=[]))).json()
    resp = await _post(client, admin_user, _sheet(base_code=first["base_code"].lower(), color_names=[]))
    assert resp.status_code == 422 and "başka bir ürüne ait" in resp.json()["detail"]


# ── One stock for every segment ──────────────────────────────────────────────


async def test_a_form_sending_the_old_quotas_saves_its_perakende_box(client: AsyncClient, admin_user: User):
    """A product page left open across the change posts four quotas; its
    Perakende box was the stock everyone now shares."""
    sheet = (await _post(client, admin_user, _sheet(stock={"bayi": 4, "toptan": 3, "kafe": 2, "perakende": 1}))).json()
    assert sheet["stock"] == {"quantity": 1} and sheet["stock_total"] == 1


async def test_a_cafe_buys_from_the_shops_one_stock(
    client: AsyncClient, admin_user: User, db_session: AsyncSession, segments: dict[SegmentType, CustomerSegment]
):
    sheet = (await _post(client, admin_user, _sheet(stock={"quantity": 2}))).json()
    cafe = User(
        email=f"cafe-{uuid.uuid4().hex[:8]}@test.com",
        hashed_password="x",
        role=UserRole.CUSTOMER,
        segment_id=segments[SegmentType.CAFE].id,
        is_active=True,
        is_verified=True,
    )
    db_session.add(cafe)
    await db_session.commit()

    body = {
        **CONSENTS,
        "payment_method": "CREDIT_CARD",
        "items": [{"variant_id": sheet["variant_id"], "quantity": 2}],
        "shipping_address": ADDRESS,
        "shipping_consent": True,
    }
    assert (await client.post("/api/v1/orders/checkout", headers=auth_header(cafe), json=body)).status_code == 201
    # The one stock is spent — and so sold out for a visitor as well.
    rows = {
        i.warehouse_type: i.quantity
        for i in (
            await db_session.execute(
                select(Inventory).where(Inventory.variant_id == uuid.UUID(sheet["variant_id"]))
            )
        ).scalars()
    }
    assert rows == {WarehouseType.RETAIL_STOCK: 0}
    public = (await client.get(f"/api/v1/products/{sheet['id']}")).json()
    assert public["variants"][0]["in_stock"] is False


async def test_storefront_serves_the_gallery_video_and_badge_colour(client: AsyncClient, admin_user: User):
    ends = datetime.now(timezone.utc) + timedelta(days=1)
    body = _sheet(
        image_urls=["https://cdn.example.com/cover.jpg", "https://cdn.example.com/second.jpg"],
        youtube_video_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        opportunity={
            "is_opportunity": True,
            "opportunity_price": "500.00",
            "opportunity_end_date": ends.isoformat(),
            "opportunity_color": "#B4122B",
        },
    )
    sheet = (await _post(client, admin_user, body)).json()

    product = (await client.get(f"/api/v1/products/{sheet['id']}")).json()
    assert product["image_urls"] == ["https://cdn.example.com/cover.jpg", "https://cdn.example.com/second.jpg"]
    assert product["image_url"] == "https://cdn.example.com/cover.jpg"  # the cover, for cards
    assert product["youtube_video_url"].endswith("dQw4w9WgXcQ")
    assert product["opportunity_color"] == "#B4122B"


@pytest.mark.parametrize("url", ["https://vimeo.com/1", "not-a-url", "javascript:alert(1)"])
async def test_sheet_rejects_a_non_youtube_video(client: AsyncClient, admin_user: User, url: str):
    assert (await _post(client, admin_user, _sheet(youtube_video_url=url))).status_code == 422


# ── Publishing ───────────────────────────────────────────────────────────────


async def test_unpublished_product_leaves_the_storefront(client: AsyncClient, admin_user: User):
    """The row toggle takes a product off the catalog, the page and the Fırsat list,
    while the admin list keeps showing it."""
    ends = datetime.now(timezone.utc) + timedelta(days=1)
    sheet = (
        await _post(
            client,
            admin_user,
            _sheet(opportunity={"is_opportunity": True, "opportunity_price": "900.00", "opportunity_end_date": ends.isoformat()}),
        )
    ).json()
    code, pid = sheet["base_code"], sheet["id"]
    h = auth_header(admin_user)

    assert (await client.get("/api/v1/products/", params={"q": code})).json() != []
    assert (await client.get(f"/api/v1/products/{pid}")).status_code == 200

    off = await client.patch(f"/api/v1/admin/products/{pid}/publish", headers=h, json={"is_published": False})
    assert off.status_code == 200 and off.json()["is_published"] is False

    assert (await client.get("/api/v1/products/", params={"q": code})).json() == []
    assert (await client.get(f"/api/v1/products/{pid}")).status_code == 404
    firsat = (await client.get("/api/v1/products/flash-sales", params={"limit": 50})).json()
    assert pid not in {p["id"] for p in firsat}
    # The admin still sees it, with its state.
    listed = (await client.get("/api/v1/admin/products", headers=h, params={"q": code})).json()
    assert listed[0]["is_published"] is False

    on = await client.patch(f"/api/v1/admin/products/{pid}/publish", headers=h, json={"is_published": True})
    assert on.json()["is_published"] is True
    assert (await client.get(f"/api/v1/products/{pid}")).status_code == 200


async def test_an_unpublished_product_is_not_sold_alongside_another(client: AsyncClient, admin_user: User):
    pinned = (await _post(client, admin_user, _sheet())).json()
    main = (await _post(client, admin_user, _sheet(related_product_ids=[pinned["id"]]))).json()
    assert len((await client.get(f"/api/v1/products/{main['id']}")).json()["cross_sells"]) == 1

    await client.patch(
        f"/api/v1/admin/products/{pinned['id']}/publish", headers=auth_header(admin_user), json={"is_published": False}
    )
    assert (await client.get(f"/api/v1/products/{main['id']}")).json()["cross_sells"] == []


async def test_a_save_without_a_weight_keeps_the_stored_one(client: AsyncClient, admin_user: User):
    """Nothing in the admin UI edits the weight any more, so a save that leaves the
    field out must not wipe what the catalogue importer put there."""
    sheet = (await _post(client, admin_user, _sheet(weight_kg="1.250"))).json()
    assert Decimal(sheet["weight_kg"]) == Decimal("1.250")
    assert sheet["is_published"] is True

    body = _sheet(base_code=sheet["base_code"])  # no weight_kg at all
    resaved = await client.put(
        f"/api/v1/admin/products/{sheet['id']}/sheet", headers=auth_header(admin_user), json=body
    )
    assert resaved.status_code == 200, resaved.text
    assert Decimal(resaved.json()["weight_kg"]) == Decimal("1.250")

    cleared = await client.put(
        f"/api/v1/admin/products/{sheet['id']}/sheet",
        headers=auth_header(admin_user),
        json=_sheet(base_code=sheet["base_code"], weight_kg=None),
    )
    assert cleared.json()["weight_kg"] is None  # sending null still clears it


# ── "ERP ve Katalog Fiyatları" ───────────────────────────────────────────────

ERP = {
    "erp_prices": {"TRY": {"DEALER": "105.00", "WHOLESALE": "105.00", "CAFE": "125.00"}, "USD": {"RETAIL": "24.50"}},
    "erp_display_bayi": False, "erp_display_toptan": True, "erp_display_kafe": None, "erp_display_perakende": True,
}
NO_ERP = {"erp_prices": {}, **dict.fromkeys(k for k in ERP if k != "erp_prices")}


async def test_erp_catalog_prices_round_trip_on_the_product(client: AsyncClient, admin_user: User):
    """Saved with the sheet, read back with it, kept by a save that leaves the
    section out, cleared by one that sends it empty, and copied by "Çoğalt"."""
    h = auth_header(admin_user)
    created = await _post(client, admin_user, _sheet(erp=ERP))
    assert created.status_code == 201, created.text
    sheet = created.json()
    assert sheet["erp"] == ERP
    url = f"/api/v1/admin/products/{sheet['id']}/sheet"
    assert (await client.get(url, headers=h)).json()["erp"] == ERP
    # Not the price table: the ERP price is no price the storefront charges.
    assert {row["currency"] for row in sheet["prices"] if row["cells"]} == {"TRY"}

    kept = await client.put(url, headers=h, json=_sheet(base_code=sheet["base_code"]))
    assert kept.status_code == 200, kept.text
    assert kept.json()["erp"] == ERP

    copied = await client.post("/api/v1/admin/products/duplicate", headers=h, json={"product_ids": [sheet["id"]]})
    assert copied.status_code == 201, copied.text
    copy_sheet = (await client.get(f"/api/v1/admin/products/{copied.json()[0]['id']}/sheet", headers=h)).json()
    assert copy_sheet["erp"] == ERP

    cleared = await client.put(url, headers=h, json=_sheet(base_code=sheet["base_code"], erp=NO_ERP))
    assert cleared.json()["erp"] == NO_ERP


@pytest.mark.parametrize(
    "bad",
    [
        {"erp_prices": {"TRY": {"DEALER": "0"}}},
        {"erp_prices": {"USD": {"CAFE": "-3"}}},
        {"erp_prices": {"EUR": {"RETAIL": "1.23456"}}},  # four places at most (0.375 is fine)
        {"erp_prices": {"GBP": {"RETAIL": "10"}}},
        {"erp_prices": {"TRY": {"VIP": "10"}}},
    ],
)
async def test_an_erp_price_must_be_a_positive_amount_in_kurus(client: AsyncClient, admin_user: User, bad: dict):
    assert (await _post(client, admin_user, _sheet(erp=bad))).status_code == 422


# ── "Birlikte satılanlar" ────────────────────────────────────────────────────


async def test_cross_sells_round_trip_and_reach_the_product_page(client: AsyncClient, admin_user: User):
    """Pinned products come back as cards for the form, and priced for the page."""
    first = (await _post(client, admin_user, _sheet(name="Yanında İyi Gider 1"))).json()
    second = (await _post(client, admin_user, _sheet(name="Yanında İyi Gider 2"))).json()
    main = (
        await _post(client, admin_user, _sheet(name="Ana Ürün", related_product_ids=[first["id"], second["id"]]))
    ).json()

    assert main["related_product_ids"] == [first["id"], second["id"]]
    cards = main["related_products"]
    assert [c["name"] for c in cards] == ["Yanında İyi Gider 1", "Yanında İyi Gider 2"]
    assert Decimal(cards[0]["price_incl_tax"]) == Decimal("1200.00")  # the public price
    assert cards[0]["currency"] == "TRY"

    # The product page carries them, priced like the product itself.
    page = (await client.get(f"/api/v1/products/{main['id']}")).json()
    assert [p["id"] for p in page["cross_sells"]] == [first["id"], second["id"]]
    assert page["cross_sells"][0]["variants"][0]["price"]["price_incl_tax"] == "1200.00"


async def test_cross_sells_are_replaced_on_save_and_capped_at_four(client: AsyncClient, admin_user: User):
    pinned = [(await _post(client, admin_user, _sheet())).json()["id"] for _ in range(5)]
    main = (await _post(client, admin_user, _sheet(related_product_ids=pinned[:2]))).json()

    body = _sheet(base_code=main["base_code"], related_product_ids=[pinned[2]])
    updated = await client.put(
        f"/api/v1/admin/products/{main['id']}/sheet", headers=auth_header(admin_user), json=body
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["related_product_ids"] == [pinned[2]]  # replaced, not added to

    too_many = _sheet(base_code=main["base_code"], related_product_ids=pinned)
    assert (
        await client.put(f"/api/v1/admin/products/{main['id']}/sheet", headers=auth_header(admin_user), json=too_many)
    ).status_code == 422


async def test_a_product_cannot_be_sold_with_itself(client: AsyncClient, admin_user: User):
    main = (await _post(client, admin_user, _sheet())).json()
    resp = await client.put(
        f"/api/v1/admin/products/{main['id']}/sheet",
        headers=auth_header(admin_user),
        json=_sheet(base_code=main["base_code"], related_product_ids=[main["id"]]),
    )
    assert resp.status_code == 422 and "kendisiyle" in resp.json()["detail"]


async def test_deleting_a_pinned_product_removes_the_link(
    client: AsyncClient, admin_user: User, db_session: AsyncSession
):
    """The cascade keeps the page from pointing at a product that is gone."""
    pinned = (await _post(client, admin_user, _sheet())).json()
    main = (await _post(client, admin_user, _sheet(related_product_ids=[pinned["id"]]))).json()

    # Products have no delete endpoint, so clear every colour's own rows the way
    # one would have to; what is being proved is that the cross-sell link goes
    # with the product.
    pinned_id = uuid.UUID(pinned["id"])
    variant_ids = [uuid.UUID(v["id"]) for v in pinned["variants"]]
    for table in (FlashSale, VariantPrice, Inventory):
        await db_session.execute(delete(table).where(table.variant_id.in_(variant_ids)))
    await db_session.execute(delete(ProductVariant).where(ProductVariant.id.in_(variant_ids)))
    await db_session.execute(delete(Product).where(Product.id == pinned_id))
    await db_session.commit()

    sheet = (await client.get(f"/api/v1/admin/products/{main['id']}/sheet", headers=auth_header(admin_user))).json()
    assert sheet["related_product_ids"] == [] and sheet["related_products"] == []
    assert (await client.get(f"/api/v1/products/{main['id']}")).json()["cross_sells"] == []


# ── Foreign-currency prices ──────────────────────────────────────────────────


async def test_usd_price_is_shown_in_both_currencies_and_charged_in_try(
    client: AsyncClient, admin_user: User, customer_user: User, tcmb_rates
):
    """Retail priced in USD: the catalog shows both, the cart locks TRY."""
    body = _sheet(
        stock={"quantity": 5},
        prices=[{"currency": "USD", "cells": {"RETAIL": {"price_excl_tax": "100.00", "price_incl_tax": "120.00"}}}],
    )
    sheet = (await _post(client, admin_user, body)).json()

    listed = (await client.get(f"/api/v1/products/{sheet['id']}")).json()["variants"][0]
    assert listed["origin_price"]["currency"] == "USD"
    assert Decimal(listed["origin_price"]["price_incl_tax"]) == Decimal("120.00")
    assert listed["price"]["currency"] == "TRY"
    assert Decimal(listed["price"]["price_incl_tax"]) == Decimal("120.00") * USD_PER_TRY

    quote = await client.post(
        "/api/v1/orders/calculate-cart",
        headers=auth_header(customer_user),
        json={"payment_method": "CREDIT_CARD", "items": [{"variant_id": sheet["variant_id"], "quantity": 1}]},
    )
    assert Decimal(quote.json()["subtotal"]) == Decimal("120.00") * USD_PER_TRY


# ── Several categories ───────────────────────────────────────────────────────


async def test_a_product_is_listed_under_every_category_it_is_in(client: AsyncClient, admin_user: User):
    """MR.WOOD and Lüleler at once: both pages list it, the first is its primary,
    the admin counts it in each, and neither category can be deleted under it."""
    h = auth_header(admin_user)
    tag = uuid.uuid4().hex[:8]
    new = lambda name: client.post("/api/v1/admin/categories", headers=h, json={"name": f"{name} {tag}"})  # noqa: E731
    wood, bowls = (await new("Mr Wood")).json(), (await new("Lule")).json()
    try:
        sheet = (await _post(client, admin_user, _sheet(category_ids=[wood["id"], bowls["id"], wood["id"]]))).json()
        assert sheet["category_ids"] == [wood["id"], bowls["id"]]  # de-duplicated, order kept
        assert sheet["category_id"] == wood["id"]  # the primary: the breadcrumb's

        for cat in (wood, bowls):
            listed = (await client.get("/api/v1/products/", params={"category": cat["slug"]})).json()
            assert [p["id"] for p in listed] == [sheet["id"]], cat["slug"]
        counts = {r["id"]: r["product_count"] for r in (await client.get("/api/v1/admin/categories", headers=h)).json()}
        assert (counts[wood["id"]], counts[bowls["id"]]) == (1, 1)
        assert (await client.delete(f"/api/v1/admin/categories/{bowls['id']}", headers=h)).status_code == 409

        # Dropping one takes the product off that page only.
        body = _sheet(base_code=sheet["base_code"], category_ids=[bowls["id"]])
        resaved = (await client.put(f"/api/v1/admin/products/{sheet['id']}/sheet", headers=h, json=body)).json()
        assert (resaved["category_ids"], resaved["category_id"]) == ([bowls["id"]], bowls["id"])
        assert (await client.get("/api/v1/products/", params={"category": wood["slug"]})).json() == []
        assert len((await client.get("/api/v1/products/", params={"category": bowls["slug"]})).json()) == 1
    finally:
        await client.post(
            "/api/v1/admin/products/category", headers=h, json={"product_ids": [sheet["id"]], "category_id": None}
        )
        for cat in (wood, bowls):
            await client.delete(f"/api/v1/admin/categories/{cat['id']}", headers=h)


async def test_unknown_category_is_refused(client: AsyncClient, admin_user: User):
    resp = await _post(client, admin_user, _sheet(category_ids=[999_999_999]))
    assert resp.status_code == 422


async def test_bulk_move_replaces_every_category(client: AsyncClient, admin_user: User):
    h = auth_header(admin_user)
    tag = uuid.uuid4().hex[:8]
    cats = [(await client.post("/api/v1/admin/categories", headers=h, json={"name": f"K{i} {tag}"})).json() for i in range(3)]
    sheet = (await _post(client, admin_user, _sheet(category_ids=[cats[0]["id"], cats[1]["id"]]))).json()
    try:
        moved = await client.post(
            "/api/v1/admin/products/category", headers=h, json={"product_ids": [sheet["id"]], "category_id": cats[2]["id"]}
        )
        assert moved.json() == {"updated": 1}
        reread = (await client.get(f"/api/v1/admin/products/{sheet['id']}/sheet", headers=h)).json()
        assert (reread["category_ids"], reread["category_id"]) == ([cats[2]["id"]], cats[2]["id"])
    finally:
        await client.post(
            "/api/v1/admin/products/category", headers=h, json={"product_ids": [sheet["id"]], "category_id": None}
        )
        for cat in cats:
            await client.delete(f"/api/v1/admin/categories/{cat['id']}", headers=h)


# ── The deals category ("Fırsat Ürünler") ────────────────────────────────────


async def test_a_deal_is_listed_under_the_deals_category_while_its_switch_is_on(
    client: AsyncClient, admin_user: User, monkeypatch
):
    """Switching "Fırsat Ürünü" on adds the deals category after the product's
    own; switching it off takes only that one out. Without a deals category
    nothing changes."""
    h = auth_header(admin_user)
    tag = uuid.uuid4().hex[:8]
    new = lambda name: client.post("/api/v1/admin/categories", headers=h, json={"name": f"{name} {tag}"})  # noqa: E731
    deals, bowls, wood = (await new("Fırsat")).json(), (await new("Lule")).json(), (await new("Wood")).json()
    monkeypatch.setattr(settings, "DEALS_CATEGORY_SLUG", deals["slug"])
    on = {"is_opportunity": True, "opportunity_price": "10.00", "opportunity_stock": 3}
    try:
        sheet = (await _post(client, admin_user, _sheet(category_ids=[bowls["id"], wood["id"]], opportunity=on))).json()
        assert sheet["category_ids"] == [bowls["id"], wood["id"], deals["id"]]
        assert sheet["category_id"] == bowls["id"]  # the primary stays the product's own
        listed = (await client.get("/api/v1/products/", params={"category": deals["slug"]})).json()
        assert [p["id"] for p in listed] == [sheet["id"]]

        # Saved again as the form sends it back (the deals category in the list): no duplicate.
        body = _sheet(base_code=sheet["base_code"], category_ids=sheet["category_ids"], opportunity=on)
        again = (await client.put(f"/api/v1/admin/products/{sheet['id']}/sheet", headers=h, json=body)).json()
        assert again["category_ids"] == [bowls["id"], wood["id"], deals["id"]]

        # Switched off: out of the deals category, the others kept in order.
        body = _sheet(base_code=sheet["base_code"], category_ids=again["category_ids"])
        off = (await client.put(f"/api/v1/admin/products/{sheet['id']}/sheet", headers=h, json=body)).json()
        assert off["category_ids"] == [bowls["id"], wood["id"]]
        assert (await client.get("/api/v1/products/", params={"category": deals["slug"]})).json() == []

        # A deal with no category of its own: the deals category is its primary too.
        lone = (await _post(client, admin_user, _sheet(opportunity=on))).json()
        assert (lone["category_ids"], lone["category_id"]) == ([deals["id"]], deals["id"])

        # No deals category configured: the categories are left as sent.
        monkeypatch.setattr(settings, "DEALS_CATEGORY_SLUG", f"yok-{tag}")
        plain = (await _post(client, admin_user, _sheet(category_ids=[wood["id"]], opportunity=on))).json()
        assert plain["category_ids"] == [wood["id"]]
    finally:
        ids = [p for p in (locals().get(n) for n in ("sheet", "lone", "plain")) if p]
        await client.post(
            "/api/v1/admin/products/category", headers=h,
            json={"product_ids": [p["id"] for p in ids], "category_id": None},
        )
        for cat in (deals, bowls, wood):
            await client.delete(f"/api/v1/admin/categories/{cat['id']}", headers=h)
