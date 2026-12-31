"""Yılbaşı 2027 (NY2027_WELCOME_200): who gets the 200 points and when, what
they may be spent on beside standard points, and that they come back as they were."""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event, func, select

from app.api.v1 import auth as auth_api
from app.models.loyalty import LoyaltyLedger, PointSource, TransactionType
from app.models.order import Order, OrderStatus
from app.models.user import AccountType, SegmentType, User, UserRole
from app.services import order_lifecycle, point_campaigns
from app.services.wallet import get_wallet
from tests.conftest import ADDRESS, CONSENTS, auth_header, own_sessions
from tests.test_loyalty_redemption import _credit_points, _seed_variant

IST = ZoneInfo("Europe/Istanbul")
CODE = "NY2027_WELCOME_200"
IN_WINDOW = datetime(2027, 1, 2, 12, 0, tzinfo=IST)


@pytest.fixture
def at(monkeypatch):
    """Set the campaign's clock."""

    def set_to(moment: datetime) -> None:
        monkeypatch.setattr(point_campaigns, "clock", lambda: moment.astimezone(timezone.utc))

    set_to(IN_WINDOW)
    return set_to


def phone() -> str:
    return f"05{uuid.uuid4().int % 10**9:09d}"


async def sign_up(client, db, *, number: str | None = None, **extra) -> User:
    email = f"ny-{uuid.uuid4().hex[:10]}@test.com"
    r = await client.post("/api/v1/auth/register", json={
        "email": email, "password": "sifre-123", "full_name": "Yeni Üye", "phone": number or phone(), **extra,
    })
    assert r.status_code == 201, r.text
    return await db.scalar(select(User).where(User.email == email))


async def member(db, segments, *, number: str | None = None, points: int = 0, segment=SegmentType.RETAIL) -> User:
    """An account from before the campaign, with `points` standard points."""
    user = User(
        email=f"old-{uuid.uuid4().hex[:10]}@test.com", hashed_password="x", role=UserRole.CUSTOMER,
        phone=number or phone(), segment_id=segments[segment].id, is_active=True,
    )
    db.add(user)
    await db.commit()
    if points:
        await _credit_points(db, user.id, points, expires_at=IN_WINDOW + timedelta(days=300))
    return user


def body(variant, points: int, *, number: str | None = None, method: str = "BANK_TRANSFER") -> dict:
    return {
        **CONSENTS, "shipping_consent": True, "payment_method": method, "points_to_redeem": points,
        "items": [{"variant_id": str(variant.id), "quantity": 1}],
        "shipping_address": {**ADDRESS, "phone": number or phone()},
    }


async def quote(client, user, variant, points: int) -> dict:
    r = await client.post("/api/v1/orders/calculate-cart", headers=auth_header(user), json=body(variant, points))
    assert r.status_code == 200, r.text
    return r.json()


async def buy(client, user, variant, points: int, **kw):
    return await client.post("/api/v1/orders/checkout", headers=auth_header(user), json=body(variant, points, **kw))


async def grants(db, user) -> list[LoyaltyLedger]:
    rows = await db.scalars(
        select(LoyaltyLedger).where(
            LoyaltyLedger.user_id == user.id, LoyaltyLedger.transaction_type == TransactionType.EARNED,
            LoyaltyLedger.campaign_code == CODE,
        )
    )
    return list(rows)


async def spent(db, order_id: str) -> dict[str | None, int]:
    rows = await db.scalars(
        select(LoyaltyLedger).where(
            LoyaltyLedger.order_id == uuid.UUID(order_id), LoyaltyLedger.transaction_type == TransactionType.SPENT
        )
    )
    return {row.campaign_code: row.amount for row in rows}


async def cancel(db, order_id: str, user: User, now: datetime = IN_WINDOW) -> None:
    order = await db.get(Order, uuid.UUID(order_id))
    await db.refresh(order, ["items"])
    await order_lifecycle.cancel(db, order, user, "test", now)
    await db.commit()


# ── 1. The three days, İstanbul time ─────────────────────────────────────────


@pytest.mark.parametrize("moment, to_new, by_admin", [
    (datetime(2026, 12, 31, 23, 59, 59, tzinfo=IST), False, False),
    (datetime(2027, 1, 1, 0, 0, 0, tzinfo=IST), True, True),
    (datetime(2027, 1, 3, 23, 59, 59, 999999, tzinfo=IST), True, True),
    # Over for new members; the admin has 4 January for the last night's messages.
    (datetime(2027, 1, 4, 0, 0, 0, tzinfo=IST), False, True),
    (datetime(2027, 1, 4, 23, 59, 59, 999999, tzinfo=IST), False, True),
    (datetime(2027, 1, 5, 0, 0, 0, tzinfo=IST), False, False),
    # The same edges as the server's own clock has them.
    (datetime(2026, 12, 31, 21, 0, 0, tzinfo=timezone.utc), True, True),
    (datetime(2027, 1, 3, 21, 0, 0, tzinfo=timezone.utc), False, True),
    (datetime(2027, 1, 4, 21, 0, 0, tzinfo=timezone.utc), False, False),
])
async def test_window_edges_for_sign_up_and_for_the_admin(
    client, db_session, segments, admin_user, at, moment, to_new, by_admin
):
    at(moment)
    new = await sign_up(client, db_session)
    assert len(await grants(db_session, new)) == (1 if to_new else 0)

    old = await member(db_session, segments)
    r = await client.post(f"/api/v1/admin/customers/{old.id}/new-year-gift", headers=auth_header(admin_user))
    assert r.status_code == (200 if by_admin else 422)
    assert len(await grants(db_session, old)) == (1 if by_admin else 0)
    seen = (await client.get(f"/api/v1/admin/customers/{old.id}", headers=auth_header(admin_user))).json()
    assert seen["new_year_gift"]["open"] is by_admin


async def test_the_gift_is_200_points_for_a_year_from_1000_tl(client, db_session, at):
    user = await sign_up(client, db_session)
    [row] = await grants(db_session, user)
    assert (row.amount, row.min_cart, row.created_by) == (200, Decimal("1000.00"), None)
    assert row.expires_at == IN_WINDOW + timedelta(days=365)
    assert row.expires_at.astimezone(IST) == datetime(2028, 1, 2, 12, 0, tzinfo=IST)

    wallet = (await client.get("/api/v1/me/wallet", headers=auth_header(user))).json()
    assert (wallet["balance"], wallet["standard_balance"]) == (200, 0)
    assert [(lot["campaign_code"], lot["min_cart"]) for lot in wallet["lots"]] == [(CODE, "1000.00")]


async def test_an_export_account_gets_none_and_a_switched_off_program_gives_none(
    client, db_session, segments, at, monkeypatch
):
    abroad = User(account_type=AccountType.INTERNATIONAL, id=uuid.uuid4())
    await auth_api._welcome_points(db_session, abroad)
    assert await grants(db_session, abroad) == []

    from dataclasses import replace

    from app.services.store_parameters import DEFAULT_LOYALTY, DEFAULT_PARAMETERS

    async def off(_db):
        return replace(DEFAULT_PARAMETERS, loyalty=replace(DEFAULT_LOYALTY, enabled=False))

    monkeypatch.setattr(auth_api, "load_parameters", off)
    assert await grants(db_session, await sign_up(client, db_session)) == []


async def test_a_guest_gets_it_on_becoming_a_member(client, db_session, at):
    email = f"guest-{uuid.uuid4().hex[:8]}@test.com"
    token = (await client.post("/api/v1/auth/guest", json={"email": email, "phone": phone()})).json()["access_token"]
    guest = await db_session.scalar(select(User).where(User.email == email))
    assert await grants(db_session, guest) == []
    r = await client.post(
        "/api/v1/auth/guest/claim", headers={"Authorization": f"Bearer {token}"}, json={"password": "sifre-123"}
    )
    assert r.status_code == 200, r.text
    assert len(await grants(db_session, guest)) == 1


# ── 2. Standard points are what they were ────────────────────────────────────


async def test_an_old_customer_spends_150_points_on_a_500_tl_cart(client, db_session, segments, at):
    user = await member(db_session, segments, points=150)
    variant = await _seed_variant(db_session, segments[SegmentType.RETAIL].id, Decimal("500.00"))
    seen = await quote(client, user, variant, 150)
    assert (seen["points_discount"], seen["points_usable"], seen["campaign_points"]) == ("150.00", 150, [])
    r = await buy(client, user, variant, 150)
    assert r.status_code == 201, r.text
    assert await spent(db_session, r.json()["id"]) == {None: 150}
    assert (await get_wallet(db_session, user.id, IN_WINDOW)).balance == 0


# ── 3. A new member: 999 TL closed, 1.000 TL open ────────────────────────────


async def test_a_new_member_is_held_to_1000_tl(client, db_session, segments, at):
    user = await sign_up(client, db_session)
    retail = segments[SegmentType.RETAIL].id
    under, over = await _seed_variant(db_session, retail, Decimal("999.00")), await _seed_variant(db_session, retail, Decimal("1000.00"))

    seen = await quote(client, user, under, 200)
    assert (seen["points_usable"], seen["points_discount"], seen["net_total"]) == (0, "0.00", "949.05")
    [gift] = seen["campaign_points"]
    assert (gift["points"], gift["missing"], gift["min_cart"], gift["phone_used"]) == (200, "1.00", "1000.00", False)
    r = await buy(client, user, under, 200)
    assert r.status_code == 422
    assert "1.000,00 TL ve üzeri" in r.json()["detail"] and "1,00 TL daha" in r.json()["detail"]
    assert (await get_wallet(db_session, user.id, IN_WINDOW)).balance == 200

    seen = await quote(client, user, over, 200)
    assert (seen["points_usable"], seen["points_discount"]) == (200, "200.00")
    r = await buy(client, user, over, 200)
    assert r.status_code == 201, r.text
    assert await spent(db_session, r.json()["id"]) == {CODE: 200}


async def test_the_least_cart_is_judged_before_discounts(client, db_session, segments, at):
    """₺1,000 paid by transfer comes to ₺950: the goods are still ₺1,000."""
    user = await sign_up(client, db_session)
    variant = await _seed_variant(db_session, segments[SegmentType.RETAIL].id, Decimal("1000.00"))
    seen = await quote(client, user, variant, 200)
    assert (seen["discount_amount"], seen["points_discount"], seen["net_total"]) == ("50.00", "200.00", "750.00")


# ── 4. Both kinds together ───────────────────────────────────────────────────


async def test_mixed_balance_under_and_over_the_least_cart(client, db_session, segments, at):
    retail = segments[SegmentType.RETAIL].id
    small, big = await _seed_variant(db_session, retail, Decimal("600.00")), await _seed_variant(db_session, retail, Decimal("1000.00"))

    user = await member(db_session, segments, points=150)
    await point_campaigns.grant(db_session, user, IN_WINDOW)
    await db_session.commit()
    seen = await quote(client, user, small, 350)
    assert (seen["points_usable"], seen["points_discount"], seen["campaign_points"][0]["missing"]) == (150, "150.00", "400.00")
    assert (await buy(client, user, small, 350)).status_code == 422
    r = await buy(client, user, small, 150)
    assert await spent(db_session, r.json()["id"]) == {None: 150}
    left = await get_wallet(db_session, user.id, IN_WINDOW)
    assert (left.balance, left.standard) == (200, 0)

    # Over it: whatever expires soonest goes first, here the standard points.
    user = await member(db_session, segments, points=150)
    await point_campaigns.grant(db_session, user, IN_WINDOW)
    await db_session.commit()
    r = await buy(client, user, big, 200)
    assert await spent(db_session, r.json()["id"]) == {None: 150, CODE: 50}
    left = await get_wallet(db_session, user.id, IN_WINDOW)
    assert (left.balance, left.standard) == (150, 0)
    await cancel(db_session, r.json()["id"], user)
    left = await get_wallet(db_session, user.id, IN_WINDOW)
    assert (left.balance, left.standard) == (350, 150)


async def test_the_soonest_expiry_goes_first_whichever_kind_it_is(client, db_session, segments, at):
    """Standard points either side of the campaign's: 100 that expire before it, 100 after."""
    big = await _seed_variant(db_session, segments[SegmentType.RETAIL].id, Decimal("1000.00"))
    user = await member(db_session, segments, points=100)
    await point_campaigns.grant(db_session, user, IN_WINDOW)
    await _credit_points(db_session, user.id, 100, expires_at=IN_WINDOW + timedelta(days=400))
    r = await buy(client, user, big, 250)
    assert await spent(db_session, r.json()["id"]) == {None: 100, CODE: 150}
    left = await get_wallet(db_session, user.id, IN_WINDOW)
    assert [(lot.campaign_code, lot.remaining) for lot in left.lots] == [(CODE, 50), (None, 100)]
    r = await buy(client, user, big, 120)
    assert await spent(db_session, r.json()["id"]) == {CODE: 50, None: 70}
    left = await get_wallet(db_session, user.id, IN_WINDOW)
    assert [(lot.campaign_code, lot.remaining) for lot in left.lots] == [(None, 30)]


async def test_an_admin_removal_takes_standard_points_first(client, db_session, segments, admin_user, at):
    user = await member(db_session, segments, points=150)
    await point_campaigns.grant(db_session, user, IN_WINDOW)
    db_session.add(LoyaltyLedger(
        user_id=user.id, amount=-170, transaction_type=TransactionType.ADJUSTMENT, source=PointSource.ADMIN,
        note="test", created_at=IN_WINDOW + timedelta(minutes=1),
    ))
    await db_session.commit()
    left = await get_wallet(db_session, user.id, IN_WINDOW + timedelta(minutes=2))
    assert (left.balance, left.standard) == (180, 0)


# ── 5. The admin's button, once, and once per phone number ───────────────────


async def test_the_admin_gives_it_once_and_the_ledger_says_who(client, db_session, segments, admin_user, at):
    user = await member(db_session, segments, points=150)
    url = f"/api/v1/admin/customers/{user.id}/new-year-gift"
    assert (await client.post(url, headers=auth_header(user))).status_code == 403

    r = await client.post(url, headers=auth_header(admin_user))
    assert r.status_code == 200, r.text
    gift = r.json()["new_year_gift"]
    assert (r.json()["loyalty_balance"], gift["granted_by"], gift["open"]) == (350, admin_user.email, True)
    [row] = await grants(db_session, user)
    assert (row.created_by, row.min_cart, row.expires_at) == (admin_user.id, Decimal("1000.00"), IN_WINDOW + timedelta(days=365))

    r = await client.post(url, headers=auth_header(admin_user))
    assert r.status_code == 409
    assert len(await grants(db_session, user)) == 1


async def test_a_new_member_cannot_be_given_a_second_one(client, db_session, admin_user, at):
    user = await sign_up(client, db_session)
    r = await client.post(f"/api/v1/admin/customers/{user.id}/new-year-gift", headers=auth_header(admin_user))
    assert r.status_code == 409


async def test_two_clicks_at_once_give_it_once(client, db_session, segments, admin_user, at):
    user = await member(db_session, segments)
    with own_sessions(db_session):
        answers = await asyncio.gather(*(
            client.post(f"/api/v1/admin/customers/{user.id}/new-year-gift", headers=auth_header(admin_user))
            for _ in range(4)
        ))
    assert sorted(a.status_code for a in answers) == [200, 409, 409, 409]
    assert len(await grants(db_session, user)) == 1


async def test_not_for_a_b2b_account(client, db_session, segments, admin_user, at):
    user = await member(db_session, segments, segment=SegmentType.CAFE)
    r = await client.post(f"/api/v1/admin/customers/{user.id}/new-year-gift", headers=auth_header(admin_user))
    assert r.status_code == 422


async def test_one_phone_number_spends_it_once(client, db_session, segments, at):
    number = "0532 " + str(uuid.uuid4().int)[:3] + " 45 67"
    same = "+90 (" + number[1:4] + ") " + number[5:8] + "-45-67"
    variant = await _seed_variant(db_session, segments[SegmentType.RETAIL].id, Decimal("1000.00"))
    first, second = await sign_up(client, db_session, number=number), await sign_up(client, db_session, number=same)
    await _credit_points(db_session, second.id, 50, expires_at=IN_WINDOW + timedelta(days=300))

    r = await buy(client, first, variant, 200)
    assert r.status_code == 201, r.text
    seen = await quote(client, second, variant, 250)
    assert (seen["points_usable"], seen["points_discount"], seen["campaign_points"][0]["phone_used"]) == (50, "50.00", True)
    refused = await buy(client, second, variant, 200)
    assert refused.status_code == 422 and "telefon numarası" in refused.json()["detail"]
    # Standard points are no part of it.
    assert (await buy(client, second, variant, 50)).status_code == 201

    # An account with a number of its own, ordering to that phone.
    third = await sign_up(client, db_session)
    assert (await buy(client, third, variant, 200, number=number)).status_code == 422
    # The first order comes to nothing: the number is free again.
    await cancel(db_session, r.json()["id"], first)
    assert (await buy(client, third, variant, 200, number=number)).status_code == 201


async def test_two_accounts_with_one_number_at_the_same_moment(client, db_session, segments, at):
    number = phone()
    variant = await _seed_variant(db_session, segments[SegmentType.RETAIL].id, Decimal("1000.00"))
    users = [await sign_up(client, db_session, number=number) for _ in range(3)]
    with own_sessions(db_session):
        answers = await asyncio.gather(*(buy(client, u, variant, 200) for u in users))
    assert sorted(a.status_code for a in answers) == [201, 422, 422]


async def test_two_checkouts_of_one_account_at_the_same_moment(client, db_session, segments, at):
    user = await sign_up(client, db_session)
    variant = await _seed_variant(db_session, segments[SegmentType.RETAIL].id, Decimal("1000.00"))
    with own_sessions(db_session):
        answers = await asyncio.gather(*(buy(client, user, variant, 200) for _ in range(3)))
    assert sorted(a.status_code for a in answers) == [201, 422, 422]


async def test_sign_ups_are_limited_per_address(client, db_session, at, monkeypatch):
    monkeypatch.setattr(auth_api, "SIGN_UPS", 2)
    for _ in range(2):
        await sign_up(client, db_session)
    payload = {"email": f"x-{uuid.uuid4().hex}@test.com", "password": "sifre-123", "full_name": "Yeni Üye", "phone": phone()}
    assert (await client.post("/api/v1/auth/register", json=payload)).status_code == 429
    elsewhere = await client.post("/api/v1/auth/register", json=payload, headers={"X-Forwarded-For": "203.0.113.9"})
    assert elsewhere.status_code == 201


# ── 6. A year on, and after a cancellation ───────────────────────────────────


async def test_after_a_year_the_points_are_gone_and_the_old_rules_stand(client, db_session, segments, at):
    user = await sign_up(client, db_session)
    variant = await _seed_variant(db_session, segments[SegmentType.RETAIL].id, Decimal("1000.00"))
    at(IN_WINDOW + timedelta(days=365) - timedelta(seconds=1))
    assert (await quote(client, user, variant, 200))["points_usable"] == 200
    at(IN_WINDOW + timedelta(days=365))
    r = await client.post("/api/v1/orders/calculate-cart", headers=auth_header(user), json=body(variant, 200))
    assert r.status_code == 422 and "Yetersiz" in r.json()["detail"]
    assert (await buy(client, user, variant, 200)).status_code == 422


@pytest.mark.parametrize("how", ["cancelled", "returned", "payment failed"])
async def test_points_come_back_with_their_own_expiry_and_least_cart(client, db_session, segments, at, how):
    user = await sign_up(client, db_session)
    await _credit_points(db_session, user.id, 150, expires_at=IN_WINDOW + timedelta(days=300))
    retail = segments[SegmentType.RETAIL].id
    variant, small = await _seed_variant(db_session, retail, Decimal("1000.00")), await _seed_variant(db_session, retail, Decimal("600.00"))
    before = await get_wallet(db_session, user.id, IN_WINDOW)

    r = await buy(client, user, variant, 350, method="CREDIT_CARD")
    assert r.status_code == 201, r.text
    assert (await get_wallet(db_session, user.id, IN_WINDOW)).balance == 0
    later = IN_WINDOW + timedelta(days=40)
    at(later)
    order = await db_session.get(Order, uuid.UUID(r.json()["id"]))
    await db_session.refresh(order, ["items"])
    if how == "returned":
        await order_lifecycle.return_order(db_session, order, "test", later, restock=True)
        assert order.status == OrderStatus.RETURNED
    else:
        act = order_lifecycle.cancel if how == "cancelled" else order_lifecycle.fail_payment
        await act(db_session, order, user, "test", later)
    await db_session.commit()

    after = await get_wallet(db_session, user.id, later)
    terms = lambda w: [(lot.campaign_code, lot.remaining, lot.min_cart, lot.expires_at) for lot in w.lots]  # noqa: E731
    assert terms(after) == terms(before)
    assert (await quote(client, user, small, 350))["points_usable"] == 150
    # Its year is counted from the gift, not from the cancellation.
    assert (await get_wallet(db_session, user.id, IN_WINDOW + timedelta(days=365))).campaign_lots == []
    # A failure dated next year would stay new to every admin the later tests make.
    order.status = OrderStatus.CANCELLED
    await db_session.commit()


async def test_an_erased_account_leaves_no_phone_number_in_the_ledger(client, db_session, segments, admin_user, at):
    user = await sign_up(client, db_session)
    variant = await _seed_variant(db_session, segments[SegmentType.RETAIL].id, Decimal("1000.00"))
    assert (await buy(client, user, variant, 200)).status_code == 201
    kept = select(func.count()).select_from(LoyaltyLedger).where(
        LoyaltyLedger.user_id == user.id, LoyaltyLedger.phone_keys.is_not(None)
    )
    assert await db_session.scalar(kept) == 1
    r = await client.delete(f"/api/v1/admin/customers/{user.id}", headers=auth_header(admin_user))
    assert r.json()["mode"] == "anonymized"
    assert await db_session.scalar(kept) == 0


# ── The load on the cart ─────────────────────────────────────────────────────


async def test_the_quote_reads_the_wallet_once_whatever_the_cart_holds(client, db_session, segments, at):
    user = await sign_up(client, db_session)
    variants = [await _seed_variant(db_session, segments[SegmentType.RETAIL].id, Decimal("500.00")) for _ in range(12)]
    seen: list[str] = []
    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", lambda c, cur, stmt, *a: seen.append(stmt))

    async def count(lines) -> tuple[int, int]:
        seen.clear()
        payload = {**body(variants[0], 200, method="CREDIT_CARD"), "items": [{"variant_id": str(v.id), "quantity": 1} for v in lines]}
        assert (await client.post("/api/v1/orders/calculate-cart", headers=auth_header(user), json=payload)).status_code == 200
        return len(seen), sum("FROM loyalty_ledger LEFT OUTER JOIN orders" in s for s in seen)

    (few, wallet_few), (many, wallet_many) = await count(variants[:2]), await count(variants)
    assert wallet_few == wallet_many == 1
    assert many <= few  # no query per line
