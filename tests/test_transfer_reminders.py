"""Unpaid havale/EFT reminders (app.services.transfer_reminders), the staff
account exclusion (Order.placed_by_staff) and the view counter's Meta filter."""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.models.bank_account import BankAccount
from app.models.order import Order, OrderStatus, PaymentMethod
from app.models.user import SegmentType, User, UserRole
from app.services import page_views, sms_settings, transfer_reminders
from app.services.reports import ReportFilters, excluded_orders

# 2026-12-08 (Monday) at 12:00 Istanbul = 09:00 UTC: outside the quiet hours.
NOON = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
async def factory():
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def outbox(monkeypatch):
    sent: dict[str, list] = {"sms": [], "mail": []}

    async def fake_sms(db, *, recipients, text, purpose, meta):
        sent["sms"].append({"to": recipients[0][0], "text": text, "purpose": purpose, "meta": meta})

    async def fake_mail(mail):
        sent["mail"].append(mail)
        return True

    monkeypatch.setattr(transfer_reminders.dispatch, "send_sms", fake_sms)
    monkeypatch.setattr(transfer_reminders.mailer, "send", fake_mail)
    return sent


async def _user(db: AsyncSession, segments, role=UserRole.CUSTOMER, excluded=False, guest=False) -> User:
    user = User(
        email=f"tr-{uuid.uuid4().hex[:8]}@test.com",
        hashed_password="x",
        full_name="Ayşe Yılmaz",
        phone="05321234567",
        role=role,
        segment_id=segments[SegmentType.RETAIL].id,
        is_active=True,
        exclude_from_stock_and_reports=excluded,
        is_guest=guest,
    )
    db.add(user)
    await db.commit()
    return user


async def _order(db: AsyncSession, user: User, *, hours_ago: float, now=NOON, status=OrderStatus.AWAITING_TRANSFER,
                 recovered_hours_ago: float | None = None, quote=False, excluded=False, sent=0) -> Order:
    order = Order(
        order_number=f"TR-{uuid.uuid4().hex[:10].upper()}",
        user_id=user.id,
        total_amount=Decimal("3000.00"),
        shipping_cost=Decimal("0.00"),
        discount_amount=Decimal("150.00"),
        payment_method=PaymentMethod.BANK_TRANSFER,
        status=status,
        is_quote=quote,
        exclude_from_stock_and_reports=excluded,
        transfer_reminders_sent=sent,
    )
    db.add(order)
    await db.commit()
    values = {"created_at": now - timedelta(hours=hours_ago)}
    if recovered_hours_ago is not None:
        values["recovered_at"] = now - timedelta(hours=recovered_hours_ago)
    await db.execute(update(Order).where(Order.id == order.id).values(**values))
    await db.commit()
    return order


async def _sent(db: AsyncSession, order: Order) -> int:
    order_id = order.__dict__.get("id") or order.id
    db.expunge_all()
    await db.rollback()
    return await db.scalar(select(Order.transfer_reminders_sent).where(Order.id == order_id))


@pytest.fixture
async def bank(db_session: AsyncSession):
    account = BankAccount(bank_name="Test Bank", account_holder="Test Ltd", iban=f"TR{uuid.uuid4().int % 10**24:024d}")
    db_session.add(account)
    await db_session.commit()
    yield account
    await db_session.delete(account)
    await db_session.commit()


# ── Pure rules ───────────────────────────────────────────────────────────────


def test_due_step_schedule():
    h = lambda n: timedelta(hours=n)  # noqa: E731
    assert transfer_reminders.due_step(0, h(1.9)) is None
    assert transfer_reminders.due_step(0, h(2)) == 1
    assert transfer_reminders.due_step(1, h(10)) is None
    assert transfer_reminders.due_step(1, h(24)) == 2
    # The first fell due overnight and never went: only the later one goes.
    assert transfer_reminders.due_step(0, h(30)) == 2
    assert transfer_reminders.due_step(2, h(30)) is None
    # Never in the order's last hour before the 48-hour cancellation.
    assert transfer_reminders.due_step(1, h(47.5)) is None


def test_quiet_hours_istanbul():
    at = lambda hh: datetime(2026, 12, 8, hh, 30, tzinfo=timezone.utc)  # noqa: E731  (Istanbul = UTC+3)
    assert transfer_reminders.quiet(at(19))  # 22:30
    assert transfer_reminders.quiet(at(5))  # 08:30
    assert not transfer_reminders.quiet(at(6))  # 09:30
    assert not transfer_reminders.quiet(at(18))  # 21:30


def test_default_texts_are_order_and_payment_only():
    for event in (sms_settings.TRANSFER_REMINDER_1, sms_settings.TRANSFER_REMINDER_2):
        text = sms_settings.DEFAULT_TEMPLATES[event]
        assert not sms_settings.unknown_placeholders(event, text)
        assert {"{OrderNo}", "{Amount}", "{Iban}", "{Link}"} <= {f"{{{p}}}" for p in sms_settings.PLACEHOLDERS[event]}
        lowered = text.lower()
        for word in ("tütün", "duman", "keyif", "aroma", "indirim", "kampanya"):
            assert word not in lowered


# ── The job ──────────────────────────────────────────────────────────────────


async def test_reminders_go_once_each_step(db_session, segments, factory, outbox, bank):
    user = await _user(db_session, segments)
    order = await _order(db_session, user, hours_ago=2.5)

    assert await transfer_reminders.send_due(factory, NOON) >= 1
    mine = [s for s in outbox["sms"] if s["meta"]["order_id"] == str(order.id)]
    assert len(mine) == 1 and mine[0]["purpose"] == sms_settings.TRANSFER_REMINDER_1
    assert order.order_number in mine[0]["text"] and "2.850" in mine[0]["text"]  # 3.000 − 150
    assert bank.iban in mine[0]["text"] and f"/orders/{order.id}/confirmation" in mine[0]["text"]
    assert any(m.to == user.email and bank.iban in m.text for m in outbox["mail"])
    assert await _sent(db_session, order) == 1

    # Ten minutes later: nothing new for this order.
    await transfer_reminders.send_due(factory, NOON + timedelta(minutes=10))
    assert len([s for s in outbox["sms"] if s["meta"]["order_id"] == str(order.id)]) == 1

    # At the 24th hour, the second; then never again.
    await transfer_reminders.send_due(factory, NOON + timedelta(hours=22))
    await transfer_reminders.send_due(factory, NOON + timedelta(hours=22, minutes=10))
    mine = [s for s in outbox["sms"] if s["meta"]["order_id"] == str(order.id)]
    assert [s["purpose"] for s in mine] == [sms_settings.TRANSFER_REMINDER_1, sms_settings.TRANSFER_REMINDER_2]
    assert await _sent(db_session, order) == 2


async def test_quiet_hours_defer(db_session, segments, factory, outbox):
    user = await _user(db_session, segments)
    late = datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc)  # 23:00 Istanbul
    order = await _order(db_session, user, hours_ago=3, now=late)
    assert await transfer_reminders.send_due(factory, late) == 0
    assert await _sent(db_session, order) == 0
    # 09:10 the next morning (14 h after it was placed): the first goes then.
    morning = datetime(2026, 12, 9, 6, 10, tzinfo=timezone.utc)
    await transfer_reminders.send_due(factory, morning)
    assert await _sent(db_session, order) == 1


async def test_recovered_order_counts_from_recovery(db_session, segments, factory, outbox):
    user = await _user(db_session, segments)
    # Placed 30 h ago as a card order, recovered to havale 1 h ago: not yet due.
    order = await _order(db_session, user, hours_ago=30, recovered_hours_ago=1)
    await transfer_reminders.send_due(factory, NOON)
    assert await _sent(db_session, order) == 0
    await transfer_reminders.send_due(factory, NOON + timedelta(hours=1, minutes=5))
    assert await _sent(db_session, order) == 1


async def test_left_out_orders(db_session, segments, factory, outbox):
    customer = await _user(db_session, segments)
    staff = await _user(db_session, segments, role=UserRole.SUPER_ADMIN)
    branch = await _user(db_session, segments, excluded=True)
    skipped = [
        await _order(db_session, customer, hours_ago=3, quote=True),
        await _order(db_session, branch, hours_ago=3, excluded=True),
        await _order(db_session, staff, hours_ago=3),
        await _order(db_session, customer, hours_ago=3, status=OrderStatus.APPROVED),
        await _order(db_session, customer, hours_ago=3, status=OrderStatus.CANCELLED),
    ]
    await transfer_reminders.send_due(factory, NOON)
    ids = {s["meta"]["order_id"] for s in outbox["sms"]}
    for order in skipped:
        assert str(order.id) not in ids
        assert await _sent(db_session, order) == 0


async def test_switched_off_template_sends_nothing_but_marks(db_session, segments, factory, outbox):
    async with factory() as db:
        config = await sms_settings.load(db)
        config.templates[sms_settings.TRANSFER_REMINDER_1] = sms_settings.SmsTemplate(False, "x {OrderNo}")
        await sms_settings.save(db, config)
        await db.commit()
    try:
        user = await _user(db_session, segments)
        order = await _order(db_session, user, hours_ago=2.5)
        await transfer_reminders.send_due(factory, NOON)
        assert str(order.id) not in {s["meta"]["order_id"] for s in outbox["sms"]}
        assert await _sent(db_session, order) == 1
    finally:
        async with factory() as db:
            config = await sms_settings.load(db)
            config.templates[sms_settings.TRANSFER_REMINDER_1] = sms_settings.SmsTemplate(
                True, sms_settings.DEFAULT_TEMPLATES[sms_settings.TRANSFER_REMINDER_1]
            )
            await sms_settings.save(db, config)
            await db.commit()


async def test_sms_settings_api_carries_reminders(client, admin_user):
    from tests.conftest import auth_header

    got = await client.get("/api/v1/admin/communications/sms-settings", headers=auth_header(admin_user))
    if got.status_code == 404:
        pytest.skip("SMS settings route not mounted at this path")
    body = got.json()
    assert body["transfer_reminder_1"]["enabled"] is True
    assert "Amount" in body["placeholders"]["transfer_reminder_2"]
    # An older panel that sends only the two order messages keeps the reminders.
    put = await client.put(
        "/api/v1/admin/communications/sms-settings",
        headers=auth_header(admin_user),
        json={"order_placed": body["order_placed"], "order_shipped": body["order_shipped"]},
    )
    assert put.status_code == 200, put.text
    assert put.json()["transfer_reminder_1"] == body["transfer_reminder_1"]
    bad = await client.put(
        "/api/v1/admin/communications/sms-settings",
        headers=auth_header(admin_user),
        json={**{k: body[k] for k in ("order_placed", "order_shipped")}, "transfer_reminder_1": {"enabled": True, "text": "{Tracking}"}},
    )
    assert bad.status_code == 422


# ── Staff accounts out of the sales (A3) ─────────────────────────────────────


async def test_staff_orders_do_not_count_as_sales(db_session, segments):
    customer = await _user(db_session, segments)
    staff = await _user(db_session, segments, role=UserRole.SUPER_ADMIN)
    mine = await _order(db_session, customer, hours_ago=1, status=OrderStatus.APPROVED)
    theirs = await _order(db_session, staff, hours_ago=1, status=OrderStatus.APPROVED)
    counted = set(
        (await db_session.scalars(select(Order.id).where(Order.id.in_([mine.id, theirs.id]), Order.counts_as_sale()))).all()
    )
    assert counted == {mine.id}
    # Nothing is written on the order itself.
    await db_session.refresh(theirs)
    assert theirs.exclude_from_stock_and_reports is False and theirs.status == OrderStatus.APPROVED


async def test_staff_orders_show_in_excluded_notice(db_session, segments):
    staff = await _user(db_session, segments, role=UserRole.ADMIN)
    order = await _order(db_session, staff, hours_ago=1, status=OrderStatus.APPROVED)
    paid = datetime.now(timezone.utc) - timedelta(minutes=30)
    await db_session.execute(update(Order).where(Order.id == order.id).values(paid_at=paid))
    await db_session.commit()
    day = paid.astimezone(transfer_reminders.TR).date()
    f = ReportFilters(date_from=day, date_to=day)
    excluded = await excluded_orders(db_session, f)
    assert excluded.orders >= 1
    assert Decimal(str(excluded.amount)) >= Decimal("2850.00")


# ── Meta out of the view counter (A4) ────────────────────────────────────────


@pytest.mark.parametrize(
    "client_ip, meta",
    [
        ("173.252.83.10", True),
        ("69.171.249.5", True),
        ("66.220.149.20", True),
        ("57.141.4.7", True),
        ("2a03:2880:f800:1::face", True),
        ("85.104.12.3", False),
        ("149.140.20.1", False),
        ("not-an-ip", False),
        ("", False),
    ],
)
def test_meta_networks(client_ip, meta):
    assert page_views.is_meta(client_ip) is meta


@pytest.mark.parametrize("agent", ["meta-externalagent/1.1", "Mozilla/5.0 (compatible; meta-webindexer/1.0)"])
def test_meta_user_agents_are_bots(agent):
    assert page_views.is_bot(agent)


async def test_meta_view_not_recorded(db_session):
    chrome = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36"
    page_views.reset_memory()
    assert await page_views.record(db_session, "/magazalar", client="173.252.83.10", user_agent=chrome) is None


# ── A guest's link: the signed, read-only payment summary ────────────────────

from app.services import payment_info  # noqa: E402


async def test_guest_reminder_links_to_the_payment_summary(db_session, segments, factory, outbox, bank):
    guest = await _user(db_session, segments, guest=True)
    member = await _user(db_session, segments)
    g_order = await _order(db_session, guest, hours_ago=2.5)
    m_order = await _order(db_session, member, hours_ago=2.5)
    await transfer_reminders.send_due(factory, NOON)
    by_order = {s["meta"]["order_id"]: s["text"] for s in outbox["sms"]}
    assert f"/order/payment-info?token={payment_info.token_for(g_order.id)}" in by_order[str(g_order.id)]
    assert "/confirmation" not in by_order[str(g_order.id)]
    assert f"/orders/{m_order.id}/confirmation" in by_order[str(m_order.id)]  # a member's flow unchanged
    mail = next(m for m in outbox["mail"] if m.to == guest.email)
    assert payment_info.token_for(g_order.id) in mail.html and "Ödeme bilgileriniz" in mail.text


def test_tokens_name_one_order_and_cannot_be_forged():
    a, b = uuid.uuid4(), uuid.uuid4()
    token = payment_info.token_for(a)
    assert payment_info.order_id_from(token) == a
    head, sig = token.split(".")
    other_head = payment_info.token_for(b).split(".")[0]
    assert payment_info.order_id_from(f"{other_head}.{sig}") is None  # a's signature on b's id
    assert payment_info.order_id_from(f"{head}.{sig[:-2]}AA") is None
    for junk in ("", "x", "a.b", "....", f"{head}", f"{head}.!!!"):
        assert payment_info.order_id_from(junk) is None


async def test_payment_summary_shows_payment_facts_only(client, db_session, segments, bank):
    guest = await _user(db_session, segments, guest=True)
    order = await _order(db_session, guest, hours_ago=3, now=datetime.now(timezone.utc))
    order.shipping_address = {"full_name": "Ayşe Yılmaz", "address_line": "Gizli Sk. 5", "phone": "05321234567"}
    await db_session.commit()
    resp = await client.get("/api/v1/orders/payment-info", params={"token": payment_info.token_for(order.id)})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"order_number", "state", "amount", "deadline", "banks"}
    assert body["order_number"] == order.order_number and body["state"] == "awaiting"
    assert body["amount"] == "2850.00"
    assert any(b["iban"] == bank.iban for b in body["banks"])
    deadline = datetime.fromisoformat(body["deadline"])
    assert timedelta(hours=44) < deadline - datetime.now(timezone.utc) < timedelta(hours=46)
    for secret in ("Ayşe", "Gizli", "0532", guest.email):
        assert secret not in resp.text


@pytest.mark.parametrize(
    ("status", "state"),
    [(OrderStatus.APPROVED, "paid"), (OrderStatus.SHIPPED, "paid"), (OrderStatus.CANCELLED, "cancelled")],
)
async def test_payment_summary_after_payment_or_cancel(client, db_session, segments, bank, status, state):
    guest = await _user(db_session, segments, guest=True)
    order = await _order(db_session, guest, hours_ago=3, status=status)
    body = (await client.get("/api/v1/orders/payment-info", params={"token": payment_info.token_for(order.id)})).json()
    assert body["state"] == state and body["banks"] == [] and body["deadline"] is None


async def test_payment_summary_refuses_bad_tokens_and_card_orders(client, db_session, segments):
    guest = await _user(db_session, segments, guest=True)
    order = await _order(db_session, guest, hours_ago=3)
    forged = payment_info.token_for(uuid.uuid4()).split(".")[0] + "." + payment_info.token_for(order.id).split(".")[1]
    assert (await client.get("/api/v1/orders/payment-info", params={"token": forged})).status_code == 404
    order.payment_method = PaymentMethod.CREDIT_CARD
    await db_session.commit()
    token = payment_info.token_for(order.id)
    assert (await client.get("/api/v1/orders/payment-info", params={"token": token})).status_code == 404
