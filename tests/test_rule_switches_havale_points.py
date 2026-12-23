"""The product sheet's "Havale / EFT İndirimi", "Sultan Puan Kazandırır" and
"Sultan Puan ile Alınabilir" switches at checkout (wired 2026-12-18).

- Havale: the retail transfer discount reaches the lines with it on only, and
  their own total decides the tier; it is taken after their share of the ciro.
- Kazandırır: Sultan Puan is earned on those lines less their share of the
  points spent; the order keeps that base (`points_base`) for the award.
- Alınabilir: points come off those lines only, up to what they come to after
  the ciro and havale discounts.
Every switch on gives exactly the old figures. Each reads the Fırsat block's
switch while the line is at the deal price.
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select

from app.models.catalog import Inventory, Product, ProductVariant, VariantPrice, WarehouseType
from app.models.loyalty import LoyaltyLedger, TransactionType
from app.models.order import Order
from app.models.promotion import FlashSale
from app.models.user import SegmentType, User
from app.services.wallet import earning_base, milestone_progress
from tests.conftest import ADDRESS, CONSENTS, auth_header


async def _make(db_session, segments, price: str, **rules) -> tuple[Product, ProductVariant]:
    prod = Product(base_code=f"RS-{uuid.uuid4().hex[:6]}", name="Kural Ürünü", tags=[], **rules)
    db_session.add(prod)
    await db_session.flush()
    v = ProductVariant(product_id=prod.id, sku=prod.base_code)
    db_session.add(v)
    await db_session.flush()
    incl = Decimal(price)
    db_session.add(VariantPrice(
        variant_id=v.id, segment_id=segments[SegmentType.RETAIL].id, currency="TRY",
        price_excl_tax=(incl / Decimal("1.2")).quantize(Decimal("0.01")), price_incl_tax=incl,
        vat_rate=Decimal("20.00"),
    ))
    db_session.add(Inventory(variant_id=v.id, warehouse_type=WarehouseType.RETAIL_STOCK, quantity=500))
    await db_session.commit()
    return prod, v


async def _credit(db_session, user: User, points: int) -> None:
    db_session.add(LoyaltyLedger(
        user_id=user.id, amount=points, transaction_type=TransactionType.EARNED,
        expires_at=datetime.now(timezone.utc) + timedelta(days=365),
    ))
    await db_session.commit()


async def _quote(client: AsyncClient, user: User, *lines, method="BANK_TRANSFER", points: int = 0) -> dict:
    resp = await client.post(
        "/api/v1/orders/calculate-cart", headers=auth_header(user),
        json={
            "payment_method": method,
            "points_to_redeem": points,
            "items": [{"variant_id": str(v.id), "quantity": q} for v, q in lines],
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


D = Decimal


# ═══════════════════════════════════════════════════════════════════════════════
# HAVALE / EFT İNDİRİMİ
# ═══════════════════════════════════════════════════════════════════════════════


async def test_havale_reaches_the_switched_on_lines_only(client, db_session, customer_user, segments):
    _, on = await _make(db_session, segments, "1000.00")
    _, off = await _make(db_session, segments, "1000.00", has_havale_discount=False)
    # Every line on: 5% of 20,000, as before.
    assert D((await _quote(client, customer_user, (on, 20)))["discount_amount"]) == D("1000.00")
    # 10,000 on + 10,000 off: 5% of the 10,000 only.
    quote = await _quote(client, customer_user, (on, 10), (off, 10))
    assert (D(quote["discount_rate"]), D(quote["discount_amount"])) == (D("0.05"), D("500.00"))
    # By card nothing, as always.
    assert D((await _quote(client, customer_user, (on, 10), method="CREDIT_CARD"))["discount_amount"]) == D("0.00")


async def test_the_havale_tier_is_judged_on_its_own_lines(client, db_session, customer_user, segments):
    _, on = await _make(db_session, segments, "1000.00", has_volume_discount=False)
    _, off = await _make(db_session, segments, "1000.00", has_volume_discount=False, has_havale_discount=False)
    # 20,000 on + 20,000 off: the cart is 40,000 but the havale lines are
    # 20,000, so 5%, not the 7% step.
    quote = await _quote(client, customer_user, (on, 20), (off, 20))
    assert (D(quote["discount_rate"]), D(quote["discount_amount"])) == (D("0.05"), D("1000.00"))
    # 30,000 of havale lines reach 7%.
    quote = await _quote(client, customer_user, (on, 30), (off, 5))
    assert (D(quote["discount_rate"]), D(quote["discount_amount"])) == (D("0.07"), D("2100.00"))


async def test_havale_comes_after_its_lines_share_of_the_ciro(client, db_session, customer_user, segments):
    _, both = await _make(db_session, segments, "1000.00")
    _, ciro_only = await _make(db_session, segments, "1000.00", has_havale_discount=False)
    # 10,000 + 25,000 = 35,000 of ciro lines: 5% ciro = 1,750, of which 500 on
    # the havale line; havale 5% of 10,000 - 500 = 9,500 → 475.
    quote = await _quote(client, customer_user, (both, 10), (ciro_only, 25))
    assert D(quote["volume_discount_amount"]) == D("1750.00")
    assert D(quote["discount_amount"]) == D("475.00")
    assert D(quote["net_total"]) == D("35000.00") - D("1750.00") - D("475.00")


async def test_during_the_deal_its_own_havale_switch_applies(client, db_session, customer_user, segments):
    prod, v = await _make(db_session, segments, "1000.00", has_havale_discount=True, opp_has_havale_discount=False)
    now = datetime.now(timezone.utc)
    db_session.add(FlashSale(
        variant_id=v.id, sale_price_incl_tax=D("900.00"),
        starts_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=1), is_active=True,
    ))
    prod.is_opportunity = True
    prod.opportunity_price = D("900.00")
    await db_session.commit()
    try:
        assert D((await _quote(client, customer_user, (v, 10)))["discount_amount"]) == D("0.00")
    finally:
        await db_session.execute(delete(FlashSale).where(FlashSale.variant_id == v.id))
        prod.is_opportunity = False
        prod.opportunity_price = None
        await db_session.commit()
    assert D((await _quote(client, customer_user, (v, 10)))["discount_amount"]) == D("500.00")


# ═══════════════════════════════════════════════════════════════════════════════
# SULTAN PUAN KAZANDIRIR / SULTAN PUAN İLE ALINABİLİR
# ═══════════════════════════════════════════════════════════════════════════════


async def test_points_are_earned_on_the_switched_on_lines_only(client, db_session, customer_user, segments):
    _, earns = await _make(db_session, segments, "1000.00")
    _, silent = await _make(db_session, segments, "1000.00", gives_points=False)
    # 22,000 earning + 5,000 not: earned on 22,000 (in the 20,000-29,999.99
    # band) → 2,200; with every switch on 27,000 → 2,700.
    quote = await _quote(client, customer_user, (earns, 22), (silent, 5), method="CREDIT_CARD")
    assert D(quote["points_base"]) == D("22000.00")
    assert quote["loyalty_points_to_earn"] == 2200
    quote = await _quote(client, customer_user, (earns, 27), method="CREDIT_CARD")
    assert (D(quote["points_base"]), quote["loyalty_points_to_earn"]) == (D("27000.00"), 2700)
    # Out of the band once the silent lines no longer count: 15,000 earns nothing.
    quote = await _quote(client, customer_user, (earns, 15), (silent, 10), method="CREDIT_CARD")
    assert (D(quote["points_base"]), quote["loyalty_points_to_earn"]) == (D("15000.00"), 0)


async def test_points_are_spent_on_the_switched_on_lines_only(client, db_session, customer_user, segments):
    await _credit(db_session, customer_user, 5000)
    _, spendable = await _make(db_session, segments, "1000.00")
    _, locked = await _make(db_session, segments, "1000.00", can_use_points=False)
    # 3,000 points asked; only 1,000 TL of the cart may take them.
    quote = await _quote(client, customer_user, (spendable, 1), (locked, 4), method="CREDIT_CARD", points=3000)
    assert D(quote["points_spend_cap"]) == D("1000.00")
    assert D(quote["points_discount"]) == D("1000.00")
    # Nothing spendable: nothing taken.
    quote = await _quote(client, customer_user, (locked, 2), method="CREDIT_CARD", points=500)
    assert D(quote["points_discount"]) == D("0.00")
    # Every line spendable: up to the whole cart, as before.
    quote = await _quote(client, customer_user, (spendable, 2), method="CREDIT_CARD", points=1500)
    assert D(quote["points_discount"]) == D("1500.00")


async def test_the_spend_cap_is_after_the_ciro_and_havale(client, db_session, customer_user, segments):
    await _credit(db_session, customer_user, 50000)
    _, spendable = await _make(db_session, segments, "1000.00")
    _, locked = await _make(db_session, segments, "1000.00", can_use_points=False)
    # 10,000 spendable + 25,000 locked, by transfer: ciro 5% on 35,000 (500 of
    # it on the spendable line); the havale lines are 35,000, so 7% on 33,250
    # (665 of it there): the spendable line comes to 10,000 - 500 - 665 = 8,835.
    quote = await _quote(client, customer_user, (spendable, 10), (locked, 25), points=50000)
    assert D(quote["points_spend_cap"]) == D("8835.00")
    assert D(quote["points_discount"]) == D("8835.00")


async def test_points_spent_come_off_the_earning_lines_by_their_share(client, db_session, customer_user, segments):
    await _credit(db_session, customer_user, 5000)
    _, a = await _make(db_session, segments, "1000.00")  # earns, spendable
    _, b = await _make(db_session, segments, "1000.00", gives_points=False)  # spendable, earns nothing
    # 20,000 + 5,000 spendable; 2,500 points: 2,000 of them on A → A earns on 18,000.
    quote = await _quote(client, customer_user, (a, 20), (b, 5), method="CREDIT_CARD", points=2500)
    assert D(quote["points_discount"]) == D("2500.00")
    assert D(quote["points_base"]) == D("18000.00")


async def test_the_order_keeps_its_points_base(client, db_session, customer_user, segments):
    _, earns = await _make(db_session, segments, "1000.00")
    _, silent = await _make(db_session, segments, "1000.00", gives_points=False)
    resp = await client.post(
        "/api/v1/orders/checkout", headers=auth_header(customer_user),
        json={**CONSENTS, "payment_method": "BANK_TRANSFER", "shipping_address": ADDRESS,
              "items": [{"variant_id": str(earns.id), "quantity": 21}, {"variant_id": str(silent.id), "quantity": 3}]},
    )
    assert resp.status_code == 201, resp.text
    order = await db_session.scalar(select(Order).where(Order.id == uuid.UUID(resp.json()["id"])))
    assert order.points_base == D("21000.00")
    assert earning_base(order) == D("21000.00")


# ── The ciro discount or Sultan Puan, never both (2026-12-23) ────────────────


@pytest.mark.parametrize(
    ("goods", "points", "volume"),
    [
        # Before: 29,000 after the points, so 2,900 earned on top of the 5%.
        (32, 3000, "1600.00"),
        # Before: 27,000 after the points, so 2,700 on top of the 8%.
        (52, 25000, "4160.00"),
        # Before: 19,000 after the points, counted toward the annual bonus.
        (31, 12000, "1550.00"),
    ],
)
async def test_a_cart_with_the_ciro_discount_earns_nothing_but_spends_points(
    client, db_session, admin_user, customer_user, segments, goods, points, volume
):
    await _credit(db_session, customer_user, points)
    _, v = await _make(db_session, segments, "1000.00")
    quote = await _quote(client, customer_user, (v, goods), method="CREDIT_CARD", points=points)
    assert D(quote["volume_discount_amount"]) == D(volume)
    assert D(quote["points_discount"]) == D(points)  # points already earned are still spent
    assert (D(quote["points_base"]), quote["loyalty_points_to_earn"]) == (D("0.00"), 0)

    # And so once the order is paid: no Sultan Puan, nothing toward the Kumbara.
    resp = await client.post(
        "/api/v1/orders/checkout", headers=auth_header(customer_user),
        json={**CONSENTS, "payment_method": "BANK_TRANSFER", "shipping_address": ADDRESS, "points_to_redeem": points,
              "items": [{"variant_id": str(v.id), "quantity": goods}]},
    )
    assert resp.status_code == 201, resp.text
    approved = await client.post(f"/api/v1/admin/orders/{resp.json()['id']}/approve", headers=auth_header(admin_user))
    assert approved.status_code == 200, approved.text
    assert approved.json()["loyalty_points_awarded"] == 0
    order = await db_session.scalar(select(Order).where(Order.id == uuid.UUID(resp.json()["id"])))
    assert order.points_base == D("0.00")
    assert (await milestone_progress(db_session, customer_user.id)).spent == D("0.00")


async def test_lines_that_earn_nothing_do_not_bring_a_ciro_cart_back_into_the_band(
    client, db_session, customer_user, segments
):
    _, earns = await _make(db_session, segments, "1000.00")
    _, silent = await _make(db_session, segments, "1000.00", gives_points=False)
    # 25,000 earning + 10,000 not = 35,000: 5% off. Before: 2,500 points as well.
    quote = await _quote(client, customer_user, (earns, 25), (silent, 10), method="CREDIT_CARD")
    assert D(quote["volume_discount_amount"]) == D("1750.00")
    assert (D(quote["points_base"]), quote["loyalty_points_to_earn"]) == (D("0.00"), 0)


async def test_without_the_ciro_discount_a_cart_earns_as_before(client, db_session, customer_user, segments):
    _, v = await _make(db_session, segments, "1000.00")
    _, no_ciro = await _make(db_session, segments, "1000.00", has_volume_discount=False)
    # One lira step under the first tier: the band as ever.
    quote = await _quote(client, customer_user, (v, 29), method="CREDIT_CARD")
    assert (D(quote["volume_discount_amount"]), quote["loyalty_points_to_earn"]) == (D("0.00"), 2900)
    # 32,000 in all but only 20,000 of ciro lines: no discount, so nothing is
    # zeroed (32,000 is over the band, and earns none by the band alone).
    quote = await _quote(client, customer_user, (v, 20), (no_ciro, 12), method="CREDIT_CARD")
    assert (D(quote["volume_discount_amount"]), D(quote["points_base"])) == (D("0.00"), D("32000.00"))


def test_an_order_from_before_earns_as_it_always_did():
    old = SimpleNamespace(total_amount=D("25000.00"), points_discount=D("3000.00"), points_base=None)
    assert earning_base(old) == D("22000.00")
