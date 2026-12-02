"""Sultan Puan is earned on what the customer pays for the goods.

`wallet.earning_base`: the goods' total less every discount — ciro, havale,
"Kurtarma İndirimi" and the Sultan Puan spent — never shipping. Spending points
does not stop an order from earning; it earns on what is left to pay, and the
band and the annual ceiling are judged on that too.

Covers:
- ₺4,000 with 2,000 points spent → ₺2,000 paid → points on ₺2,000 (preview = award)
- Paid in full with points → 0 points, and nothing toward the annual bonus
- No points spent → unchanged (card); a transfer's havale discount comes off
- Points bring an order under the band → it counts toward the annual bonus
- Cancellation / return: the points earned are void, the points spent come back
- No double award on a repeated approval or a second call
- Orders paid before NET_EARNING_SINCE keep counting their goods' total
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Inventory, Product, ProductVariant, VariantPrice, WarehouseType
from app.models.loyalty import LoyaltyLedger, PointSource, TransactionType
from app.models.order import Order
from app.models.user import SegmentType, User
from app.services.wallet import NET_EARNING_SINCE, award_for_paid_order, earning_base, net_paid
from tests.conftest import auth_header
from tests.test_operations import _approve, _checkout
from tests.test_sultan_puan import _set_loyalty, _wallet, restore_defaults  # noqa: F401 (autouse)

FLAT = {"band_min": Decimal("0"), "band_max": Decimal("1000000")}  # 10% on any order, for the ₺4,000 example


async def _variant(db: AsyncSession, segments, price: str) -> ProductVariant:
    suffix = uuid.uuid4().hex[:6]
    product = Product(base_code=f"SPN-{suffix}", name="Net Puan Ürünü", tags=[])
    db.add(product)
    await db.flush()
    variant = ProductVariant(product_id=product.id, sku=f"SPN-{suffix}")
    db.add(variant)
    await db.flush()
    gross = Decimal(price)
    db.add(VariantPrice(
        variant_id=variant.id, segment_id=segments[SegmentType.RETAIL].id, currency="TRY",
        price_excl_tax=(gross / Decimal("1.18")).quantize(Decimal("0.01")), price_incl_tax=gross,
        vat_rate=Decimal("18.00"),
    ))
    db.add(Inventory(variant_id=variant.id, warehouse_type=WarehouseType.RETAIL_STOCK, quantity=100))
    await db.commit()
    return variant


async def _give_points(db: AsyncSession, user: User, amount: int) -> None:
    db.add(LoyaltyLedger(
        user_id=user.id, amount=amount, transaction_type=TransactionType.ADJUSTMENT,
        source=PointSource.ADMIN, expires_at=datetime.now(timezone.utc) + timedelta(days=60),
    ))
    await db.commit()


async def _quote(client, user, variant, qty=1, points=0, payment_method="CREDIT_CARD") -> dict:
    resp = await client.post(
        "/api/v1/orders/calculate-cart",
        headers=auth_header(user),
        json={"payment_method": payment_method, "points_to_redeem": points,
              "items": [{"variant_id": str(variant.id), "quantity": qty}]},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _order(client, user, variant, qty=1, points=0, payment_method="CREDIT_CARD") -> dict:
    resp = await _checkout(client, user, variant, qty=qty, payment_method=payment_method, points_to_redeem=points)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _approved(client, admin, order_id) -> int:
    resp = await _approve(client, admin, order_id)
    assert resp.status_code == 200, resp.text
    return resp.json()["loyalty_points_awarded"]


# ── The rule itself ──────────────────────────────────────────────────────────


def test_net_paid_is_the_goods_less_every_discount_never_below_zero():
    assert net_paid(Decimal("4000.00"), Decimal("2000.00")) == Decimal("2000.00")
    assert net_paid(Decimal("4000.00"), Decimal("4000.00")) == Decimal("0.00")
    assert net_paid(Decimal("4000.00"), Decimal("4500.00")) == Decimal("0.00")
    order = SimpleNamespace(total_amount=Decimal("25000.00"), discount_amount=Decimal("1250.00"))
    assert earning_base(order) == Decimal("23750.00")


# ── The owner's example: ₺4,000, 2,000 points spent ─────────────────────────


async def test_points_spent_still_earn_on_the_money_paid(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, segments
):
    await _set_loyalty(client, admin_user, **FLAT)
    v4000 = await _variant(db_session, segments, "4000.00")
    await _give_points(db_session, customer_user, 2000)

    quote = await _quote(client, customer_user, v4000, points=2000)
    assert Decimal(quote["subtotal"]) == Decimal("4000.00")
    assert Decimal(quote["points_discount"]) == Decimal("2000.00")
    assert Decimal(quote["net_total"]) == Decimal("2000.00")  # shipping is free from ₺3,000
    assert quote["loyalty_points_to_earn"] == 200  # 10% of the ₺2,000 paid, not of ₺4,000

    order = await _order(client, customer_user, v4000, points=2000)
    assert await _approved(client, admin_user, order["id"]) == 200  # the preview is what is granted
    wallet = await _wallet(client, customer_user)
    assert wallet["balance"] == 200  # 2,000 − 2,000 spent + 200 earned


async def test_paid_in_full_with_points_earns_nothing(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, segments
):
    await _set_loyalty(client, admin_user, **FLAT)
    v4000 = await _variant(db_session, segments, "4000.00")
    await _give_points(db_session, customer_user, 4000)

    quote = await _quote(client, customer_user, v4000, points=4000)
    assert Decimal(quote["net_total"]) == Decimal("0.00")
    assert quote["loyalty_points_to_earn"] == 0

    order = await _order(client, customer_user, v4000, points=4000)
    assert await _approved(client, admin_user, order["id"]) == 0
    wallet = await _wallet(client, customer_user)
    assert wallet["balance"] == 0
    assert Decimal(wallet["milestone"]["spent"]) == 0  # ₺0 paid adds nothing toward the annual bonus


# ── No points spent ──────────────────────────────────────────────────────────


async def test_without_points_a_card_order_earns_as_before(
    client: AsyncClient, admin_user: User, customer_user: User, catalog
):
    normal_v, _ = catalog  # ₺5,000
    assert (await _quote(client, customer_user, normal_v, qty=5))["loyalty_points_to_earn"] == 2500
    order = await _order(client, customer_user, normal_v, qty=5)
    assert await _approved(client, admin_user, order["id"]) == 2500


async def test_a_transfers_havale_discount_comes_off_what_is_earned_on(
    client: AsyncClient, admin_user: User, customer_user: User, catalog
):
    normal_v, _ = catalog
    # ₺25,000 less 5% havale = ₺23,750 paid → 2,375 points.
    assert (await _quote(client, customer_user, normal_v, qty=5, payment_method="BANK_TRANSFER"))[
        "loyalty_points_to_earn"
    ] == 2375
    order = await _order(client, customer_user, normal_v, qty=5, payment_method="BANK_TRANSFER")
    assert await _approved(client, admin_user, order["id"]) == 2375


# ── The live band and the annual bonus ("kumbara") ──────────────────────────


async def test_points_that_bring_an_order_under_the_band_count_toward_the_annual_bonus(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, catalog
):
    """Live rules: 10% from ₺20,000 to ₺29,999.99; the annual 1,000 once orders
    under ₺20,000 reach ₺20,000. ₺25,000 with 6,000 points spent is ₺19,000
    paid: no band award, but ₺19,000 toward the bonus — which the next ₺5,000
    order completes."""
    normal_v, _ = catalog
    await _give_points(db_session, customer_user, 6000)

    quote = await _quote(client, customer_user, normal_v, qty=5, points=6000)
    assert quote["loyalty_points_to_earn"] == 0
    order = await _order(client, customer_user, normal_v, qty=5, points=6000)
    assert await _approved(client, admin_user, order["id"]) == 0
    assert Decimal((await _wallet(client, customer_user))["milestone"]["spent"]) == Decimal("19000.00")

    nxt = await _order(client, customer_user, normal_v)
    assert await _approved(client, admin_user, nxt["id"]) == 1000  # ₺24,000 ≥ ₺20,000: the annual bonus


async def test_a_band_order_with_some_points_earns_on_the_rest(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, catalog
):
    """₺30,000 is above the band alone; less its 5% ciro discount and 3,000
    points it is ₺25,500 paid — inside the band — so 2,550 points, granted as previewed."""
    normal_v, _ = catalog
    await _give_points(db_session, customer_user, 3000)
    quote = await _quote(client, customer_user, normal_v, qty=6, points=3000)
    assert Decimal(quote["volume_discount_amount"]) == Decimal("1500.00")
    assert Decimal(quote["net_total"]) == Decimal("25500.00")
    assert quote["loyalty_points_to_earn"] == 2550
    order = await _order(client, customer_user, normal_v, qty=6, points=3000)
    assert await _approved(client, admin_user, order["id"]) == 2550


# ── Cancellation, return, double award ───────────────────────────────────────


async def test_cancelling_voids_the_points_earned_and_returns_the_points_spent(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, segments
):
    await _set_loyalty(client, admin_user, **FLAT)
    v4000 = await _variant(db_session, segments, "4000.00")
    await _give_points(db_session, customer_user, 2000)
    order = await _order(client, customer_user, v4000, points=2000)
    assert await _approved(client, admin_user, order["id"]) == 200
    assert (await _wallet(client, customer_user))["balance"] == 200

    resp = await client.post(
        f"/api/v1/admin/orders/{order['id']}/cancel", headers=auth_header(admin_user), json={"reason": "müşteri iptali"}
    )
    assert resp.status_code == 200, resp.text
    wallet = await _wallet(client, customer_user)
    assert wallet["balance"] == 2000  # the 2,000 spent are back, the 200 earned are void
    assert Decimal(wallet["milestone"]["spent"]) == 0
    # The ledger itself is untouched: the rows are still there, read as void.
    rows = (await db_session.scalars(select(LoyaltyLedger).where(LoyaltyLedger.order_id == uuid.UUID(order["id"])))).all()
    assert sorted((r.transaction_type.value if hasattr(r.transaction_type, "value") else r.transaction_type, r.amount)
                  for r in rows) == [("EARNED", 200), ("SPENT", 2000)]


async def test_a_return_voids_the_points_earned_and_returns_the_points_spent(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, segments
):
    await _set_loyalty(client, admin_user, **FLAT)
    v4000 = await _variant(db_session, segments, "4000.00")
    await _give_points(db_session, customer_user, 1000)
    order = await _order(client, customer_user, v4000, points=1000)
    assert await _approved(client, admin_user, order["id"]) == 300  # ₺3,000 paid
    h = auth_header(admin_user)
    assert (await client.post(f"/api/v1/admin/orders/{order['id']}/deliver-in-store", headers=h)).status_code == 200
    resp = await client.post(
        f"/api/v1/admin/orders/{order['id']}/return", headers=h, json={"reason": "iade", "restock": True}
    )
    assert resp.status_code == 200, resp.text
    assert (await _wallet(client, customer_user))["balance"] == 1000


async def test_an_order_is_never_awarded_twice(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, segments
):
    await _set_loyalty(client, admin_user, **FLAT)
    v4000 = await _variant(db_session, segments, "4000.00")
    await _give_points(db_session, customer_user, 2000)
    order = await _order(client, customer_user, v4000, points=2000)
    assert await _approved(client, admin_user, order["id"]) == 200
    assert (await _approve(client, admin_user, order["id"])).status_code == 409

    row = await db_session.get(Order, uuid.UUID(order["id"]))
    await db_session.refresh(row)
    assert await award_for_paid_order(db_session, row, datetime.now(timezone.utc)) == (0, 0)
    await db_session.commit()
    earned = await db_session.scalars(select(LoyaltyLedger.amount).where(
        LoyaltyLedger.order_id == row.id, LoyaltyLedger.transaction_type == TransactionType.EARNED
    ))
    assert list(earned) == [200]


# ── History stays as it was ──────────────────────────────────────────────────


async def test_orders_paid_before_the_rule_count_their_goods_total_toward_the_bonus(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, catalog
):
    normal_v, _ = catalog
    old = await _order(client, customer_user, normal_v, payment_method="BANK_TRANSFER")  # ₺5,000, ₺4,750 paid
    new = await _order(client, customer_user, normal_v, payment_method="BANK_TRANSFER")
    for o in (old, new):
        await _approved(client, admin_user, o["id"])
    await db_session.execute(
        update(Order).where(Order.id == uuid.UUID(old["id"])).values(paid_at=NET_EARNING_SINCE - timedelta(days=3))
    )
    await db_session.commit()
    # The old one counts ₺5,000 as it did; the new one what was paid.
    assert Decimal((await _wallet(client, customer_user))["milestone"]["spent"]) == Decimal("9750.00")
