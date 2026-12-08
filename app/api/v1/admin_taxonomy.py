"""Admin-only menu taxonomy: the category tree (three levels at most), product → category
mapping, and brands (with logos) for the menu and the homepage marquee."""

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Request, Response, UploadFile, status
from starlette.concurrency import run_in_threadpool
from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import get_current_admin_user, get_session_factory
from app.api.v1.brands import brand_read
from app.core.database import get_db
from app.models.brand import Brand
from app.models.catalog import Category, CategoryProductOrder, Product, ProductCategory
from app.models.user import User
from app.schemas import i18n
from app.schemas.taxonomy import (
    AdminBrandRead,
    AdminCategoryRead,
    BrandOrderWrite,
    CategoryBulkResult,
    CategoryBulkScope,
    CategoryBulkSettings,
    BrandRead,
    BrandWrite,
    CategoryProductOrderRow,
    CategoryProductOrderWrite,
    CategoryWrite,
    ProductCategoryAssign,
    ProductCategoryAssignResult,
    slugify,
)
from app.services import root_slugs, slug_redirects
from app.services.categories import category_subtree, category_subtree_ids, memberships, placement_error, products_in, ranked_order
from app.services.media import MAX_IMAGE_BYTES, WIDE_SIDE, InvalidImage, delete_media, save_image
from app.services import auto_translate, indexnow
from app.services.localize import locales_of

router = APIRouter(prefix="/admin", tags=["admin-taxonomy"])


# ── Categories ───────────────────────────────────────────────────────────────

#: The SEO overrides, kept like the closing passage when a save leaves them out.
CATEGORY_SEO_FIELDS = ("meta_title", "meta_description", "h1", "summary")


async def _category_rows(db: AsyncSession, ids: list[int] | None = None) -> list[AdminCategoryRead]:
    listed = memberships().subquery()
    counts = (
        select(listed.c.category_id, func.count().label("n"))
        # A deleted product is in no list of the panel's: not in the count either.
        .join(Product, and_(Product.id == listed.c.product_id, Product.is_deleted.is_(False)))
        .group_by(listed.c.category_id)
        .subquery()
    )
    stmt = (
        select(Category, func.coalesce(counts.c.n, 0))
        .outerjoin(counts, counts.c.category_id == Category.id)
        .order_by(Category.sort_order, Category.name, Category.id)
    )
    if ids is not None:
        stmt = stmt.where(Category.id.in_(ids))
    return [
        AdminCategoryRead(
            id=c.id, name=c.name, slug=c.slug, parent_id=c.parent_id, sort_order=c.sort_order,
            is_active=c.is_active, image_url=c.image_url, banner_url=c.banner_url, description=c.description,
            seo_title=c.seo_title, seo_text=c.seo_text, meta_title=c.meta_title,
            meta_description=c.meta_description, h1=c.h1, summary=c.summary,
            translations=c.translations, product_count=n
        )
        for c, n in (await db.execute(stmt)).all()
    ]


async def _apply_category(db: AsyncSession, category: Category, payload: CategoryWrite) -> None:
    slug = payload.slug or slugify(payload.name)
    if not slug:
        raise HTTPException(status_code=422, detail="Could not derive a slug from the name")
    clash = await db.scalar(select(Category.id).where(Category.slug == slug, Category.id != category.id))
    if clash is not None:
        raise HTTPException(status_code=409, detail=f"Slug '{slug}' is already used")
    if slug != category.slug:
        # Products share the storefront's root (/<slug>) with categories.
        shared = await root_slugs.taken_by(db, "category", slug)
        if shared:
            raise HTTPException(status_code=409, detail=shared)

    if payload.parent_id is not None:
        if payload.parent_id == category.id:
            raise HTTPException(status_code=422, detail="Bir kategori kendisinin altına taşınamaz.")
        parent = await db.get(Category, payload.parent_id)
        if parent is None:
            raise HTTPException(status_code=404, detail="Parent category not found")
        # Three levels at most, and never under its own branch.
        parents = dict((await db.execute(select(Category.id, Category.parent_id))).all())
        problem = placement_error(category.id, payload.parent_id, parents)
        if problem:
            raise HTTPException(status_code=422, detail=problem)

    if category.id is not None and category.slug and category.slug != slug:
        # Renamed: /<old> keeps leading here.
        await slug_redirects.moved(db, "category", category.slug, slug, category_id=category.id)
    else:
        await slug_redirects.release(db, "category", slug)
    category.name = payload.name
    category.slug = slug
    category.parent_id = payload.parent_id
    category.sort_order = payload.sort_order
    category.is_active = payload.is_active
    category.image_url = payload.image_url
    # Only when sent: a caller that predates the field must not wipe it.
    if "description" in payload.model_fields_set:
        category.description = payload.description
    for field in ("banner_url", "seo_title", "seo_text", *CATEGORY_SEO_FIELDS):
        if field in payload.model_fields_set:
            setattr(category, field, getattr(payload, field))
    if "translations" in payload.model_fields_set:
        kept = category.translations or {}
        new = i18n.stored(payload.translations)
        # A language's closing passage the save did not send (the panel's form
        # edits only the name and the introduction) stays as stored.
        for locale, sent in (payload.translations or {}).items():
            for field in ("seo_title", "seo_text", *CATEGORY_SEO_FIELDS):
                old = (kept.get(locale) or {}).get(field)
                if field not in sent.model_fields_set and old:
                    new[locale][field] = old
        category.translations = new


@router.get("/categories", response_model=list[AdminCategoryRead])
async def list_categories_admin(
    _admin: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)
):
    return await _category_rows(db)


@router.post("/categories", response_model=AdminCategoryRead, status_code=status.HTTP_201_CREATED)
async def create_category(
    payload: CategoryWrite,
    background: BackgroundTasks,
    sessions: async_sessionmaker = Depends(get_session_factory),
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    category = Category()
    await _apply_category(db, category, payload)
    db.add(category)
    await db.commit()
    background.add_task(auto_translate.translate, "category", category.id, sessions)
    background.add_task(indexnow.queue_categories, sessions, [category.id])
    return (await _category_rows(db, [category.id]))[0]


@router.put("/categories/{category_id}", response_model=AdminCategoryRead)
async def update_category(
    category_id: int,
    payload: CategoryWrite,
    background: BackgroundTasks,
    sessions: async_sessionmaker = Depends(get_session_factory),
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    category = await db.get(Category, category_id)
    if category is None:
        raise HTTPException(status_code=404, detail="Category not found")
    await _apply_category(db, category, payload)
    await db.commit()
    background.add_task(auto_translate.translate, "category", category_id, sessions)
    background.add_task(indexnow.queue_categories, sessions, [category_id])
    return (await _category_rows(db, [category_id]))[0]


@router.delete("/categories/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_category(
    category_id: int,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    category = await db.get(Category, category_id)
    if category is None:
        raise HTTPException(status_code=404, detail="Category not found")
    if await db.scalar(select(Category.id).where(Category.parent_id == category_id).limit(1)):
        raise HTTPException(status_code=409, detail="Move or delete its subcategories first")
    if await db.scalar(products_in([category_id]).limit(1)):
        raise HTTPException(status_code=409, detail="Move its products to another category first")
    gone = indexnow.page_urls(category.slug, locales_of(category.translations))
    await db.delete(category)
    await db.commit()
    indexnow.queue(gone)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/products/category", response_model=ProductCategoryAssignResult)
async def assign_product_category(
    payload: ProductCategoryAssign,
    background: BackgroundTasks,
    sessions: async_sessionmaker = Depends(get_session_factory),
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Bulk-move products into a category (or out of any, with category_id null).

    A move: the category replaces every one the products were listed under.
    """
    if payload.category_id is not None and await db.get(Category, payload.category_id) is None:
        raise HTTPException(status_code=404, detail="Category not found")
    # The shelves they leave, read before the move; their new one comes with them after it.
    listed = memberships().subquery()
    left = (await db.scalars(select(listed.c.category_id).where(listed.c.product_id.in_(payload.product_ids)))).all()
    result = await db.execute(
        update(Product)
        .where(Product.id.in_(payload.product_ids))
        .values(category_id=payload.category_id)
        .execution_options(synchronize_session=False)
    )
    await db.execute(delete(ProductCategory).where(ProductCategory.product_id.in_(payload.product_ids)))
    if payload.category_id is not None:
        moved = (await db.execute(select(Product.id).where(Product.id.in_(payload.product_ids)))).scalars()
        db.add_all(ProductCategory(product_id=pid, category_id=payload.category_id, position=0) for pid in moved)
    await db.commit()
    background.add_task(indexnow.queue_products, sessions, payload.product_ids)
    background.add_task(indexnow.queue_categories, sessions, left)
    return ProductCategoryAssignResult(updated=result.rowcount)


def _bulk_targets(category_id: int, include_subcategories: bool):
    """The products a bulk setting writes: listed under the category (and its
    subcategories, when asked), deleted ones left alone."""
    categories = category_subtree_ids(category_id) if include_subcategories else [category_id]
    return select(Product.id).where(Product.id.in_(products_in(categories)), Product.is_deleted.is_(False))


@router.get("/categories/{category_id}/bulk-update-settings", response_model=CategoryBulkScope)
async def category_bulk_scope(
    category_id: int, _admin: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)
):
    """How many products "Tüm Ürünlere Toplu Ayar Uygula" would write, before it does."""
    await _category(db, category_id)
    count = lambda subtree: select(func.count()).select_from(_bulk_targets(category_id, subtree).subquery())  # noqa: E731
    return CategoryBulkScope(products=await db.scalar(count(False)), with_subcategories=await db.scalar(count(True)))


@router.post("/categories/{category_id}/bulk-update-settings", response_model=CategoryBulkResult)
async def category_bulk_update_settings(
    category_id: int,
    payload: CategoryBulkSettings,
    background: BackgroundTasks,
    sessions: async_sessionmaker = Depends(get_session_factory),
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Write the sent "Genel Kurallar" and "KDV gösterimi" fields on every product
    of the category, in one statement: all of them or, on an error, none."""
    await _category(db, category_id)
    targets = (await db.scalars(_bulk_targets(category_id, payload.include_subcategories))).all()
    result = await db.execute(
        update(Product)
        .where(Product.id.in_(_bulk_targets(category_id, payload.include_subcategories)))
        .values(**payload.changes())
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    background.add_task(indexnow.queue_products, sessions, targets)
    return CategoryBulkResult(updated=result.rowcount)


# ── Brands ───────────────────────────────────────────────────────────────────


async def _brand(db: AsyncSession, brand_id: int) -> Brand:
    brand = await db.get(Brand, brand_id)
    if brand is None:
        raise HTTPException(status_code=404, detail="Brand not found")
    return brand


def admin_brand_read(brand: Brand, request: Request) -> AdminBrandRead:
    return AdminBrandRead(
        **brand_read(brand, request).model_dump(), seo_title=brand.seo_title, seo_text=brand.seo_text
    )


async def _apply_brand(db: AsyncSession, brand: Brand, payload: BrandWrite) -> None:
    slug = payload.slug or slugify(payload.name)
    if not slug:
        raise HTTPException(status_code=422, detail="Could not derive a slug from the name")
    clash = await db.scalar(select(Brand.id).where(Brand.slug == slug, Brand.id != brand.id))
    if clash is not None:
        raise HTTPException(status_code=409, detail=f"Slug '{slug}' is already used")
    if slug != brand.slug:
        # Its page is /<slug>, beside products and categories.
        shared = await root_slugs.taken_by(db, "brand", slug)
        if shared:
            raise HTTPException(status_code=409, detail=shared)
    brand.name = payload.name
    brand.slug = slug
    brand.search_term = (payload.search_term or "").strip() or payload.name
    brand.description = payload.description
    # Only when sent: a caller that predates the fields must not wipe them.
    for field in ("meta_title", "meta_description", "seo_title", "seo_text"):
        if field in payload.model_fields_set:
            setattr(brand, field, getattr(payload, field))
    brand.is_active = payload.is_active
    brand.sort_order = payload.sort_order


@router.get("/brands", response_model=list[AdminBrandRead])
async def list_brands_admin(
    request: Request, _admin: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)
):
    result = await db.execute(select(Brand).order_by(Brand.sort_order, Brand.name))
    return [admin_brand_read(b, request) for b in result.scalars()]


@router.post("/brands", response_model=AdminBrandRead, status_code=status.HTTP_201_CREATED)
async def create_brand(
    payload: BrandWrite,
    request: Request,
    background: BackgroundTasks,
    sessions: async_sessionmaker = Depends(get_session_factory),
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    brand = Brand()
    await _apply_brand(db, brand, payload)
    db.add(brand)
    await db.commit()
    background.add_task(indexnow.queue_brands, sessions, [brand.id])
    return admin_brand_read(brand, request)


@router.put("/brands/order", response_model=list[AdminBrandRead])
async def reorder_brands(
    payload: BrandOrderWrite,
    request: Request,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """The brands' order in the menu and the marquee, first to last (as dragged)."""
    if len(set(payload.ids)) != len(payload.ids):
        raise HTTPException(status_code=422, detail="A brand is listed twice")
    brands = {b.id: b for b in (await db.scalars(select(Brand).where(Brand.id.in_(payload.ids)))).all()}
    missing = [i for i in payload.ids if i not in brands]
    if missing:
        raise HTTPException(status_code=404, detail=f"Unknown brand ids: {missing}")
    for place, brand_id in enumerate(payload.ids, start=1):
        brands[brand_id].sort_order = place * 10
    await db.commit()
    result = await db.execute(select(Brand).order_by(Brand.sort_order, Brand.name))
    return [admin_brand_read(b, request) for b in result.scalars()]


@router.put("/brands/{brand_id}", response_model=AdminBrandRead)
async def update_brand(
    brand_id: int,
    payload: BrandWrite,
    request: Request,
    background: BackgroundTasks,
    sessions: async_sessionmaker = Depends(get_session_factory),
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    brand = await _brand(db, brand_id)
    await _apply_brand(db, brand, payload)
    dropped = None
    if payload.clears_logo:
        dropped, brand.logo_path = brand.logo_path, None
    await db.commit()
    delete_media(dropped)
    background.add_task(indexnow.queue_brands, sessions, [brand_id])
    return admin_brand_read(brand, request)


@router.delete("/brands/{brand_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_brand(
    brand_id: int, _admin: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)
):
    brand = await _brand(db, brand_id)
    logo = brand.logo_path
    gone = indexnow.page_urls(brand.slug) if brand.is_active else []
    await db.delete(brand)
    await db.commit()
    indexnow.queue(gone)
    delete_media(logo)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/brands/{brand_id}/logo", response_model=BrandRead)
async def upload_brand_logo(
    brand_id: int,
    request: Request,
    file: UploadFile = File(...),
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """PNG, JPEG or WebP up to 1 MB, stored as a WebP (lossless when it has
    transparency, as a logo usually does); replaces any previous logo."""
    brand = await _brand(db, brand_id)
    data = await file.read(MAX_IMAGE_BYTES + 1)
    try:
        path = await run_in_threadpool(save_image, data, "brands", optimise=True, max_side=WIDE_SIDE)
    except InvalidImage as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    old, brand.logo_path = brand.logo_path, path
    await db.commit()
    delete_media(old)
    return brand_read(brand, request)


@router.delete("/brands/{brand_id}/logo", response_model=BrandRead)
async def delete_brand_logo(
    brand_id: int,
    request: Request,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    brand = await _brand(db, brand_id)
    old, brand.logo_path = brand.logo_path, None
    await db.commit()
    delete_media(old)
    return brand_read(brand, request)


# ── A category page's own product order ("Önerilen") ─────────────────────────


async def _order_rows(db: AsyncSession, category: Category) -> list[CategoryProductOrderRow]:
    """Every product the category's page lists (its subcategories' too), in the
    page's order: the ranked first by position, the rest by name, the ones kept
    at the bottom last."""
    rank = (
        select(CategoryProductOrder.position)
        .where(CategoryProductOrder.category_id == category.id, CategoryProductOrder.product_id == Product.id)
        .correlate(Product)
        .scalar_subquery()
    )
    rows = await db.execute(
        select(Product, rank.label("position"))
        .where(Product.id.in_(products_in(category_subtree(category.slug))), Product.is_deleted.is_(False))
        .order_by(*ranked_order(rank), Product.name, Product.id)
    )
    return [
        CategoryProductOrderRow(
            product_id=p.id,
            name=p.name,
            base_code=p.base_code,
            brand=p.brand,
            image_url=p.image_url,
            is_published=p.is_published,
            position=None if position is None else position % CategoryProductOrder.BOTTOM,
            bottom=position is not None and position >= CategoryProductOrder.BOTTOM,
        )
        for p, position in rows.all()
    ]


async def _category(db: AsyncSession, category_id: int) -> Category:
    category = await db.get(Category, category_id)
    if category is None:
        raise HTTPException(status_code=404, detail="Category not found")
    return category


@router.get("/categories/{category_id}/product-order", response_model=list[CategoryProductOrderRow])
async def category_product_order(
    category_id: int, _admin: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)
):
    return await _order_rows(db, await _category(db, category_id))


@router.put("/categories/{category_id}/product-order", response_model=list[CategoryProductOrderRow])
async def set_category_product_order(
    category_id: int,
    payload: CategoryProductOrderWrite,
    _admin: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Rank these products first, in this order, on this category's page (and
    only there: a group and its subcategories each keep their own), and keep
    ``bottom_ids`` last, in theirs. Products left out of both are unranked:
    they follow the first, by name. Empty lists clear it."""
    category = await _category(db, category_id)
    named = [*payload.product_ids, *payload.bottom_ids]
    if len(set(named)) != len(named):
        raise HTTPException(status_code=422, detail="A product is listed twice")
    listed = set((await db.scalars(products_in(category_subtree(category.slug)))).all())
    strangers = [str(p) for p in named if p not in listed]
    if strangers:
        raise HTTPException(status_code=422, detail=f"Not on this category's page: {strangers[:5]}")
    await db.execute(delete(CategoryProductOrder).where(CategoryProductOrder.category_id == category.id))
    db.add_all(
        CategoryProductOrder(category_id=category.id, product_id=product_id, position=place)
        for place, product_id in enumerate(payload.product_ids)
    )
    db.add_all(
        CategoryProductOrder(category_id=category.id, product_id=product_id, position=CategoryProductOrder.BOTTOM + place)
        for place, product_id in enumerate(payload.bottom_ids)
    )
    await db.commit()
    return await _order_rows(db, category)
