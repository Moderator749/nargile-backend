"""Toptan Satış başvuruları.

Public: POST /wholesale-applications, the /toptan-satis page's form. Guarded
by a hidden honeypot field (a filled one is answered as a success and stored
nowhere), a per-address rate limit and the schema's checks.

Admin: GET /admin/wholesale-applications (list, by status), GET …/{id} and
PATCH …/{id} (status Yeni / İnceleniyor / Onaylandı / Reddedildi and the
admin's note).
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import get_current_admin_user, get_session_factory
from app.api.v1.payments import client_ip
from app.core.database import get_db
from app.models.user import User
from app.models.wholesale import NEW, STATUSES, WholesaleApplication
from app.schemas.wholesale import (
    WholesaleApplicationAck,
    WholesaleApplicationCreate,
    WholesaleApplicationPage,
    WholesaleApplicationRead,
    WholesaleApplicationUpdate,
)
from app.services import wholesale

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/wholesale-applications", tags=["wholesale"])
admin_router = APIRouter(prefix="/admin/wholesale-applications", tags=["admin-wholesale"])

#: Applications per address in RATE_WINDOW seconds: a business sends one, a script many.
RATE_LIMIT = 5
RATE_WINDOW = 3600.0
_recent: dict[str, deque[float]] = defaultdict(deque)
TOO_MANY = "Çok fazla başvuru gönderildi. Lütfen daha sonra tekrar deneyin veya bizi telefonla arayın."


def _limited(address: str) -> bool:
    now = time.monotonic()
    hits = _recent[address]
    while hits and now - hits[0] > RATE_WINDOW:
        hits.popleft()
    if len(hits) >= RATE_LIMIT:
        return True
    hits.append(now)
    return False


@router.post("", response_model=WholesaleApplicationAck, status_code=status.HTTP_201_CREATED)
async def apply(
    payload: WholesaleApplicationCreate,
    request: Request,
    background: BackgroundTasks,
    sessions: async_sessionmaker = Depends(get_session_factory),
    db: AsyncSession = Depends(get_db),
):
    if _limited(client_ip(request) or "?"):
        raise HTTPException(status_code=429, detail=TOO_MANY)
    if payload.website:
        # A bot filled the field no person sees: the same answer, nothing kept.
        logger.info("Wholesale application honeypot hit from %s", client_ip(request) or "?")
        return WholesaleApplicationAck()
    try:
        application = await wholesale.create(db, payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await db.commit()
    background.add_task(wholesale.notify, sessions, application.id)
    return WholesaleApplicationAck()


async def _read(db: AsyncSession, row: WholesaleApplication) -> WholesaleApplicationRead:
    by = (
        (await db.execute(select(User.full_name, User.email).where(User.id == row.updated_by))).first()
        if row.updated_by
        else None
    )
    return WholesaleApplicationRead.model_validate(
        {
            **{c.key: getattr(row, c.key) for c in WholesaleApplication.__table__.columns},
            "updated_by_name": (by.full_name or by.email) if by else None,
        }
    )


@admin_router.get("", response_model=WholesaleApplicationPage)
async def list_applications(
    status_: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    if status_ is not None and status_ not in STATUSES:
        raise HTTPException(status_code=422, detail="Bilinmeyen durum")
    where = [WholesaleApplication.status == status_] if status_ else []
    total = await db.scalar(select(func.count()).select_from(WholesaleApplication).where(*where)) or 0
    new_count = await db.scalar(
        select(func.count()).select_from(WholesaleApplication).where(WholesaleApplication.status == NEW)
    ) or 0
    rows = await db.scalars(
        select(WholesaleApplication)
        .where(*where)
        .order_by(WholesaleApplication.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return WholesaleApplicationPage(items=[await _read(db, r) for r in rows], total=total, new_count=new_count)


async def _get(db: AsyncSession, application_id: uuid.UUID) -> WholesaleApplication:
    row = await db.get(WholesaleApplication, application_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Başvuru bulunamadı")
    return row


@admin_router.get("/{application_id}", response_model=WholesaleApplicationRead)
async def get_application(
    application_id: uuid.UUID, _admin: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)
):
    return await _read(db, await _get(db, application_id))


@admin_router.patch("/{application_id}", response_model=WholesaleApplicationRead)
async def update_application(
    application_id: uuid.UUID,
    payload: WholesaleApplicationUpdate,
    admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    row = await _get(db, application_id)
    if "status" in payload.model_fields_set and payload.status:
        row.status = payload.status
    if "admin_note" in payload.model_fields_set:
        row.admin_note = payload.admin_note or None
    row.updated_by = admin.id
    row.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(row)
    return await _read(db, row)
