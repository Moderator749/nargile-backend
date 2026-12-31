"""In-site notifications ("Bildirimler"): the customer's list and the panel's.

Customers (`/notifications`): their unread count (the header badge), their
list, marking one or all read — only ever what `customer_notifications._visible`
lets their group see. The panel (`/admin/notifications`): write, approve,
publish, archive, turn down, the automatic triggers' settings, a manual run
of the scan — and each admin's own "okundu" (`admin_notification_reads`):
the list's `is_read`, the menu badge's `unread`, read / unread / read-all
are always the signed-in admin's, never the team's.
"""

from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_account_user, get_current_admin_user
from app.core.database import get_db
from app.models.catalog import Product
from app.models.customer_notification import (
    ARCHIVED,
    DRAFT,
    MANUAL,
    PUBLISHED,
    CustomerNotification,
    CustomerNotificationRead,
)
from app.models.user import User
from app.schemas.customer_notifications import (
    AdminNotification,
    AdminNotificationList,
    AutoSettings,
    BulkIds,
    Counts,
    NotificationList,
    NotificationRead,
    NotificationWrite,
    ScanResult,
    UnreadCount,
)
from app.services import admin_notification_reads as admin_reads
from app.services import customer_notifications as svc

router = APIRouter(prefix="/notifications", tags=["notifications"])
admin = APIRouter(prefix="/admin/notifications", tags=["admin-notifications"])


# ── Customers ─────────────────────────────────────────────────────────────────


@router.get("/unread-count", response_model=UnreadCount)
async def unread_count(user: User = Depends(get_account_user), db: AsyncSession = Depends(get_db)):
    return UnreadCount(unread=await svc.unread_count(db, user))


@router.get("", response_model=NotificationList)
async def my_notifications(user: User = Depends(get_account_user), db: AsyncSession = Depends(get_db)):
    rows = await svc.list_for(db, user)
    items = [NotificationRead.model_validate(n).model_copy(update={"read_at": read_at}) for n, read_at in rows]
    return NotificationList(unread=sum(1 for i in items if i.read_at is None), items=items)


@router.post("/read-all", response_model=UnreadCount)
async def read_all(user: User = Depends(get_account_user), db: AsyncSession = Depends(get_db)):
    await svc.mark_all_read(db, user)
    return UnreadCount(unread=0)


@router.post("/{notification_id:int}/read", response_model=UnreadCount)
async def read_one(notification_id: int, user: User = Depends(get_account_user), db: AsyncSession = Depends(get_db)):
    if not await svc.mark_read(db, user, notification_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bildirim bulunamadı")
    return UnreadCount(unread=await svc.unread_count(db, user))


# ── Panel ─────────────────────────────────────────────────────────────────────


async def _admin_rows(db: AsyncSession, rows: list[CustomerNotification], me: User) -> list[AdminNotification]:
    ids = [n.id for n in rows]
    mine = await admin_reads.read_state(db, me, ids)
    reads = dict(
        (
            await db.execute(
                select(CustomerNotificationRead.notification_id, func.count())
                .where(CustomerNotificationRead.notification_id.in_(ids))
                .group_by(CustomerNotificationRead.notification_id)
            )
        ).all()
    ) if ids else {}
    pids = {n.product_id for n in rows if n.product_id}
    names = dict((await db.execute(select(Product.id, Product.name).where(Product.id.in_(pids)))).all()) if pids else {}
    return [
        AdminNotification.model_validate(n).model_copy(
            update={
                "read_count": reads.get(n.id, 0),
                "product_name": names.get(n.product_id),
                "is_read": mine.get(n.id) is not None,
                "admin_read_at": mine.get(n.id),
            }
        )
        for n in rows
    ]


async def _get(db: AsyncSession, notification_id: int) -> CustomerNotification:
    n = await db.get(CustomerNotification, notification_id)
    if n is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bildirim bulunamadı")
    return n


async def _apply(db: AsyncSession, n: CustomerNotification, body: NotificationWrite) -> None:
    if body.product_id is not None and await db.get(Product, body.product_id) is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Ürün bulunamadı")
    # New Turkish words without new translations: the old ones no longer say the same.
    if body.translations is not None:
        n.translations = body.translations.model_dump(exclude_none=True) or None
    elif (n.title, n.body) != (body.title, body.body):
        n.translations = None
    for field in ("title", "body", "category", "target_groups", "product_id", "cta_label", "old_price", "new_price", "valid_days"):
        setattr(n, field, getattr(body, field))
    # A product without a typed link goes to the product's page.
    n.cta_url = body.cta_url or await svc.product_url(db, body.product_id)
    if n.cta_url and not n.cta_label:
        n.cta_label = svc.PRODUCT_CTA if body.product_id else "İncele"
    if n.status == PUBLISHED and n.published_at is not None:
        n.expires_at = n.published_at + timedelta(days=n.valid_days)


@admin.get("", response_model=AdminNotificationList)
async def admin_list(
    view: Literal["pending", "published", "drafts", "archived", "all"] = "all",
    limit: int = Query(100, ge=1, le=300),
    me: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """`pending`: automatic drafts waiting for approval; `drafts`: the manual
    ones; `published`: live and expired; `archived`: taken down or turned down."""
    N = CustomerNotification
    q = select(N)
    if view == "pending":
        q = q.where(N.status == DRAFT, N.source != MANUAL)
    elif view == "drafts":
        q = q.where(N.status == DRAFT, N.source == MANUAL)
    elif view == "published":
        q = q.where(N.status == PUBLISHED)
    elif view == "archived":
        q = q.where(N.status == ARCHIVED)
    total = await db.scalar(select(func.count()).select_from(q.subquery())) or 0
    order = N.created_at.desc() if view in ("pending", "drafts") else func.coalesce(N.published_at, N.created_at).desc()
    rows = (await db.scalars(q.order_by(order, N.id.desc()).limit(limit))).all()
    return AdminNotificationList(
        items=await _admin_rows(db, list(rows), me), total=total, unread=await admin_reads.unread_count(db, me)
    )


@admin.get("/counts", response_model=Counts)
async def admin_counts(me: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    N = CustomerNotification
    pending = await db.scalar(select(func.count(N.id)).where(N.status == DRAFT, N.source != MANUAL)) or 0
    return Counts(pending=pending, unread=await admin_reads.unread_count(db, me))


@admin.post("/read-all", response_model=UnreadCount)
async def admin_read_all(me: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    """"Tümünü okundu işaretle": for the signed-in admin only."""
    await admin_reads.mark_all_read(db, me)
    await db.commit()
    return UnreadCount(unread=await admin_reads.unread_count(db, me))


@admin.post("/{notification_id:int}/read", response_model=UnreadCount)
async def admin_read_one(
    notification_id: int, me: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)
):
    await _get(db, notification_id)
    await admin_reads.mark_read(db, me, [notification_id])
    await db.commit()
    return UnreadCount(unread=await admin_reads.unread_count(db, me))


@admin.post("/{notification_id:int}/unread", response_model=UnreadCount)
async def admin_unread_one(
    notification_id: int, me: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)
):
    """"Okunmadı işaretle": back on this admin's badge, nobody else's."""
    await _get(db, notification_id)
    await admin_reads.mark_unread(db, me, notification_id)
    await db.commit()
    return UnreadCount(unread=await admin_reads.unread_count(db, me))


@admin.post("", response_model=AdminNotification, status_code=status.HTTP_201_CREATED)
async def admin_create(
    body: NotificationWrite,
    publish: bool = False,
    me: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    n = CustomerNotification(status=DRAFT, source=MANUAL, created_by=me.id)
    await _apply(db, n, body)
    if publish:
        svc.publish(n)
    db.add(n)
    await db.commit()
    await db.refresh(n)
    return (await _admin_rows(db, [n], me))[0]


@admin.put("/{notification_id:int}", response_model=AdminNotification)
async def admin_update(
    notification_id: int,
    body: NotificationWrite,
    publish: bool = False,
    me: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    n = await _get(db, notification_id)
    await _apply(db, n, body)
    if publish and n.status != PUBLISHED:
        svc.publish(n)
    # Whoever edits it has read it; the rest of the team has not.
    await admin_reads.mark_read(db, me, [n.id])
    await db.commit()
    await db.refresh(n)
    return (await _admin_rows(db, [n], me))[0]


@admin.post("/publish", response_model=AdminNotificationList)
async def admin_publish(body: BulkIds, me: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    """"Onayla ve Yayınla": drafts (or archived ones) go live, for their own
    `valid_days` from now. Already live ones are left as they are."""
    rows = (await db.scalars(select(CustomerNotification).where(CustomerNotification.id.in_(body.ids)))).all()
    now = datetime.now(timezone.utc)
    for n in rows:
        if n.status != PUBLISHED:
            svc.publish(n, now)
    await admin_reads.mark_read(db, me, [n.id for n in rows])
    await db.commit()
    return AdminNotificationList(
        items=await _admin_rows(db, list(rows), me), total=len(rows), unread=await admin_reads.unread_count(db, me)
    )


@admin.post("/archive", response_model=AdminNotificationList)
async def admin_archive(body: BulkIds, me: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    """"Yayından kaldır": off every customer's list at once; reads are kept."""
    rows = (await db.scalars(select(CustomerNotification).where(CustomerNotification.id.in_(body.ids)))).all()
    for n in rows:
        n.status = ARCHIVED
    await admin_reads.mark_read(db, me, [n.id for n in rows])
    await db.commit()
    return AdminNotificationList(
        items=await _admin_rows(db, list(rows), me), total=len(rows), unread=await admin_reads.unread_count(db, me)
    )


@admin.post("/reject", response_model=AdminNotificationList)
async def admin_reject(body: BulkIds, me: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    """"Reddet": an automatic draft is archived and marked turned down — it keeps
    its product's 24-hour slot, so the same drop does not come straight back.
    A manual draft is simply deleted."""
    rows = (
        await db.scalars(
            select(CustomerNotification).where(CustomerNotification.id.in_(body.ids), CustomerNotification.status == DRAFT)
        )
    ).all()
    for n in rows:
        if n.source == MANUAL:
            await db.delete(n)
        else:
            n.status = ARCHIVED
            n.rejected = True
    await db.flush()
    await admin_reads.mark_read(db, me, [n.id for n in rows if n.source != MANUAL])
    await db.commit()
    return AdminNotificationList(items=[], total=len(rows), unread=await admin_reads.unread_count(db, me))


@admin.delete("/{notification_id:int}", status_code=status.HTTP_204_NO_CONTENT)
async def admin_delete(notification_id: int, _: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    n = await _get(db, notification_id)
    await db.delete(n)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@admin.get("/settings", response_model=AutoSettings)
async def admin_settings(_: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    return AutoSettings(**await svc.auto_settings(db))


@admin.put("/settings", response_model=AutoSettings)
async def admin_save_settings(body: AutoSettings, me: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    await svc.save_auto_settings(db, body.mode, me.id, new_products=body.new_products)
    await db.commit()
    return AutoSettings(**await svc.auto_settings(db))


@admin.post("/scan", response_model=ScanResult)
async def admin_scan(_: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    """Run the automatic triggers now instead of at the next 5-minute tick."""
    return ScanResult(**await svc.scan(db))
