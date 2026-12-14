"""Müşteri yorumları: the signed link of a delivered order, a member's review,
the guards (honeypot, rate limit, one per order/member and product), the
panel's approve/reject/reply, and stars that count approved reviews only."""

import uuid
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import reviews as reviews_api
from app.models.catalog import Inventory, Product, ProductVariant, VariantPrice, WarehouseType
from app.models.order import Order, OrderItem, OrderStatus, PaymentMethod
from app.models.review import ProductReview
from app.models.user import SegmentType, User, UserRole
from app.services import reviews, storefront_cache
from tests.conftest import auth_header

D = Decimal


async def _no_refresh() -> None:
    return None


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    reviews_api._recent.clear()
    monkeypatch.setattr(storefront_cache, "request_refresh", lambda: None)
    monkeypatch.setattr(storefront_cache, "refresh_now", _no_refresh)
    yield
    reviews_api._recent.clear()


async def _product(db: AsyncSession, segments) -> Product:
    tag = uuid.uuid4().hex[:6]
    product = Product(base_code=f"RV-{tag}", name=f"Yorum Ürünü {tag}", slug=f"yorum-urunu-{tag}", tags=[], is_published=True)
    db.add(product)
    await db.flush()
    variant = ProductVariant(product_id=product.id, sku=f"RV-{tag}")
    db.add(variant)
    await db.flush()
    db.add(VariantPrice(variant_id=variant.id, segment_id=segments[SegmentType.RETAIL].id, currency="TRY",
                        price_excl_tax=D("100.00"), price_incl_tax=D("120.00"), vat_rate=D("20.00")))
    db.add(Inventory(variant_id=variant.id, warehouse_type=WarehouseType.RETAIL_STOCK, quantity=5))
    await db.commit()
    product.variant = variant
    return product


async def _order(db: AsyncSession, user: User, product: Product, status: OrderStatus = OrderStatus.DELIVERED) -> Order:
    order = Order(
        order_number=f"TST-{uuid.uuid4().hex[:10].upper()}", user_id=user.id, total_amount=D("120.00"),
        shipping_cost=D("0"), discount_amount=D("0"), payment_method=PaymentMethod.BANK_TRANSFER, status=status,
        shipping_address={"full_name": "Ayşe Nur Demir"},
        items=[OrderItem(variant_id=product.variant.id, quantity=1, unit_price=D("120.00"), line_total=D("120.00"),
                         stock_warehouse=WarehouseType.RETAIL_STOCK)],
    )
    db.add(order)
    await db.commit()
    return order


def _body(product: Product, **over) -> dict:
    return {"product_id": str(product.id), "rating": 5, "comment": "Paketleme sağlam, ürün açıklamadaki gibi geldi.", **over}


async def test_the_signed_link_takes_a_verified_review_once_per_product(
    client: AsyncClient, db_session: AsyncSession, segments, customer_user: User
):
    product = await _product(db_session, segments)
    order = await _order(db_session, customer_user, product)
    token = reviews.token_for(order.id)

    info = (await client.get("/api/v1/reviews/order", params={"token": token})).json()
    assert info["author_name"] == "Ayşe D." and [p["reviewed"] for p in info["products"]] == [False]

    ok = await client.post("/api/v1/reviews/order", params={"token": token}, json=_body(product))
    assert ok.status_code == 201, ok.text
    review = await db_session.scalar(select(ProductReview).where(ProductReview.order_id == order.id))
    assert review.is_verified_purchase and review.status == "pending" and review.author_name == "Ayşe D."

    again = await client.post("/api/v1/reviews/order", params={"token": token}, json=_body(product))
    assert again.status_code == 422
    assert (await client.get("/api/v1/reviews/order", params={"token": token})).json()["products"][0]["reviewed"] is True


async def test_a_bad_token_or_an_undelivered_order_is_refused(
    client: AsyncClient, db_session: AsyncSession, segments, customer_user: User
):
    product = await _product(db_session, segments)
    shipped = await _order(db_session, customer_user, product, OrderStatus.SHIPPED)
    assert (await client.get("/api/v1/reviews/order", params={"token": reviews.token_for(shipped.id)})).status_code == 404
    forged = reviews.token_for(shipped.id)[:-3] + "abc"
    assert (await client.get("/api/v1/reviews/order", params={"token": forged})).status_code == 404
    other = await _product(db_session, segments)
    delivered = await _order(db_session, customer_user, product)
    not_in_order = await client.post("/api/v1/reviews/order", params={"token": reviews.token_for(delivered.id)}, json=_body(other))
    assert not_in_order.status_code == 422


async def test_a_member_is_verified_only_with_a_delivered_order(
    client: AsyncClient, db_session: AsyncSession, segments, customer_user: User
):
    headers = auth_header(customer_user)
    bought, browsed = await _product(db_session, segments), await _product(db_session, segments)
    await _order(db_session, customer_user, bought)
    assert (await client.post("/api/v1/reviews", headers=headers, json=_body(bought))).status_code == 201
    assert (await client.post("/api/v1/reviews", headers=headers, json=_body(browsed, rating=3))).status_code == 201
    rows = {r.product_id: r for r in (await db_session.scalars(select(ProductReview).where(ProductReview.user_id == customer_user.id))).all()}
    assert rows[bought.id].is_verified_purchase is True and rows[browsed.id].is_verified_purchase is False
    assert (await client.post("/api/v1/reviews", headers=headers, json=_body(bought))).status_code == 422
    assert (await client.post("/api/v1/reviews", json=_body(bought))).status_code == 401


@pytest.mark.parametrize("over", [{"rating": 0}, {"rating": 6}, {"comment": "kısa"}, {"comment": "x" * 2001}])
async def test_bad_reviews_are_refused(client: AsyncClient, db_session: AsyncSession, segments, customer_user: User, over):
    product = await _product(db_session, segments)
    assert (await client.post("/api/v1/reviews", headers=auth_header(customer_user), json=_body(product, **over))).status_code == 422


async def test_honeypot_and_rate_limit(client: AsyncClient, db_session: AsyncSession, segments, customer_user: User):
    headers = auth_header(customer_user)
    product = await _product(db_session, segments)
    trap = await client.post("/api/v1/reviews", headers=headers, json=_body(product, website="http://spam"))
    assert trap.status_code == 201
    assert await db_session.scalar(select(ProductReview.id).where(ProductReview.product_id == product.id)) is None
    codes = [(await client.post("/api/v1/reviews", headers=headers, json=_body(product, website="x"))).status_code
             for _ in range(reviews_api.RATE_LIMIT)]
    assert codes[-1] == 429


async def test_only_approved_reviews_show_and_count(
    client: AsyncClient, db_session: AsyncSession, segments, customer_user: User, admin_user: User
):
    admin, member = auth_header(admin_user), auth_header(customer_user)
    product = await _product(db_session, segments)
    await _order(db_session, customer_user, product)
    await client.post("/api/v1/reviews", headers=member, json=_body(product, rating=4))

    summary = (await client.get(f"/api/v1/reviews/product/{product.id}")).json()
    assert summary["count"] == 0 and summary["average"] is None and summary["reviews"] == []
    card = (await client.get(f"/api/v1/products/{product.slug}")).json()
    assert card["rating_count"] == 0 and card["rating_average"] is None

    page = (await client.get("/api/v1/admin/reviews", headers=admin, params={"status": "pending"})).json()
    mine = next(i for i in page["items"] if i["product_id"] == str(product.id))
    assert page["pending_count"] >= 1
    assert (await client.get("/api/v1/admin/reviews", headers=member)).status_code == 403

    done = await client.patch(f"/api/v1/admin/reviews/{mine['id']}", headers=admin,
                              json={"status": "approved", "admin_reply": "Teşekkür ederiz."})
    assert done.status_code == 200 and done.json()["approved_at"]
    summary = (await client.get(f"/api/v1/reviews/product/{product.id}")).json()
    assert (summary["count"], D(summary["average"])) == (1, D("4.0"))
    assert summary["reviews"][0]["admin_reply"] == "Teşekkür ederiz." and summary["reviews"][0]["is_verified_purchase"]
    card = (await client.get(f"/api/v1/products/{product.slug}")).json()
    assert (card["rating_count"], D(card["rating_average"])) == (1, D("4.0"))

    await client.patch(f"/api/v1/admin/reviews/{mine['id']}", headers=admin, json={"status": "rejected"})
    assert (await client.get(f"/api/v1/reviews/product/{product.id}")).json()["count"] == 0


async def test_what_a_visitor_sees_drops_the_storefront_cache_at_once(
    client: AsyncClient, db_session: AsyncSession, segments, customer_user: User, admin_user: User, monkeypatch
):
    """Approve, reply to an approved one, un-approve: the product page redraws
    on its next visit, without the batching wait. Rejecting a review nobody
    could see drops nothing."""
    calls: list[int] = []

    async def counted() -> None:
        calls.append(1)

    monkeypatch.setattr(storefront_cache, "refresh_now", counted)
    admin, member = auth_header(admin_user), auth_header(customer_user)
    product = await _product(db_session, segments)
    await _order(db_session, customer_user, product)
    await client.post("/api/v1/reviews", headers=member, json=_body(product, rating=5))
    review_id = (await db_session.scalar(select(ProductReview.id).where(ProductReview.product_id == product.id)))
    url = f"/api/v1/admin/reviews/{review_id}"

    async def patch(body: dict) -> int:
        before = len(calls)
        assert (await client.patch(url, headers=admin, json=body)).status_code == 200
        return len(calls) - before

    assert await patch({"status": "rejected"}) == 0  # was never shown
    assert await patch({"status": "approved"}) == 1
    assert await patch({"status": "approved"}) == 0  # nothing changed
    assert await patch({"admin_reply": "Teşekkürler!"}) == 1
    assert await patch({"status": "rejected"}) == 1  # taken off the page
    assert await patch({"admin_reply": "Not"}) == 0  # on a hidden review


@pytest.mark.parametrize("full, shown", [("Ahmet Yılmaz", "Ahmet Y."), ("Ayşe Nur Demir", "Ayşe D."), ("Can", "Can"), ("", "Müşteri"), (None, "Müşteri")])
def test_names_are_masked(full, shown):
    assert reviews.mask_name(full) == shown
