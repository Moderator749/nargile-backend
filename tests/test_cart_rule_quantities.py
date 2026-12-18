"""The product sheet's two "Adet şartı" fields and the "Sepet İndirimi" switch
at checkout (2026-12-18).

- "Ücretsiz Kargo" → "Adet şartı": a retail parcel ships free once the cart
  holds that many units of the product, its colours counted together.
- "Sepet Kuralı" → "Adet şartı" (the "%50 Kuralı", restored): while the
  products under it are more than half of a retail cart, it ships free only
  once it holds enough of them, whatever the total. An empty minimum keeps the
  product out of the rule.
- "Sepet İndirimi": the ciro tiers are judged on, and taken off, the lines
  with it on only.
Each one reads the Fırsat block's pair while the line is at the deal price.
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

from httpx import AsyncClient
from sqlalchemy import delete

from app.models.catalog import Inventory, Product, ProductVariant, VariantPrice, WarehouseType
from app.models.order import PaymentMethod, ShippingMethod
from app.models.promotion import FlashSale
from app.models.user import SegmentType, User
from app.services.checkout_engine import CheckoutEngine, ResolvedCartItem, cart_rule_short
from tests.conftest import auth_header


def _product(**rules) -> SimpleNamespace:
    base = dict(
        id=uuid.uuid4(), tags=[],
        is_free_shipping=False, free_shipping_min_quantity=None,
        opp_is_free_shipping=False, opp_free_shipping_min_quantity=None,
        is_cart_rule_applied=False, cart_rule_min_quantity=None,
        opp_is_cart_rule_applied=False, opp_cart_rule_min_quantity=None,
        has_volume_discount=True, opp_has_volume_discount=True,
    )
    return SimpleNamespace(**{**base, **rules})


def _line(product: SimpleNamespace, unit: str, qty: int = 1, *, offer: bool = False) -> ResolvedCartItem:
    return ResolvedCartItem(
        variant=MagicMock(), product=product, unit_price=Decimal(unit), quantity=qty, offer_applied=offer
    )


def _reason(*items: ResolvedCartItem, perks: bool = True, method=ShippingMethod.YURTICI_DOOR) -> str:
    subtotal = sum((i.line_total for i in items), Decimal("0"))
    return CheckoutEngine.quote_shipping(subtotal, list(items), method, perks=perks).reason


# ═══════════════════════════════════════════════════════════════════════════════
# "ÜCRETSİZ KARGO" → "ADET ŞARTI"
# ═══════════════════════════════════════════════════════════════════════════════


class TestFreeShippingQuantity:
    def test_below_the_minimum_the_buyer_pays_from_it_the_shop(self):
        lule = _product(is_free_shipping=True, free_shipping_min_quantity=3)
        assert _reason(_line(lule, "200", 2)) == "below_threshold"
        assert _reason(_line(lule, "200", 3)) == "free"
        assert _reason(_line(lule, "200", 4)) == "free"

    def test_no_minimum_means_one_unit_is_enough(self):
        assert _reason(_line(_product(is_free_shipping=True), "100", 1)) == "free"

    def test_a_minimum_without_the_switch_frees_nothing(self):
        assert _reason(_line(_product(free_shipping_min_quantity=1), "100", 5)) == "below_threshold"

    def test_the_colours_of_one_product_count_together(self):
        """2 red + 1 blue meet a condition of 3: it is about the product, not a colour."""
        lule = _product(is_free_shipping=True, free_shipping_min_quantity=3)
        assert _reason(_line(lule, "200", 2), _line(lule, "200", 1)) == "free"
        # Two different products with the same rule do not add up.
        other = _product(is_free_shipping=True, free_shipping_min_quantity=3)
        assert _reason(_line(lule, "200", 2), _line(other, "200", 1)) == "below_threshold"

    def test_during_the_deal_its_own_minimum_applies(self):
        lule = _product(
            is_free_shipping=True, free_shipping_min_quantity=1,
            opp_is_free_shipping=True, opp_free_shipping_min_quantity=5,
        )
        assert _reason(_line(lule, "100", 3, offer=True)) == "below_threshold"
        assert _reason(_line(lule, "100", 5, offer=True)) == "free"
        # The same product at its regular price: "Genel Kurallar".
        assert _reason(_line(lule, "100", 1)) == "free"

    def test_the_deal_switch_off_frees_nothing_even_with_the_general_one_on(self):
        lule = _product(is_free_shipping=True, opp_is_free_shipping=False)
        assert _reason(_line(lule, "100", 10, offer=True)) == "below_threshold"

    def test_never_for_a_b2b_list(self):
        lule = _product(is_free_shipping=True, free_shipping_min_quantity=1)
        assert _reason(_line(lule, "100", 5), perks=False) == "tier_price"


# ═══════════════════════════════════════════════════════════════════════════════
# "SEPET KURALI" → "ADET ŞARTI" (THE "%50 KURALI")
# ═══════════════════════════════════════════════════════════════════════════════


def _coal(minimum: int | None = 20, **more) -> SimpleNamespace:
    return _product(is_cart_rule_applied=True, cart_rule_min_quantity=minimum, **more)


class TestCartRule:
    def test_a_dominant_cart_short_of_the_minimum_is_receiver_pays_even_past_the_threshold(self):
        boxes = _line(_coal(20), "400", 10)  # 4,000 TL, all of it under the rule
        assert _reason(boxes) == "cart_rule"
        short = cart_rule_short([boxes], boxes.line_total)
        assert (short.minimum, short.quantity) == (20, 10)

    def test_at_or_over_the_minimum_the_threshold_decides(self):
        assert _reason(_line(_coal(20), "200", 20)) == "free"  # 4,000 TL
        assert _reason(_line(_coal(20), "200", 25)) == "free"
        # The rule never grants free shipping on its own: 20 boxes for 1,000 TL.
        assert _reason(_line(_coal(20), "50", 20)) == "below_threshold"

    def test_half_or_less_of_the_cart_changes_nothing(self):
        set_ = _product()
        # Exactly half: not "more than half".
        assert _reason(_line(_coal(20), "100", 10), _line(set_, "1000")) == "below_threshold"
        assert _reason(_line(_coal(20), "300", 5), _line(set_, "1500")) == "free"  # 3,000 TL, 50%

    def test_just_over_half_applies_it(self):
        assert _reason(_line(_coal(20), "301", 5), _line(_product(), "1500")) == "cart_rule"

    def test_an_empty_minimum_keeps_the_product_out(self):
        """"Boş bırakılırsa adet şartı yok": the switch alone changes nothing,
        which is how the old switches still on in the data are left."""
        assert _reason(_line(_coal(None), "400", 10)) == "free"
        assert _reason(_line(_coal(None), "100", 10)) == "below_threshold"

    def test_a_minimum_without_the_switch_changes_nothing(self):
        assert _reason(_line(_product(cart_rule_min_quantity=20), "400", 10)) == "free"

    def test_the_colours_of_one_product_count_together(self):
        coal = _coal(20)
        assert _reason(_line(coal, "200", 12), _line(coal, "200", 8)) == "free"

    def test_products_with_different_minimums_count_as_shares(self):
        """10 of a 20-minimum and 5 of a 10-minimum: half of each, one in all."""
        a, b = _coal(20), _coal(10)
        assert _reason(_line(a, "200", 10), _line(b, "200", 5)) == "free"  # 3,000 TL
        items = [_line(a, "200", 10), _line(b, "200", 4)]
        assert _reason(*items) == "cart_rule"
        short = cart_rule_short(items, sum((i.line_total for i in items), Decimal("0")))
        assert short.minimum is None and short.quantity == 14

    def test_kargo_bedava_still_frees_the_parcel(self):
        lule = _product(is_free_shipping=True)
        assert _reason(_line(_coal(20), "400", 10), _line(lule, "100")) == "free"

    def test_during_the_deal_its_own_pair_applies(self):
        coal = _product(
            is_cart_rule_applied=False, cart_rule_min_quantity=None,
            opp_is_cart_rule_applied=True, opp_cart_rule_min_quantity=10,
        )
        assert _reason(_line(coal, "700", 5, offer=True)) == "cart_rule"
        assert _reason(_line(coal, "350", 10, offer=True)) == "free"
        # At its regular price the product is out of the rule.
        assert _reason(_line(coal, "700", 5)) == "free"

    def test_the_general_pair_does_not_reach_a_deal_line(self):
        coal = _coal(20, opp_is_cart_rule_applied=False)
        assert _reason(_line(coal, "400", 10, offer=True)) == "free"

    def test_never_for_a_b2b_list_nor_by_nakliye(self):
        boxes = _line(_coal(20), "400", 10)
        assert _reason(boxes, perks=False) == "tier_price"
        assert _reason(boxes, method=ShippingMethod.NAKLIYE_AMBARI) == "freight"


# ═══════════════════════════════════════════════════════════════════════════════
# "SEPET İNDİRİMİ" SWITCH → CİRO TIERS
# ═══════════════════════════════════════════════════════════════════════════════


class TestVolumeSwitch:
    def test_base_decides_the_tier_and_the_amount(self):
        assert CheckoutEngine.calculate_volume_discount(Decimal("40000"), base=Decimal("20000")) == (
            Decimal("0.00"), Decimal("0.00"),
        )
        assert CheckoutEngine.calculate_volume_discount(Decimal("60000"), base=Decimal("35000")) == (
            Decimal("0.05"), Decimal("1750.00"),
        )
        # Without a base: the subtotal, as before.
        assert CheckoutEngine.calculate_volume_discount(Decimal("35000"))[1] == Decimal("1750.00")

    def test_the_line_reads_its_block(self):
        p = _product(has_volume_discount=False, opp_has_volume_discount=True)
        assert _line(p, "1").volume_eligible is False
        assert _line(p, "1", offer=True).volume_eligible is True


# ═══════════════════════════════════════════════════════════════════════════════
# END TO END: calculate-cart, the product sheet, cart-lines
# ═══════════════════════════════════════════════════════════════════════════════


async def _make(db_session, segments, price: str, **rules) -> tuple[Product, ProductVariant]:
    prod = Product(base_code=f"CR-{uuid.uuid4().hex[:6]}", name="Kural Ürünü", tags=[], **rules)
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


async def _quote(client: AsyncClient, user: User, *lines: tuple[ProductVariant, int]) -> dict:
    resp = await client.post(
        "/api/v1/orders/calculate-cart", headers=auth_header(user),
        json={
            "payment_method": PaymentMethod.CREDIT_CARD.value,
            "items": [{"variant_id": str(v.id), "quantity": q} for v, q in lines],
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_calculate_cart_applies_the_free_shipping_minimum(
    client: AsyncClient, db_session, customer_user: User, segments
):
    prod, v = await _make(db_session, segments, "250.00", is_free_shipping=True, free_shipping_min_quantity=3)
    assert (await _quote(client, customer_user, (v, 2)))["shipping"]["reason"] == "below_threshold"
    assert (await _quote(client, customer_user, (v, 3)))["shipping"]["reason"] == "free"
    assert (await _quote(client, customer_user, (v, 4)))["shipping"]["reason"] == "free"


async def test_calculate_cart_applies_the_cart_rule(
    client: AsyncClient, db_session, customer_user: User, segments
):
    prod, v = await _make(db_session, segments, "200.00", is_cart_rule_applied=True, cart_rule_min_quantity=20)
    # 3,200 TL of it, short of 20: karşı ödemeli past the threshold.
    quote = await _quote(client, customer_user, (v, 16))
    assert quote["shipping"]["reason"] == "cart_rule"
    assert quote["shipping"]["receiver_pays"] is True
    assert (quote["shipping"]["cart_rule_min_quantity"], quote["shipping"]["cart_rule_quantity"]) == (20, 16)
    assert (await _quote(client, customer_user, (v, 20)))["shipping"]["reason"] == "free"
    # Emptied minimum: the default, threshold only.
    prod.cart_rule_min_quantity = None
    await db_session.commit()
    quote = await _quote(client, customer_user, (v, 16))
    assert quote["shipping"]["reason"] == "free"
    assert quote["shipping"]["cart_rule_min_quantity"] is None


async def test_the_deal_block_decides_while_the_deal_runs(
    client: AsyncClient, db_session, customer_user: User, segments
):
    prod, v = await _make(
        db_session, segments, "400.00",
        is_free_shipping=True, free_shipping_min_quantity=1,
        opp_is_free_shipping=True, opp_free_shipping_min_quantity=4,
        is_cart_rule_applied=False,
        opp_is_cart_rule_applied=True, opp_cart_rule_min_quantity=12,
        has_volume_discount=True, opp_has_volume_discount=False,
    )
    now = datetime.now(timezone.utc)
    db_session.add(FlashSale(
        variant_id=v.id, sale_price_incl_tax=Decimal("300.00"),
        starts_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=1), is_active=True,
    ))
    prod.is_opportunity = True
    prod.opportunity_price = Decimal("300.00")
    await db_session.commit()
    try:
        # 2 at the deal price: short of the deal's own 4 for Kargo Bedava, and
        # of its 12 for the "%50 Kuralı" (all of the cart is under it).
        assert (await _quote(client, customer_user, (v, 2)))["shipping"]["reason"] == "cart_rule"
        # 4 meet Kargo Bedava, which frees the parcel before the cart rule is asked.
        assert (await _quote(client, customer_user, (v, 4)))["shipping"]["reason"] == "free"
        prod.opp_is_free_shipping = False
        await db_session.commit()
        # 11 × 300 = 3,300 TL, short of the deal's 12: the "%50 Kuralı".
        assert (await _quote(client, customer_user, (v, 11)))["shipping"]["reason"] == "cart_rule"
        assert (await _quote(client, customer_user, (v, 12)))["shipping"]["reason"] == "free"
        # The deal block has "Sepet İndirimi" off: 110 × 300 = 33,000 TL, no ciro.
        quote = await _quote(client, customer_user, (v, 110))
        assert Decimal(quote["volume_discount_amount"]) == Decimal("0.00")
        assert Decimal(quote["volume_base"]) == Decimal("0.00")
    finally:
        await db_session.execute(delete(FlashSale).where(FlashSale.variant_id == v.id))
        prod.is_opportunity = False
        prod.opportunity_price = None
        await db_session.commit()
    # Deal over: "Genel Kurallar" again — Kargo Bedava from 1, ciro on.
    assert (await _quote(client, customer_user, (v, 1)))["shipping"]["reason"] == "free"
    quote = await _quote(client, customer_user, (v, 80))  # 32,000 TL
    assert Decimal(quote["volume_discount_amount"]) == Decimal("1600.00")


async def test_the_volume_switch_takes_a_product_out_of_the_ciro(
    client: AsyncClient, db_session, customer_user: User, segments
):
    _, on = await _make(db_session, segments, "1000.00")
    _, off = await _make(db_session, segments, "1000.00", has_volume_discount=False)
    # 35,000 TL, all of it with the switch on: 5%.
    quote = await _quote(client, customer_user, (on, 35))
    assert Decimal(quote["volume_discount_amount"]) == Decimal("1750.00")
    # 25,000 on + 25,000 off: the tier is judged on 25,000, so no ciro at all.
    quote = await _quote(client, customer_user, (on, 25), (off, 25))
    assert Decimal(quote["subtotal"]) == Decimal("50000.00")
    assert Decimal(quote["volume_base"]) == Decimal("25000.00")
    assert Decimal(quote["volume_discount_amount"]) == Decimal("0.00")
    # The nudge is about the eligible lines too: 5,000 more of them for 5%.
    assert Decimal(quote["volume_next_tier"]["threshold"]) == Decimal("30000")
    # 35,000 on + 20,000 off: 5% of 35,000 only.
    quote = await _quote(client, customer_user, (on, 35), (off, 20))
    assert Decimal(quote["volume_discount_amount"]) == Decimal("1750.00")


async def test_sheet_saves_and_reads_both_conditions(client: AsyncClient, db_session, admin_user: User, segments):
    prod, _ = await _make(db_session, segments, "100.00")
    url = f"/api/v1/admin/products/{prod.id}/sheet"
    sheet = (await client.get(url, headers=auth_header(admin_user))).json()
    body = {k: v for k, v in sheet.items() if k != "id"}
    body["rules"] = {
        **sheet["rules"], "is_free_shipping": True, "free_shipping_min_quantity": 3,
        "is_cart_rule_applied": True, "cart_rule_min_quantity": 20,
    }
    body["opportunity"] = {**sheet["opportunity"], "opp_is_cart_rule_applied": True, "opp_cart_rule_min_quantity": 10}
    resp = await client.put(url, headers=auth_header(admin_user), json=body)
    assert resp.status_code == 200, resp.text
    again = (await client.get(url, headers=auth_header(admin_user))).json()
    assert again["rules"]["free_shipping_min_quantity"] == 3
    assert (again["rules"]["is_cart_rule_applied"], again["rules"]["cart_rule_min_quantity"]) == (True, 20)
    assert (again["opportunity"]["opp_is_cart_rule_applied"], again["opportunity"]["opp_cart_rule_min_quantity"]) == (
        True, 10,
    )
    # Zero is not a condition: the form sends null for an empty box.
    body["rules"] = {**body["rules"], "cart_rule_min_quantity": 0}
    assert (await client.put(url, headers=auth_header(admin_user), json=body)).status_code == 422


async def test_cart_lines_carry_the_rules_as_they_stand(client: AsyncClient, db_session, segments):
    prod, v = await _make(
        db_session, segments, "100.00",
        is_free_shipping=True, free_shipping_min_quantity=3,
        is_cart_rule_applied=True, cart_rule_min_quantity=20, has_volume_discount=False,
    )
    resp = await client.get("/api/v1/products/cart-lines", params={"ids": [str(v.id)]})
    assert resp.status_code == 200, resp.text
    [line] = resp.json()
    assert line["deal_live"] is False
    assert (line["ships_free_from"], line["cart_rule_from"], line["volume_discount"]) == (3, 20, False)
    prod.is_free_shipping = False
    prod.is_cart_rule_applied = False
    await db_session.commit()
    [line] = (await client.get("/api/v1/products/cart-lines", params={"ids": [str(v.id)]})).json()
    assert (line["ships_free_from"], line["cart_rule_from"]) == (None, None)
