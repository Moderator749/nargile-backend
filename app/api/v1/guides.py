"""/rehber: buying guides (app.models.guide).

Public: GET /guides (published, newest first) and GET /guides/{slug} (with the
ids of its live product cards, which the storefront prices and stocks through
the usual product list). Admin: GET/POST /admin/guides, GET/PUT/DELETE
/admin/guides/{id}. Every admin write drops the storefront's cache.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin_user
from app.core.database import get_db
from app.core.rich_text import sanitize_guide_html
from app.models.catalog import Product, ProductVariant
from app.models.guide import Guide
from app.models.user import User
from app.schemas.review import AdminGuideRead, FaqItem, GuideListItem, GuideRead, GuideWrite
from app.services import storefront_cache

router = APIRouter(prefix="/guides", tags=["guides"])
admin_router = APIRouter(prefix="/admin/guides", tags=["admin-guides"])


def codes_of(raw: str | None) -> list[str]:
    """'SKU1, SKU2;BASE3' → ['SKU1', 'SKU2', 'BASE3'] (each once, in order)."""
    seen, out = set(), []
    for code in re.split(r"[,;\n]+", raw or ""):
        code = code.strip()
        if code and code.lower() not in seen:
            seen.add(code.lower())
            out.append(code)
    return out


async def featured_ids(db: AsyncSession, raw: str | None) -> list[uuid.UUID]:
    """The products the codes name — a variant's SKU or a product's base code,
    case-insensitive — on the storefront, in the guide's order."""
    codes = codes_of(raw)
    if not codes:
        return []
    lowered = [c.lower() for c in codes]
    rows = (
        await db.execute(
            select(Product.id, Product.base_code, ProductVariant.sku)
            .outerjoin(ProductVariant, ProductVariant.product_id == Product.id)
            .where(
                Product.on_storefront(),
                or_(func.lower(Product.base_code).in_(lowered), func.lower(ProductVariant.sku).in_(lowered)),
            )
        )
    ).all()
    by_code: dict[str, uuid.UUID] = {}
    for pid, base, sku in rows:
        by_code.setdefault((base or "").lower(), pid)
        if sku:
            by_code.setdefault(sku.lower(), pid)
    out: list[uuid.UUID] = []
    for code in lowered:
        pid = by_code.get(code)
        if pid and pid not in out:
            out.append(pid)
    return out


def _list_item(g: Guide) -> GuideListItem:
    return GuideListItem(slug=g.slug, title=g.title, excerpt=g.excerpt, target_category_slug=g.target_category_slug,
                         published_at=g.published_at, updated_at=g.updated_at)


async def _read(db: AsyncSession, g: Guide) -> GuideRead:
    return GuideRead(
        **_list_item(g).model_dump(), meta_title=g.meta_title, meta_description=g.meta_description,
        body_html=g.body_html, faq=[FaqItem(**f) for f in (g.faq_json or [])],
        featured_product_ids=await featured_ids(db, g.featured_product_skus),
    )


@router.get("", response_model=list[GuideListItem])
async def list_guides(db: AsyncSession = Depends(get_db)):
    rows = (await db.scalars(select(Guide).where(Guide.is_published.is_(True)).order_by(Guide.published_at.desc().nulls_last(), Guide.id.desc()))).all()
    return [_list_item(g) for g in rows]


@router.get("/{slug}", response_model=GuideRead)
async def get_guide(slug: str, db: AsyncSession = Depends(get_db)):
    g = await db.scalar(select(Guide).where(Guide.slug == slug, Guide.is_published.is_(True)))
    if g is None:
        raise HTTPException(status_code=404, detail="Rehber bulunamadı")
    return await _read(db, g)


async def _admin_read(db: AsyncSession, g: Guide) -> AdminGuideRead:
    return AdminGuideRead(**(await _read(db, g)).model_dump(), id=g.id, featured_product_skus=g.featured_product_skus,
                          is_published=g.is_published, created_at=g.created_at)


@admin_router.get("", response_model=list[AdminGuideRead])
async def admin_list(_admin: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    return [await _admin_read(db, g) for g in (await db.scalars(select(Guide).order_by(Guide.updated_at.desc()))).all()]


@admin_router.get("/{guide_id}", response_model=AdminGuideRead)
async def admin_get(guide_id: int, _admin: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    g = await db.get(Guide, guide_id)
    if g is None:
        raise HTTPException(status_code=404, detail="Rehber bulunamadı")
    return await _admin_read(db, g)


async def _apply(db: AsyncSession, g: Guide, payload: GuideWrite) -> None:
    clash = await db.scalar(select(Guide.id).where(Guide.slug == payload.slug, Guide.id != g.id))
    if clash:
        raise HTTPException(status_code=409, detail="Bu adres başka bir rehberde kullanılıyor.")
    now = datetime.now(timezone.utc)
    g.slug, g.title = payload.slug, payload.title
    g.meta_title, g.meta_description, g.excerpt = payload.meta_title, payload.meta_description, payload.excerpt
    g.body_html = sanitize_guide_html(payload.body_html)
    g.faq_json = [f.model_dump() for f in payload.faq]
    g.target_category_slug = payload.target_category_slug
    g.featured_product_skus = ", ".join(codes_of(payload.featured_product_skus)) or None
    if payload.is_published and not g.is_published:
        g.published_at = g.published_at or now
    g.is_published = payload.is_published
    g.updated_at = now


@admin_router.post("", response_model=AdminGuideRead, status_code=status.HTTP_201_CREATED)
async def admin_create(payload: GuideWrite, _admin: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    g = Guide()
    await _apply(db, g, payload)
    db.add(g)
    await db.commit()
    await db.refresh(g)
    storefront_cache.request_refresh()
    return await _admin_read(db, g)


@admin_router.put("/{guide_id}", response_model=AdminGuideRead)
async def admin_update(
    guide_id: int, payload: GuideWrite, _admin: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)
):
    g = await db.get(Guide, guide_id)
    if g is None:
        raise HTTPException(status_code=404, detail="Rehber bulunamadı")
    await _apply(db, g, payload)
    await db.commit()
    await db.refresh(g)
    storefront_cache.request_refresh()
    return await _admin_read(db, g)


@admin_router.delete("/{guide_id}", status_code=status.HTTP_204_NO_CONTENT)
async def admin_delete(guide_id: int, _admin: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    g = await db.get(Guide, guide_id)
    if g is None:
        raise HTTPException(status_code=404, detail="Rehber bulunamadı")
    await db.delete(g)
    await db.commit()
    storefront_cache.request_refresh()
