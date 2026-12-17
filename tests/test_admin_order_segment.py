"""The order list's group pill: every order carries its group (Perakende /
Kafe / Toptan / Bayi) — the price list it was charged from, else the account's
group, else Perakende — beside the "Şube / Test" flag."""

import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.models.order import Order, OrderStatus, PaymentMethod
from app.models.user import SegmentType, User, UserRole
from tests.conftest import auth_header

pytestmark = pytest.mark.asyncio


async def _user(db, segments, code: SegmentType | None, *, guest: bool = False) -> User:
    user = User(
        email=f"seg-{uuid.uuid4().hex[:8]}@test.com", hashed_password="x", role=UserRole.CUSTOMER,
        segment_id=segments[code].id if code else None, is_active=True, is_verified=True, is_guest=guest,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _order(db, user: User, *, segment_code: SegmentType | None, internal: bool = False) -> str:
    number = f"ORD-SEG-{uuid.uuid4().hex[:10].upper()}"
    db.add(Order(
        order_number=number, user_id=user.id, total_amount=Decimal("100.00"), payment_method=PaymentMethod.CREDIT_CARD,
        status=OrderStatus.APPROVED, created_at=datetime.now(timezone.utc), segment_code=segment_code,
        exclude_from_stock_and_reports=internal,
    ))
    await db.commit()
    return number


async def _listed(client: AsyncClient, admin: User, number: str) -> dict:
    resp = await client.get("/api/v1/admin/orders", headers=auth_header(admin), params={"number": number})
    assert resp.status_code == 200, resp.text
    [row] = resp.json()
    return row


async def test_each_order_carries_its_group(client, db_session, segments, admin_user):
    cases = {
        SegmentType.RETAIL: await _order(db_session, await _user(db_session, segments, SegmentType.RETAIL), segment_code=SegmentType.RETAIL),
        SegmentType.CAFE: await _order(db_session, await _user(db_session, segments, SegmentType.CAFE), segment_code=SegmentType.CAFE),
        SegmentType.WHOLESALE: await _order(db_session, await _user(db_session, segments, SegmentType.WHOLESALE), segment_code=SegmentType.WHOLESALE),
        SegmentType.DEALER: await _order(db_session, await _user(db_session, segments, SegmentType.DEALER), segment_code=SegmentType.DEALER),
    }
    for code, number in cases.items():
        assert (await _listed(client, admin_user, number))["customer_segment"] == code.value


async def test_the_group_it_was_charged_at_wins_over_a_later_move(client, db_session, segments, admin_user):
    # Bought as Toptan, moved to Kafe since: the order stays a Toptan sale.
    user = await _user(db_session, segments, SegmentType.CAFE)
    number = await _order(db_session, user, segment_code=SegmentType.WHOLESALE)
    assert (await _listed(client, admin_user, number))["customer_segment"] == "WHOLESALE"


async def test_without_a_kept_group_the_account_decides_else_perakende(client, db_session, segments, admin_user):
    dealer = await _order(db_session, await _user(db_session, segments, SegmentType.DEALER), segment_code=None)
    plain = await _order(db_session, await _user(db_session, segments, None), segment_code=None)
    guest = await _order(db_session, await _user(db_session, segments, None, guest=True), segment_code=None)
    assert (await _listed(client, admin_user, dealer))["customer_segment"] == "DEALER"
    assert (await _listed(client, admin_user, plain))["customer_segment"] == "RETAIL"
    assert (await _listed(client, admin_user, guest))["customer_segment"] == "RETAIL"


async def test_a_branch_order_shows_both_its_group_and_the_flag(client, db_session, segments, admin_user):
    number = await _order(db_session, await _user(db_session, segments, SegmentType.CAFE), segment_code=SegmentType.CAFE, internal=True)
    row = await _listed(client, admin_user, number)
    assert (row["customer_segment"], row["exclude_from_stock_and_reports"]) == ("CAFE", True)
    # The single-order read (the sheet) says the same.
    one = await client.get(f"/api/v1/admin/orders/{row['id']}", headers=auth_header(admin_user))
    assert one.json()["customer_segment"] == "CAFE"
