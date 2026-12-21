"""The panel's "Bildirimler": what each admin has read, kept per admin.

The notifications are the team's (one approval queue, one list), but the
"okundu" on them is each admin's own (`admin_notification_reads`, one row per
admin and notification). Admin A opening one, or pressing "Tümünü okundu
işaretle", writes rows for Admin A only: Admin B's badge and the "Okunmadı"
highlight on B's screen do not move. A notification that just arrived has no
row for anyone, so it is unread for every admin.

Which notifications can be unread for an admin at all — their inbox (`_inbox`):

- written after the admin's account was (a new admin does not start with the
  whole history piled on them);
- written within the last `INBOX_DAYS` (an account promoted from outside the
  panel, or an admin back from a long break, is never buried either);
- not written by the admin themself (one's own is read by definition).

Anything outside the inbox reads as read. Acting on one (approve, edit,
archive, turn down) marks it read for whoever acted.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.customer_notification import AdminNotificationRead, CustomerNotification
from app.models.user import User, UserRole

#: How far back an admin's unread reaches.
INBOX_DAYS = 30
ADMIN_ROLES = (UserRole.SUPER_ADMIN, UserRole.ADMIN)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def is_admin(user: User) -> bool:
    return UserRole(user.role) in ADMIN_ROLES


def _inbox(admin: User, now: datetime | None = None):
    """The notifications that may be unread for `admin` (see the module's note)."""
    N = CustomerNotification
    clauses = [
        N.created_at > (now or _now()) - timedelta(days=INBOX_DAYS),
        or_(N.created_by.is_(None), N.created_by != admin.id),
    ]
    if admin.created_at is not None:
        clauses.append(N.created_at >= admin.created_at)
    return and_(*clauses)


def _not_read_by(admin_id: uuid.UUID):
    R = AdminNotificationRead
    return ~exists(
        select(R.id).where(R.admin_user_id == admin_id, R.notification_id == CustomerNotification.id)
    )


async def unread_count(db: AsyncSession, admin: User) -> int:
    """The panel menu's "Bildirimler" badge, for this admin alone."""
    return (
        await db.scalar(
            select(func.count(CustomerNotification.id)).where(_inbox(admin), _not_read_by(admin.id))
        )
        or 0
    )


async def read_state(db: AsyncSession, admin: User, ids: Iterable[int]) -> dict[int, datetime | None]:
    """For each id: when this admin read it, or None while it is unread for them.

    Read without a row (outside the inbox) answers the notification's own
    `created_at`, so the caller only has to ask `is not None`.
    """
    ids = list(ids)
    if not ids:
        return {}
    N = CustomerNotification
    R = AdminNotificationRead
    rows = await db.execute(
        select(N.id, R.read_at, _inbox(admin).label("in_inbox"), N.created_at)
        .outerjoin(R, and_(R.notification_id == N.id, R.admin_user_id == admin.id))
        .where(N.id.in_(ids))
    )
    return {nid: read_at or (None if in_inbox else created) for nid, read_at, in_inbox, created in rows.all()}


async def mark_read(db: AsyncSession, admin: User, ids: Iterable[int]) -> None:
    """Rows for this admin only; ids that are gone are skipped. The caller commits."""
    ids = list(dict.fromkeys(ids))
    if not ids:
        return
    existing = (await db.scalars(select(CustomerNotification.id).where(CustomerNotification.id.in_(ids)))).all()
    if existing:
        await db.execute(
            pg_insert(AdminNotificationRead)
            .values([{"notification_id": i, "admin_user_id": admin.id} for i in existing])
            .on_conflict_do_nothing(constraint="uq_admin_notification_reads_pair")
        )


async def mark_unread(db: AsyncSession, admin: User, notification_id: int) -> None:
    """Back to "Okunmadı" for this admin only. The caller commits."""
    await db.execute(
        delete(AdminNotificationRead).where(
            AdminNotificationRead.admin_user_id == admin.id,
            AdminNotificationRead.notification_id == notification_id,
        )
    )


async def mark_all_read(db: AsyncSession, admin: User) -> int:
    """Everything unread in this admin's inbox, read for them alone. The caller commits."""
    ids = (
        await db.scalars(select(CustomerNotification.id).where(_inbox(admin), _not_read_by(admin.id)))
    ).all()
    await mark_read(db, admin, ids)
    return len(ids)


async def start_clean(db: AsyncSession, user: User) -> int:
    """An account that has just joined the admins (a role change in "Ekip"):
    whatever is already there starts read for them. The caller commits."""
    return await mark_all_read(db, user)
