"""The panel's "Bildirimler": each admin's own read state.

Admin A reading a notification, or pressing "Tümünü okundu işaretle", never
moves Admin B's badge or highlight; a new notification is unread for every
admin; a new admin does not start with the history piled on them; the
customers' own reads stay apart. Plus the migration, up and down, on a
database of its own.
"""

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.models.customer_notification import AdminNotificationRead, CustomerNotification
from app.models.user import SegmentType, User, UserRole
from tests.conftest import BACKEND_DIR, auth_header

NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
async def clean(db_session):
    async def wipe():
        await db_session.execute(delete(CustomerNotification))
        await db_session.commit()

    await wipe()
    yield
    await wipe()


async def _user(db, segments, role=UserRole.ADMIN, *, created=NOW - timedelta(days=60), superadmin=False) -> User:
    user = User(
        email=f"anr-{uuid.uuid4().hex[:8]}@test.com",
        hashed_password="x",
        role=role,
        segment_id=segments[SegmentType.RETAIL].id,
        is_active=True,
        is_verified=True,
        is_superadmin=superadmin,
        created_at=created,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _note(db, *, created=None, status="published", source="auto_price_drop", created_by=None) -> CustomerNotification:
    created = created or datetime.now(timezone.utc)
    n = CustomerNotification(
        title=f"Fiyat düştü {uuid.uuid4().hex[:4]}",
        body="",
        category="price_drop" if source != "manual" else "announcement",
        target_groups=["ALL"],
        status=status,
        source=source,
        created_by=created_by,
        created_at=created,
        published_at=created if status == "published" else None,
        expires_at=created + timedelta(days=30) if status == "published" else None,
    )
    db.add(n)
    await db.commit()
    await db.refresh(n)
    return n


async def _unread(client, admin) -> int:
    r = await client.get("/api/v1/admin/notifications/counts", headers=auth_header(admin))
    assert r.status_code == 200, r.text
    return r.json()["unread"]


async def _flags(client, admin, view="all") -> dict[int, bool]:
    r = await client.get("/api/v1/admin/notifications", params={"view": view}, headers=auth_header(admin))
    assert r.status_code == 200, r.text
    return {i["id"]: i["is_read"] for i in r.json()["items"]}


# ── Two admins ────────────────────────────────────────────────────────────────


async def test_two_admins_read_on_their_own(client, db_session, segments):
    a = await _user(db_session, segments, UserRole.SUPER_ADMIN)
    b = await _user(db_session, segments, UserRole.ADMIN)
    assert (await _unread(client, a), await _unread(client, b)) == (0, 0)

    # A new notification: unread for both.
    first = await _note(db_session)
    assert (await _unread(client, a), await _unread(client, b)) == (1, 1)
    second = await _note(db_session, status="draft")
    assert (await _unread(client, a), await _unread(client, b)) == (2, 2)

    # A reads one: read for A, still unread (and counted) for B.
    r = await client.post(f"/api/v1/admin/notifications/{first.id}/read", headers=auth_header(a))
    assert r.status_code == 200 and r.json() == {"unread": 1}
    assert (await _flags(client, a))[first.id] is True
    assert (await _flags(client, b))[first.id] is False
    assert await _unread(client, b) == 2

    # "Tümünü okundu işaretle" by A: B untouched.
    r = await client.post("/api/v1/admin/notifications/read-all", headers=auth_header(a))
    assert r.json() == {"unread": 0}
    assert await _unread(client, a) == 0
    assert await _unread(client, b) == 2
    assert set((await _flags(client, b)).values()) == {False}

    # The list answers the reader's own count too.
    listed = await client.get("/api/v1/admin/notifications", headers=auth_header(b))
    assert listed.json()["unread"] == 2

    # B reads them: zero for B, and A is still zero.
    await client.post(f"/api/v1/admin/notifications/{second.id}/read", headers=auth_header(b))
    assert await _unread(client, b) == 1
    await client.post("/api/v1/admin/notifications/read-all", headers=auth_header(b))
    assert (await _unread(client, a), await _unread(client, b)) == (0, 0)

    # One more arrives: unread for both again.
    await _note(db_session)
    assert (await _unread(client, a), await _unread(client, b)) == (1, 1)


async def test_mark_unread_is_one_admins_too(client, db_session, segments):
    a = await _user(db_session, segments)
    b = await _user(db_session, segments)
    n = await _note(db_session)
    for admin in (a, b):
        await client.post(f"/api/v1/admin/notifications/{n.id}/read", headers=auth_header(admin))
    r = await client.post(f"/api/v1/admin/notifications/{n.id}/unread", headers=auth_header(a))
    assert r.status_code == 200 and r.json() == {"unread": 1}
    assert (await _flags(client, a))[n.id] is False
    assert (await _flags(client, b))[n.id] is True
    assert await _unread(client, b) == 0
    # Reading twice is harmless; an unknown id is a 404.
    await client.post(f"/api/v1/admin/notifications/{n.id}/read", headers=auth_header(a))
    r = await client.post(f"/api/v1/admin/notifications/{n.id}/read", headers=auth_header(a))
    assert r.json() == {"unread": 0}
    assert (await client.post("/api/v1/admin/notifications/999999/read", headers=auth_header(a))).status_code == 404
    assert (await client.post("/api/v1/admin/notifications/999999/unread", headers=auth_header(a))).status_code == 404
    rows = await db_session.scalars(select(AdminNotificationRead).where(AdminNotificationRead.notification_id == n.id))
    assert len(rows.all()) == 2


async def test_acting_marks_read_for_the_one_who_acted(client, db_session, segments):
    a = await _user(db_session, segments)
    b = await _user(db_session, segments)
    queued = await _note(db_session, status="draft")
    turned_down = await _note(db_session, status="draft")
    live = await _note(db_session)

    r = await client.post("/api/v1/admin/notifications/publish", json={"ids": [queued.id]}, headers=auth_header(a))
    assert r.status_code == 200 and r.json()["items"][0]["is_read"] is True
    await client.post("/api/v1/admin/notifications/reject", json={"ids": [turned_down.id]}, headers=auth_header(a))
    await client.post("/api/v1/admin/notifications/archive", json={"ids": [live.id]}, headers=auth_header(a))
    assert await _unread(client, a) == 0
    # B never saw any of it: the queue moved for the team, B's badge did not.
    assert await _unread(client, b) == 3
    # "pending" is still the team's one queue.
    counts = (await client.get("/api/v1/admin/notifications/counts", headers=auth_header(b))).json()
    assert counts["pending"] == 0


async def test_own_notification_is_read_for_its_author(client, db_session, segments):
    a = await _user(db_session, segments)
    b = await _user(db_session, segments)
    body = {"title": "Kampanya", "body": "", "category": "announcement", "target_groups": ["ALL"], "valid_days": 7}
    r = await client.post("/api/v1/admin/notifications", json=body, params={"publish": True}, headers=auth_header(a))
    assert r.status_code == 201, r.text
    assert r.json()["is_read"] is True
    assert (await _unread(client, a), await _unread(client, b)) == (0, 1)

    # Editing it marks it read for the editor, B.
    nid = r.json()["id"]
    r = await client.put(f"/api/v1/admin/notifications/{nid}", json=body, headers=auth_header(b))
    assert r.status_code == 200 and r.json()["is_read"] is True
    assert await _unread(client, b) == 0


# ── New admins ────────────────────────────────────────────────────────────────


async def test_new_admin_starts_without_the_history(client, db_session, segments):
    old = [await _note(db_session, created=NOW - timedelta(days=d)) for d in (3, 2, 1)]
    newcomer = await _user(db_session, segments, created=datetime.now(timezone.utc))
    assert await _unread(client, newcomer) == 0
    flags = await _flags(client, newcomer)
    assert all(flags[n.id] for n in old)
    # Nor does "okunmadı" bring an old one back onto their badge.
    await client.post(f"/api/v1/admin/notifications/{old[0].id}/unread", headers=auth_header(newcomer))
    assert await _unread(client, newcomer) == 0

    fresh = await _note(db_session)
    assert await _unread(client, newcomer) == 1
    assert (await _flags(client, newcomer))[fresh.id] is False


async def test_inbox_reaches_back_30_days_only(client, db_session, segments):
    admin = await _user(db_session, segments, created=NOW - timedelta(days=400))
    stale = await _note(db_session, created=NOW - timedelta(days=45))
    recent = await _note(db_session, created=NOW - timedelta(days=5))
    assert await _unread(client, admin) == 1
    flags = await _flags(client, admin)
    assert (flags[stale.id], flags[recent.id]) == (True, False)


async def test_promoted_to_admin_starts_clean(client, db_session, segments):
    root = await _user(db_session, segments, UserRole.SUPER_ADMIN, superadmin=True)
    staff = await _user(db_session, segments, UserRole.STAFF, created=NOW - timedelta(days=200))
    await _note(db_session)
    await _note(db_session, status="draft")
    r = await client.patch(f"/api/v1/admin/users/{staff.id}", json={"role": "ADMIN"}, headers=auth_header(root))
    assert r.status_code == 200, r.text
    await db_session.refresh(staff)
    assert await _unread(client, staff) == 0
    await _note(db_session)
    assert await _unread(client, staff) == 1
    # The root, who promoted them, still has all three to read.
    assert await _unread(client, root) == 3


async def test_staff_and_customers_are_kept_out(client, db_session, segments):
    staff = await _user(db_session, segments, UserRole.STAFF)
    customer = await _user(db_session, segments, UserRole.CUSTOMER)
    n = await _note(db_session)
    for who in (staff, customer):
        assert (await client.get("/api/v1/admin/notifications/counts", headers=auth_header(who))).status_code == 403
        assert (await client.post(f"/api/v1/admin/notifications/{n.id}/read", headers=auth_header(who))).status_code == 403
        assert (await client.post("/api/v1/admin/notifications/read-all", headers=auth_header(who))).status_code == 403


async def test_customer_reads_stay_apart(client, db_session, segments):
    admin = await _user(db_session, segments)
    customer = await _user(db_session, segments, UserRole.CUSTOMER)
    n = await _note(db_session, source="manual")
    assert (await client.get("/api/v1/notifications/unread-count", headers=auth_header(customer))).json() == {"unread": 1}

    await client.post(f"/api/v1/admin/notifications/{n.id}/read", headers=auth_header(admin))
    # The customer's own unread is untouched by an admin's "okundu"…
    assert (await client.get("/api/v1/notifications/unread-count", headers=auth_header(customer))).json() == {"unread": 1}
    await client.post(f"/api/v1/admin/notifications/{n.id}/unread", headers=auth_header(admin))
    # …and the customer reading it neither marks it for the admin nor
    # counts the admin among the panel's "kişi okudu".
    await client.post(f"/api/v1/notifications/{n.id}/read", headers=auth_header(customer))
    assert await _unread(client, admin) == 1
    listed = (await client.get("/api/v1/admin/notifications", headers=auth_header(admin))).json()["items"]
    assert listed[0]["read_count"] == 1


# ── The migration ─────────────────────────────────────────────────────────────

PREVIOUS = "d7f3b1e5a092"
THIS = "a4d9c2f7e815"


def _alembic(url: str, *args: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_DIR,
        env={**os.environ, "DATABASE_URL": url},
        check=True,
        capture_output=True,
    )


async def _server(url):
    u = make_url(url)
    return await asyncpg.connect(user=u.username, password=u.password, host=u.host, port=u.port or 5432, database="postgres")


def _plain(url: str) -> dict:
    u = make_url(url)
    return {"user": u.username, "password": u.password, "host": u.host, "port": u.port or 5432, "database": u.database}


def test_migration_backfills_and_downgrades():
    """On a database of its own: the history is read for the admins there at the
    deploy, the drafts waiting for approval stay unread (the badge carries on
    from the same number), and the downgrade drops the table."""
    url = make_url(settings.DATABASE_URL)
    url = url.set(database=f"{url.database}_migr_{uuid.uuid4().hex[:6]}").render_as_string(hide_password=False)
    name = make_url(url).database

    async def create():
        server = await _server(url)
        await server.execute(f'CREATE DATABASE "{name}"')
        await server.close()

    async def drop():
        server = await _server(url)
        await server.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await server.close()

    async def seed():
        conn = await asyncpg.connect(**_plain(url))
        try:
            users = {}
            for key, role, active in (
                ("a", "SUPER_ADMIN", True),
                ("b", "ADMIN", True),
                ("gone", "ADMIN", False),
                ("staff", "STAFF", True),
                ("cust", "CUSTOMER", True),
            ):
                users[key] = uuid.uuid4()
                await conn.execute(
                    "INSERT INTO users (id, email, hashed_password, role, is_active, is_verified, created_at, updated_at) "
                    "VALUES ($1, $2, 'x', $3, $4, true, now() - interval '90 days', now())",
                    users[key], f"{key}-{uuid.uuid4().hex[:6]}@m.test", role, active,
                )
            notes = {}
            for key, status, source, rejected in (
                ("published", "published", "auto_price_drop", False),
                ("manual_draft", "draft", "manual", False),
                ("archived", "archived", "manual", False),
                ("rejected", "archived", "auto_price_drop", True),
                ("pending", "draft", "auto_back_in_stock", False),
            ):
                notes[key] = await conn.fetchval(
                    "INSERT INTO customer_notifications (title, body, category, target_groups, status, source, rejected, "
                    "created_at, updated_at, valid_days) VALUES ($1, '', 'announcement', ARRAY['ALL'], $2, $3, $4, "
                    "now() - interval '2 days', now(), 30) RETURNING id",
                    key, status, source, rejected,
                )
            return users, notes
        finally:
            await conn.close()

    async def reads():
        conn = await asyncpg.connect(**_plain(url))
        try:
            return {(r["admin_user_id"], r["notification_id"]) for r in await conn.fetch("SELECT * FROM admin_notification_reads")}
        finally:
            await conn.close()

    async def table_exists():
        conn = await asyncpg.connect(**_plain(url))
        try:
            return await conn.fetchval("SELECT to_regclass('public.admin_notification_reads') IS NOT NULL")
        finally:
            await conn.close()

    asyncio.run(create())
    try:
        _alembic(url, "upgrade", PREVIOUS)
        users, notes = asyncio.run(seed())
        _alembic(url, "upgrade", THIS)

        got = asyncio.run(reads())
        history = [notes[k] for k in ("published", "manual_draft", "archived", "rejected")]
        assert got == {(users[a], n) for a in ("a", "b") for n in history}
        # Inactive admins, staff and customers get nothing; the pending draft
        # is unread for every admin.
        assert not any(uid in (users["gone"], users["staff"], users["cust"]) for uid, _ in got)
        assert not any(n == notes["pending"] for _, n in got)

        _alembic(url, "downgrade", PREVIOUS)
        assert asyncio.run(table_exists()) is False
        # And up again: the migration runs twice without trouble.
        _alembic(url, "upgrade", THIS)
        assert asyncio.run(table_exists()) is True
    finally:
        asyncio.run(drop())
