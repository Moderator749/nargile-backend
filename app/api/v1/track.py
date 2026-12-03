"""The storefront's view beacon: POST /track/view (app.services.page_views).

Sent with navigator.sendBeacon as text/plain — a "simple" request, so no CORS
preflight — whose body is JSON: {"path": "/en/some-slug"}. The answer is
always 204 and says nothing about whether the view counted; a beacon never
waits for it, and a failure here must never reach the shopper.
"""

import json
import logging

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.payments import client_ip
from app.core.database import get_db
from app.services import page_views

log = logging.getLogger(__name__)
router = APIRouter(prefix="/track", tags=["track"])

BODY_MAX = 1024


@router.post("/view", status_code=204, response_class=Response)
async def view(request: Request, db: AsyncSession = Depends(get_db)) -> Response:
    purpose = (request.headers.get("sec-purpose") or request.headers.get("purpose") or "").lower()
    if "prefetch" not in purpose:
        try:
            body = await request.body()
            path = json.loads(body).get("path") if 0 < len(body) <= BODY_MAX else None
            await page_views.record(
                db, path if isinstance(path, str) else None,
                client=client_ip(request), user_agent=request.headers.get("user-agent"),
            )
        except (ValueError, AttributeError):
            pass  # not JSON, or not an object
        except Exception:  # noqa: BLE001 — a tally must never fail the page
            log.exception("page view not recorded")
            await db.rollback()
    return Response(status_code=204)
