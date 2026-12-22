"""PayTR card payments.

Covers:
- The token and notification hashes, per PayTR's specification
- Amounts in kuruş, merchant_oid shape, the basket encoding
- The token endpoint: priced from the order, owner-only, card orders only, off
  without credentials, and a refused page releasing the order
- The notification: a signed success marks the order paid (once), a bad hash
  is refused, a failure releases stock and points, a short amount pays nothing
- An abandoned payment page released by the hourly job
"""

import asyncio
import base64
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1 import payments
from app.core.config import settings
from app.models.catalog import Inventory, ProductVariant, WarehouseType
from app.models.loyalty import LoyaltyLedger, PointSource, TransactionType
from app.models.notification import NotificationLog
from app.models.order import Order
from app.models.payment import PaymentStatus, PaymentTransaction
from app.models.user import User
from app.services import order_lifecycle
from app.services.order_tasks import cancel_expired_pending_orders
from app.services.payment_failures import FailureSource, classify
from app.services.paytr_service import (
    PaytrCredentials,
    PaytrError,
    TokenRequest,
    basket,
    kurus,
    merchant_oid,
    notification_hash,
    token_form,
    token_hash,
    verify_notification,
)
from tests.conftest import auth_header, own_sessions
from tests.test_operations import _checkout

CREDS = PaytrCredentials("100000", "test-merchant-key", "test-merchant-salt")


def _hmac(message: str) -> str:
    return base64.b64encode(hmac.new(b"test-merchant-key", message.encode(), hashlib.sha256).digest()).decode()


# ── Hashes and encodings ─────────────────────────────────────────────────────


def test_the_token_hash_follows_paytrs_formula():
    got = token_hash(
        CREDS, user_ip="85.34.78.112", merchant_oid="ORD1P1", email="a@b.com", payment_amount=10050,
        user_basket="W10=", no_installment=0, max_installment=0, currency="TL", test_mode=1,
    )
    assert got == _hmac("10000085.34.78.112ORD1P1a@b.com10050W10=00TL1" + "test-merchant-salt")
    # Pinned, so a change to the formula cannot pass by changing the test too.
    assert got == "idxQ+Vrh0ki5x1Cyhbg3jeKIttI8ds2Gk3hf5jLGsao="


def test_the_notification_hash_follows_paytrs_formula():
    got = notification_hash(CREDS, merchant_oid="ORD1P1", status="success", total_amount="10050")
    assert got == _hmac("ORD1P1" + "test-merchant-salt" + "success" + "10050")
    form = {"merchant_oid": "ORD1P1", "status": "success", "total_amount": "10050", "hash": got}
    assert verify_notification(CREDS, form)
    assert not verify_notification(CREDS, {**form, "total_amount": "10051"})
    assert not verify_notification(CREDS, {**form, "hash": "forged"})
    assert not verify_notification(PaytrCredentials("100000", "other-key", "test-merchant-salt"), form)


def test_amounts_references_and_basket():
    assert kurus(Decimal("100.50")) == 10050
    assert kurus(Decimal("0.005")) == 1  # rounded half up, as money is
    assert merchant_oid("ORD-20261013120000-AB12CD", 2) == "ORD20261013120000AB12CDP2"
    decoded = json.loads(base64.b64decode(basket([("Çelik Nargile", Decimal("4500"), 2)])))
    assert decoded == [["Çelik Nargile", "4500.00", 2]]


def test_the_token_form_signs_what_it_sends():
    form = token_form(CREDS, TokenRequest(
        user_ip="85.34.78.112", merchant_oid="ORD1P1", email="a@b.com", amount=Decimal("100.50"),
        lines=[("X", Decimal("100.50"), 1)], user_name="A B", user_address="Adres", user_phone="0532",
        ok_url="https://ok", fail_url="https://fail", test_mode=True, timeout_minutes=30,
    ))
    assert form["payment_amount"] == "10050" and form["currency"] == "TL" and form["test_mode"] == "1"
    assert form["paytr_token"] == token_hash(
        CREDS, user_ip=form["user_ip"], merchant_oid=form["merchant_oid"], email=form["email"],
        payment_amount=10050, user_basket=form["user_basket"], no_installment=0, max_installment=0,
        currency="TL", test_mode=1,
    )


# ── Token endpoint ───────────────────────────────────────────────────────────


@pytest.fixture
def fake_paytr(monkeypatch):
    """Stand in for PayTR's get-token call; records what would have been sent."""
    sent: list[TokenRequest] = []

    async def fake(creds, req):
        sent.append(req)
        return "tok123"

    monkeypatch.setattr(payments, "request_token", fake)
    return sent


async def _card_order(client: AsyncClient, user: User, variant: ProductVariant, qty: int = 1) -> dict:
    resp = await _checkout(client, user, variant, qty=qty, payment_method="CREDIT_CARD")
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "AWAITING_PAYMENT"
    return resp.json()


async def _stock(db: AsyncSession, variant: ProductVariant) -> int:
    # A column, not an entity: read from the table, never from the session's cache.
    return await db.scalar(
        select(Inventory.quantity).where(
            Inventory.variant_id == variant.id, Inventory.warehouse_type == WarehouseType.RETAIL_STOCK
        )
    )


async def test_a_card_order_opens_a_payment_page_for_its_total(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog  # ₺5,000
    order = await _card_order(client, customer_user, normal_v, qty=2)
    resp = await client.post(
        "/api/v1/payments/paytr/token", headers={**auth_header(customer_user), "X-Forwarded-For": "85.34.78.112"},
        json={"order_id": order["id"]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["iframe_url"] == "https://www.paytr.com/odeme/guvenli/tok123"
    assert Decimal(body["amount"]) == Decimal("10000.00")

    req = fake_paytr[0]
    assert (req.user_ip, req.email, req.amount) == ("85.34.78.112", customer_user.email, Decimal("10000.00"))
    assert req.merchant_oid.isalnum() and req.merchant_oid.endswith("P1")
    assert req.lines[0][1:] == (Decimal("5000.00"), 2)
    assert order["id"] in req.ok_url and order["id"] in req.fail_url

    tx = await db_session.scalar(select(PaymentTransaction).where(PaymentTransaction.merchant_oid == req.merchant_oid))
    assert (tx.status, tx.amount) == (PaymentStatus.PENDING, Decimal("10000.00"))


async def test_only_the_owner_of_an_unpaid_card_order_can_open_its_page(
    client: AsyncClient, customer_user: User, admin_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    order = await _card_order(client, customer_user, normal_v)
    other = await client.post("/api/v1/payments/paytr/token", headers=auth_header(admin_user), json={"order_id": order["id"]})
    assert other.status_code == 404
    transfer = (await _checkout(client, customer_user, normal_v)).json()  # havale
    refused = await client.post(
        "/api/v1/payments/paytr/token", headers=auth_header(customer_user), json={"order_id": transfer["id"]}
    )
    assert refused.status_code == 409


async def test_without_credentials_card_payment_is_off(
    client: AsyncClient, customer_user: User, catalog, monkeypatch
):
    normal_v, _ = catalog
    monkeypatch.setattr(settings, "PAYTR_MERCHANT_SALT", "")
    assert (await client.get("/api/v1/payments/paytr/status")).json()["enabled"] is False
    resp = await _checkout(client, customer_user, normal_v, payment_method="CREDIT_CARD")
    assert resp.status_code == 422 and "Havale" in resp.json()["detail"]


async def test_a_refused_payment_page_releases_the_order(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, monkeypatch
):
    normal_v, _ = catalog
    before = await _stock(db_session, normal_v)
    order = await _card_order(client, customer_user, normal_v)
    assert await _stock(db_session, normal_v) == before - 1

    async def refuse(creds, req):
        raise PaytrError("paytr_token gonderilmedi veya gecersiz")

    monkeypatch.setattr(payments, "request_token", refuse)
    resp = await client.post("/api/v1/payments/paytr/token", headers=auth_header(customer_user), json={"order_id": order["id"]})
    assert resp.status_code == 502 and "gecersiz" in resp.json()["detail"]
    assert (await db_session.get(Order, order["id"], populate_existing=True)).status == "PAYMENT_FAILED"
    assert await _stock(db_session, normal_v) == before


# ── Notification ─────────────────────────────────────────────────────────────


async def _opened(client, user, variant, qty=1) -> tuple[dict, dict]:
    """A card order with its payment page open; (order, token response)."""
    order = await _card_order(client, user, variant, qty=qty)
    body = (await client.post(
        "/api/v1/payments/paytr/token", headers=auth_header(user), json={"order_id": order["id"]}
    )).json()
    return order, body


def _notification(oid: str, status: str, total_kurus: int, **extra) -> dict:
    total = str(total_kurus)
    return {
        "merchant_oid": oid, "status": status, "total_amount": total,
        "hash": notification_hash(CREDS, merchant_oid=oid, status=status, total_amount=total),
        "payment_type": "card", "currency": "TL", "test_mode": "1", **extra,
    }


async def test_a_signed_success_marks_the_order_paid_once(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    order, page = await _opened(client, customer_user, normal_v, qty=5)  # ₺25,000: inside the Sultan Puan band
    form = _notification(page["merchant_oid"], "success", 2500000)

    resp = await client.post("/api/v1/payments/paytr/callback", data=form)
    assert (resp.status_code, resp.text) == (200, "OK")
    paid = await db_session.get(Order, order["id"], populate_existing=True)
    assert paid.status == "APPROVED" and paid.paid_at is not None
    tx = await db_session.scalar(select(PaymentTransaction).where(PaymentTransaction.merchant_oid == page["merchant_oid"]))
    assert (tx.status, tx.total_amount, tx.payment_type) == (PaymentStatus.SUCCESS, Decimal("25000.00"), "card")

    # PayTR repeats a notification until it hears OK: the repeat changes nothing.
    again = await client.post("/api/v1/payments/paytr/callback", data=form)
    assert again.text == "OK"
    earned = (await db_session.execute(
        select(LoyaltyLedger.amount).where(
            LoyaltyLedger.order_id == paid.id, LoyaltyLedger.transaction_type == TransactionType.EARNED
        )
    )).scalars().all()
    assert earned == [2500]

    # Placed now that it is paid: "Siparişiniz alınmıştır", once, repeats or not.
    texted = (await db_session.scalars(select(NotificationLog).where(NotificationLog.purpose == "order_placed"))).all()
    assert [log.status for log in texted if (log.meta or {}).get("order_id") == order["id"]] == ["sent"]


async def test_a_bad_hash_is_refused_and_changes_nothing(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    order, page = await _opened(client, customer_user, normal_v)
    forged = {**_notification(page["merchant_oid"], "success", 500000), "hash": "Zm9yZ2Vk"}
    resp = await client.post("/api/v1/payments/paytr/callback", data=forged)
    assert resp.status_code == 400 and resp.text != "OK"
    assert (await db_session.get(Order, order["id"], populate_existing=True)).status == "AWAITING_PAYMENT"


async def test_a_failed_payment_releases_stock_and_points(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    db_session.add(LoyaltyLedger(
        user_id=customer_user.id, amount=300, transaction_type=TransactionType.ADJUSTMENT,
        source=PointSource.ADMIN, expires_at=datetime.now(timezone.utc) + timedelta(days=30),
    ))
    await db_session.commit()
    before = await _stock(db_session, normal_v)
    order = await _card_order_with_points(client, customer_user, normal_v, points=300)
    page = (await client.post(
        "/api/v1/payments/paytr/token", headers=auth_header(customer_user), json={"order_id": order["id"]}
    )).json()
    assert (await client.get("/api/v1/me/wallet", headers=auth_header(customer_user))).json()["balance"] == 0

    form = _notification(page["merchant_oid"], "failed", 470000, failed_reason_code="2", failed_reason_msg="Kart limiti yetersiz")
    assert (await client.post("/api/v1/payments/paytr/callback", data=form)).text == "OK"

    failed = await db_session.get(Order, order["id"], populate_existing=True)
    assert failed.status == "PAYMENT_FAILED" and "Kart limiti yetersiz" in failed.cancel_reason
    assert await _stock(db_session, normal_v) == before
    assert (await client.get("/api/v1/me/wallet", headers=auth_header(customer_user))).json()["balance"] == 300


async def _card_order_with_points(client, user, variant, points: int) -> dict:
    resp = await _checkout(client, user, variant, payment_method="CREDIT_CARD", points_to_redeem=points)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def test_a_short_payment_does_not_pay_the_order(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    order, page = await _opened(client, customer_user, normal_v)  # ₺5,000 = 500000 kuruş
    form = _notification(page["merchant_oid"], "success", 100)
    assert (await client.post("/api/v1/payments/paytr/callback", data=form)).text == "OK"
    kept = await db_session.get(Order, order["id"], populate_existing=True)
    assert kept.status == "AWAITING_PAYMENT" and kept.paid_at is None
    assert "İNCELEME GEREKLİ" in kept.internal_note


async def test_an_abandoned_payment_page_is_released_by_the_hourly_job(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog
):
    normal_v, _ = catalog
    before = await _stock(db_session, normal_v)
    order = await _card_order(client, customer_user, normal_v)
    await db_session.execute(
        update(Order).where(Order.id == order["id"]).values(
            created_at=datetime.now(timezone.utc) - timedelta(minutes=settings.PAYTR_ABANDON_AFTER_MINUTES + 1)
        )
    )
    await db_session.commit()
    assert await cancel_expired_pending_orders(db_session) >= 1
    assert (await db_session.get(Order, order["id"], populate_existing=True)).status == "PAYMENT_FAILED"
    assert await _stock(db_session, normal_v) == before


# ── Ödeme Hata Kaydı (admin) ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("code", "message", "source", "advice_hint"),
    [
        # The bank's own refusal ("0"): its words say why.
        ("0", "Yetersiz bakiye", FailureSource.CUSTOMER_BANK, "limit"),
        ("0", "KARTINIZ İNTERNET ALIŞVERİŞİNE KAPALI", FailureSource.CUSTOMER_BANK, "internet alışverişine"),
        ("0", "3D Secure zaman aşımı", FailureSource.CUSTOMER_BANK, "3D Secure"),
        ("0", "Bilinmeyen banka cevabı", FailureSource.CUSTOMER_BANK, "bankasıyla"),
        # A specific code is PayTR's verdict, whatever the words.
        ("2", "Kimlik Doğrulama başarısız", FailureSource.CUSTOMER_BANK, "SMS"),
        ("6", "Müşteri ödeme yapmaktan vazgeçti", FailureSource.CUSTOMER_BANK, "tamamlamadan"),
        ("10", "Bu işlemde 3D Secure kullanılmalıdır", FailureSource.SYSTEM_STORE, "PayTR hesap"),
        ("11", "Güvenlik uyarısı", FailureSource.SYSTEM_STORE, "güvenlik"),
        ("99", "İşlem başarısız: Teknik entegrasyon hatası", FailureSource.SYSTEM_STORE, "entegrasyon"),
        # A code PayTR never documented, in words nobody knows: the shop looks.
        ("42", "???", FailureSource.SYSTEM_STORE, "Teknik"),
    ],
)
def test_a_failure_is_put_on_the_customers_or_the_shops_side(code, message, source, advice_hint):
    verdict = classify(code, message)
    assert verdict.source == source
    assert advice_hint.casefold() in verdict.advice.casefold()


async def test_a_failed_payment_shows_its_reason_to_the_admin(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, admin_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    counts_url = "/api/v1/admin/orders/status-counts"
    before = (await client.get(counts_url, headers=auth_header(admin_user))).json()
    paid, paid_page = await _opened(client, customer_user, normal_v)
    failed, page = await _opened(client, customer_user, normal_v)
    await client.post("/api/v1/payments/paytr/callback", data=_notification(paid_page["merchant_oid"], "success", 500000))
    form = _notification(
        page["merchant_oid"], "failed", 500000, failed_reason_code="0", failed_reason_msg="Yetersiz bakiye"
    )
    assert (await client.post("/api/v1/payments/paytr/callback", data=form)).text == "OK"

    # The tab, with its count (other tests' orders share the database).
    counts = (await client.get(counts_url, headers=auth_header(admin_user))).json()
    assert set(counts) == set(before) and "PAYMENT_FAILED" in counts
    assert {s: counts[s] - before[s] for s in counts if counts[s] != before[s]} == {"PAYMENT_FAILED": 1, "APPROVED": 1}
    rows = (await client.get(
        "/api/v1/admin/orders", params={"status": "PAYMENT_FAILED"}, headers=auth_header(admin_user)
    )).json()
    assert {r["status"] for r in rows} == {"PAYMENT_FAILED"}
    assert next(r for r in rows if r["id"] == failed["id"])["payment_failure"]["source"] == "CUSTOMER_BANK"

    # The sheet's record: whose side, PayTR's own words and code, when, what to say.
    sheet = (await client.get(f"/api/v1/admin/orders/{failed['id']}", headers=auth_header(admin_user))).json()
    record = sheet["payment_failure"]
    assert (record["source"], record["code"], record["message"]) == ("CUSTOMER_BANK", "0", "Yetersiz bakiye")
    assert record["at"] and record["merchant_oid"] == page["merchant_oid"] and "limit" in record["advice"]

    # A paid order has no such record.
    ok = (await client.get(f"/api/v1/admin/orders/{paid['id']}", headers=auth_header(admin_user))).json()
    assert ok["status"] == "APPROVED" and ok["payment_failure"] is None


async def test_a_refused_payment_page_is_the_shops_to_fix(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, admin_user: User, catalog, monkeypatch
):
    normal_v, _ = catalog
    order = await _card_order(client, customer_user, normal_v)

    async def refuse(creds, req):
        raise PaytrError("paytr_token gonderilmedi veya gecersiz")

    monkeypatch.setattr(payments, "request_token", refuse)
    await client.post("/api/v1/payments/paytr/token", headers=auth_header(customer_user), json={"order_id": order["id"]})
    record = (await client.get(f"/api/v1/admin/orders/{order['id']}", headers=auth_header(admin_user))).json()["payment_failure"]
    assert record["source"] == "SYSTEM_STORE" and record["code"] is None and "açılamadı" in record["message"]


# ── Leaving the payment page (no zombie orders) ──────────────────────────────


async def _release(client, user, order_id):
    return await client.post(f"/api/v1/orders/{order_id}/release-payment", headers=auth_header(user))


async def _set_stock(db: AsyncSession, variant: ProductVariant, quantity: int) -> None:
    await db.execute(
        update(Inventory)
        .where(Inventory.variant_id == variant.id, Inventory.warehouse_type == WarehouseType.RETAIL_STOCK)
        .values(quantity=quantity)
    )
    await db.commit()


async def test_changing_the_payment_method_releases_the_order_at_once(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, admin_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    before = await _stock(db_session, normal_v)
    order, _page = await _opened(client, customer_user, normal_v, qty=2)
    assert await _stock(db_session, normal_v) == before - 2

    # Someone else's order is not theirs to release.
    assert (await _release(client, admin_user, order["id"])).status_code == 404

    resp = await _release(client, customer_user, order["id"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "CANCELLED"
    released = await db_session.get(Order, order["id"], populate_existing=True)
    assert released.cancel_reason == order_lifecycle.RELEASED_BY_CUSTOMER
    # Back on the shelf now, not in half an hour; and it is no failed payment.
    assert await _stock(db_session, normal_v) == before
    assert released.status != "PAYMENT_FAILED"

    # Pressed twice (or after the page closed): nothing more happens.
    again = await _release(client, customer_user, order["id"])
    assert again.status_code == 200 and again.json()["status"] == "CANCELLED"
    assert await _stock(db_session, normal_v) == before

    # Its payment page cannot be opened again.
    reopen = await client.post(
        "/api/v1/payments/paytr/token", headers=auth_header(customer_user), json={"order_id": order["id"]}
    )
    assert reopen.status_code == 409


async def test_releasing_a_paid_order_changes_nothing(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    order, page = await _opened(client, customer_user, normal_v)
    await client.post("/api/v1/payments/paytr/callback", data=_notification(page["merchant_oid"], "success", 500000))
    resp = await _release(client, customer_user, order["id"])
    assert resp.status_code == 200 and resp.json()["status"] == "APPROVED"


async def test_a_new_checkout_replaces_the_open_card_order_and_can_have_its_stock(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    # The last two in stock: the abandoned attempt holds both.
    await _set_stock(db_session, normal_v, 2)
    first, _page = await _opened(client, customer_user, normal_v, qty=2)
    assert await _stock(db_session, normal_v) == 0

    # Back (the browser's, a reload), then the same cart again, by transfer this time.
    resp = await _checkout(client, customer_user, normal_v, qty=2)
    assert resp.status_code == 201, resp.text

    replaced = await db_session.get(Order, first["id"], populate_existing=True)
    assert (replaced.status, replaced.cancel_reason) == ("CANCELLED", order_lifecycle.SUPERSEDED)
    assert await _stock(db_session, normal_v) == 0  # held once, by the new order
    open_card = await db_session.scalar(
        select(func.count()).select_from(Order).where(
            Order.user_id == customer_user.id, Order.status == "AWAITING_PAYMENT"
        )
    )
    assert open_card == 0


async def test_a_payment_after_the_customer_left_brings_the_order_back_paid(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    before = await _stock(db_session, normal_v)
    order, page = await _opened(client, customer_user, normal_v)
    await _release(client, customer_user, order["id"])
    assert await _stock(db_session, normal_v) == before

    # The card had gone through just as they pressed back.
    form = _notification(page["merchant_oid"], "success", 500000)
    assert (await client.post("/api/v1/payments/paytr/callback", data=form)).text == "OK"

    paid = await db_session.get(Order, order["id"], populate_existing=True)
    assert paid.status == "APPROVED" and paid.paid_at is not None and paid.recovered_at is not None
    assert "mükerrer ödemeyi kontrol edin" in paid.internal_note
    assert await _stock(db_session, normal_v) == before - 1


async def test_a_payment_after_release_with_the_goods_sold_waits_for_a_person(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    order, page = await _opened(client, customer_user, normal_v)
    await _release(client, customer_user, order["id"])
    await _set_stock(db_session, normal_v, 0)  # sold to someone else meanwhile

    form = _notification(page["merchant_oid"], "success", 500000)
    assert (await client.post("/api/v1/payments/paytr/callback", data=form)).text == "OK"

    kept = await db_session.get(Order, order["id"], populate_existing=True)
    assert kept.status == "CANCELLED" and kept.paid_at is None
    assert "stok" in kept.internal_note and "iade" in kept.internal_note
    assert await _stock(db_session, normal_v) == 0
    tx = await db_session.scalar(select(PaymentTransaction).where(PaymentTransaction.merchant_oid == page["merchant_oid"]))
    assert tx.status == PaymentStatus.SUCCESS  # the money is on record


async def test_a_payment_after_an_admin_cancelled_the_order_is_left_to_them(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, admin_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    order, page = await _opened(client, customer_user, normal_v)
    resp = await client.post(
        f"/api/v1/admin/orders/{order['id']}/cancel", headers=auth_header(admin_user), json={"reason": "Müşteri aradı, iptal"}
    )
    assert resp.status_code == 200, resp.text
    form = _notification(page["merchant_oid"], "success", 500000)
    assert (await client.post("/api/v1/payments/paytr/callback", data=form)).text == "OK"
    assert (await db_session.get(Order, order["id"], populate_existing=True)).status == "CANCELLED"


# ── A second try on the same page (one merchant_oid, several notifications) ──


async def _notify(client: AsyncClient, oid: str, status: str, total: int, **extra) -> None:
    resp = await client.post("/api/v1/payments/paytr/callback", data=_notification(oid, status, total, **extra))
    assert (resp.status_code, resp.text) == (200, "OK")


async def _tx(db: AsyncSession, oid: str) -> PaymentTransaction:
    return await db.scalar(
        select(PaymentTransaction).where(PaymentTransaction.merchant_oid == oid).execution_options(populate_existing=True)
    )


async def _placed_texts(db: AsyncSession, order_id: str) -> int:
    logs = (await db.scalars(select(NotificationLog).where(NotificationLog.purpose == "order_placed"))).all()
    return sum((log.meta or {}).get("order_id") == order_id for log in logs)


async def test_a_second_try_on_the_same_page_pays_the_order(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, admin_user: User, catalog, fake_paytr,
    paytr_status, caplog,
):
    """ORD-20261221182122-32CC91: failed, failed, then collected, all as P1."""
    normal_v, _ = catalog
    before = await _stock(db_session, normal_v)
    order, page = await _opened(client, customer_user, normal_v, qty=2)
    oid = page["merchant_oid"]
    paytr_status[oid] = {"status": "success", "auth_code": "659306"}
    for _try in range(2):
        await _notify(client, oid, "failed", 0, failed_reason_code="0", failed_reason_msg="3D Secure tamamlanmadı")
        # Released once, not once per try.
        assert await _stock(db_session, normal_v) == before
    assert (await db_session.get(Order, order["id"], populate_existing=True)).status == "PAYMENT_FAILED"

    await _notify(client, oid, "success", 1000000, payment_amount="1000000")
    paid = await db_session.get(Order, order["id"], populate_existing=True)
    assert paid.status == "APPROVED" and paid.paid_at is not None and paid.recovered_at is not None
    assert "ödenmiş olarak geri alındı" in paid.internal_note and "KRİTİK" not in paid.internal_note
    assert await _stock(db_session, normal_v) == before - 2
    tx = await _tx(db_session, oid)
    assert (tx.status, tx.total_amount, tx.failed_reason_msg) == (PaymentStatus.SUCCESS, Decimal("10000.00"), None)

    # The bank's approval code reaches the order sheet, and the list.
    assert tx.bank_auth_code == "659306"
    sheet = (await client.get(f"/api/v1/admin/orders/{order['id']}", headers=auth_header(admin_user))).json()
    assert sheet["bank_auth_code"] == "659306" and sheet["payment_failure"] is None

    # Repeats, and a failure arriving late, change nothing.
    note = paid.internal_note
    await _notify(client, oid, "success", 1000000)
    await _notify(client, oid, "failed", 0)
    again = await db_session.get(Order, order["id"], populate_existing=True)
    assert again.status == "APPROVED" and again.internal_note == note
    assert await _stock(db_session, normal_v) == before - 2
    assert await _placed_texts(db_session, order["id"]) == 1
    for action in ("failed", "ignored_repeat_failed", "revived_from_failed", "ignored_duplicate_success",
                   "ignored_failed_after_success"):
        assert f'"action": "{action}"' in caplog.text
    assert "hash" not in "".join(r.getMessage() for r in caplog.records if "PAYTR_CALLBACK" in r.getMessage())


async def test_a_second_try_pays_even_when_the_goods_are_gone(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, admin_user: User, catalog, fake_paytr, caplog
):
    normal_v, _ = catalog
    order, page = await _opened(client, customer_user, normal_v, qty=2)
    await _notify(client, page["merchant_oid"], "failed", 0)
    await _set_stock(db_session, normal_v, 1)  # one of the two sold meanwhile

    await _notify(client, page["merchant_oid"], "success", 1000000)
    paid = await db_session.get(Order, order["id"], populate_existing=True)
    assert paid.status == "APPROVED" and paid.paid_at is not None
    assert "KRİTİK — STOK KONTROLÜ" in paid.internal_note and "2 adet gerekli, stokta 1" in paid.internal_note
    assert (await _tx(db_session, page["merchant_oid"])).status == PaymentStatus.SUCCESS
    assert await _stock(db_session, normal_v) == 1  # not taken, never below zero
    assert '"action": "revived_from_failed_stock_short"' in caplog.text

    # Cancelled for want of goods: what was never taken is not put back.
    resp = await client.post(
        f"/api/v1/admin/orders/{order['id']}/cancel", headers=auth_header(admin_user), json={"reason": "Stok yok, iade"}
    )
    assert resp.status_code == 200, resp.text
    assert await _stock(db_session, normal_v) == 1


async def test_a_late_failure_leaves_an_open_second_page_its_order(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    before = await _stock(db_session, normal_v)
    order, first = await _opened(client, customer_user, normal_v)
    second = (await client.post(
        "/api/v1/payments/paytr/token", headers=auth_header(customer_user), json={"order_id": order["id"]}
    )).json()
    assert second["merchant_oid"].endswith("P2")

    await _notify(client, first["merchant_oid"], "failed", 0)
    assert (await db_session.get(Order, order["id"], populate_existing=True)).status == "AWAITING_PAYMENT"
    assert await _stock(db_session, normal_v) == before - 1
    # The last open page failing releases it…
    await _notify(client, second["merchant_oid"], "failed", 0)
    assert (await db_session.get(Order, order["id"], populate_existing=True)).status == "PAYMENT_FAILED"
    assert await _stock(db_session, normal_v) == before
    # …and either page may still turn out paid.
    await _notify(client, second["merchant_oid"], "success", 500000)
    assert (await db_session.get(Order, order["id"], populate_existing=True)).status == "APPROVED"
    assert await _stock(db_session, normal_v) == before - 1


async def test_a_payment_for_an_order_now_awaiting_a_transfer_is_flagged(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, admin_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    order, page = await _opened(client, customer_user, normal_v)
    await _notify(client, page["merchant_oid"], "failed", 0)
    resp = await client.post(f"/api/v1/admin/orders/{order['id']}/recover-to-transfer", headers=auth_header(admin_user))
    assert resp.status_code == 200, resp.text
    await _notify(client, page["merchant_oid"], "success", 500000)
    kept = await db_session.get(Order, order["id"], populate_existing=True)
    assert kept.status == "AWAITING_TRANSFER" and "tekrar ödeme istemeyin" in kept.internal_note
    assert (await _tx(db_session, page["merchant_oid"])).status == PaymentStatus.SUCCESS


async def test_a_success_about_another_amount_is_flagged_not_paid(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, fake_paytr, caplog
):
    normal_v, _ = catalog
    order, page = await _opened(client, customer_user, normal_v)
    await _notify(client, page["merchant_oid"], "failed", 0)
    await _notify(client, page["merchant_oid"], "success", 500000, payment_amount="100")
    kept = await db_session.get(Order, order["id"], populate_existing=True)
    assert kept.status == "PAYMENT_FAILED" and kept.paid_at is None and "İNCELEME GEREKLİ" in kept.internal_note
    assert "amount_mismatch_review" in caplog.text


@pytest.mark.parametrize("statuses", [("failed", "success"), ("success", "failed"), ("success", "success")])
async def test_two_notifications_at_once(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, fake_paytr, statuses
):
    """Each on its own connection: whichever is first, the order ends paid,
    once, with its stock taken once."""
    normal_v, _ = catalog
    before = await _stock(db_session, normal_v)
    order, page = await _opened(client, customer_user, normal_v)
    with own_sessions(db_session):
        await asyncio.gather(*(
            _notify(client, page["merchant_oid"], s, 500000 if s == "success" else 0) for s in statuses
        ))
    paid = await db_session.get(Order, order["id"], populate_existing=True)
    assert paid.status == "APPROVED" and paid.paid_at is not None
    assert (await _tx(db_session, page["merchant_oid"])).status == PaymentStatus.SUCCESS
    assert await _stock(db_session, normal_v) == before - 1
    assert await _placed_texts(db_session, order["id"]) == 1


async def test_an_unrecorded_notification_is_not_acknowledged(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, catalog, fake_paytr, monkeypatch, caplog
):
    """A database error answers no "OK", so PayTR sends it again."""
    normal_v, _ = catalog
    _order, page = await _opened(client, customer_user, normal_v)

    async def broken(*_a, **_k):
        raise RuntimeError("db down")

    monkeypatch.setattr(order_lifecycle, "mark_paid", broken)
    with pytest.raises(RuntimeError):
        await client.post("/api/v1/payments/paytr/callback", data=_notification(page["merchant_oid"], "success", 500000))
    await db_session.rollback()
    assert "error_not_recorded" in caplog.text
    assert (await _tx(db_session, page["merchant_oid"])).status == PaymentStatus.PENDING


# ── "Ödeme başarısız" badge: new failures until an admin sees the tab ────────

UNSEEN_URL = "/api/v1/admin/orders/failed/unseen-count"
MARK_URL = "/api/v1/admin/orders/failed/mark-seen"


async def _fail(client, customer_user, variant) -> dict:
    order, page = await _opened(client, customer_user, variant)
    form = _notification(page["merchant_oid"], "failed", 500000, failed_reason_code="0", failed_reason_msg="Yetersiz bakiye")
    assert (await client.post("/api/v1/payments/paytr/callback", data=form)).text == "OK"
    return order


async def _row(client, admin_user, order_id) -> dict:
    return (await client.get(f"/api/v1/admin/orders/{order_id}", headers=auth_header(admin_user))).json()


async def test_a_new_failure_is_on_the_badge_until_the_tab_is_seen(
    client: AsyncClient, customer_user: User, admin_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    admin = auth_header(admin_user)
    await client.post(MARK_URL, headers=admin)
    assert (await client.get(UNSEEN_URL, headers=admin)).json()["unseen_failed_count"] == 0

    failed = await _fail(client, customer_user, normal_v)
    assert (await client.get(UNSEEN_URL, headers=admin)).json()["unseen_failed_count"] == 1
    assert (await _row(client, admin_user, failed["id"]))["payment_failed_seen_at"] is None
    # The tab's own count is every failure, seen or not.
    counts = (await client.get("/api/v1/admin/orders/status-counts", headers=admin)).json()
    assert counts["PAYMENT_FAILED"] >= 1

    seen = (await client.post(MARK_URL, headers=admin)).json()
    assert seen == {"unseen_failed_count": 0, "marked": 1}
    assert (await _row(client, admin_user, failed["id"]))["payment_failed_seen_at"] is not None
    assert (await client.get(UNSEEN_URL, headers=admin)).json()["unseen_failed_count"] == 0
    # Seen once stays seen; a second look marks nothing.
    assert (await client.post(MARK_URL, headers=admin)).json()["marked"] == 0
    counts_after = (await client.get("/api/v1/admin/orders/status-counts", headers=admin)).json()
    assert counts_after["PAYMENT_FAILED"] == counts["PAYMENT_FAILED"]


async def test_a_paid_or_open_order_is_never_on_the_badge(
    client: AsyncClient, customer_user: User, admin_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    admin = auth_header(admin_user)
    await client.post(MARK_URL, headers=admin)
    _, paid_page = await _opened(client, customer_user, normal_v)
    await _opened(client, customer_user, normal_v)  # left open: AWAITING_PAYMENT
    await client.post("/api/v1/payments/paytr/callback", data=_notification(paid_page["merchant_oid"], "success", 500000))
    assert (await client.get(UNSEEN_URL, headers=admin)).json()["unseen_failed_count"] == 0


async def test_marking_seen_keeps_to_the_filters_it_was_looked_at_with(
    client: AsyncClient, customer_user: User, admin_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    admin = auth_header(admin_user)
    await client.post(MARK_URL, headers=admin)
    await _fail(client, customer_user, normal_v)
    # A normal order: the "Şube / Test" view of the tab does not see it.
    assert (await client.post(MARK_URL, headers=admin, params={"kind": "internal"})).json()["marked"] == 0
    assert (await client.get(UNSEEN_URL, headers=admin, params={"kind": "normal"})).json()["unseen_failed_count"] == 1
    assert (await client.get(UNSEEN_URL, headers=admin, params={"kind": "internal"})).json()["unseen_failed_count"] == 0
    assert (await client.post(MARK_URL, headers=admin, params={"kind": "normal"})).json()["marked"] == 1


async def test_a_failure_after_a_recovery_is_new_again(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, admin_user: User, catalog, fake_paytr
):
    """`_release` clears the stamp whenever an order fails, so a seen order that
    fails again (a revived payment that fails once more) is back on the badge."""
    normal_v, _ = catalog
    admin = auth_header(admin_user)
    failed = await _fail(client, customer_user, normal_v)
    await client.post(MARK_URL, headers=admin)
    order = await db_session.get(Order, uuid.UUID(failed["id"]), options=[selectinload(Order.items)], populate_existing=True)
    user = await db_session.get(User, customer_user.id, options=[selectinload(User.segment)])
    assert order.payment_failed_seen_at is not None
    await order_lifecycle.fail_payment(db_session, order, user, "tekrar", datetime.now(timezone.utc))
    await db_session.commit()
    assert (await client.get(UNSEEN_URL, headers=admin)).json()["unseen_failed_count"] == 1
    await client.post(MARK_URL, headers=admin)


async def test_only_an_admin_reads_or_marks_the_badge(client: AsyncClient, customer_user: User):
    for method, url in (("get", UNSEEN_URL), ("post", MARK_URL)):
        assert (await getattr(client, method)(url)).status_code == 401
        assert (await getattr(client, method)(url, headers=auth_header(customer_user))).status_code == 403


# ── "Ödeme başarısız": each admin's own badge ────────────────────────────────


async def _another_admin(db_session: AsyncSession, *, created: datetime | None = None) -> User:
    from app.models.user import UserRole

    user = User(
        email=f"admin-b-{uuid.uuid4().hex[:8]}@test.com",
        hashed_password="x",
        role=UserRole.ADMIN,
        is_active=True,
        is_verified=True,
        created_at=created or datetime.now(timezone.utc),
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def test_two_admins_see_failures_on_their_own(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, admin_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    b_user = await _another_admin(db_session)
    a, b = auth_header(admin_user), auth_header(b_user)
    unseen = lambda h, **p: client.get(UNSEEN_URL, headers=h, params=p)  # noqa: E731

    first = await _fail(client, customer_user, normal_v)
    second = await _fail(client, customer_user, normal_v)
    assert (await unseen(a)).json()["unseen_failed_count"] == 2
    assert (await unseen(b)).json()["unseen_failed_count"] == 2

    # A looks at the tab: seen for A only — B's badge and "Yeni" marks stay.
    assert (await client.post(MARK_URL, headers=a)).json() == {"unseen_failed_count": 0, "marked": 2}
    assert (await unseen(a)).json()["unseen_failed_count"] == 0
    assert (await unseen(b)).json()["unseen_failed_count"] == 2
    assert (await _row(client, admin_user, first["id"]))["failed_seen_by_me"] is True
    assert (await _row(client, b_user, first["id"]))["failed_seen_by_me"] is False
    listed = (await client.get("/api/v1/admin/orders", headers=b, params={"status": "PAYMENT_FAILED"})).json()
    assert {o["id"]: o["failed_seen_by_me"] for o in listed if o["id"] in (first["id"], second["id"])} == {
        first["id"]: False,
        second["id"]: False,
    }
    # The shared stamp is still set by the first to look, as before.
    assert (await _row(client, b_user, first["id"]))["payment_failed_seen_at"] is not None

    # A third failure: new for both.
    await _fail(client, customer_user, normal_v)
    assert (await unseen(a)).json()["unseen_failed_count"] == 1
    assert (await unseen(b)).json()["unseen_failed_count"] == 3

    # B looks: zero for B; A is untouched.
    assert (await client.post(MARK_URL, headers=b)).json()["marked"] == 3
    assert (await unseen(b)).json()["unseen_failed_count"] == 0
    assert (await unseen(a)).json()["unseen_failed_count"] == 1
    # Orders in other statuses carry no per-admin mark.
    paid = (await client.get("/api/v1/admin/orders", headers=a, params={"status": "AWAITING_PAYMENT"})).json()
    assert all(o["failed_seen_by_me"] is None for o in paid)


async def test_a_new_failure_is_new_for_every_admin_again(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, admin_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    b_user = await _another_admin(db_session)
    failed = await _fail(client, customer_user, normal_v)
    for h in (auth_header(admin_user), auth_header(b_user)):
        await client.post(MARK_URL, headers=h)
    order = await db_session.get(Order, uuid.UUID(failed["id"]), options=[selectinload(Order.items)], populate_existing=True)
    user = await db_session.get(User, customer_user.id, options=[selectinload(User.segment)])
    await order_lifecycle.fail_payment(db_session, order, user, "tekrar", datetime.now(timezone.utc))
    await db_session.commit()
    for h in (auth_header(admin_user), auth_header(b_user)):
        assert (await client.get(UNSEEN_URL, headers=h)).json()["unseen_failed_count"] == 1


async def test_a_new_admin_does_not_inherit_old_failures(
    client: AsyncClient, db_session: AsyncSession, customer_user: User, admin_user: User, catalog, fake_paytr
):
    normal_v, _ = catalog
    await _fail(client, customer_user, normal_v)
    newcomer = await _another_admin(db_session, created=datetime.now(timezone.utc) + timedelta(seconds=1))
    assert (await client.get(UNSEEN_URL, headers=auth_header(newcomer))).json()["unseen_failed_count"] == 0
    assert (await client.get(UNSEEN_URL, headers=auth_header(admin_user))).json()["unseen_failed_count"] == 1
