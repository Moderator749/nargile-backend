"""Sultan Puan is earned on the goods less the Sultan Puan spent on them.

`wallet.earning_base` = max(0, goods' total − `points_discount`). The havale
(5% / 7%) discount does not reduce it, shipping is never part of it, and the
band and the annual ceiling are judged on it. An order that takes the ciro
discount earns nothing at all (since 2026-12-23).

Covers the owner's four examples (2026-12-02):
1. ₺20,000 by havale, no points → base ₺20,000 → 2,000 points (not pushed under the band by the 5%)
2. ₺25,000 by havale with 3,000 points → base ₺22,000 → 2,200 points
3. ₺4,000 with 2,000 points → base ₺2,000 → 0 points, ₺2,000 toward the annual bonus
4. Paid in full with points → base ₺0 → 0 points, nothing toward the annual bonus
and: preview = award, the ciro discount, cancellation / return, no double award,
the WhatsApp recovery promise.
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Inventory, Product, ProductVariant, VariantPrice, WarehouseType
from app.models.loyalty import LoyaltyLedger, PointSource, TransactionType
from app.models.order import Order
from app.models.user import SegmentType, User
from app.services.wallet import award_for_paid_order, earning_base, net_paid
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


def test_the_base_is_the_goods_less_the_points_spent_never_below_zero():
    assert net_paid(Decimal("4000.00"), Decimal("2000.00")) == Decimal("2000.00")
    assert net_paid(Decimal("4000.00"), Decimal("4000.00")) == Decimal("0.00")
    assert net_paid(Decimal("4000.00"), Decimal("4500.00")) == Decimal("0.00")
    # A havale discount sits in discount_amount, and does not come off.
    order = SimpleNamespace(
        total_amount=Decimal("25000.00"), discount_amount=Decimal("4100.00"), points_discount=Decimal("3000.00")
    )
    assert earning_base(order) == Decimal("22000.00")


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


async def test_example_4_paid_in_full_with_points_earns_nothing(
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


# ── Havale / ciro do not reduce it (examples 1 and 2) ───────────────────────


async def test_example_1_a_20000_transfer_earns_2000_the_havale_discount_does_not_count(
    client: AsyncClient, admin_user: User, customer_user: User, catalog
):
    normal_v, _ = catalog  # ₺5,000
    quote = await _quote(client, customer_user, normal_v, qty=4, payment_method="BANK_TRANSFER")
    assert Decimal(quote["discount_amount"]) == Decimal("1000.00")  # 5% havale
    assert Decimal(quote["net_total"]) == Decimal("19000.00")
    assert quote["loyalty_points_to_earn"] == 2000
    order = await _order(client, customer_user, normal_v, qty=4, payment_method="BANK_TRANSFER")
    assert await _approved(client, admin_user, order["id"]) == 2000


async def test_example_2_a_25000_transfer_with_3000_points_earns_2200(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, catalog
):
    normal_v, _ = catalog
    await _give_points(db_session, customer_user, 3000)
    quote = await _quote(client, customer_user, normal_v, qty=5, points=3000, payment_method="BANK_TRANSFER")
    assert Decimal(quote["points_discount"]) == Decimal("3000.00")
    assert quote["loyalty_points_to_earn"] == 2200
    order = await _order(client, customer_user, normal_v, qty=5, points=3000, payment_method="BANK_TRANSFER")
    assert Decimal(str((await db_session.get(Order, uuid.UUID(order["id"]))).points_discount)) == Decimal("3000.00")
    assert await _approved(client, admin_user, order["id"]) == 2200
    assert (await _wallet(client, customer_user))["balance"] == 2200  # 3,000 − 3,000 + 2,200


async def test_without_points_a_card_order_earns_as_before(
    client: AsyncClient, admin_user: User, customer_user: User, catalog
):
    normal_v, _ = catalog
    assert (await _quote(client, customer_user, normal_v, qty=5))["loyalty_points_to_earn"] == 2500
    order = await _order(client, customer_user, normal_v, qty=5)
    assert await _approved(client, admin_user, order["id"]) == 2500


# ── The live band and the annual bonus ("kumbara") ──────────────────────────


async def test_example_3_points_that_bring_an_order_under_the_band_go_to_the_annual_bonus(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, segments, catalog
):
    """Live band: ₺4,000 with 2,000 points is a ₺2,000 base — no award now,
    ₺2,000 toward the annual bonus (kumbara)."""
    v4000 = await _variant(db_session, segments, "4000.00")
    await _give_points(db_session, customer_user, 2000)
    assert (await _quote(client, customer_user, v4000, points=2000))["loyalty_points_to_earn"] == 0
    order = await _order(client, customer_user, v4000, points=2000)
    assert await _approved(client, admin_user, order["id"]) == 0
    assert Decimal((await _wallet(client, customer_user))["milestone"]["spent"]) == Decimal("2000.00")


async def test_points_under_the_band_count_toward_the_bonus_which_the_next_order_completes(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, catalog
):
    """₺25,000 with 6,000 points: ₺19,000 base, no band award, ₺19,000 toward
    the bonus — the next ₺5,000 order makes ₺24,000 and earns the 1,000."""
    normal_v, _ = catalog
    await _give_points(db_session, customer_user, 6000)
    order = await _order(client, customer_user, normal_v, qty=5, points=6000)
    assert await _approved(client, admin_user, order["id"]) == 0
    assert Decimal((await _wallet(client, customer_user))["milestone"]["spent"]) == Decimal("19000.00")
    nxt = await _order(client, customer_user, normal_v)
    assert await _approved(client, admin_user, nxt["id"]) == 1000


async def test_the_ciro_discount_takes_the_place_of_the_points(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, catalog
):
    """₺30,000 with 3,000 points: the 5% ciro discount, the points spent, and none
    earned (since 2026-12-23; until then 2,700 on the ₺27,000 left)."""
    normal_v, _ = catalog
    await _give_points(db_session, customer_user, 3000)
    quote = await _quote(client, customer_user, normal_v, qty=6, points=3000)
    assert Decimal(quote["volume_discount_amount"]) == Decimal("1500.00")
    assert Decimal(quote["points_discount"]) == Decimal("3000.00")
    assert quote["loyalty_points_to_earn"] == 0
    order = await _order(client, customer_user, normal_v, qty=6, points=3000)
    assert await _approved(client, admin_user, order["id"]) == 0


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


# ── "WhatsApp ile Kurtar" ───────────────────────────────────────────────────


async def test_the_recovery_message_promises_points_on_the_full_goods(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, catalog
):
    """A failed ₺20,000 card order, recovered at 5% havale: still 2,000 points,
    so the message promises them."""
    normal_v, _ = catalog
    order = await _order(client, customer_user, normal_v, qty=4)
    row = await db_session.get(Order, uuid.UUID(order["id"]))
    row.status = "PAYMENT_FAILED"
    await db_session.commit()
    resp = await client.get(f"/api/v1/admin/orders/{order['id']}", headers=auth_header(admin_user))
    assert resp.status_code == 200, resp.text
    assert resp.json()["recovery_earns_points"] is True
