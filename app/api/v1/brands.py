"""Public brand list (menu "Markalar" and the homepage marquee)."""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_optional_user
from app.core.database import get_db
from app.models.brand import Brand
from app.models.catalog import Product
from app.schemas.taxonomy import BrandRead, BrandSeoRead
from app.models.user import User
from app.services.media import media_url
from app.services.tier_access import restrictions_for, visible

router = APIRouter(prefix="/brands", tags=["brands"])


def brand_read(brand: Brand, request: Request) -> BrandRead:
    return BrandRead(
        id=brand.id,
        name=brand.name,
        slug=brand.slug,
        search_term=brand.search_term,
        logo_url=media_url(request, brand.logo_path) if brand.logo_path else None,
        description=brand.description,
        meta_title=brand.meta_title,
        meta_description=brand.meta_description,
        is_active=brand.is_active,
        sort_order=brand.sort_order,
    )


@router.get("", response_model=list[BrandRead])
async def list_brands(
    request: Request, user: User | None = Depends(get_optional_user), db: AsyncSession = Depends(get_db)
):
    """The active brands — less those the viewer's group may not see — each
    with how many of its products the viewer can buy (`product_count`), as its
    page lists them: by the brand relation, published and not deleted."""
    access = await restrictions_for(db, user)
    hidden = access.brand_ids
    result = await db.execute(
        select(Brand)
        .where(Brand.is_active.is_(True), *([Brand.id.notin_(hidden)] if hidden else []))
        .order_by(Brand.sort_order, Brand.name)
    )
    brands = list(result.scalars())
    counts = dict(
        (
            await db.execute(
                select(Product.brand_id, func.count(Product.id))
                .where(Product.brand_id.is_not(None), Product.on_storefront(), visible(access))
                .group_by(Product.brand_id)
            )
        ).all()
    )
    return [brand_read(b, request).model_copy(update={"product_count": counts.get(b.id, 0)}) for b in brands]


@router.get("/{slug}/seo", response_model=BrandSeoRead)
async def brand_seo(slug: str, user: User | None = Depends(get_optional_user), db: AsyncSession = Depends(get_db)):
    """The closing passage under a brand page's products; 404 for a brand the viewer may not see."""
    brand = await db.scalar(select(Brand).where(Brand.slug == slug, Brand.is_active.is_(True)))
    if brand is None or brand.id in (await restrictions_for(db, user)).brand_ids:
        raise HTTPException(status_code=404, detail="Brand not found")
    return BrandSeoRead(seo_title=brand.seo_title, seo_text=brand.seo_text)
