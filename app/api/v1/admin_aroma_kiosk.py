"""Aroma Kiosk tab: the in-store tablet menu's branch × size stock, from the panel.

The kiosk (menu.sultannargile.com) is its own service on the same server with its
own SQLite database. This router is a thin, admin-only proxy to its admin API:
it calls ``AROMA_KIOSK_URL`` (the loopback) with ``Authorization: Bearer
AROMA_KIOSK_TOKEN``; the kiosk accepts that token from the loopback only. The
panel never sees the token, and a panel admin needs no second password.

- ``GET  /admin/aroma-kiosk/status``: is the integration configured, and where the
  kiosk's own panel is.
- ``GET  /admin/aroma-kiosk/catalog``: brands, flavours and their Var/Yok grid.
- ``PUT  /admin/aroma-kiosk/stock/{flavor}/{branch}/{size}``: one switch.
- ``PUT  /admin/aroma-kiosk/stock/{flavor}/{branch}``: a branch's three sizes.
- ``POST /admin/aroma-kiosk/stock/bulk``: many flavours, one branch (one size or all).
- ``PUT  /admin/aroma-kiosk/prices/{flavor}/{size}``: one size's price (₺), one branch or both.
- ``GET  /admin/aroma-kiosk/brand-logo/{name}``: a brand's logo for the admin's price
  catalogue (the kiosk shows logos to its own devices and admins only).
- ``POST /admin/aroma-kiosk/batch``: the panel's "Değişiklikleri Kaydet" — every drafted
  stock switch and price in ONE kiosk transaction (all or nothing).
- ``POST /admin/aroma-kiosk/prices/bulk``: brand pricing — a brand's (or the listed)
  flavours get a 25/50/250 GR price at once; an omitted size is left alone.
- ``POST /admin/aroma-kiosk/sso-url``: a one-time link into the kiosk's own panel
  (/yonetim) with no second password. Signed with a key derived from
  ``AROMA_KIOSK_TOKEN`` (HMAC-SHA256 over ``v1\\n<user>\\n<ts>\\n<nonce>``); the
  kiosk accepts it for 60 seconds and only once (the nonce is recorded).

"Tedarik Listesi" — supply lists in whole boxes, with no price anywhere:

- ``GET  /admin/aroma-kiosk/supply``: channels (which brands are ordered together), drafts.
- ``PUT  /admin/aroma-kiosk/supply/channels``: names, order and brands of every channel.
- ``PUT  /admin/aroma-kiosk/supply/drafts/{channel}``: a channel's one draft.
- ``POST /admin/aroma-kiosk/supply/orders``: number a list (``TDR-…``) and close it.
- ``GET  /admin/aroma-kiosk/supply/orders`` and ``…/orders/{id}``: past lists.
"""

import hashlib
import hmac
import secrets
import time
from typing import Annotated, Any, Literal
from urllib.parse import urlencode

import httpx
import re
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import get_current_admin_user
from app.core.config import settings
from app.models.user import User

router = APIRouter(
    prefix="/admin/aroma-kiosk",
    tags=["admin-aroma-kiosk"],
    dependencies=[Depends(get_current_admin_user)],
)

Branch = Literal["bahcelievler", "esenyurt"]
SIZES = (25, 50, 250)
TIMEOUT = httpx.Timeout(10.0, connect=3.0)

#: Tests swap this for an ``httpx.MockTransport``.
transport: httpx.AsyncBaseTransport | None = None


def _configured() -> bool:
    return bool(settings.AROMA_KIOSK_URL and settings.AROMA_KIOSK_TOKEN)


async def _call(method: str, path: str, json: Any = None) -> Any:
    if not _configured():
        raise HTTPException(status_code=503, detail="Aroma Kiosk entegrasyonu kapalı (AROMA_KIOSK_URL / AROMA_KIOSK_TOKEN).")
    base = settings.AROMA_KIOSK_URL.rstrip("/")
    try:
        async with httpx.AsyncClient(transport=transport, timeout=TIMEOUT) as client:
            r = await client.request(
                method, f"{base}/api/admin{path}", json=json,
                headers={"Authorization": f"Bearer {settings.AROMA_KIOSK_TOKEN}"},
            )
    except httpx.HTTPError:
        raise HTTPException(status_code=503, detail="Aroma Kiosk servisine ulaşılamadı.")
    if r.status_code == 401:
        # The token is ours, not the admin's: never let it look like the admin's session ended.
        raise HTTPException(status_code=502, detail="Aroma Kiosk anahtarı kabul edilmedi (AROMA_KIOSK_TOKEN).")
    if r.status_code >= 500:
        raise HTTPException(status_code=502, detail="Aroma Kiosk servisi hata verdi.")
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        raise HTTPException(status_code=r.status_code, detail=detail)
    return r.json()


class KioskStatus(BaseModel):
    configured: bool
    panel_url: str


@router.get("/status", response_model=KioskStatus)
async def status() -> KioskStatus:
    return KioskStatus(configured=_configured(), panel_url=settings.AROMA_KIOSK_PANEL_URL)


@router.get("/catalog")
async def catalog() -> Any:
    return await _call("GET", "/catalog")


class StockIn(BaseModel):
    in_stock: bool


def _check_size(size: int) -> None:
    if size not in SIZES:
        raise HTTPException(status_code=422, detail="Gramaj 25, 50 ya da 250 olmalı.")


@router.put("/stock/{flavor_id}/{branch}/{size}")
async def set_size(flavor_id: int, branch: Branch, size: int, body: StockIn) -> Any:
    _check_size(size)
    return await _call("PUT", f"/stock/{flavor_id}/{branch}/{size}", {"in_stock": body.in_stock})


@router.put("/stock/{flavor_id}/{branch}")
async def set_branch(flavor_id: int, branch: Branch, body: StockIn) -> Any:
    return await _call("PUT", f"/stock/{flavor_id}/{branch}", {"in_stock": body.in_stock})


class BulkIn(BaseModel):
    branch: Branch
    in_stock: bool
    size: int | None = None
    brand_id: int | None = None
    flavor_ids: list[int] | None = Field(default=None, max_length=2000)


@router.post("/stock/bulk")
async def bulk(body: BulkIn) -> Any:
    if body.size is not None:
        _check_size(body.size)
    if body.brand_id is None and body.flavor_ids is None:
        raise HTTPException(status_code=422, detail="brand_id ya da flavor_ids gerekli.")
    return await _call("POST", "/stock/bulk", body.model_dump(exclude_none=True))


# ── Prices (₺ per branch × size; the kiosk stores kuruş) ─────────────────────

PRICE_MAX = 1_000_000


class PriceIn(BaseModel):
    price: float | None = Field(default=None, ge=0, le=PRICE_MAX)   # None / 0 = no price ("—")
    branch: Branch | None = None                                     # None = both branches


@router.put("/prices/{flavor_id}/{size}")
async def set_price(flavor_id: int, size: int, body: PriceIn) -> Any:
    _check_size(size)
    return await _call("PUT", f"/prices/{flavor_id}/{size}", body.model_dump())


class BulkPriceIn(BaseModel):
    prices: dict[Literal["25", "50", "250"], float | None] = Field(min_length=1)
    branch: Branch | None = None
    brand_id: int | None = None
    flavor_ids: list[int] | None = Field(default=None, max_length=2000)


@router.post("/prices/bulk")
async def bulk_price(body: BulkPriceIn) -> Any:
    for p in body.prices.values():
        if p is not None and not (0 <= p <= PRICE_MAX):
            raise HTTPException(status_code=422, detail="Fiyat 0 ile 1.000.000 ₺ arasında olmalı.")
    if body.brand_id is None and body.flavor_ids is None:
        raise HTTPException(status_code=422, detail="brand_id ya da flavor_ids gerekli.")
    payload = body.model_dump(exclude_none=True)
    payload["prices"] = body.prices                 # null = clear that size: keep it
    payload["branch"] = body.branch
    return await _call("POST", "/prices/bulk", payload)


# ── Brand logos for the price catalogue ─────────────────────────────────────

LOGO_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.(png|jpe?g|webp|svg)$")


@router.get("/brand-logo/{name}")
async def brand_logo(name: str) -> Response:
    """The kiosk's /media/brands/<name>, fetched with the service token (loopback). The
    browser reads it as a blob through the admin's own session, never from the kiosk."""
    if not LOGO_NAME.match(name) or ".." in name:
        raise HTTPException(status_code=404, detail="Logo bulunamadı.")
    if not _configured():
        raise HTTPException(status_code=503, detail="Aroma Kiosk entegrasyonu kapalı (AROMA_KIOSK_URL / AROMA_KIOSK_TOKEN).")
    try:
        async with httpx.AsyncClient(transport=transport, timeout=TIMEOUT) as client:
            r = await client.get(f"{settings.AROMA_KIOSK_URL.rstrip('/')}/media/brands/{name}",
                                 headers={"Authorization": f"Bearer {settings.AROMA_KIOSK_TOKEN}"})
    except httpx.HTTPError:
        raise HTTPException(status_code=503, detail="Aroma Kiosk servisine ulaşılamadı.")
    if r.status_code != 200:
        raise HTTPException(status_code=404, detail="Logo bulunamadı.")
    media = r.headers.get("content-type", "application/octet-stream").split(";")[0]
    if not media.startswith("image/"):
        raise HTTPException(status_code=404, detail="Logo bulunamadı.")
    # An SVG is served as an attachment-free image with no script: CSP keeps it inert in a tab.
    return Response(content=r.content, media_type=media,
                    headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff",
                             "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})


# ── Draft save: stock + prices in one kiosk transaction ─────────────────────

Size = Literal[25, 50, 250]


class BatchStock(BaseModel):
    flavor_id: int
    branch: Branch
    size: Size
    in_stock: bool


class BatchPrice(BaseModel):
    flavor_id: int
    branch: Branch
    size: Size
    price: float | None = Field(default=None, ge=0, le=PRICE_MAX)


class BatchTier(BaseModel):
    """Toptan / Kafe price (VAT included, the same at both branches). Perakende is the branch price."""

    flavor_id: int
    tier: Literal["WHOLESALE", "CAFE"]
    size: Size
    price: float | None = Field(default=None, ge=0, le=PRICE_MAX)


class TobaccoRule(BaseModel):
    """A "Tütün Fiyat Cetveli" row: the pricing worksheet's chain (cost → +Toptan% → +Kafe% → +Perakende%)."""

    cost: Decimal = Field(gt=0, le=PRICE_MAX, decimal_places=4)
    vat_mode: Literal["EXCL", "INCL"] = "EXCL"
    vat_rate: Literal[0, 1, 10, 20] = 20
    wholesale_pct: Decimal = Field(default=Decimal(0), gt=-100, le=10000, decimal_places=2)
    cafe_pct: Decimal = Field(default=Decimal(0), gt=-100, le=10000, decimal_places=2)
    retail_pct: Decimal = Field(default=Decimal(0), gt=-100, le=10000, decimal_places=2)
    # A hand-typed final price for a tier (VAT included); None = the calculated one. Never feeds the chain.
    wholesale_price: Decimal | None = Field(default=None, gt=0, le=PRICE_MAX, decimal_places=2)
    cafe_price: Decimal | None = Field(default=None, gt=0, le=PRICE_MAX, decimal_places=2)
    retail_price: Decimal | None = Field(default=None, gt=0, le=PRICE_MAX, decimal_places=2)


class BatchRule(BaseModel):
    brand_id: int
    size: Size
    rule: TobaccoRule | None = None        # None = delete the rule


class BatchIn(BaseModel):
    stock: list[BatchStock] = Field(default_factory=list, max_length=5000)
    prices: list[BatchPrice] = Field(default_factory=list, max_length=5000)
    tiers: list[BatchTier] = Field(default_factory=list, max_length=5000)
    rules: list[BatchRule] = Field(default_factory=list, max_length=200)


@router.post("/batch")
async def save_batch(body: BatchIn) -> Any:
    if not (body.stock or body.prices or body.tiers or body.rules):
        raise HTTPException(status_code=422, detail="Kaydedilecek değişiklik yok.")
    return await _call("POST", "/batch", body.model_dump(mode="json"))


# ── Tedarik Listesi: supply lists in boxes ──────────────────────────────────
#
# No price field exists here and an unknown one is refused, so none can pass. The
# kiosk checks the rest (which brands a channel has, price wording in the notes).

Id = Annotated[int, Field(strict=True, ge=1)]
Boxes = Annotated[int, Field(strict=True, ge=0, le=999)]     # whole boxes: -1, 2.5, 2.0 and "2" are refused, not rounded


class SupplyItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    aroma_id: Id
    boxes_25g: Boxes = 0
    boxes_50g: Boxes = 0
    boxes_250g: Boxes = 0
    row_note: str = Field(default="", max_length=80)


class SupplyList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(default="", max_length=300)
    items: list[SupplyItem] = Field(default_factory=list, max_length=2000)
    base: int | None = None                # the draft the admin was editing; the kiosk answers 409 if it changed since


class SupplyOrder(SupplyList):
    channel_id: Id


class SupplyChannel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Id | None = None                   # None = a new channel
    name: str = Field(min_length=1, max_length=40)
    brand_ids: list[Id] = Field(default_factory=list, max_length=200)


class SupplyChannels(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channels: list[SupplyChannel] = Field(max_length=50)
    remove: list[Id] = Field(default_factory=list, max_length=50)


@router.get("/supply")
async def supply() -> Any:
    return await _call("GET", "/supply")


@router.put("/supply/channels")
async def supply_channels(body: SupplyChannels) -> Any:
    return await _call("PUT", "/supply/channels", body.model_dump())


@router.put("/supply/drafts/{channel_id}")
async def supply_draft(channel_id: int, body: SupplyList) -> Any:
    return await _call("PUT", f"/supply/drafts/{channel_id}", body.model_dump())


@router.post("/supply/orders")
async def supply_finalize(body: SupplyOrder) -> Any:
    return await _call("POST", "/supply/orders", body.model_dump())


@router.get("/supply/orders")
async def supply_orders(offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100)) -> Any:
    return await _call("GET", f"/supply/orders?offset={offset}&limit={limit}")


@router.get("/supply/orders/{order_id}")
async def supply_order(order_id: int) -> Any:
    return await _call("GET", f"/supply/orders/{order_id}")


# ── SSO into the kiosk's own panel ───────────────────────────────────────────

SSO_PURPOSE = b"aroma-kiosk-sso-v1"


def sso_signature(token: str, user: str, ts: int, nonce: str) -> str:
    """The kiosk computes the same: a purpose-bound key, so the service token
    itself never signs anything a browser carries."""
    key = hmac.new(token.encode(), SSO_PURPOSE, hashlib.sha256).digest()
    return hmac.new(key, f"v1\n{user}\n{ts}\n{nonce}".encode(), hashlib.sha256).hexdigest()


class SsoUrl(BaseModel):
    url: str
    expires_in: int


@router.post("/sso-url", response_model=SsoUrl)
async def sso_url(me: User = Depends(get_current_admin_user)) -> SsoUrl:
    if not _configured():
        raise HTTPException(status_code=503, detail="Aroma Kiosk entegrasyonu kapalı (AROMA_KIOSK_URL / AROMA_KIOSK_TOKEN).")
    user = (me.email or "").strip().lower()[:120]
    ts = int(time.time())
    nonce = secrets.token_urlsafe(18)
    sig = sso_signature(settings.AROMA_KIOSK_TOKEN, user, ts, nonce)
    base = settings.AROMA_KIOSK_PANEL_URL.rstrip("/")
    query = urlencode({"u": user, "ts": ts, "n": nonce, "sig": sig})
    return SsoUrl(url=f"{base}/sso?{query}", expires_in=60)
