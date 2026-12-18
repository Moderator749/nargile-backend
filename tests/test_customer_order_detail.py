""""Siparişlerim" › Detay: GET /orders/{id or number} for the order's own buyer.

Isolation (another customer's order is a 404 by id and by number), the lines
with their products (name, colour, code, photo, link), a deleted or unpublished
product shown by name only, names in the asked language, and the amounts as the
order recorded them.
"""

import uuid
from decimal import Decimal

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Product, ProductVariant
from app.models.user import CustomerSegment, SegmentType, User, UserRole
from tests.conftest import ADDRESS, CONSENTS, auth_header


async def _another_customer(db: AsyncSession, segments: dict[SegmentType, CustomerSegment]) -> User:
    user = User(
        email=f"other-{uuid.uuid4().hex[:8]}@test.com",
        hashed_password="not-a-real-hash",
        role=UserRole.CUSTOMER,
        segment_id=segments[SegmentType.RETAIL].id,
        is_active=True,
        is_verified=True,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _place(client: AsyncClient, user: User, lines: list[tuple[ProductVariant, int]], method="BANK_TRANSFER") -> dict:
    resp = await client.post(
        "/api/v1/orders/checkout",
        headers=auth_header(user),
        json={
            **CONSENTS,
            "payment_method": method,
            "items": [{"variant_id": str(v.id), "quantity": q} for v, q in lines],
            "shipping_address": ADDRESS,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _product_of(db: AsyncSession, variant: ProductVariant) -> Product:
    product = await db.get(Product, variant.product_id)
    assert product is not None
    return product


async def test_detail_is_scoped_to_the_buyer_by_id_and_by_number(
    client: AsyncClient, db_session: AsyncSession, catalog, customer_user: User, admin_user: User, segments
):
    normal_v, _ = catalog
    order = await _place(client, customer_user, [(normal_v, 1)])
    stranger = await _another_customer(db_session, segments)

    for ref in (order["id"], order["order_number"], order["order_number"].lower()):
        own = await client.get(f"/api/v1/orders/{ref}", headers=auth_header(customer_user))
        assert own.status_code == 200, (ref, own.text)
        assert own.json()["id"] == order["id"]

    # Another customer — or an admin on the customer route — gets 404 by either key:
    # the same answer as for an order that does not exist.
    for who in (stranger, admin_user):
        for ref in (order["id"], order["order_number"]):
            resp = await client.get(f"/api/v1/orders/{ref}", headers=auth_header(who))
            assert resp.status_code == 404, (who.email, ref)
            assert resp.json()["detail"] == "Order not found"

    for ref in (str(uuid.uuid4()), "NM-DOES-NOT-EXIST", "x", "' OR 1=1 --"):
        assert (await client.get(f"/api/v1/orders/{ref}", headers=auth_header(customer_user))).status_code == 404

    assert (await client.get(f"/api/v1/orders/{order['order_number']}")).status_code in (401, 403)


async def test_lines_carry_their_products_and_the_amounts_add_up(
    client: AsyncClient, db_session: AsyncSession, catalog, customer_user: User
):
    normal_v, heavy_v = catalog
    normal_v.color_name = "Kırmızı"
    product = await _product_of(db_session, normal_v)
    product.image_url = "/api/backend/media/products/normal.webp"
    await db_session.commit()

    order = await _place(client, customer_user, [(normal_v, 2), (heavy_v, 3)])
    body = (await client.get(f"/api/v1/orders/{order['id']}", headers=auth_header(customer_user))).json()

    items = {i["sku"]: i for i in body["items"]}
    assert set(items) == {normal_v.sku, heavy_v.sku}
    red = items[normal_v.sku]
    assert red["product_name"] == "Normal Nargile"
    assert red["color_name"] == "Kırmızı"
    assert red["product_code"] == product.base_code
    assert red["product_slug"] == product.slug and red["product_slug"]
    assert red["product_id"] == str(product.id)
    assert red["image_url"] == "/api/backend/media/products/normal.webp"
    assert red["quantity"] == 2
    assert Decimal(red["unit_price"]) * 2 == Decimal(red["line_total"])
    coal = items[heavy_v.sku]
    assert coal["product_name"] == "Odun Komuru" and coal["color_name"] is None and coal["quantity"] == 3
    assert coal["image_url"] is None                     # no photo on file: the page shows its placeholder

    subtotal = Decimal(body["subtotal"])
    assert subtotal == sum(Decimal(i["line_total"]) for i in body["items"]) == Decimal(body["total_amount"])
    discount = Decimal(body["discount_amount"])
    assert discount > 0                                  # havale/EFT took something off
    assert Decimal(body["other_discount"]) + Decimal(body["points_discount"]) + Decimal(body["recovery_discount"]) == discount
    assert Decimal(body["grand_total"]) == subtotal - discount + Decimal(body["shipping_cost"])
    # Delivery as entered at checkout.
    assert body["shipping_address"]["city"] == ADDRESS["city"]
    assert body["shipping_address"]["line"] == ADDRESS["line"]
    # Nothing internal leaks.
    assert "internal_note" not in body and "unit_cost" not in red and "stock_warehouse" not in red


async def test_deleted_or_unpublished_product_is_shown_by_name_only(
    client: AsyncClient, db_session: AsyncSession, catalog, customer_user: User
):
    normal_v, heavy_v = catalog
    for v in (normal_v, heavy_v):
        (await _product_of(db_session, v)).image_url = "/api/backend/media/products/x.webp"
    await db_session.commit()
    order = await _place(client, customer_user, [(normal_v, 1), (heavy_v, 1)])

    gone = await _product_of(db_session, normal_v)
    gone.is_deleted = True
    gone.is_published = False
    hidden = await _product_of(db_session, heavy_v)
    hidden.is_published = False
    await db_session.commit()

    body = (await client.get(f"/api/v1/orders/{order['id']}", headers=auth_header(customer_user))).json()
    items = {i["sku"]: i for i in body["items"]}
    for sku, name in ((normal_v.sku, "Normal Nargile"), (heavy_v.sku, "Odun Komuru")):
        line = items[sku]
        assert line["product_name"] == name
        assert line["product_slug"] is None              # no link to a page that 404s
        assert line["image_url"] is None
        assert Decimal(line["line_total"]) > 0           # the line and its price stay


async def test_names_in_the_asked_language_with_turkish_fallback(
    client: AsyncClient, db_session: AsyncSession, catalog, customer_user: User
):
    normal_v, heavy_v = catalog
    (await _product_of(db_session, normal_v)).translations = {
        "en": {"name": "Normal Hookah"},
        "ar": {"name": "نرجيلة عادية"},
    }
    await db_session.commit()
    order = await _place(client, customer_user, [(normal_v, 1), (heavy_v, 1)])

    def names(resp) -> dict[str, str]:
        return {i["sku"]: i["product_name"] for i in resp.json()["items"]}

    url = f"/api/v1/orders/{order['order_number']}"
    tr = names(await client.get(url, headers=auth_header(customer_user)))
    en = names(await client.get(url, params={"lang": "en"}, headers=auth_header(customer_user)))
    ar = names(await client.get(url, params={"lang": "ar"}, headers=auth_header(customer_user)))
    assert tr == {normal_v.sku: "Normal Nargile", heavy_v.sku: "Odun Komuru"}
    assert en == {normal_v.sku: "Normal Hookah", heavy_v.sku: "Odun Komuru"}     # untranslated → Turkish
    assert ar == {normal_v.sku: "نرجيلة عادية", heavy_v.sku: "Odun Komuru"}
    junk = names(await client.get(url, params={"lang": "xx"}, headers=auth_header(customer_user)))
    assert junk == tr


async def test_card_order_detail_has_no_discount_and_list_stays_light(
    client: AsyncClient, catalog, customer_user: User
):
    normal_v, _ = catalog
    order = await _place(client, customer_user, [(normal_v, 1)], method="CREDIT_CARD")
    body = (await client.get(f"/api/v1/orders/{order['id']}", headers=auth_header(customer_user))).json()
    assert Decimal(body["other_discount"]) == Decimal(body["points_discount"]) == Decimal("0")
    assert Decimal(body["grand_total"]) == Decimal(body["subtotal"]) + Decimal(body["shipping_cost"])
    # The list keeps its own shape (no catalogue lookups per order).
    listing = (await client.get("/api/v1/orders", headers=auth_header(customer_user))).json()
    assert "product_name" not in listing[0]["items"][0] and "grand_total" not in listing[0]
