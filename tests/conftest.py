"""Shared fixtures for integration tests.

Tests run against their own PostgreSQL database (``<dev db>_test``, or
TEST_DATABASE_URL), rebuilt from the Alembic migrations at the start of every
session. They never touch the dev/prod database.

Each test gets a fresh engine + session to avoid asyncio event loop conflicts.
"""

import asyncio
from contextlib import contextmanager
import os
import subprocess
import sys
import uuid
from decimal import Decimal
from pathlib import Path

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from app.core.config import settings

# ── Point everything at the test database BEFORE anything creates an engine ──
_DEV_URL = make_url(settings.DATABASE_URL)
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL") or _DEV_URL.set(
    database=f"{_DEV_URL.database}_test"
).render_as_string(hide_password=False)
if make_url(TEST_DATABASE_URL).database == _DEV_URL.database:
    raise RuntimeError("TEST_DATABASE_URL must not point at the dev/prod database")
settings.DATABASE_URL = TEST_DATABASE_URL
# Card checkout needs the gateway configured; these are dummies, and nothing in
# the suite reaches PayTR (its HTTP call is replaced where it is exercised).
settings.PAYTR_MERCHANT_ID = "100000"
settings.PAYTR_MERCHANT_KEY = "test-merchant-key"
settings.PAYTR_MERCHANT_SALT = "test-merchant-salt"
settings.PAYTR_TEST_MODE = True
# Never Yurtiçi's real accounts, whatever .env holds: the suite runs as an
# unconfigured shop, and the tests that ship through the web service use a
# stand-in provider (tests/test_shipping.py).
for _name in (
    "YURTICI_MUSTERI_KODU", "YURTICI_API_USER_GO", "YURTICI_API_PASS_GO", "YURTICI_API_USER_AO",
    "YURTICI_API_PASS_AO", "YURTICI_API_USER", "YURTICI_API_PASSWORD", "YURTICI_CUSTOMER_CODE",
):
    setattr(settings, _name, "")
settings.YURTICI_TEST_MODE = True
# Never Anthropic's real API either: without a key auto-translation is off, and
# the tests that turn it on answer for Claude themselves (no_claude_calls below).
settings.ANTHROPIC_API_KEY = None

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402

from app.api.deps import get_session_factory  # noqa: E402
from app.core.database import get_db  # noqa: E402
from app.core.security import create_access_token  # noqa: E402
from app.main import app  # noqa: E402
from app.models.catalog import (  # noqa: E402
    Inventory,
    Product,
    ProductVariant,
    VariantPrice,
    WarehouseType,
)
from app.models.user import CustomerSegment, SegmentType, User, UserRole  # noqa: E402

BACKEND_DIR = Path(__file__).resolve().parents[1]

# A valid delivery address for checkout calls (required to place an order).
# What every order has to carry: the two agreements (an order is a contract, and
# the engine refuses one that was not accepted) and the pre-contract form. Price
# previews need none of them.
CONSENTS = {"distance_sales_accepted": True, "terms_accepted": True, "preliminary_info_accepted": True}

ADDRESS = {
    "full_name": "Test Müşteri",
    "phone": "0532 000 00 00",
    "city": "Ankara",
    "district": "Çankaya",
    "line": "Atatürk Bulvarı No: 1",
}
SEGMENTS = (
    (SegmentType.RETAIL, "Perakende"),
    (SegmentType.CAFE, "Kafe"),
    (SegmentType.WHOLESALE, "Toptan"),
    (SegmentType.DEALER, "Bayi"),
)


async def _recreate_test_database() -> None:
    url = make_url(TEST_DATABASE_URL)
    admin = await asyncpg.connect(
        user=url.username, password=url.password, host=url.host, port=url.port or 5432, database="postgres"
    )
    try:
        # Identifier comes from our own config, not user input; quote it anyway.
        name = url.database.replace('"', '""')
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()


async def _seed_segments() -> None:
    engine = create_async_engine(TEST_DATABASE_URL)
    async with async_sessionmaker(engine)() as session:
        for code, label in SEGMENTS:
            session.add(CustomerSegment(code=code, label=label))
        await session.commit()
    await engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def test_database():
    """Fresh schema every session: drop/create the test DB, migrate, seed segments."""
    asyncio.run(_recreate_test_database())
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND_DIR,
        env={**os.environ, "DATABASE_URL": TEST_DATABASE_URL},
        check=True,
        capture_output=True,
    )
    asyncio.run(_seed_segments())
    yield

# ---------------------------------------------------------------------------
# Fresh engine + session per test (avoids event-loop contamination)
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def fresh_login_limit():
    """Failed logins and sign-ups are counted in-process: no test inherits another's."""
    from app.api.v1 import auth as auth_api

    auth_api._failures.clear()
    auth_api._sign_ups.clear()
    yield
    auth_api._failures.clear()
    auth_api._sign_ups.clear()


@pytest.fixture(autouse=True)
def no_rates_snapshot(monkeypatch):
    """The stored TCMB bulletin belongs to the exchange-rate tests, which point
    it at their own database. Anywhere else a rate lookup would open the app's
    global engine inside the test's event loop and leave a broken connection
    behind for a later test; here it simply finds no store."""
    from app.services import exchange_rates

    def no_store():
        raise RuntimeError("no rates snapshot store in this test")

    monkeypatch.setattr(exchange_rates, "_sessions", no_store)


@pytest.fixture(autouse=True)
def no_indexnow_pings(monkeypatch):
    """No test announces pages to IndexNow, whatever .env holds; the IndexNow
    tests turn it on with a key and a stand-in `send` (tests/test_indexnow.py)."""
    monkeypatch.setattr(settings, "INDEXNOW_KEY", None)


@pytest.fixture(autouse=True)
def no_storefront_refresh(monkeypatch):
    """No test calls the storefront's /api/revalidate, whatever .env holds; the
    tests of the batching turn it on with a stand-in (tests/test_storefront_cache.py)."""
    from app.services import storefront_cache

    monkeypatch.setattr(settings, "STOREFRONT_REVALIDATE_URL", None)
    storefront_cache._first = storefront_cache._last = None


@pytest.fixture(autouse=True)
def no_claude_calls(monkeypatch):
    """No test reaches Anthropic's API, whatever .env holds. A test that turns
    auto-translation on replaces `auto_translate.complete` itself (see
    tests/test_auto_translate.py); one that forgets fails here, even though the
    background task that made the call swallows the error."""
    from app.services import auto_translate

    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", None)
    calls: list[str] = []

    async def refuse(system, prompt, tool):
        calls.append(tool["name"])
        raise RuntimeError("a real Claude call in a test: replace auto_translate.complete")

    monkeypatch.setattr(auto_translate, "complete", refuse)
    yield
    if calls:
        pytest.fail(f"{len(calls)} real Claude call(s) attempted in this test")


@pytest.fixture
async def db_session():
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    # A stock write may have started "Gelince Haber Ver" sends on this engine.
    from app.services import stock_alerts

    await stock_alerts.drain()
    await engine.dispose()


@pytest.fixture(autouse=True)
def paytr_status(monkeypatch):
    """PayTR's status query (the bank's approval code), never asked for real:
    what it answers per merchant_oid; a test adds its own."""
    from app.api.v1 import payments

    answers: dict[str, dict] = {}

    async def fake(creds, oid):
        return answers.get(oid, {"status": "error", "err_no": "004"})

    monkeypatch.setattr(payments, "query_status", fake)
    return answers


@pytest.fixture
async def client(db_session: AsyncSession):
    async def _override():
        yield db_session

    app.dependency_overrides[get_db] = _override
    # Work that runs once the response is out (an order's SMS, a campaign)
    # opens its sessions on the test database too.
    factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    app.dependency_overrides[get_session_factory] = lambda: factory
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


@pytest.fixture
async def segments(db_session: AsyncSession) -> dict[SegmentType, CustomerSegment]:
    result = await db_session.execute(select(CustomerSegment))
    return {seg.code: seg for seg in result.scalars().all()}


@pytest.fixture
async def admin_user(
    db_session: AsyncSession,
    segments: dict[SegmentType, CustomerSegment],
) -> User:
    user = User(
        email=f"admin-{uuid.uuid4().hex[:8]}@test.com",
        hashed_password="not-a-real-hash",
        role=UserRole.SUPER_ADMIN,
        segment_id=segments[SegmentType.RETAIL].id,
        is_active=True,
        is_verified=True,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest.fixture
async def customer_user(
    db_session: AsyncSession,
    segments: dict[SegmentType, CustomerSegment],
) -> User:
    user = User(
        email=f"customer-{uuid.uuid4().hex[:8]}@test.com",
        hashed_password="not-a-real-hash",
        role=UserRole.CUSTOMER,
        segment_id=segments[SegmentType.RETAIL].id,
        is_active=True,
        is_verified=True,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


def make_token(user: User) -> str:
    return create_access_token({"sub": str(user.id), "role": user.role})


def auth_header(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_token(user)}"}


# ---------------------------------------------------------------------------
# Catalog seed
# ---------------------------------------------------------------------------


@pytest.fixture
async def catalog(
    db_session: AsyncSession,
    segments: dict[SegmentType, CustomerSegment],
):
    retail_id = segments[SegmentType.RETAIL].id
    suffix = uuid.uuid4().hex[:6]

    prod = Product(base_code=f"NRM-{suffix}", name="Normal Nargile", tags=[])
    db_session.add(prod)
    await db_session.flush()

    normal_v = ProductVariant(product_id=prod.id, sku=f"NRM-{suffix}")
    db_session.add(normal_v)
    await db_session.flush()

    db_session.add(VariantPrice(
        variant_id=normal_v.id, segment_id=retail_id, currency="TRY",
        price_excl_tax=Decimal("4237.29"), price_incl_tax=Decimal("5000.00"),
        vat_rate=Decimal("18.00"),
    ))
    db_session.add(Inventory(
        variant_id=normal_v.id,
        warehouse_type=WarehouseType.RETAIL_STOCK, quantity=500,
    ))

    # Coal, with the retired "Sepet Kuralı" column still on (as on production):
    # since 2026-12-07 no cargo rule reads it.
    heavy_prod = Product(
        base_code=f"HVY-{suffix}", name="Odun Komuru", tags=["HEAVY_CARGO"], is_cart_rule_applied=True
    )
    db_session.add(heavy_prod)
    await db_session.flush()

    heavy_v = ProductVariant(product_id=heavy_prod.id, sku=f"HVY-{suffix}")
    db_session.add(heavy_v)
    await db_session.flush()

    db_session.add(VariantPrice(
        variant_id=heavy_v.id, segment_id=retail_id, currency="TRY",
        price_excl_tax=Decimal("847.46"), price_incl_tax=Decimal("1000.00"),
        vat_rate=Decimal("18.00"),
    ))
    db_session.add(Inventory(
        variant_id=heavy_v.id,
        warehouse_type=WarehouseType.RETAIL_STOCK, quantity=500,
    ))

    await db_session.commit()
    return normal_v, heavy_v


@contextmanager
def own_sessions(db_session: AsyncSession):
    """Every request on its own session and connection, as in production, for
    requests that run at the same time (`client` shares the test's one)."""
    shared = app.dependency_overrides[get_db]
    factory = async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False)

    async def _own():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _own
    try:
        yield
    finally:
        app.dependency_overrides[get_db] = shared
