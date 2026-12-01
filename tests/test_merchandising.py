"""A category page's own product order ("Önerilen"), and brands' description and order."""

import uuid
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.brand import Brand
from app.api.v1 import products as products_api
from app.models.catalog import (
    Category,
    CategoryProductOrder,
    Inventory,
    Product,
    ProductCategory,
    ProductVariant,
    VariantPrice,
    WarehouseType,
)
from app.models.user import SegmentType, User
from tests.conftest import auth_header


@pytest.fixture
def tag() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
async def cleanup(db_session: AsyncSession, tag: str):
    yield
    await db_session.rollback()
    tagged = select(Category.id).where(Category.slug.like(f"%{tag}%"))
    await db_session.execute(delete(CategoryProductOrder).where(CategoryProductOrder.category_id.in_(tagged)))
    await db_session.execute(Product.__table__.update().where(Product.category_id.in_(tagged)).values(category_id=None))
    await db_session.execute(delete(ProductCategory).where(ProductCategory.category_id.in_(tagged)))
    await db_session.execute(Category.__table__.update().where(Category.slug.like(f"%{tag}%")).values(parent_id=None))
    await db_session.execute(delete(Category).where(Category.slug.like(f"%{tag}%")))
    await db_session.execute(delete(Brand).where(Brand.slug.like(f"%{tag}%")))
    await db_session.commit()


async def _ids(client: AsyncClient, slug: str, **params) -> list[str]:
    return [p["id"] for p in (await client.get("/api/v1/products/", params={"category": slug, **params})).json()]


async def test_a_category_page_follows_its_own_order(
    client: AsyncClient, admin_user: User, catalog, tag: str, cleanup
):
    h = auth_header(admin_user)
    normal_v, heavy_v = catalog
    parent = (await client.post("/api/v1/admin/categories", headers=h, json={"name": f"Grup {tag}"})).json()
    child = (await client.post("/api/v1/admin/categories", headers=h, json={"name": f"Alt {tag}", "parent_id": parent["id"]})).json()
    a, b = str(normal_v.product_id), str(heavy_v.product_id)
    await client.post("/api/v1/admin/products/category", headers=h, json={"product_ids": [a, b], "category_id": child["id"]})

    by_name = await _ids(client, child["slug"])
    assert set(by_name) == {a, b}
    first, second = by_name

    # The subcategory ranks the second one first; the group keeps its own (by name).
    saved = await client.put(f"/api/v1/admin/categories/{child['id']}/product-order", headers=h, json={"product_ids": [second, first]})
    assert saved.status_code == 200, saved.text
    assert [(r["product_id"], r["position"]) for r in saved.json()] == [(second, 0), (first, 1)]
    assert await _ids(client, child["slug"]) == [second, first]
    assert await _ids(client, parent["slug"]) == by_name

    # A ranked product goes before the unranked; "newest" ignores the order.
    await client.put(f"/api/v1/admin/categories/{parent['id']}/product-order", headers=h, json={"product_ids": [second]})
    assert await _ids(client, parent["slug"]) == [second, first]
    rows = (await client.get(f"/api/v1/admin/categories/{parent['id']}/product-order", headers=h)).json()
    assert [r["position"] for r in rows] == [0, None]
    assert set(await _ids(client, parent["slug"], sort="newest")) == {a, b}

    # Clearing it brings back the order by name.
    await client.put(f"/api/v1/admin/categories/{child['id']}/product-order", headers=h, json={"product_ids": []})
    assert await _ids(client, child["slug"]) == by_name

    for bad in ([first, first], [str(uuid.uuid4())]):
        resp = await client.put(f"/api/v1/admin/categories/{child['id']}/product-order", headers=h, json={"product_ids": bad})
        assert resp.status_code == 422, resp.text
    assert (await client.get("/api/v1/admin/categories/999999/product-order", headers=h)).status_code == 404


async def test_products_kept_at_the_bottom_come_last(
    client: AsyncClient, admin_user: User, catalog, tag: str, cleanup
):
    h = auth_header(admin_user)
    normal_v, heavy_v = catalog
    cat = (await client.post("/api/v1/admin/categories", headers=h, json={"name": f"Dip {tag}"})).json()
    a, b = str(normal_v.product_id), str(heavy_v.product_id)
    await client.post("/api/v1/admin/products/category", headers=h, json={"product_ids": [a, b], "category_id": cat["id"]})
    first, second = await _ids(client, cat["slug"])
    url = f"/api/v1/admin/categories/{cat['id']}/product-order"
    zones = lambda rows: [(r["product_id"], r["position"], r["bottom"]) for r in rows]  # noqa: E731

    # The first by name kept at the bottom: the unranked one (as a product added later would) comes before it.
    saved = await client.put(url, headers=h, json={"product_ids": [], "bottom_ids": [first]})
    assert saved.status_code == 200, saved.text
    assert zones(saved.json()) == [(second, None, False), (first, 0, True)]
    assert await _ids(client, cat["slug"]) == [second, first]

    # The bottom keeps its own order; the top still leads.
    saved = await client.put(url, headers=h, json={"product_ids": [], "bottom_ids": [second, first]})
    assert zones(saved.json()) == [(second, 0, True), (first, 1, True)]
    assert await _ids(client, cat["slug"]) == [second, first]
    saved = await client.put(url, headers=h, json={"product_ids": [second], "bottom_ids": [first]})
    assert zones(saved.json()) == [(second, 0, False), (first, 0, True)]
    assert await _ids(client, cat["slug"]) == [second, first]
    assert zones((await client.get(url, headers=h)).json()) == [(second, 0, False), (first, 0, True)]

    # A client that sends only the top (as before) clears the bottom too.
    saved = await client.put(url, headers=h, json={"product_ids": [second]})
    assert zones(saved.json()) == [(second, 0, False), (first, None, False)]

    # A product in both parts, or a stranger at the bottom, is refused.
    for body in ({"product_ids": [first], "bottom_ids": [first]}, {"product_ids": [], "bottom_ids": [str(uuid.uuid4())]}):
        resp = await client.put(url, headers=h, json=body)
        assert resp.status_code == 422, resp.text


async def test_the_order_editor_is_for_admins(client: AsyncClient, customer_user: User):
    for method in ("get", "put"):
        resp = await client.request(
            method.upper(), "/api/v1/admin/categories/1/product-order", headers=auth_header(customer_user), json={"product_ids": []}
        )
        assert resp.status_code == 403


async def test_brands_have_a_description_and_an_order(client: AsyncClient, admin_user: User, tag: str, cleanup):
    h = auth_header(admin_user)
    one = (await client.post("/api/v1/admin/brands", headers=h, json={"name": f"Bir {tag}", "description": "  Türk zanaatı.  "})).json()
    two = (await client.post("/api/v1/admin/brands", headers=h, json={"name": f"İki {tag}", "description": "   "})).json()
    assert one["description"] == "Türk zanaatı." and two["description"] is None
    public = {b["id"]: b for b in (await client.get("/api/v1/brands/")).json()}
    assert public[one["id"]]["description"] == "Türk zanaatı."

    everyone = [b["id"] for b in (await client.get("/api/v1/admin/brands", headers=h)).json()]
    wanted = [two["id"], one["id"]] + [i for i in everyone if i not in (one["id"], two["id"])]
    ordered = await client.put("/api/v1/admin/brands/order", headers=h, json={"ids": wanted})
    assert ordered.status_code == 200, ordered.text
    assert [b["id"] for b in ordered.json()][:2] == [two["id"], one["id"]]
    assert (await client.put("/api/v1/admin/brands/order", headers=h, json={"ids": [one["id"], one["id"]]})).status_code == 422
    assert (await client.put("/api/v1/admin/brands/order", headers=h, json={"ids": [999999]})).status_code == 404


async def _rus_set(db: AsyncSession, retail_id: int, name: str, stock: int) -> str:
    """A published product with one colour, priced for retail, `stock` in the central pool."""
    code = f"T{uuid.uuid4().hex[:8]}"
    product = Product(base_code=code, name=name, tags=[])
    db.add(product)
    await db.flush()
    variant = ProductVariant(product_id=product.id, sku=code)
    db.add(variant)
    await db.flush()
    db.add(VariantPrice(
        variant_id=variant.id, segment_id=retail_id, currency="TRY",
        price_excl_tax=Decimal("833.33"), price_incl_tax=Decimal("1000.00"), vat_rate=Decimal("20.00"),
    ))
    db.add(Inventory(variant_id=variant.id, warehouse_type=WarehouseType.RETAIL_STOCK, quantity=stock))
    await db.commit()
    return str(product.id)


async def test_a_group_in_thin_first_opens_with_its_thin_brands(
    client: AsyncClient, admin_user: User, db_session: AsyncSession, segments, tag: str, cleanup, monkeypatch
):
    """/rus-takimlar's "Önerilen": the products of its 1–2 product brands first
    (sold out still last), live as a brand grows; its other views keep their order."""
    h = auth_header(admin_user)
    retail_id = segments[SegmentType.RETAIL].id
    new = lambda name, parent=None: client.post(  # noqa: E731
        "/api/v1/admin/categories", headers=h, json={"name": f"{name} {tag}", **({"parent_id": parent} if parent else {})}
    )
    group = (await new("Rus")).json()
    other_group = (await new("Klasik")).json()
    big, thin, single = [(await new(n, group["id"])).json() for n in ("Buyuk", "Ince", "Tek")]
    monkeypatch.setattr(products_api, "THIN_FIRST", frozenset({group["slug"]}))

    a1, a2, a3 = [await _rus_set(db_session, retail_id, f"A{i} {tag}", 5) for i in (1, 2, 3)]
    z1 = await _rus_set(db_session, retail_id, f"Z1 {tag}", 5)
    z2 = await _rus_set(db_session, retail_id, f"Z2 {tag}", 0)  # sold out
    z3 = await _rus_set(db_session, retail_id, f"Z3 {tag}", 5)
    place = lambda ids, cat: client.post(  # noqa: E731
        "/api/v1/admin/products/category", headers=h, json={"product_ids": ids, "category_id": cat["id"]}
    )
    for ids, cat in (([a1, a2, a3], big), ([z1, z2], thin), ([z3], single)):
        assert (await place(ids, cat)).status_code == 200

    # The thin brands' products lead the group; the sold out one stays last.
    assert await _ids(client, group["slug"]) == [z1, z3, a1, a2, a3, z2]
    assert await _ids(client, group["slug"], lang="en") == [z1, z3, a1, a2, a3, z2]
    # Their own pages and "newest" keep their order; a search is not reordered.
    assert await _ids(client, thin["slug"]) == [z1, z2]
    assert await _ids(client, big["slug"]) == [a1, a2, a3]
    assert set(await _ids(client, group["slug"], sort="newest")) == {a1, a2, a3, z1, z2, z3}

    # A group not in THIN_FIRST keeps the order by name.
    moved = [(await new(n, other_group["id"])).json() for n in ("Buyuk2", "Ince2")]
    b1, b2, b3, y1 = [await _rus_set(db_session, retail_id, f"{n} {tag}", 5) for n in ("B1", "B2", "B3", "Y1")]
    await place([b1, b2, b3], moved[0])
    await place([y1], moved[1])
    assert await _ids(client, other_group["slug"]) == [b1, b2, b3, y1]

    # A brand reaching three products is no longer thin: it goes back among the rest.
    z4, z5 = [await _rus_set(db_session, retail_id, f"Z{i} {tag}", 5) for i in (4, 5)]
    assert (await place([z4, z5], single)).status_code == 200
    assert await _ids(client, group["slug"]) == [z1, a1, a2, a3, z3, z4, z5, z2]
