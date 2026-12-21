"""Migration b8e2f4a6c193 ("Ödeme başarısız" and "Cari Ödemeler" seen per admin),
up, down and up again, on a database of its own: what the shared stamps said
was seen is seen by every active admin, what was new stays new for all of
them, and the shared stamps themselves are left as they were.

The badges' behaviour with two admins is tested beside the rest of each
badge: tests/test_paytr.py and tests/test_cari_payments.py.
"""

import asyncio
import uuid

import asyncpg
from sqlalchemy.engine import make_url

from app.core.config import settings
from tests.test_admin_notification_reads import _alembic, _plain, _server

PREVIOUS = "a4d9c2f7e815"
THIS = "b8e2f4a6c193"


def test_migration_backfills_from_the_shared_stamps_and_downgrades():
    url = make_url(settings.DATABASE_URL)
    url = url.set(database=f"{url.database}_seen_{uuid.uuid4().hex[:6]}").render_as_string(hide_password=False)
    name = make_url(url).database

    async def server(sql: str):
        conn = await _server(url)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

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
            orders = {}
            for key, status, seen in (
                ("failed_seen", "PAYMENT_FAILED", True),
                ("failed_new", "PAYMENT_FAILED", False),
                ("paid_stamped", "APPROVED", True),  # a stamp left on an order that moved on
            ):
                orders[key] = uuid.uuid4()
                await conn.execute(
                    "INSERT INTO orders (id, order_number, user_id, total_amount, shipping_cost, discount_amount, "
                    "payment_method, status, created_at, updated_at, cancelled_at, payment_failed_seen_at) "
                    "VALUES ($1, $2, $3, 100, 0, 0, 'CREDIT_CARD', $4, now() - interval '3 days', now(), "
                    "now() - interval '2 days', CASE WHEN $5 THEN now() - interval '1 day' END)",
                    orders[key], f"NM-{uuid.uuid4().hex[:8]}", users["cust"], status, seen,
                )
            cari = {}
            for key, status, seen in (
                ("paid_seen", "paid", True),
                ("paid_new", "paid", False),
                ("failed_seen", "failed", True),
                ("pending", "pending", False),
            ):
                cari[key] = uuid.uuid4()
                await conn.execute(
                    "INSERT INTO cari_payments (id, reference_code, user_id, segment_code, amount, status, merchant_oid, "
                    "created_at, completed_at, admin_seen_at) VALUES ($1, $2, $3, 'WHOLESALE', 100, $4, $5, "
                    "now() - interval '2 days', now() - interval '2 days', CASE WHEN $6 THEN now() - interval '1 day' END)",
                    cari[key], f"CARI-{uuid.uuid4().hex[:10]}", users["cust"], status, uuid.uuid4().hex, seen,
                )
            return users, orders, cari
        finally:
            await conn.close()

    async def fetch(sql: str):
        conn = await asyncpg.connect(**_plain(url))
        try:
            return await conn.fetch(sql)
        finally:
            await conn.close()

    asyncio.run(server(f'CREATE DATABASE "{name}"'))
    try:
        _alembic(url, "upgrade", PREVIOUS)
        users, orders, cari = asyncio.run(seed())
        stamps_before = asyncio.run(fetch("SELECT id, payment_failed_seen_at FROM orders ORDER BY id"))
        _alembic(url, "upgrade", THIS)

        failed = {(r["admin_user_id"], r["order_id"]) for r in asyncio.run(fetch("SELECT * FROM admin_failed_payment_seen"))}
        assert failed == {(users[a], orders["failed_seen"]) for a in ("a", "b")}
        paid = {(r["admin_user_id"], r["cari_payment_id"]) for r in asyncio.run(fetch("SELECT * FROM admin_cari_payment_seen"))}
        assert paid == {(users[a], cari[k]) for a in ("a", "b") for k in ("paid_seen", "failed_seen")}
        # Seen at the time the shared stamp says.
        row = asyncio.run(fetch("SELECT s.seen_at, o.payment_failed_seen_at FROM admin_failed_payment_seen s JOIN orders o ON o.id = s.order_id"))
        assert all(r["seen_at"] == r["payment_failed_seen_at"] for r in row)
        # The shared stamps are untouched.
        assert asyncio.run(fetch("SELECT id, payment_failed_seen_at FROM orders ORDER BY id")) == stamps_before

        _alembic(url, "downgrade", PREVIOUS)
        gone = asyncio.run(fetch(
            "SELECT to_regclass('public.admin_failed_payment_seen') IS NULL AND to_regclass('public.admin_cari_payment_seen') IS NULL AS gone"
        ))
        assert gone[0]["gone"] is True
        assert asyncio.run(fetch("SELECT id, payment_failed_seen_at FROM orders ORDER BY id")) == stamps_before
        _alembic(url, "upgrade", THIS)
        assert len(asyncio.run(fetch("SELECT * FROM admin_failed_payment_seen"))) == 2
    finally:
        asyncio.run(server(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
