"""Cari Ödeme (Toptan / Bayi card payments towards the account).

Covers:
- Access: no token 401; Perakende, Kafe, no group and a guest 403 on every
  customer endpoint; Toptan and Bayi allowed; each sees only its own rows
- Amount bounds and formats (100,00 – 500.000,00 TL, two decimals, no zero,
  no negatives, no junk)
- The PayTR request: always a single charge (no_installment=1,
  max_installment=1) in the request and in the signed form, whatever the
  shop's installment settings
- The notification: a forged hash changes nothing; success marks paid once;
  a repeat (or a contradicting late repeat) changes nothing; a failure is
  recorded with its reason; a wrong amount is not paid; checkout's orders are
  untouched by a cari notification
- The panel: unseen_count and mark-seen, filters, totals, CSV / Excel export,
  admin-only
"""

import asyncio
import csv
import io
import uuid
from decimal import Decimal

import pytest
from httpx import AsyncClient
from openpyxl import load_workbook
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import payments
from app.core.config import settings
from app.models.cari_payment import CariPayment
from app.models.order import Order
from app.models.user import CustomerSegment, SegmentType, User, UserRole
from app.services import cari_payments as cari
from app.services.paytr_service import PaytrCredentials, PaytrError, notification_hash, token_form, token_hash
from tests.conftest import auth_header, own_sessions

CREDS = PaytrCredentials("100000", "test-merchant-key", "test-merchant-salt")


@pytest.fixture
def fake_paytr(monkeypatch):
    """Stand in for PayTR's get-token call; records what would have been sent."""
    sent = []

    async def fake(creds, req):
        sent.append(req)
        return "tok-cari"

    monkeypatch.setattr(payments, "request_token", fake)
    return sent


async def _user(db: AsyncSession, segments, segment: SegmentType | None, **kw) -> User:
    user = User(
        email=f"cari-{uuid.uuid4().hex[:8]}@test.com",
        full_name="Cari Test",
        hashed_password="not-a-real-hash",
        role=kw.pop("role", UserRole.CUSTOMER),
        segment_id=segments[segment].id if segment else None,
        is_active=True,
        is_verified=True,
        **kw,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


@pytest.fixture
async def toptan(db_session, segments) -> User:
    return await _user(db_session, segments, SegmentType.WHOLESALE)


@pytest.fixture
async def bayi(db_session, segments) -> User:
    return await _user(db_session, segments, SegmentType.DEALER)


def _callback_form(oid: str, status: str, total: str, **extra) -> dict[str, str]:
    form = {"merchant_oid": oid, "status": status, "total_amount": total, **extra}
    form["hash"] = notification_hash(CREDS, merchant_oid=oid, status=status, total_amount=total)
    return form


async def _initiate(client: AsyncClient, user: User, amount="1250,50", description="Aralık cari kapama"):
    return await client.post(
        "/api/v1/cari-payments/initiate",
        headers={**auth_header(user), "X-Forwarded-For": "85.34.78.112"},
        json={"amount": amount, "description": description},
    )


async def _row(db: AsyncSession, reference: str) -> CariPayment:
    # Read afresh: the endpoints wrote it through the same session.
    return await db.scalar(
        select(CariPayment).where(CariPayment.reference_code == reference).execution_options(populate_existing=True)
    )


# ── Access ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("method,path", [
    ("post", "/api/v1/cari-payments/initiate"),
    ("get", "/api/v1/cari-payments"),
    ("get", "/api/v1/cari-payments/CARI-X"),
])
async def test_no_token_is_401(client: AsyncClient, method, path):
    resp = await client.request(method.upper(), path, json={"amount": "500"} if method == "post" else None)
    assert resp.status_code == 401


@pytest.mark.parametrize("segment", [SegmentType.RETAIL, SegmentType.CAFE, None])
async def test_other_groups_are_403_everywhere(client, db_session, segments, fake_paytr, segment):
    user = await _user(db_session, segments, segment)
    h = auth_header(user)
    for resp in (
        await client.post("/api/v1/cari-payments/initiate", headers=h, json={"amount": "500"}),
        await client.get("/api/v1/cari-payments", headers=h),
        await client.get("/api/v1/cari-payments/CARI-X", headers=h),
    ):
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"]["code"] == "CARI_NOT_ALLOWED"
    assert fake_paytr == []
    assert await db_session.scalar(select(func.count()).select_from(CariPayment).where(CariPayment.user_id == user.id)) == 0


async def test_a_guest_checkout_on_a_b2b_group_is_403(client, db_session, segments, fake_paytr):
    guest = await _user(db_session, segments, SegmentType.WHOLESALE, is_guest=True)
    assert (await _initiate(client, guest)).status_code == 403


async def test_an_admin_on_retail_is_not_a_cari_customer(client, admin_user, fake_paytr):
    assert (await _initiate(client, admin_user)).status_code == 403


@pytest.mark.parametrize("segment", [SegmentType.WHOLESALE, SegmentType.DEALER])
async def test_toptan_and_bayi_open_a_payment_page(client, db_session, segments, fake_paytr, segment):
    user = await _user(db_session, segments, segment)
    resp = await _initiate(client, user)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["iframe_url"] == "https://www.paytr.com/odeme/guvenli/tok-cari"
    assert Decimal(body["amount"]) == Decimal("1250.50")
    assert body["reference_code"].startswith("CARI-")
    assert body["merchant_oid"] == body["reference_code"].replace("-", "")

    row = await _row(db_session, body["reference_code"])
    assert (row.status, row.segment_code, row.amount, row.currency) == ("pending", segment.value, Decimal("1250.50"), "TRY")
    assert row.description == "Aralık cari kapama"
    assert row.admin_seen_at is None and row.paid_at is None
    # No order, no basket: nothing in checkout's tables.
    assert await db_session.scalar(select(func.count()).select_from(Order).where(Order.user_id == user.id)) == 0


async def test_a_segment_change_is_read_from_the_database(client, db_session, segments, toptan, fake_paytr):
    toptan.segment_id = segments[SegmentType.RETAIL].id
    await db_session.commit()
    assert (await _initiate(client, toptan)).status_code == 403


async def test_each_account_sees_only_its_own(client, db_session, toptan, bayi, fake_paytr):
    mine = (await _initiate(client, toptan, amount="500")).json()["reference_code"]
    theirs = (await _initiate(client, bayi, amount="700")).json()["reference_code"]

    listed = (await client.get("/api/v1/cari-payments", headers=auth_header(toptan))).json()
    assert [i["reference_code"] for i in listed["items"]] == [mine]
    assert Decimal(listed["min_amount"]) == Decimal("100.00") and Decimal(listed["max_amount"]) == Decimal("500000.00")
    assert (await client.get(f"/api/v1/cari-payments/{mine}", headers=auth_header(toptan))).status_code == 200
    assert (await client.get(f"/api/v1/cari-payments/{theirs}", headers=auth_header(toptan))).status_code == 404
    assert "merchant_oid" not in listed["items"][0]  # the customer sees no POS internals


# ── Amounts ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw,expected", [
    ("100", Decimal("100.00")),
    ("100,00", Decimal("100.00")),
    ("1.250,50", Decimal("1250.50")),
    ("1250.5", Decimal("1250.50")),
    (500000, Decimal("500000.00")),
    ("500.000,00", Decimal("500000.00")),
    (" 2500 TL", Decimal("2500.00")),
])
def test_amounts_accepted(raw, expected):
    assert cari.parse_amount(raw) == expected


@pytest.mark.parametrize("raw", [
    "0", "-100", "99.99", "99,99", "500000.01", "500.000,01", "1e5", "abc", "", "12.345", "100.001",
    "NaN", "Infinity", None, True, "1,2,3", "--5",
])
def test_amounts_refused(raw):
    with pytest.raises(cari.AmountError):
        cari.parse_amount(raw)


@pytest.mark.parametrize("amount", ["0", "-50", "99,99", "500000,01", "abc", "10.555"])
async def test_the_endpoint_refuses_bad_amounts(client, db_session, toptan, fake_paytr, amount):
    resp = await _initiate(client, toptan, amount=amount)
    assert resp.status_code == 422
    assert fake_paytr == []
    assert await db_session.scalar(select(func.count()).select_from(CariPayment).where(CariPayment.user_id == toptan.id)) == 0


async def test_the_description_is_cleaned_and_capped(client, db_session, toptan, fake_paytr):
    resp = await _initiate(client, toptan, amount="150", description="  Fatura\nNo:\t123  " + "x" * 300)
    row = await _row(db_session, resp.json()["reference_code"])
    assert row.description.startswith("Fatura No: 123 x") and len(row.description) == 200


async def test_too_many_attempts_in_an_hour_are_refused(client, toptan, fake_paytr):
    for _ in range(cari.MAX_ATTEMPTS_PER_HOUR):
        assert (await _initiate(client, toptan, amount="150")).status_code == 201
    assert (await _initiate(client, toptan, amount="150")).status_code == 429


# ── Single charge ────────────────────────────────────────────────────────────


async def test_the_request_is_always_a_single_charge(client, db_session, toptan, fake_paytr, monkeypatch):
    # Even if the shop allowed installments at checkout.
    monkeypatch.setattr(settings, "PAYTR_NO_INSTALLMENT", 0)
    monkeypatch.setattr(settings, "PAYTR_MAX_INSTALLMENT", 12)
    body = (await _initiate(client, toptan, amount="2500")).json()

    req = fake_paytr[0]
    assert (req.no_installment, req.max_installment) == (1, 1)
    assert (req.user_ip, req.email, req.amount) == ("85.34.78.112", toptan.email, Decimal("2500.00"))
    assert req.merchant_oid == body["merchant_oid"]
    assert req.lines == [(f"Cari hesap tahsilatı {body['reference_code']}", Decimal("2500.00"), 1)]
    assert req.ok_url.endswith(f"/account/cari-payment?payment=ok&ref={body['reference_code']}")
    assert req.fail_url.endswith(f"/account/cari-payment?payment=failed&ref={body['reference_code']}")

    # What would go over the wire, and what PayTR checks the signature against.
    form = token_form(CREDS, req)
    assert (form["no_installment"], form["max_installment"], form["payment_amount"]) == ("1", "1", "250000")
    assert form["paytr_token"] == token_hash(
        CREDS, user_ip=form["user_ip"], merchant_oid=form["merchant_oid"], email=form["email"],
        payment_amount=250000, user_basket=form["user_basket"], no_installment=1, max_installment=1,
        currency="TL", test_mode=int(form["test_mode"]),
    )


async def test_the_return_page_is_in_the_customers_language(client, toptan, fake_paytr):
    resp = await client.post(
        "/api/v1/cari-payments/initiate", headers=auth_header(toptan), json={"amount": "500", "locale": "en"}
    )
    ref = resp.json()["reference_code"]
    assert fake_paytr[0].ok_url.endswith(f"/en/account/cari-payment?payment=ok&ref={ref}")
    assert "/tr/" not in cari.return_url("ok", ref, "tr")
    bad = await client.post(
        "/api/v1/cari-payments/initiate", headers=auth_header(toptan), json={"amount": "500", "locale": "xx"}
    )
    assert bad.status_code == 422


async def test_a_refused_page_leaves_a_failed_row(client, db_session, toptan, monkeypatch):
    async def refuse(creds, req):
        raise PaytrError("geçersiz istek")

    monkeypatch.setattr(payments, "request_token", refuse)
    resp = await _initiate(client, toptan)
    assert resp.status_code == 502
    row = await db_session.scalar(select(CariPayment).where(CariPayment.user_id == toptan.id))
    assert row.status == "failed" and "geçersiz istek" in row.failure_reason


async def test_card_payments_off_is_503(client, toptan, fake_paytr, monkeypatch):
    monkeypatch.setattr(settings, "PAYTR_MERCHANT_KEY", "")
    assert (await _initiate(client, toptan)).status_code == 503


# ── Notification ─────────────────────────────────────────────────────────────


async def _post_callback(client: AsyncClient, form: dict[str, str]):
    return await client.post("/api/v1/payments/paytr/callback", data=form)


async def test_a_signed_success_pays_once(client, db_session, toptan, fake_paytr):
    body = (await _initiate(client, toptan)).json()
    oid = body["merchant_oid"]

    resp = await _post_callback(client, _callback_form(oid, "success", "125050", payment_type="card"))
    assert resp.status_code == 200 and resp.text == "OK"
    row = await _row(db_session, body["reference_code"])
    assert row.status == "paid" and row.paid_at is not None
    assert row.collected_amount == Decimal("1250.50") and row.pos_transaction_id == oid
    paid_at = row.paid_at

    # PayTR repeats itself until it hears OK: the same notice again changes nothing…
    assert (await _post_callback(client, _callback_form(oid, "success", "125050"))).text == "OK"
    # …and nor does a contradicting one arriving late.
    assert (await _post_callback(client, _callback_form(oid, "failed", "125050", failed_reason_msg="x"))).text == "OK"
    row = await _row(db_session, body["reference_code"])
    assert row.status == "paid" and row.paid_at == paid_at and row.failure_reason is None
    assert await db_session.scalar(select(func.count()).select_from(CariPayment).where(CariPayment.user_id == toptan.id)) == 1


async def test_a_forged_notification_changes_nothing(client, db_session, toptan, fake_paytr):
    body = (await _initiate(client, toptan)).json()
    form = _callback_form(body["merchant_oid"], "success", "125050")
    form["hash"] = "forged"
    assert (await _post_callback(client, form)).status_code == 400
    tampered = _callback_form(body["merchant_oid"], "success", "125050")
    tampered["status"] = "success"
    tampered["total_amount"] = "999999"
    assert (await _post_callback(client, tampered)).status_code == 400
    assert (await _row(db_session, body["reference_code"])).status == "pending"


async def test_a_failure_is_recorded_with_its_reason(client, db_session, toptan, fake_paytr):
    body = (await _initiate(client, toptan)).json()
    form = _callback_form(body["merchant_oid"], "failed", "125050", failed_reason_code="2", failed_reason_msg="Yetersiz bakiye")
    assert (await _post_callback(client, form)).text == "OK"
    row = await _row(db_session, body["reference_code"])
    assert row.status == "failed" and row.failure_reason == "Yetersiz bakiye (kod 2)" and row.paid_at is None
    # The same page failing again changes nothing.
    first = row.completed_at
    assert (await _post_callback(client, {**form, "failed_reason_msg": "başka"})).text == "OK"
    row = await _row(db_session, body["reference_code"])
    assert row.status == "failed" and row.completed_at == first and row.failure_reason == "Yetersiz bakiye (kod 2)"


async def test_a_second_try_on_the_same_page_pays(client, db_session, toptan, fake_paytr, caplog):
    """PayTR lets the customer try again under the same reference."""
    body = (await _initiate(client, toptan)).json()
    oid = body["merchant_oid"]
    await _post_callback(client, _callback_form(oid, "failed", "0", failed_reason_code="0", failed_reason_msg="3D"))
    success = _callback_form(oid, "success", "125050", payment_amount="125050")
    assert (await _post_callback(client, success)).text == "OK"
    row = await _row(db_session, body["reference_code"])
    assert row.status == "paid" and row.paid_at is not None and row.failure_reason is None
    assert row.collected_amount == Decimal("1250.50")
    assert '"action": "revived_from_failed"' in caplog.text

    paid_at = row.paid_at
    assert (await _post_callback(client, success)).text == "OK"
    assert (await _post_callback(client, _callback_form(oid, "failed", "0"))).text == "OK"
    row = await _row(db_session, body["reference_code"])
    assert row.status == "paid" and row.paid_at == paid_at
    assert "ignored_duplicate_success" in caplog.text and "ignored_failed_after_success" in caplog.text


async def test_a_second_try_with_another_amount_is_for_a_person(client, db_session, toptan, fake_paytr):
    body = (await _initiate(client, toptan)).json()
    oid = body["merchant_oid"]
    await _post_callback(client, _callback_form(oid, "failed", "0"))
    assert (await _post_callback(client, _callback_form(oid, "success", "100"))).text == "OK"
    row = await _row(db_session, body["reference_code"])
    assert row.status == "failed" and row.paid_at is None and "elle kontrol" in row.failure_reason


async def test_two_cari_notifications_at_once(client, db_session, toptan, fake_paytr):
    body = (await _initiate(client, toptan)).json()
    oid = body["merchant_oid"]
    with own_sessions(db_session):
        answers = await asyncio.gather(
            _post_callback(client, _callback_form(oid, "failed", "0")),
            _post_callback(client, _callback_form(oid, "success", "125050")),
            _post_callback(client, _callback_form(oid, "success", "125050")),
        )
    assert [a.text for a in answers] == ["OK"] * 3
    row = await _row(db_session, body["reference_code"])
    assert row.status == "paid" and row.paid_at is not None


async def test_a_different_amount_is_not_paid(client, db_session, toptan, fake_paytr):
    body = (await _initiate(client, toptan)).json()
    assert (await _post_callback(client, _callback_form(body["merchant_oid"], "success", "100000"))).text == "OK"
    row = await _row(db_session, body["reference_code"])
    assert row.status == "failed" and "elle kontrol" in row.failure_reason


async def test_an_unknown_cari_reference_is_acknowledged(client):
    assert (await _post_callback(client, _callback_form("CARI20990101000000ABCDEF", "success", "10000"))).text == "OK"


# ── Admin ────────────────────────────────────────────────────────────────────


async def _paid(client, db_session, user, amount: str) -> str:
    body = (await _initiate(client, user, amount=amount)).json()
    total = str(cari.kurus(cari.parse_amount(amount)))
    assert (await _post_callback(client, _callback_form(body["merchant_oid"], "success", total))).text == "OK"
    return body["reference_code"]


async def test_admin_endpoints_are_admin_only(client, toptan, customer_user):
    for user in (toptan, customer_user):
        h = auth_header(user)
        assert (await client.get("/api/v1/admin/cari-payments", headers=h)).status_code == 403
        assert (await client.get("/api/v1/admin/cari-payments/unseen-count", headers=h)).status_code == 403
        assert (await client.post("/api/v1/admin/cari-payments/mark-seen", headers=h)).status_code == 403
        assert (await client.get("/api/v1/admin/cari-payments/export", headers=h)).status_code == 403
    assert (await client.get("/api/v1/admin/cari-payments")).status_code == 401


async def test_unseen_count_and_mark_seen(client, db_session, admin_user, toptan, bayi, fake_paytr):
    h = auth_header(admin_user)
    await client.post("/api/v1/admin/cari-payments/mark-seen", headers=h)  # whatever earlier tests left
    base = (await client.get("/api/v1/admin/cari-payments/unseen-count", headers=h)).json()["unseen_count"]
    assert base == 0

    await _paid(client, db_session, toptan, "1000")
    await _paid(client, db_session, bayi, "2000")
    pending = (await _initiate(client, toptan, amount="300")).json()
    assert (await client.get("/api/v1/admin/cari-payments/unseen-count", headers=h)).json()["unseen_count"] == 2

    resp = await client.post("/api/v1/admin/cari-payments/mark-seen", headers=h)
    assert resp.status_code == 200 and resp.json()["unseen_count"] == 0 and resp.json()["marked"] == 2
    # Still pending: not marked, and its later outcome comes in as news.
    assert (await _row(db_session, pending["reference_code"])).admin_seen_at is None
    await _post_callback(client, _callback_form(pending["merchant_oid"], "success", "30000"))
    assert (await client.get("/api/v1/admin/cari-payments/unseen-count", headers=h)).json()["unseen_count"] == 1


async def test_admin_list_filters_and_totals(client, db_session, admin_user, toptan, bayi, fake_paytr, monkeypatch):
    monkeypatch.setattr(settings, "PAYTR_TEST_MODE", False)  # live payments: counted
    h = auth_header(admin_user)
    before = (await client.get("/api/v1/admin/cari-payments", headers=h)).json()["summary"]
    ref_t = await _paid(client, db_session, toptan, "1000")
    await _paid(client, db_session, bayi, "2000,50")
    failed = (await _initiate(client, bayi, amount="400", description="Fatura 778")).json()
    await _post_callback(client, _callback_form(failed["merchant_oid"], "failed", "40000", failed_reason_msg="Red"))

    body = (await client.get("/api/v1/admin/cari-payments", headers=h)).json()
    s = body["summary"]
    assert Decimal(s["paid_total"]) - Decimal(before["paid_total"]) == Decimal("3000.50")
    assert s["paid_count"] - before["paid_count"] == 2
    assert s["month_paid_count"] - before["month_paid_count"] == 2
    item = next(i for i in body["items"] if i["reference_code"] == ref_t)
    assert item["customer_email"] == toptan.email and item["segment_code"] == "WHOLESALE"
    assert item["pos_transaction_id"] == item["merchant_oid"]

    only = (await client.get("/api/v1/admin/cari-payments", headers=h, params={"q": "Fatura 778"})).json()
    assert [i["reference_code"] for i in only["items"]] == [failed["reference_code"]]
    assert only["total"] == 1 and Decimal(only["summary"]["filtered_paid_total"]) == 0

    mine = (await client.get("/api/v1/admin/cari-payments", headers=h, params={"q": toptan.email})).json()
    assert {i["reference_code"] for i in mine["items"]} == {ref_t}
    dealer_paid = (await client.get(
        "/api/v1/admin/cari-payments", headers=h, params={"segment": "DEALER", "status": "paid", "q": bayi.email}
    )).json()
    assert dealer_paid["total"] == 1 and Decimal(dealer_paid["summary"]["filtered_paid_total"]) == Decimal("2000.50")
    assert (await client.get("/api/v1/admin/cari-payments", headers=h, params={"status": "bogus"})).status_code == 422
    assert (await client.get("/api/v1/admin/cari-payments", headers=h, params={"segment": "RETAIL"})).status_code == 422


async def test_admin_export_csv_and_excel(client, db_session, admin_user, toptan, fake_paytr):
    h = auth_header(admin_user)
    ref = await _paid(client, db_session, toptan, "1.234,56")

    resp = await client.get("/api/v1/admin/cari-payments/export", headers=h, params={"format": "csv", "q": ref})
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in resp.headers["content-disposition"]
    text = resp.content.decode("utf-8")
    assert text.startswith("﻿")
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿")), delimiter=";"))
    assert rows[0][:3] == ["Tarih", "Ödeme Tarihi", "Referans No"]
    assert len(rows) == 2
    record = dict(zip(rows[0], rows[1]))
    assert (record["Referans No"], record["Grup"], record["Tutar (TL)"], record["Durum"]) == (ref, "Toptan", "1234,56", "Başarılı")

    resp = await client.get("/api/v1/admin/cari-payments/export", headers=h, params={"q": ref})
    assert resp.status_code == 200 and "spreadsheetml" in resp.headers["content-type"]
    ws = load_workbook(io.BytesIO(resp.content)).active
    assert ws["A1"].value == "Cari Ödemeler"
    header = [c.value for c in ws[4]]
    values = dict(zip(header, [c.value for c in ws[5]]))
    assert values["Referans No"] == ref and Decimal(str(values["Tutar (TL)"])) == Decimal("1234.56")


async def test_test_mode_payments_stay_out_of_the_totals(client, db_session, admin_user, toptan, fake_paytr, monkeypatch):
    h = auth_header(admin_user)
    before = (await client.get("/api/v1/admin/cari-payments", headers=h)).json()["summary"]
    monkeypatch.setattr(settings, "PAYTR_TEST_MODE", True)
    ref = await _paid(client, db_session, toptan, "999")
    assert (await _row(db_session, ref)).test_mode is True
    after = (await client.get("/api/v1/admin/cari-payments", headers=h)).json()["summary"]
    assert after["paid_total"] == before["paid_total"] and after["paid_count"] == before["paid_count"]
    monkeypatch.setattr(settings, "PAYTR_TEST_MODE", False)
    await _paid(client, db_session, toptan, "999")
    live = (await client.get("/api/v1/admin/cari-payments", headers=h)).json()["summary"]
    assert Decimal(live["paid_total"]) - Decimal(before["paid_total"]) == Decimal("999.00")


async def test_segment_seed_has_both_groups(db_session):
    codes = set((await db_session.scalars(select(CustomerSegment.code))).all())
    assert {SegmentType.WHOLESALE, SegmentType.DEALER} <= {SegmentType(c) for c in codes}


# ── "Cari Ödemeler": each admin's own badge ──────────────────────────────────


async def _another_admin(db_session, *, role=UserRole.ADMIN, created=None, superadmin=False) -> User:
    from datetime import datetime, timezone

    user = User(
        email=f"admin-c-{uuid.uuid4().hex[:8]}@test.com",
        hashed_password="x",
        role=role,
        is_active=True,
        is_verified=True,
        is_superadmin=superadmin,
        created_at=created or datetime.now(timezone.utc),
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _cari_unseen(client, user) -> int:
    return (await client.get("/api/v1/admin/cari-payments/unseen-count", headers=auth_header(user))).json()["unseen_count"]


async def test_two_admins_see_cari_payments_on_their_own(client, db_session, admin_user, toptan, bayi, fake_paytr):
    b_user = await _another_admin(db_session)
    ref = await _paid(client, db_session, toptan, "1000")
    await _paid(client, db_session, bayi, "2000")
    assert (await _cari_unseen(client, admin_user), await _cari_unseen(client, b_user)) == (2, 2)

    resp = await client.post("/api/v1/admin/cari-payments/mark-seen", headers=auth_header(admin_user))
    assert resp.json() == {"marked": 2, "unseen_count": 0}
    assert await _cari_unseen(client, b_user) == 2
    # The list: "Yeni" is B's alone; the shared stamp is set as before.
    listed = (await client.get("/api/v1/admin/cari-payments", headers=auth_header(b_user))).json()
    mine = next(i for i in listed["items"] if i["reference_code"] == ref)
    assert mine["seen_by_me"] is False and mine["admin_seen_at"] is not None and listed["unseen_count"] == 2
    a_listed = (await client.get("/api/v1/admin/cari-payments", headers=auth_header(admin_user))).json()
    assert next(i for i in a_listed["items"] if i["reference_code"] == ref)["seen_by_me"] is True

    # A pending page's outcome is news for both, whoever looked before.
    pending = (await _initiate(client, toptan, amount="300")).json()
    await client.post("/api/v1/admin/cari-payments/mark-seen", headers=auth_header(b_user))
    assert await _cari_unseen(client, b_user) == 0
    await _post_callback(client, _callback_form(pending["merchant_oid"], "success", "30000"))
    assert (await _cari_unseen(client, admin_user), await _cari_unseen(client, b_user)) == (1, 1)


async def test_promoted_admin_starts_clean_on_both_badges(client, db_session, admin_user, toptan, fake_paytr):
    from datetime import datetime, timedelta, timezone

    root = await _another_admin(db_session, role=UserRole.SUPER_ADMIN, superadmin=True)
    staff = await _another_admin(db_session, role=UserRole.STAFF, created=datetime.now(timezone.utc) - timedelta(days=200))
    await _paid(client, db_session, toptan, "1000")
    resp = await client.patch(f"/api/v1/admin/users/{staff.id}", json={"role": "ADMIN"}, headers=auth_header(root))
    assert resp.status_code == 200, resp.text
    assert await _cari_unseen(client, staff) == 0
    assert (await client.get("/api/v1/admin/orders/failed/unseen-count", headers=auth_header(staff))).json()[
        "unseen_failed_count"
    ] == 0
    # Joining is not looking: the others still have it, the shared stamp is untouched.
    assert await _cari_unseen(client, root) == 1
    row = await db_session.scalar(select(CariPayment).where(CariPayment.user_id == toptan.id).order_by(CariPayment.created_at.desc()))
    await db_session.refresh(row)
    assert row.admin_seen_at is None
