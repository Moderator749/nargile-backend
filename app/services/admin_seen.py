"""The "Ödeme başarısız" and "Cari Ödemeler" badges, per admin.

Same rule as the panel's "Bildirimler" (`admin_notification_reads`): what an
admin has seen is a row of their own, so one admin opening a tab or pressing
"Tümünü okundu işaretle" never clears it for another, and something new is
new for every admin.

Which items can be new for an admin at all — their inbox: the item's news
moment (when the card payment failed; when the cari payment's outcome came)
is after the admin's account was made and within the last `INBOX_DAYS`, so a
new or promoted admin does not start with the history piled on them.

- Ödeme başarısız: an order in PAYMENT_FAILED with no row for the admin. A
  new failure of the same order (`forget_failed`) deletes its rows.
- Cari Ödemeler: a paid payment with no row for the admin. Marking marks every
  finished one (paid or failed); a page still open (pending) waits for its
  outcome, as before.

The shared stamps (`orders.payment_failed_seen_at`, `cari_payments.admin_seen_at`)
are still set by the first admin to look, so the data they held keeps its
meaning; nothing reads them for a badge any more. Every write leaves the
commit to the caller.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_seen import AdminCariPaymentSeen, AdminFailedPaymentSeen
from app.models.cari_payment import PAID, PENDING, CariPayment
from app.models.order import Order, OrderStatus
from app.models.user import User
from app.services.admin_notification_reads import INBOX_DAYS


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _inbox(moment, admin: User, now: datetime | None = None) -> list:
    clauses = [moment > (now or _now()) - timedelta(days=INBOX_DAYS)]
    if admin.created_at is not None:
        clauses.append(moment >= admin.created_at)
    return clauses


# ── Ödeme başarısız ───────────────────────────────────────────────────────────

#: When the card payment failed (`_release` stamps cancelled_at).
FAILED_AT = func.coalesce(Order.cancelled_at, Order.created_at)


def _failed_seen_by(admin_id: uuid.UUID):
    S = AdminFailedPaymentSeen
    return exists(select(S.id).where(S.admin_user_id == admin_id, S.order_id == Order.id))


def failed_unseen_where(admin: User, filters: Iterable = ()) -> list:
    """The admin's new failures, under the tab's own filters (İstanbul, kind)."""
    return [Order.status == OrderStatus.PAYMENT_FAILED, *_inbox(FAILED_AT, admin), ~_failed_seen_by(admin.id), *filters]


async def failed_unseen_count(db: AsyncSession, admin: User, filters: Iterable = ()) -> int:
    return await db.scalar(select(func.count()).select_from(Order).where(*failed_unseen_where(admin, filters))) or 0


async def failed_seen_map(db: AsyncSession, admin: User, order_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, bool]:
    """For each failed order among these: whether this admin has seen it (outside
    their inbox counts as seen). Orders in any other status are left out."""
    ids = list(order_ids)
    if not ids:
        return {}
    inbox = and_(*_inbox(FAILED_AT, admin))
    rows = await db.execute(
        select(Order.id, _failed_seen_by(admin.id), inbox).where(
            Order.id.in_(ids), Order.status == OrderStatus.PAYMENT_FAILED
        )
    )
    return {oid: bool(seen) or not in_inbox for oid, seen, in_inbox in rows.all()}


async def mark_failed_seen(db: AsyncSession, admin: User, filters: Iterable = (), *, stamp_shared: bool = True) -> int:
    """This admin's new failures (under the filters) are seen — for them alone."""
    filters = list(filters)
    ids = (await db.scalars(select(Order.id).where(*failed_unseen_where(admin, filters)))).all()
    if ids:
        await db.execute(
            pg_insert(AdminFailedPaymentSeen)
            .values([{"order_id": i, "admin_user_id": admin.id} for i in ids])
            .on_conflict_do_nothing(constraint="uq_admin_failed_payment_seen_pair")
        )
    if not stamp_shared:
        return len(ids)
    # The shared stamp: set by the first admin to look, as it always was.
    await db.execute(
        update(Order)
        .where(Order.status == OrderStatus.PAYMENT_FAILED, Order.payment_failed_seen_at.is_(None), *filters)
        .values(payment_failed_seen_at=_now())
        .execution_options(synchronize_session="fetch")
    )
    return len(ids)


async def forget_failed(db: AsyncSession, order_id: uuid.UUID) -> None:
    """A new failure of this order: news to every admin again."""
    await db.execute(delete(AdminFailedPaymentSeen).where(AdminFailedPaymentSeen.order_id == order_id))


# ── Cari Ödemeler ─────────────────────────────────────────────────────────────

#: When the payment's outcome came (PayTR's notification stamps completed_at).
CARI_AT = func.coalesce(CariPayment.completed_at, CariPayment.created_at)


def _cari_seen_by(admin_id: uuid.UUID):
    S = AdminCariPaymentSeen
    return exists(select(S.id).where(S.admin_user_id == admin_id, S.cari_payment_id == CariPayment.id))


def cari_unseen_where(admin: User) -> list:
    """The badge's question: paid payments this admin has not seen."""
    return [CariPayment.status == PAID, *_inbox(CARI_AT, admin), ~_cari_seen_by(admin.id)]


async def cari_unseen_count(db: AsyncSession, admin: User) -> int:
    return await db.scalar(select(func.count()).select_from(CariPayment).where(*cari_unseen_where(admin))) or 0


async def cari_seen_map(db: AsyncSession, admin: User, payment_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, bool]:
    """For each payment: whether this admin has seen it (outside the inbox counts as seen)."""
    ids = list(payment_ids)
    if not ids:
        return {}
    inbox = and_(*_inbox(CARI_AT, admin))
    rows = await db.execute(select(CariPayment.id, _cari_seen_by(admin.id), inbox).where(CariPayment.id.in_(ids)))
    return {pid: bool(seen) or not in_inbox for pid, seen, in_inbox in rows.all()}


async def mark_cari_seen(db: AsyncSession, admin: User, *, stamp_shared: bool = True) -> int:
    """The tab was opened: every finished payment in this admin's inbox is seen by them."""
    ids = (
        await db.scalars(
            select(CariPayment.id).where(
                CariPayment.status != PENDING, *_inbox(CARI_AT, admin), ~_cari_seen_by(admin.id)
            )
        )
    ).all()
    if ids:
        await db.execute(
            pg_insert(AdminCariPaymentSeen)
            .values([{"cari_payment_id": i, "admin_user_id": admin.id} for i in ids])
            .on_conflict_do_nothing(constraint="uq_admin_cari_payment_seen_pair")
        )
    if not stamp_shared:
        return len(ids)
    await db.execute(
        update(CariPayment)
        .where(CariPayment.admin_seen_at.is_(None), CariPayment.status != PENDING)
        .values(admin_seen_at=_now())
    )
    return len(ids)


async def forget_cari(db: AsyncSession, payment_id: uuid.UUID) -> None:
    """The payment's outcome has come: news to every admin."""
    await db.execute(delete(AdminCariPaymentSeen).where(AdminCariPaymentSeen.cari_payment_id == payment_id))


# ── A new admin ───────────────────────────────────────────────────────────────


async def start_clean(db: AsyncSession, user: User) -> None:
    """An account that has just joined the admins: what is already on both
    badges starts seen for them. Joining is not looking: the shared stamps stay."""
    await mark_failed_seen(db, user, stamp_shared=False)
    await mark_cari_seen(db, user, stamp_shared=False)
