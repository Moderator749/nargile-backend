"""Tests for self-service registration hardening and segment-aware catalog pricing."""

import json
import uuid
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Product, ProductVariant, VariantPrice
from app.models.user import CustomerSegment, SegmentType, User, UserRole
from tests.conftest import auth_header


async def _register(client: AsyncClient, **extra) -> dict:
    payload = {
        "email": f"reg-{uuid.uuid4().hex[:8]}@test.com",
        "password": "Secret123!",
        "full_name": "Test Müşteri",
        "phone": "0532 111 22 33",
        **extra,
    }
    resp = await client.post("/api/v1/auth/register", json=payload)
    assert resp.status_code == 201, resp.text
    return payload


async def _me(client: AsyncClient, email: str, password: str) -> dict:
    login = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200
    token = login.json()["access_token"]
    resp = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    return resp.json()


# ── Registration privilege escalation ────────────────────────────────────────


@pytest.mark.parametrize("requested", ["DEALER", "WHOLESALE", "CAFE"])
async def test_register_ignores_client_segment(client: AsyncClient, requested: str):
    creds = await _register(client, segment_code=requested)
    me = await _me(client, creds["email"], creds["password"])
    assert me["segment_code"] == "RETAIL"
    assert me["role"] == "CUSTOMER"


async def test_register_ignores_client_role(client: AsyncClient):
    creds = await _register(client, role="SUPER_ADMIN")
    me = await _me(client, creds["email"], creds["password"])
    assert me["role"] == "CUSTOMER"


async def test_register_stores_full_name(client: AsyncClient):
    creds = await _register(client, full_name="  Ayşe Yılmaz  ")
    me = await _me(client, creds["email"], creds["password"])
    assert me["full_name"] == "Ayşe Yılmaz"


# ── Catalog pricing per segment ──────────────────────────────────────────────


@pytest.fixture
async def priced_variant(
    db_session: AsyncSession, segments: dict[SegmentType, CustomerSegment]
) -> ProductVariant:
    suffix = uuid.uuid4().hex[:6]
    product = Product(base_code=f"CAT-{suffix}", name=f"Catalog Test {suffix}", tags=[])
    db_session.add(product)
    await db_session.flush()
    variant = ProductVariant(product_id=product.id, sku=f"CAT-{suffix}")
    db_session.add(variant)
    await db_session.flush()
    for code, incl in ((SegmentType.RETAIL, "1200.00"), (SegmentType.DEALER, "800.00")):
        db_session.add(VariantPrice(
            variant_id=variant.id, segment_id=segments[code].id, currency="TRY",
            price_excl_tax=(Decimal(incl) / Decimal("1.2")).quantize(Decimal("0.01")),
            price_incl_tax=Decimal(incl), vat_rate=Decimal("20.00"),
        ))
    await db_session.commit()
    return variant


@pytest.fixture
async def dealer_user(
    db_session: AsyncSession, segments: dict[SegmentType, CustomerSegment]
) -> User:
    user = User(
        email=f"dealer-{uuid.uuid4().hex[:8]}@test.com",
        hashed_password="not-a-real-hash",
        role=UserRole.CUSTOMER,
        segment_id=segments[SegmentType.DEALER].id,
        is_active=True,
        is_verified=True,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _find_variant(client: AsyncClient, variant_id: uuid.UUID, headers=None) -> dict:
    skip = 0
    while True:
        resp = await client.get(
            "/api/v1/products/", params={"skip": skip, "limit": 100}, headers=headers
        )
        assert resp.status_code == 200
        page = resp.json()
        for product in page:
            for v in product["variants"]:
                if v["id"] == str(variant_id):
                    return v
        if len(page) < 100:
            raise AssertionError("variant not found in catalog")
        skip += 100


async def test_catalog_anonymous_gets_retail_price(client: AsyncClient, priced_variant):
    v = await _find_variant(client, priced_variant.id)
    assert v["price"]["price_incl_tax"] == "1200.00"
    assert v["list_price"]["price_incl_tax"] == "1200.00"


async def test_catalog_dealer_gets_dealer_price(
    client: AsyncClient, priced_variant, dealer_user: User
):
    v = await _find_variant(client, priced_variant.id, headers=auth_header(dealer_user))
    assert v["price"]["price_incl_tax"] == "800.00"
    assert v["list_price"]["price_incl_tax"] == "1200.00"


async def test_catalog_never_exposes_other_segment_prices(client: AsyncClient, priced_variant):
    v = await _find_variant(client, priced_variant.id)
    # origin_price is the caller's own price in the currency it was entered in,
    # never another segment's.
    assert set(v) == {
        "id",
        "sku",
        "color_name",
        "attributes",
        # Not a price: the colour's recorded weight (no shipping rule reads it).
        "weight_kg",
        "price",
        "origin_price",
        "list_price",
        "flash_sale",
        "in_stock",
        "available_quantity",
    }
    assert "800.00" not in json.dumps(v)
    # A visitor gets the stock flag alone, never a count.
    assert v["available_quantity"] is None


async def test_catalog_rejects_invalid_token(client: AsyncClient):
    resp = await client.get(
        "/api/v1/products/", headers={"Authorization": "Bearer this.is.garbage"}
    )
    assert resp.status_code == 401


async def test_catalog_limit_is_capped(client: AsyncClient):
    resp = await client.get("/api/v1/products/", params={"limit": 1000})
    assert resp.status_code == 422


# ── Product detail ───────────────────────────────────────────────────────────


async def test_product_detail_is_priced_for_the_caller(client: AsyncClient, priced_variant, dealer_user: User):
    listing = (await client.get("/api/v1/products/", params={"q": priced_variant.sku})).json()
    product_id = listing[0]["id"]

    public = (await client.get(f"/api/v1/products/{product_id}")).json()
    v = next(v for v in public["variants"] if v["id"] == str(priced_variant.id))
    assert v["price"]["price_incl_tax"] == "1200.00" and v["in_stock"] in (True, False)

    dealer = (await client.get(f"/api/v1/products/{product_id}", headers=auth_header(dealer_user))).json()
    v = next(v for v in dealer["variants"] if v["id"] == str(priced_variant.id))
    assert v["price"]["price_incl_tax"] == "800.00"
    assert v["list_price"]["price_incl_tax"] == "1200.00"


async def test_product_detail_404s(client: AsyncClient):
    assert (await client.get(f"/api/v1/products/{uuid.uuid4()}")).status_code == 404
    # Anything else is read as a slug: unknown → 404, too long → 422.
    assert (await client.get("/api/v1/products/not-a-known-slug")).status_code == 404
    assert (await client.get(f"/api/v1/products/{'x' * 256}")).status_code == 422


async def test_the_catalog_states_the_cart_rule_with_its_minimum(client, db_session, segments):
    """The "%50 Kuralı" retired on 2026-12-07 is back since 2026-12-18 with a
    minimum per product: the storefront is told both, so the visitor's
    estimate and the product page can follow checkout."""
    from app.models.catalog import Product, ProductVariant

    product = Product(base_code=f"KMR-{uuid.uuid4().hex[:6]}", name="Kömür Testi", tags=[], is_cart_rule_applied=True)
    db_session.add(product)
    await db_session.flush()
    db_session.add(ProductVariant(product_id=product.id, sku=product.base_code))
    await db_session.commit()
    page = (await client.get(f"/api/v1/products/{product.id}")).json()
    assert page["is_cart_rule_applied"] is True
    assert page["cart_rule_min_quantity"] is None  # no minimum: out of the rule
