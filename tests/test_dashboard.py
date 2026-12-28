"""B2B applications and the admin dashboard (Genel Bakış) KPIs.

An application is made from the account page, by a customer who is already
signed in — sign-up itself never asks for a price group, so there is nothing
here about registering with one.
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import admin_dashboard
from app.api.v1.admin_dashboard import GROUP_ROWS, period_starts
from app.models.b2b import B2BApplication
from app.models.cari_payment import CariPayment
from app.models.order import Order, OrderStatus, PaymentMethod
from app.models.user import CustomerProfile, CustomerSegment, SegmentType, User, UserRole
from tests.conftest import ADDRESS, CONSENTS, auth_header

TR = ZoneInfo("Europe/Istanbul")
APPLICATION = {"segment": "CAFE", "company_title": "Köşe Kafe Ltd.", "tax_number": "1234567890"}


def _register_body(**extra):
    return {
        "email": f"b2b-{uuid.uuid4().hex[:8]}@test.com",
        "password": "Gizli-Parola-123",
        "full_name": "Kafe Sahibi",
        "phone": "0532 111 22 33",
        **extra,
    }


# ── B2B applications ─────────────────────────────────────────────────────────


async def test_an_application_waits_for_an_admin_and_grants_nothing_itself(
    client: AsyncClient, db_session: AsyncSession, customer_user: User
):
    resp = await client.post("/api/v1/me/b2b-application", headers=auth_header(customer_user), json=APPLICATION)
    assert resp.status_code == 201, resp.text
    retail = await db_session.scalar(select(CustomerSegment.id).where(CustomerSegment.code == SegmentType.RETAIL))
    assert customer_user.segment_id == retail  # never self-granted
    row = await db_session.scalar(select(B2BApplication).where(B2BApplication.user_id == customer_user.id))
    assert row.status == "PENDING" and row.requested_segment == "CAFE"


@pytest.mark.parametrize(
    "application",
    [
        {**APPLICATION, "tax_number": "12345"},
        {**APPLICATION, "segment": "RETAIL"},
        {**APPLICATION, "company_title": " "},
    ],
)
async def test_bad_applications_are_rejected(
    client: AsyncClient, customer_user: User, application: dict
):
    resp = await client.post("/api/v1/me/b2b-application", headers=auth_header(customer_user), json=application)
    assert resp.status_code == 422, resp.text


async def test_customer_applies_once_at_a_time(client: AsyncClient, customer_user: User):
    h = auth_header(customer_user)
    assert (await client.get("/api/v1/me/b2b-application", headers=h)).json() is None
    first = await client.post("/api/v1/me/b2b-application", headers=h, json=APPLICATION)
    assert first.status_code == 201 and first.json()["status"] == "PENDING"
    assert (await client.post("/api/v1/me/b2b-application", headers=h, json=APPLICATION)).status_code == 409


async def test_admin_approves_with_override_and_records_company(
    client: AsyncClient, admin_user: User, customer_user: User, db_session: AsyncSession
):
    user_id = customer_user.id
    created = (await client.post("/api/v1/me/b2b-application", headers=auth_header(customer_user), json=APPLICATION)).json()
    pending = (await client.get("/api/v1/admin/b2b-applications", headers=auth_header(admin_user))).json()
    assert any(a["id"] == created["id"] for a in pending)

    url = f"/api/v1/admin/b2b-applications/{created['id']}/approve"
    resp = await client.post(url, headers=auth_header(admin_user), json={"segment": "DEALER"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "APPROVED"
    assert (await client.post(url, headers=auth_header(admin_user), json={})).status_code == 409

    dealer = await db_session.scalar(select(CustomerSegment.id).where(CustomerSegment.code == SegmentType.DEALER))
    segment_id = await db_session.scalar(select(User.segment_id).where(User.id == user_id))
    assert segment_id == dealer
    title = await db_session.scalar(select(CustomerProfile.company_title).where(CustomerProfile.user_id == user_id))
    assert title == "Köşe Kafe Ltd."


async def test_admin_rejects_with_reason(client: AsyncClient, admin_user: User, customer_user: User):
    created = (await client.post("/api/v1/me/b2b-application", headers=auth_header(customer_user), json=APPLICATION)).json()
    url = f"/api/v1/admin/b2b-applications/{created['id']}/reject"
    assert (await client.post(url, headers=auth_header(admin_user), json={"note": ""})).status_code == 422
    resp = await client.post(url, headers=auth_header(admin_user), json={"note": "Vergi no doğrulanamadı"})
    assert resp.json()["status"] == "REJECTED" and resp.json()["admin_note"] == "Vergi no doğrulanamadı"
    mine = (await client.get("/api/v1/me/b2b-application", headers=auth_header(customer_user))).json()
    assert mine["status"] == "REJECTED"


# ── Dashboard ────────────────────────────────────────────────────────────────


def test_period_starts_use_turkey_time():
    wednesday = datetime(2026, 10, 7, 10, 0, tzinfo=TR)
    starts = period_starts(wednesday)
    assert starts["daily"] == datetime(2026, 10, 7, tzinfo=TR)  # today 00:00
    assert starts["weekly"] == datetime(2026, 10, 5, tzinfo=TR)  # Monday
    assert starts["monthly"] == datetime(2026, 10, 1, tzinfo=TR)
    assert starts["yearly"] == datetime(2026, 1, 1, tzinfo=TR)
    # Sunday 21:30 UTC is already Monday 00:30 in Istanbul: a new week.
    late_sunday_utc = period_starts(datetime(2026, 10, 11, 21, 30, tzinfo=timezone.utc))
    assert late_sunday_utc["weekly"] == datetime(2026, 10, 12, tzinfo=TR)
    assert late_sunday_utc["daily"] == datetime(2026, 10, 12, tzinfo=TR)


async def _dashboard(client, admin):
    resp = await client.get("/api/v1/admin/dashboard", headers=auth_header(admin))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _order(user, method, status, paid_at, net: str, **kw) -> Order:
    return Order(**{
        "order_number": f"T-{uuid.uuid4().hex[:10]}", "user_id": user.id,
        "total_amount": Decimal(net), "shipping_cost": Decimal("0"), "discount_amount": Decimal("0"),
        "payment_method": method, "status": status, "paid_at": paid_at, **kw,
    })


async def test_dashboard_counts_only_paid_orders(
    client: AsyncClient, admin_user: User, customer_user: User, db_session: AsyncSession
):
    before = await _dashboard(client, admin_user)
    now = datetime.now(timezone.utc)
    last_year = datetime(now.astimezone(TR).year - 1, 6, 1, tzinfo=TR)
    # Paid before today's midnight (Turkey time): in the weekly/monthly totals but not daily,
    # unless today is Monday / the 1st (then it falls outside those too).
    yesterday = period_starts(now)["daily"] - timedelta(hours=1)
    db_session.add_all([
        _order(customer_user, PaymentMethod.CREDIT_CARD, OrderStatus.APPROVED, now, "1000.00"),
        _order(customer_user, PaymentMethod.BANK_TRANSFER, OrderStatus.SHIPPED, now, "2500.00"),
        _order(customer_user, PaymentMethod.BANK_TRANSFER, OrderStatus.CANCELLED, None, "9999.00"),
        _order(customer_user, PaymentMethod.BANK_TRANSFER, OrderStatus.AWAITING_TRANSFER, None, "7777.00"),
        _order(customer_user, PaymentMethod.CREDIT_CARD, OrderStatus.APPROVED, last_year, "500.00"),
        _order(customer_user, PaymentMethod.CREDIT_CARD, OrderStatus.APPROVED, yesterday, "300.00"),
    ])
    await db_session.commit()
    after = await _dashboard(client, admin_user)

    starts = period_starts(now)
    for period in ("daily", "weekly", "monthly", "yearly"):
        d = lambda k: Decimal(after[period][k]) - Decimal(before[period][k])  # noqa: E731
        # Yesterday's ₺300 card order counts wherever "yesterday" is inside the period.
        extra = 1 if yesterday >= starts[period] else 0
        assert after[period]["order_count"] - before[period]["order_count"] == 2 + extra, period
        assert d("order_total") == Decimal("3500.00") + 300 * extra, period
        assert d("card_total") == Decimal("1000.00") + 300 * extra, period
        assert d("transfer_total") == Decimal("2500.00"), period
    assert after["member_count"] >= 1


# ── Genel Bakış: "Müşteri Grubu Bazlı Satış Özeti" ───────────────────────────

ROWS = [("DEALER", "Bayi"), ("WHOLESALE", "Toptan"), ("CAFE", "Kafe"), ("RETAIL", "Perakende"), ("TOTAL", "Toplam")]
PERIODS = ("daily", "weekly", "monthly", "yearly")


@pytest.fixture
def clock(monkeypatch):
    """Genel Bakış read at a chosen moment. No other test sells anything after
    2039, so its figures are exact there; the orders these tests add are only
    flushed, never committed, so nobody else counts them either."""

    def read_at(now: datetime) -> None:
        class At(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        monkeypatch.setattr(admin_dashboard, "datetime", At)

    return read_at


def _sale(user, paid_at, net: str, **kw) -> Order:
    return _order(user, PaymentMethod.CREDIT_CARD, OrderStatus.APPROVED, paid_at, net, **kw)


def _cells(answer: dict, period: str) -> dict[str, tuple[int, str]]:
    return {r["group"]: (r["order_count"], r["net_total"]) for r in answer["group_sales"][period]}


def _assert_adds_up(answer: dict) -> None:
    """The four groups are the total, and the total is the period's own figures."""
    for period in PERIODS:
        *groups, total = answer["group_sales"][period]
        assert total["group"] == "TOTAL"
        assert sum(r["order_count"] for r in groups) == total["order_count"] == answer[period]["order_count"], period
        assert sum(Decimal(r["net_total"]) for r in groups) == Decimal(total["net_total"]), period
        assert total["net_total"] == answer[period]["order_total"], period


def test_every_customer_group_has_a_row():
    assert set(GROUP_ROWS) == set(SegmentType)  # a new group must be given its row


async def test_groups_without_sales_keep_their_rows(client: AsyncClient, admin_user: User, clock):
    clock(datetime(2040, 5, 9, 12, tzinfo=TR))
    answer = await _dashboard(client, admin_user)
    assert tuple(answer["group_sales"]) == PERIODS
    for period in PERIODS:
        rows = answer["group_sales"][period]
        assert [(r["group"], r["label"]) for r in rows] == ROWS, period
        assert all((r["order_count"], r["net_total"]) == (0, "0.00") for r in rows), period


async def test_a_guest_order_is_a_perakende_sale(client: AsyncClient, admin_user: User, catalog):
    normal_v, _ = catalog
    before = await _dashboard(client, admin_user)
    guest = await client.post("/api/v1/auth/guest", json={
        "email": f"misafir-{uuid.uuid4().hex[:8]}@test.com", "full_name": "Misafir Alıcı",
        "phone": f"0535 {uuid.uuid4().int % 10**7:07d}",
    })
    assert guest.status_code == 201, guest.text
    placed = await client.post(
        "/api/v1/orders/checkout", headers={"Authorization": f"Bearer {guest.json()['access_token']}"},
        json={**CONSENTS, "payment_method": "BANK_TRANSFER", "shipping_address": ADDRESS, "shipping_consent": True,
              "items": [{"variant_id": str(normal_v.id), "quantity": 1}]},
    )
    assert placed.status_code == 201, placed.text
    # Placed but not paid: no sale yet.
    assert (await _dashboard(client, admin_user))["group_sales"] == before["group_sales"]

    paid = await client.post(f"/api/v1/admin/orders/{placed.json()['id']}/approve", headers=auth_header(admin_user), json={})
    assert paid.status_code == 200, paid.text
    after = await _dashboard(client, admin_user)
    net = Decimal(after["daily"]["order_total"]) - Decimal(before["daily"]["order_total"])
    assert net > 0
    for period in PERIODS:
        was, now = _cells(before, period), _cells(after, period)
        assert now["RETAIL"][0] == was["RETAIL"][0] + 1, period
        assert Decimal(now["RETAIL"][1]) == Decimal(was["RETAIL"][1]) + net, period
        assert all(now[g] == was[g] for g in ("DEALER", "WHOLESALE", "CAFE")), period
    _assert_adds_up(after)


async def test_an_order_without_a_group_is_a_perakende_sale(
    client: AsyncClient, admin_user: User, customer_user: User, db_session: AsyncSession, clock
):
    now = datetime(2041, 5, 8, 12, tzinfo=TR)
    clock(now)
    db_session.add_all([
        _sale(customer_user, now, "120.50", segment_code=None),
        _sale(customer_user, now, "80.00", segment_code=SegmentType.RETAIL),
    ])
    await db_session.flush()
    answer = await _dashboard(client, admin_user)
    assert _cells(answer, "daily") == {
        "DEALER": (0, "0.00"), "WHOLESALE": (0, "0.00"), "CAFE": (0, "0.00"), "RETAIL": (2, "200.50"), "TOTAL": (2, "200.50"),
    }
    _assert_adds_up(answer)


async def test_a_sale_stays_in_the_group_it_was_made_in(
    client: AsyncClient, admin_user: User, customer_user: User, segments, db_session: AsyncSession, clock
):
    now = datetime(2042, 5, 8, 12, tzinfo=TR)
    clock(now)
    # Bought as Toptan; the account is a Bayi today.
    customer_user.segment_id = segments[SegmentType.DEALER].id
    db_session.add(_sale(customer_user, now, "900.00", segment_code=SegmentType.WHOLESALE))
    await db_session.flush()
    cells = _cells(await _dashboard(client, admin_user), "yearly")
    assert (cells["WHOLESALE"], cells["DEALER"]) == ((1, "900.00"), (0, "0.00"))


async def test_the_groups_add_up_to_the_total_in_every_period(
    client: AsyncClient, admin_user: User, customer_user: User, db_session: AsyncSession, clock
):
    now = datetime(2043, 5, 14, 15, tzinfo=TR)  # a Thursday
    clock(now)
    monday, first, january = now - timedelta(days=3), now.replace(day=1), now.replace(month=1, day=20)
    card, transfer = PaymentMethod.CREDIT_CARD, PaymentMethod.BANK_TRANSFER
    sales = [
        (SegmentType.DEALER, card, now, "10000.10", "0.00", "499.99"),
        (SegmentType.WHOLESALE, transfer, monday, "7250.35", "150.00", "507.52"),
        (SegmentType.WHOLESALE, card, first, "333.33", "0.00", "0.00"),
        (SegmentType.CAFE, transfer, january, "1999.99", "0.01", "100.00"),
        (SegmentType.RETAIL, card, now, "3236.50", "0.00", "0.00"),
        (None, transfer, monday, "0.07", "0.00", "0.00"),
    ]
    db_session.add_all(
        _order(customer_user, method, status, at, amount, segment_code=group,
               shipping_cost=Decimal(shipping), discount_amount=Decimal(discount))
        for status, (group, method, at, amount, shipping, discount) in zip(
            [OrderStatus.APPROVED, OrderStatus.SHIPPED, OrderStatus.DELIVERED] * 2, sales
        )
    )
    await db_session.flush()
    answer = await _dashboard(client, admin_user)
    _assert_adds_up(answer)
    assert _cells(answer, "daily") == {
        "DEALER": (1, "9500.11"), "WHOLESALE": (0, "0.00"), "CAFE": (0, "0.00"), "RETAIL": (1, "3236.50"), "TOTAL": (2, "12736.61"),
    }
    assert _cells(answer, "weekly") == {
        "DEALER": (1, "9500.11"), "WHOLESALE": (1, "6892.83"), "CAFE": (0, "0.00"), "RETAIL": (2, "3236.57"), "TOTAL": (4, "19629.51"),
    }
    assert _cells(answer, "monthly")["WHOLESALE"] == (2, "7226.16")
    assert _cells(answer, "yearly") == {
        "DEALER": (1, "9500.11"), "WHOLESALE": (2, "7226.16"), "CAFE": (1, "1900.00"), "RETAIL": (2, "3236.57"), "TOTAL": (6, "21862.84"),
    }
    # The figures the four cards showed are still answered, to the kuruş.
    assert answer["yearly"] == {
        "order_count": 6, "order_total": "21862.84", "card_total": "13069.94", "transfer_total": "8792.90",
    }


async def test_periods_open_at_midnight_in_turkey(
    client: AsyncClient, admin_user: User, customer_user: User, db_session: AsyncSession, clock
):
    now = datetime(2044, 5, 12, 0, 30, tzinfo=TR)  # Thursday 00:30: still Wednesday in UTC
    clock(now)
    tick = timedelta(microseconds=1)
    # Each group's order sits on one period's first moment, or just before it.
    edges = {
        SegmentType.DEALER: datetime(2044, 5, 12, tzinfo=TR),  # today
        SegmentType.WHOLESALE: datetime(2044, 5, 9, tzinfo=TR),  # Monday
        SegmentType.CAFE: datetime(2044, 5, 1, tzinfo=TR),
        SegmentType.RETAIL: datetime(2044, 1, 1, tzinfo=TR),
    }
    for group, opens in edges.items():
        db_session.add(_sale(customer_user, opens.astimezone(timezone.utc), "10.00", segment_code=group))
        db_session.add(_sale(customer_user, (opens - tick).astimezone(timezone.utc), "1.00", segment_code=group))
    await db_session.flush()
    answer = await _dashboard(client, admin_user)
    _assert_adds_up(answer)
    none, first, both = (0, "0.00"), (1, "10.00"), (2, "11.00")
    expected = {
        "daily": (first, none, none, none), "weekly": (both, first, none, none),
        "monthly": (both, both, first, none), "yearly": (both, both, both, first),
    }
    for period, cells in expected.items():
        assert tuple(_cells(answer, period)[g] for g in ("DEALER", "WHOLESALE", "CAFE", "RETAIL")) == cells, period


async def test_the_first_week_of_january_reaches_back_into_december(
    client: AsyncClient, admin_user: User, customer_user: User, db_session: AsyncSession, clock
):
    now = datetime(2045, 1, 1, 12, tzinfo=TR)  # a Sunday: its week began on Monday 26 December
    clock(now)
    db_session.add_all([
        _sale(customer_user, datetime(2044, 12, 26, tzinfo=TR), "500.00", segment_code=SegmentType.CAFE),
        _sale(customer_user, now, "40.00", segment_code=SegmentType.CAFE),
    ])
    await db_session.flush()
    answer = await _dashboard(client, admin_user)
    assert _cells(answer, "weekly")["CAFE"] == (2, "540.00")
    assert _cells(answer, "monthly")["CAFE"] == _cells(answer, "yearly")["CAFE"] == (1, "40.00")
    _assert_adds_up(answer)


async def test_what_is_not_a_sale_reaches_no_group(
    client: AsyncClient, admin_user: User, customer_user: User, db_session: AsyncSession, clock
):
    now = datetime(2046, 5, 10, 12, tzinfo=TR)
    clock(now)
    card, dealer = PaymentMethod.CREDIT_CARD, {"segment_code": SegmentType.DEALER}
    staff = User(
        email=f"staff-{uuid.uuid4().hex[:8]}@test.com", hashed_password="x", role=UserRole.STAFF, is_active=True, is_verified=True
    )
    db_session.add(staff)
    await db_session.flush()
    db_session.add_all([
        # Paid once, then cancelled or brought back: the payment date stays on the order.
        _order(customer_user, card, OrderStatus.CANCELLED, now, "1.00", **dealer),
        _order(customer_user, card, OrderStatus.RETURNED, now, "2.00", **dealer),
        _order(customer_user, card, OrderStatus.PAYMENT_FAILED, now, "4.00", **dealer),
        # Never paid.
        _order(customer_user, card, OrderStatus.AWAITING_PAYMENT, None, "8.00", **dealer),
        _order(customer_user, PaymentMethod.BANK_TRANSFER, OrderStatus.AWAITING_TRANSFER, None, "16.00", **dealer),
        # Not a sale: an export request, a "Şube / Test" order, one placed by the team.
        _sale(customer_user, now, "32.00", is_quote=True, **dealer),
        _sale(customer_user, now, "64.00", exclude_from_stock_and_reports=True, **dealer),
        _sale(staff, now, "128.00", **dealer),
        # "Cari Ödemeler" has its own screen.
        CariPayment(
            reference_code=f"CARI-{uuid.uuid4().hex[:12]}", merchant_oid=f"CARI{uuid.uuid4().hex[:12]}", user_id=customer_user.id,
            segment_code="DEALER", amount=Decimal("256.00"), status="paid", paid_at=now, completed_at=now,
        ),
        _sale(customer_user, now, "512.00", **dealer),
    ])
    await db_session.flush()
    answer = await _dashboard(client, admin_user)
    for period in PERIODS:
        cells = _cells(answer, period)
        assert cells["DEALER"] == cells["TOTAL"] == (1, "512.00"), period
    _assert_adds_up(answer)


async def test_dashboard_counts_pending_applications(client: AsyncClient, admin_user: User, customer_user: User):
    before = (await _dashboard(client, admin_user))["pending_applications"]
    await client.post("/api/v1/me/b2b-application", headers=auth_header(customer_user), json=APPLICATION)
    assert (await _dashboard(client, admin_user))["pending_applications"] == before + 1


async def test_admin_orders_report_total(client: AsyncClient, admin_user: User):
    resp = await client.get("/api/v1/admin/orders", headers=auth_header(admin_user), params={"limit": 1})
    assert int(resp.headers["x-total-count"]) >= len(resp.json())


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", "/api/v1/admin/dashboard"), ("GET", "/api/v1/admin/b2b-applications"), ("POST", "/api/v1/admin/b2b-applications/1/approve")],
)
async def test_dashboard_routes_require_admin(client: AsyncClient, customer_user: User, method: str, path: str):
    assert (await client.request(method, path, headers=auth_header(customer_user), json={})).status_code == 403
