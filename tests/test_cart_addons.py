"""The cart's "Sepetinizi Tamamlayın" strip: GET /products/cart-addons and the
picker behind it (in-stock, one-click, under 200 TL, never what the cart holds)."""

import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import products as products_api
from app.api.v1.products import pick_cart_addons
from app.models.catalog import Category, Inventory, Product, ProductVariant, VariantPrice
from app.models.user import CustomerSegment, SegmentType
from app.services.checkout_engine import CENTRAL_STOCK


# ── The picker on its own ────────────────────────────────────────────────────


def _view(price: str | None, *, in_stock: bool = True, colours: int = 1, sale: str | None = None, currency: str = "TRY"):
    def money(amount: str):
        return SimpleNamespace(currency=currency, price_incl_tax=Decimal(amount))

    variant = SimpleNamespace(
        in_stock=in_stock,
        price=money(price) if price is not None else None,
        flash_sale=SimpleNamespace(price=money(sale)) if sale else None,
    )
    return SimpleNamespace(id=uuid.uuid4(), variants=[variant] * colours)


def test_picker_takes_one_from_each_shelf_in_turn():
    folyo = [_view("20"), _view("35")]
    delici = [_view("17")]
    conta = [_view("8"), _view("10"), _view("15")]
    picked = pick_cart_addons([folyo, delici, conta], limit=5)
    assert picked == [folyo[0], delici[0], conta[0], folyo[1], conta[1]]


def test_picker_skips_what_cannot_be_one_click_under_the_limit():
    ok = _view("199.99")
    shelf = [
        _view("200"),  # not under 200
        _view("250", sale="150"),  # its live deal price is: offered
        _view("20", in_stock=False),
        _view("20", colours=2),  # a colour to choose
        _view(None),  # no price for this viewer
        _view("20", currency="USD"),
        ok,
    ]
    picked = pick_cart_addons([shelf], limit=6)
    assert picked == [shelf[1], ok]


def test_picker_offers_a_product_on_two_shelves_once():
    both = _view("20")
    other = _view("30")
    assert pick_cart_addons([[both], [both, other]], limit=6) == [both, other]


def test_picker_stops_at_the_limit_and_when_shelves_run_out():
    shelves = [[_view("10") for _ in range(5)], [_view("10") for _ in range(5)]]
    assert len(pick_cart_addons(shelves, limit=4)) == 4
    assert pick_cart_addons([[], []], limit=4) == []


# ── The endpoint ─────────────────────────────────────────────────────────────


@pytest.fixture
async def addon_shelves(db_session: AsyncSession, segments: dict[SegmentType, CustomerSegment], monkeypatch):
    """Two shelves of their own (the strip's are swapped for them):
    A: a1 20 TL, a2 250 TL, a3 30 TL sold out, a4 40 TL, a5 unpublished;
    B: b1 15 TL, b2 two colours."""
    retail_id = segments[SegmentType.RETAIL].id
    suffix = uuid.uuid4().hex[:6]
    shelf_a = Category(name=f"Folyo {suffix}", slug=f"addon-a-{suffix}")
    shelf_b = Category(name=f"Conta {suffix}", slug=f"addon-b-{suffix}")
    db_session.add_all([shelf_a, shelf_b])
    await db_session.flush()
    monkeypatch.setattr(products_api, "CART_ADDON_SHELVES", (shelf_a.slug, shelf_b.slug))

    spec = {
        "a1": (shelf_a, ["20.00"], 5, True),
        "a2": (shelf_a, ["250.00"], 5, True),
        "a3": (shelf_a, ["30.00"], 0, True),
        "a4": (shelf_a, ["40.00"], 5, True),
        "a5": (shelf_a, ["10.00"], 5, False),
        "b1": (shelf_b, ["15.00"], 5, True),
        "b2": (shelf_b, ["12.00", "12.00"], 5, True),
    }
    made: dict[str, tuple[Product, list[ProductVariant]]] = {}
    for key, (shelf, prices, stock, published) in spec.items():
        product = Product(
            base_code=f"ADD-{key}-{suffix}", name=f"Addon {key} {suffix}", tags=[],
            category_id=shelf.id, is_published=published,
        )
        db_session.add(product)
        await db_session.flush()
        variants = [
            ProductVariant(product_id=product.id, sku=f"{product.base_code}-{i}", color_name=f"Renk {i}" if len(prices) > 1 else None)
            for i in range(len(prices))
        ]
        db_session.add_all(variants)
        await db_session.flush()
        for variant, price in zip(variants, prices):
            incl = Decimal(price)
            db_session.add(VariantPrice(
                variant_id=variant.id, segment_id=retail_id, currency="TRY",
                price_excl_tax=(incl / Decimal("1.2")).quantize(Decimal("0.01")), price_incl_tax=incl,
                vat_rate=Decimal("20.00"),
            ))
            db_session.add(Inventory(variant_id=variant.id, warehouse_type=CENTRAL_STOCK, quantity=stock))
        made[key] = (product, variants)
    await db_session.commit()
    yield made

    pids = [p.id for p, _ in made.values()]
    vids = [v.id for _, vs in made.values() for v in vs]
    await db_session.execute(delete(Inventory).where(Inventory.variant_id.in_(vids)))
    await db_session.execute(delete(VariantPrice).where(VariantPrice.variant_id.in_(vids)))
    await db_session.execute(delete(ProductVariant).where(ProductVariant.id.in_(vids)))
    await db_session.execute(delete(Product).where(Product.id.in_(pids)))
    await db_session.execute(delete(Category).where(Category.id.in_([shelf_a.id, shelf_b.id])))
    await db_session.commit()


async def _addons(client: AsyncClient, **params) -> list[dict]:
    resp = await client.get("/api/v1/products/cart-addons", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_cart_addons_offer_in_stock_one_click_products_under_200(client: AsyncClient, addon_shelves):
    made = addon_shelves
    got = [p["id"] for p in await _addons(client)]
    # One from each shelf in turn: a1, b1, then a4 (a2 too dear, a3 sold out,
    # a5 unpublished, b2 has colours to choose between).
    assert got == [str(made[k][0].id) for k in ("a1", "b1", "a4")]


async def test_cart_addons_leave_out_what_is_already_in_the_cart(client: AsyncClient, addon_shelves):
    made = addon_shelves
    in_cart = [str(made["a1"][1][0].id), str(made["b2"][1][1].id)]
    got = [p["id"] for p in await _addons(client, variants=in_cart)]
    assert got == [str(made[k][0].id) for k in ("a4", "b1")]
    # And the answer carries what one click adds: the colour, its price, in stock.
    first = (await _addons(client, variants=in_cart, limit=1))[0]
    assert first["variants"][0]["id"] == str(made["a4"][1][0].id)
    assert first["variants"][0]["in_stock"] is True
    assert Decimal(first["variants"][0]["price"]["price_incl_tax"]) == Decimal("40.00")


async def test_cart_addons_limit_is_bounded(client: AsyncClient):
    resp = await client.get("/api/v1/products/cart-addons", params={"limit": 50})
    assert resp.status_code == 422
