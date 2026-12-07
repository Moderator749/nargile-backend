""""Gelince Haber Ver": POST /stock-alerts (app.services.stock_alerts).

Public: a visitor on a sold-out colour asks to hear once that it is back,
by e-mail or mobile, with an explicit consent tick. A second request for the
same colour and contact before it is back answers the same alert (200), so a
double tap or a return visit never makes a second row.
"""

import time
import uuid
from collections import defaultdict, deque
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.payments import client_ip
from app.core.database import get_db
from app.services import stock_alerts

router = APIRouter(prefix="/stock-alerts", tags=["stock-alerts"])

#: Requests per address in RATE_WINDOW seconds: plenty for a shopper, too few for a script.
RATE_LIMIT = 10
RATE_WINDOW = 600.0
_recent: dict[str, deque[float]] = defaultdict(deque)


class StockAlertCreate(BaseModel):
    variant_id: uuid.UUID
    contact: str = Field(min_length=1, max_length=254)
    consent: bool
    locale: Literal["tr", "en", "ar"] = "tr"


class StockAlertRead(BaseModel):
    created: bool
    channel: Literal["email", "sms"]


def _limited(address: str) -> bool:
    now = time.monotonic()
    hits = _recent[address]
    while hits and now - hits[0] > RATE_WINDOW:
        hits.popleft()
    if len(hits) >= RATE_LIMIT:
        return True
    hits.append(now)
    return False


@router.post("", response_model=StockAlertRead)
async def create_stock_alert(payload: StockAlertCreate, request: Request, db: AsyncSession = Depends(get_db)):
    if _limited(client_ip(request) or "?"):
        raise HTTPException(status_code=429, detail="Çok fazla istek. Lütfen biraz sonra tekrar deneyin.")
    try:
        alert, created = await stock_alerts.subscribe(
            db, variant_id=payload.variant_id, contact=payload.contact, consent=payload.consent, locale=payload.locale
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except stock_alerts.AlertError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await db.commit()
    return StockAlertRead(created=created, channel="email" if alert.email else "sms")
