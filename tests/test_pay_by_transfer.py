""""Havale/EFT ile tamamla" on a failed card payment's page: the customer turns
the same order into a bank transfer at the havale rate (POST
/orders/{id}/pay-by-transfer) — their own, retail, failed within 72 hours,
in stock — and the quote states the havale total before havale is picked."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import Order, OrderStatus, PaymentMethod
from app.models.user import SegmentType, User
from tests.conftest import auth_header
from tests.test_checkout_perks_and_delivery import _buyer, _quote, _variant
from tests.test_recover_to_transfer import QTY, _failed_card_order, _set_stock, _stock


def _url(order_id) -> str:
    return f"/api/v1/orders/{order_id}/pay-by-transfer"


def _payable(data: dict) -> Decimal:
    return Decimal(data["total_amount"]) + Decimal(data["shipping_cost"]) - Decimal(data["discount_amount"])


async def test_umuts_failed_28_tl_order_becomes_a_26_60_tl_transfer(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog
):
    variant, _ = catalog
    order = await _failed_card_order(db_session, customer_user, variant, total="28.00")
    order_id, variant_id = order.id, variant.id
    before = await _stock(db_session, variant_id)

    resp = await client.post(_url(order_id), headers=auth_header(customer_user))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "AWAITING_TRANSFER"
    assert data["payment_method"] == "BANK_TRANSFER"
    assert Decimal(data["recovery_discount"]) == Decimal("1.40")
    assert _payable(data) == Decimal("26.60")
    # Its goods are held again; why the card failed stays on record.
    assert await _stock(db_session, variant_id) == before - QTY
    assert data["cancel_reason"] == "Kart limiti yetersiz"
    db_session.expire_all()
    note = (await db_session.get(Order, order_id)).internal_note
    assert note and note.startswith("Müşteri ödeme hatası sayfasından havaleye çevirdi")


async def test_the_rate_is_the_stores_havale_tier_and_rounds_half_up(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog
):
    variant, _ = catalog
    order = await _failed_card_order(db_session, customer_user, variant, total="1600.00", discount="48.48")
    assert _payable((await client.post(_url(order.id), headers=auth_header(customer_user))).json()) == Decimal("1473.94")
    order = await _failed_card_order(db_session, customer_user, variant, total="30000.00")
    data = (await client.post(_url(order.id), headers=auth_header(customer_user))).json()
    assert Decimal(data["recovery_discount"]) == Decimal("2100.00")  # 7% from 30.000 TL
    assert _payable(data) == Decimal("27900.00")


async def test_a_second_tap_changes_nothing(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog
):
    variant, _ = catalog
    order = await _failed_card_order(db_session, customer_user, variant)
    order_id, headers = order.id, auth_header(customer_user)
    first = await client.post(_url(order_id), headers=headers)
    again = await client.post(_url(order_id), headers=headers)
    assert first.status_code == again.status_code == 200
    assert again.json()["discount_amount"] == first.json()["discount_amount"] == "150.00"


async def test_another_customers_order_is_not_found_and_untouched(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, admin_user: User, catalog
):
    variant, _ = catalog
    order = await _failed_card_order(db_session, admin_user, variant)
    order_id = order.id
    assert (await client.post(_url(order_id), headers=auth_header(customer_user))).status_code == 404
    assert (await client.post(_url(order_id))).status_code == 401
    db_session.expire_all()
    unchanged = await db_session.get(Order, order_id)
    assert unchanged.status == OrderStatus.PAYMENT_FAILED
    assert unchanged.discount_amount == Decimal("0.00")


async def test_only_a_recent_retail_failed_card_payment(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog
):
    variant, _ = catalog
    h = auth_header(customer_user)
    for status in (OrderStatus.AWAITING_PAYMENT, OrderStatus.CANCELLED, OrderStatus.APPROVED):
        other = await _failed_card_order(db_session, customer_user, variant, status=status)
        assert (await client.post(_url(other.id), headers=h)).status_code == 409, status
    firm = await _failed_card_order(db_session, customer_user, variant, segment_code=SegmentType.DEALER)
    assert (await client.post(_url(firm.id), headers=h)).status_code == 409
    quote = await _failed_card_order(db_session, customer_user, variant, is_quote=True)
    assert (await client.post(_url(quote.id), headers=h)).status_code == 409
    old = await _failed_card_order(
        db_session, customer_user, variant, created_at=datetime.now(timezone.utc) - timedelta(hours=73)
    )
    resp = await client.post(_url(old.id), headers=h)
    assert resp.status_code == 409 and "süresi doldu" in resp.json()["detail"]
    guest_era = await _failed_card_order(db_session, customer_user, variant, segment_code=None)
    assert (await client.post(_url(guest_era.id), headers=h)).status_code == 200


async def test_with_the_goods_sold_since_the_order_stays_as_it_was(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog
):
    variant, _ = catalog
    order = await _failed_card_order(db_session, customer_user, variant, lines=2)
    await _set_stock(db_session, variant, 4)
    order_id, headers = order.id, auth_header(customer_user)
    resp = await client.post(_url(order_id), headers=headers)
    assert resp.status_code == 409
    assert resp.json()["detail"].startswith("Stok yetersiz, sipariş havaleye çevrilemedi")
    db_session.expire_all()
    unchanged = await db_session.get(Order, order_id)
    assert (unchanged.status, unchanged.payment_method) == (OrderStatus.PAYMENT_FAILED, PaymentMethod.CREDIT_CARD)
    assert unchanged.recovery_discount == Decimal("0.00")


async def test_the_card_quote_states_the_havale_total_up_front(
    client: AsyncClient, db_session: AsyncSession, segments
):
    user = await _buyer(db_session, segments)
    variant = await _variant(db_session, segments)
    card = await _quote(client, user, variant, payment_method="CREDIT_CARD")
    transfer = await _quote(client, user, variant, payment_method="BANK_TRANSFER")
    assert Decimal(card["discount_amount"]) == Decimal("0.00")
    # The card quote carries what the havale quote charges, to the kuruş.
    assert card["transfer_net_total"] == transfer["net_total"] == transfer["transfer_net_total"]
    assert Decimal(card["transfer_discount_rate"]) == Decimal(transfer["discount_rate"]) > 0
    assert card["transfer_discount_amount"] == transfer["discount_amount"]


async def test_a_firm_without_havale_gets_no_havale_total(
    client: AsyncClient, db_session: AsyncSession, segments
):
    from app.models.user import AccountType

    user = await _buyer(db_session, segments, AccountType.CAFE, SegmentType.CAFE)
    variant = await _variant(db_session, segments)
    card = await _quote(client, user, variant, payment_method="CREDIT_CARD")
    assert card["transfer_net_total"] is None and card["transfer_discount_rate"] is None


async def test_the_brand_list_counts_what_each_brand_page_lists_and_variants_carry_their_weight(
    client: AsyncClient, db_session: AsyncSession, catalog
):
    variant, _ = catalog
    brands = (await client.get("/api/v1/brands")).json()
    assert all(isinstance(b["product_count"], int) for b in brands)
    variant.weight_kg = Decimal("1.250")
    await db_session.commit()
    listed = (await client.get("/api/v1/products", params={"ids": [str(variant.product_id)]})).json()
    assert listed[0]["variants"][0]["weight_kg"] == "1.250"
