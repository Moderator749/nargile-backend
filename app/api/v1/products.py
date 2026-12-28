import re
import uuid
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from pydantic import BaseModel

from app.api.deps import get_current_user, get_optional_user
from app.core.database import get_db
from app.models.brand import Brand
from app.models.catalog import (
    Category,
    CategoryProductOrder,
    CurrencyType,
    Inventory,
    Product,
    ProductCrossSell,
    ProductVariant,
)
from app.models.order import PAID_STATUSES, Order, OrderItem
from app.models.promotion import FlashSale
from app.models.user import CustomerSegment, SegmentType, User
from app.schemas.catalog import (
    CatalogPrice,
    CatalogSummary,
    SearchSuggestions,
    SuggestedCategory,
    CatalogProductDetail,
    CatalogProductRead,
    CatalogVariantRead,
    FlashSaleInfo,
    PriceListItem,
    PriceListPrice,
    PriceListRequest,
    ProductRead,
    SultanPuanShowcase,
)
from app.schemas.cart import CartLineInfo, StockCheckLine, StockCheckRequest
from app.schemas.i18n import Locale
from app.services import localize, slug_redirects
from app.services.categories import THIN_LISTING, category_subtree, memberships, products_in, ranked_order
from app.services.search_synonyms import squashed, synonym_categories, synonym_subtree
from app.services import reviews
from app.services.checkout_engine import CENTRAL_STOCK, HAVALE_SWITCH, shows_stock_count, stock_on_hand
from app.services.exchange_rates import Rates, RatesUnavailable, get_rates
from app.services.pricing_engine import CENT, ERP_PLACES, pick_price_row, row_in_try, to_try
from app.services.flash_sales import discounted_price, excl_tax, live_flash_sales
from app.services.store_parameters import load_parameters
from app.services.tier_access import (
    Restrictions,
    ensure_brand_visible,
    ensure_category_visible,
    ensure_product_visible,
    restrictions_for,
    visible,
)

# Read-only. Catalog writes live in admin_catalog.py behind admin auth.
router = APIRouter(prefix="/products", tags=["products"])


# Turkish letters don't case-fold like ASCII under ILIKE ("nargile" misses
# "NARGİLE"), and a phone's keyboard types "lule" for "lüle", "komur" for
# "kömür": fold both sides to plain lowercase ASCII before comparing.
_TR_FROM = "İIıÖöÜüŞşÇçĞğÂâÎîÛû"
_TR_TO = "iiioouussccggaaiiuu"
_TR_FOLD = str.maketrans(_TR_FROM, _TR_TO)


def _fold_tr(text: str) -> str:
    return text.translate(_TR_FOLD).lower()


def _folded(column):
    return func.lower(func.translate(column, _TR_FROM, _TR_TO))


# Lower case with ş, ğ, ö, ü and ç kept ("MAŞA" → "maşa"), while the dotted
# and dotless i stay one letter (İ, I, ı → i): "nargıle" is a slip for
# "nargile", never a different word, and a capital I says nothing either way.
# A circumflex goes too: a phone corrects "rüzgarlık" to "rüzgârlık".
_TR_UPPER = "İIıŞĞÜÖÇÂâÎîÛû"
_TR_LOWER = "iiişğüöçaaiiuu"
_TR_LOWERING = str.maketrans(_TR_UPPER, _TR_LOWER)
#: Letters a phone without Turkish keys cannot type: whoever typed one meant it.
_TR_MARKS = set("şğöüç")


def _lower_tr(text: str) -> str:
    return text.translate(_TR_LOWERING).lower()


def _lowered(column):
    return func.lower(func.translate(column, _TR_UPPER, _TR_LOWER))


#: The punctuation a word is typed between ("-PRISMA", "(şişe dahil)", "takım,"): not part of it.
_AROUND_WORD = "-–—.,;:!?&+*/|'\"’‘“”()[]"

#: No search needs more words than a product's full name has; the rest of a longer one is not read.
MAX_WORDS = 12


def _typed_words(q: str) -> list[str]:
    """The words of a query, lower case with their Turkish letters, once each;
    empty for one of punctuation alone."""
    words = (raw.strip(_AROUND_WORD) for raw in _lower_tr(q).split())
    return list(dict.fromkeys(w for w in words if w))[:MAX_WORDS]


def _marked_words(q: str) -> list[str]:
    """The words of a query typed with ş, ğ, ö, ü or ç ("maşa", "kömür"): those
    the search holds to as typed, so "maşa" is not "masa"."""
    return [w for w in _typed_words(q) if _TR_MARKS & set(w)]


#: Between the fields a search reads as one text (_search_text): no name has a line break, and no query.
_APART = "\n"


def _squashed_col(column):
    """A column folded and stripped of spaces and punctuation ("Mr.Wood" → "mrwood"): search_synonyms.squashed."""
    return func.regexp_replace(_folded(column), f"[^0-9a-z{_APART}]", "", "g")


#: A Turkish "SEO Açıklaması" on this many products on sale counts as boilerplate.
META_SHARED_FROM = 3

#: A squashed query shorter than this would match across words by accident.
SQUASHED_MIN = 4


def _name_matches(column, folded_query: str):
    """`column` holds the query: as typed (folded), or with spaces and
    punctuation dropped on both sides, so "mr wood" finds "Mr.Wood" and
    "dark side" finds "Darkside"."""
    pattern = f"%{_escape_like(folded_query)}%"
    tight = squashed(folded_query)
    plain = _folded(column).like(pattern, escape="\\")
    if len(tight) < SQUASHED_MIN:
        return plain
    return or_(plain, _squashed_col(column).like(f"%{tight}%"))


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


#: A word this short ("x", "26") is looked for as a word of its own: half the names have it somewhere in them.
SHORT_WORD = 2


def _word_matches(column, word: str, *, last: bool = False):
    """`column` holds this (folded) word of a query: anywhere in it, so "takim"
    is found in "Takımı" and in "Takımları". A short one stands there as a word
    of its own; the query's last, which may still be being typed, may also
    begin one ("alpha x" finds "Alpha Hookah X Vandal", "çelik ta" the takımlar)."""
    if len(word) > SHORT_WORD or not (word.isascii() and word.isalnum()):
        return _name_matches(column, word)
    return _folded(column).regexp_match(f"(?<![0-9a-z]){word}" + ("" if last else "(?![0-9a-z])"))


def _name_columns(lang: str | None) -> list:
    return [Product.name, *([Product.translations[lang]["name"].astext] if lang in ("en", "ar") else [])]


def _search_text(lang: str | None):
    """What a search reads of a product, as one text: its name, its name in the
    page's language, its brand and its code, each apart from the next."""
    return func.concat_ws(_APART, *_name_columns(lang), Product.brand, Product.base_code)


def _every_word(words: list[str], text, shelves: list):
    """Every (folded) word of a query, in any order: each in the product's own
    text, or in the name of a category it is filed under, or — a word that
    stands for a shelf (search_synonyms) — on that shelf (`shelves`, the
    query's). "çelik takım" finds "Apollo 13 Çelik Nargile Takımı", "alpha
    lüle" every Alpha bowl."""
    clauses = []
    for i, word in enumerate(words):
        last = i == len(words) - 1
        filed = select(Category.id).where(_word_matches(Category.name, word, last=last))
        clauses.append(
            or_(
                _word_matches(text, word, last=last),
                Product.id.in_(products_in(filed)),
                *(shelves if synonym_categories(word) else []),
            )
        )
    return and_(*clauses)


def best_first(q: str, lang: str | None = None):
    """An ordering key for what a search finds. 0: a name holding the query
    exactly as typed, Turkish letters and all. For a query of several words, 1:
    a code holding it ("na 17"), a name holding its words as typed, or, where a
    word stands for a shelf ("oduman cam"), a product holding the other words.
    2: a name holding the words folded. 3: found by its brand, category or shelf."""
    typed = _typed_words(q)
    words = [_fold_tr(w) for w in typed]
    names = _name_columns(lang)
    phrase = " ".join(typed) or _lower_tr(q.strip())

    def holds(name, parts: list[str]):
        return and_(*(_lowered(name).like(f"%{_escape_like(part)}%", escape="\\") for part in parts))

    ranks = [(or_(*(holds(name, [phrase]) for name in names)), 0)]
    if len(words) > 1:
        others = [w for w in words if not synonym_categories(w)]
        ranks.append(
            (
                or_(
                    *(holds(name, typed) for name in names),
                    _name_matches(Product.base_code, _fold_tr(phrase)),
                    *(
                        [and_(*(_word_matches(_search_text(lang), w) for w in others))]
                        if 0 < len(others) < len(words)
                        else []
                    ),
                ),
                1,
            )
        )
    if words:
        ranks.append(
            (or_(*(and_(*(_word_matches(name, w, last=w == words[-1]) for w in words)) for name in names)), 2)
        )
    return case(*ranks, else_=3)


async def _brand_terms(db: AsyncSession) -> list[tuple[re.Pattern[str], str]]:
    """The active brands, each as the whole word its page searches for (folded) and its name."""
    rows = (await db.execute(select(Brand.name, Brand.search_term).where(Brand.is_active.is_(True)))).all()
    return [
        (re.compile(rf"(?<![0-9a-z]){re.escape(_fold_tr(term.strip()))}(?![0-9a-z])"), name)
        for name, term in rows
        if term and term.strip()
    ]


def brand_in_name(name: str, terms: list[tuple[re.Pattern[str], str]]) -> str | None:
    """The brand a product's name carries, for one whose own brand field is empty.

    Most of the imported catalogue has none ("Alpha Hookah Echo Gold Noir"),
    though its brand page lists it, found by the brand's search term: the
    brand whose term comes first in the name, as a whole word, the longer term
    on a tie. None when no brand's term is in it.
    """
    folded = _fold_tr(name)
    best: tuple[tuple[int, int], str] | None = None
    for pattern, brand in terms:
        found = pattern.search(folded)
        if found and (best is None or (found.start(), -len(pattern.pattern)) < best[0]):
            best = ((found.start(), -len(pattern.pattern)), brand)
    return best[1] if best else None


async def _brand_slug_in(db: AsyncSession, q: str) -> str | None:
    """The active brand a search names ("MR.WOOD NARGİLE TAKIMI -PRISMA …" →
    mr-wood), by the whole word its page searches for: the one that comes
    first in the query, the longer on a tie. None when it names none."""
    folded = _fold_tr(q.strip())
    rows = (await db.execute(select(Brand.slug, Brand.search_term).where(Brand.is_active.is_(True)))).all()
    best: tuple[tuple[int, int], str] | None = None
    for slug, term in rows:
        term = _fold_tr((term or "").strip())
        if not term:
            continue
        found = re.search(rf"(?<![0-9a-z]){re.escape(term)}(?![0-9a-z])", folded)
        if found and (best is None or (found.start(), -len(term)) < best[0]):
            best = ((found.start(), -len(term)), slug)
    return best[1] if best else None


async def _search_or_brand(
    db: AsyncSession, *, category: str | None, q: str | None, brand: str | None, lang: str | None,
    access: Restrictions | None = None,
) -> tuple[str | None, str | None]:
    """The (q, brand) a listing is filtered by. A search that finds nothing on
    sale but names a brand lists that brand's products instead: an old or
    retired product's full name ("MR.WOOD NARGİLE TAKIMI -PRISMA BLACK
    ZEBRANO", a line no longer sold) leads to what the brand has now rather
    than to an empty page. The listing and its summary ask the same, so they agree."""
    if not (q and q.strip()) or brand:
        return q, brand
    stmt = apply_catalog_filters(select(Product.id), category=category, q=q, published_only=True, lang=lang, access=access)
    if await db.scalar(select(stmt.limit(1).exists())):
        return q, brand
    named = await _brand_slug_in(db, q)
    if named and access is not None and access.brand_ids:
        brand_id = await db.scalar(select(Brand.id).where(Brand.slug == named))
        if brand_id in access.brand_ids:
            return q, brand  # a brand this viewer may not see is not offered instead
    return (None, named) if named else (q, brand)


async def _guard_listing(db: AsyncSession, access: Restrictions, *, category: str | None, brand: str | None) -> None:
    """A category or brand page this viewer's group may not see: 403, a notice
    and nothing of what is in it."""
    if category and access.category_ids:
        category_id = await db.scalar(select(Category.id).where(Category.slug == category))
        if category_id is not None:
            ensure_category_visible(access, category_id)
    if brand and access.brand_ids:
        brand_id = await db.scalar(select(Brand.id).where(Brand.slug == brand))
        if brand_id is not None:
            ensure_brand_visible(access, brand_id)


#: How many of each the header search suggests while a visitor types.
SUGGESTED_PRODUCTS = 6
SUGGESTED_CATEGORIES = 4

#: The group of complete sets, listed first on a brand's page.
SETS_CATEGORY = "nargile-takimlari"

#: `lang` on the storefront's reads: the answer in English or Arabic (app.services.localize).
LANG = Query(None, description="en | ar — the product text in that language; Turkish when absent")


def apply_catalog_filters(
    stmt,
    *,
    category: str | None,
    q: str | None,
    published_only: bool = False,
    lang: str | None = None,
    brand: str | None = None,
    include_deleted: bool = False,
    access: Restrictions | None = None,
):
    """Filter by category slug (a parent includes its subcategories) and
    Turkish-aware free-text search — in English or Arabic too, with `lang`, so
    "hookah bowl" finds the Lüleler.

    `published_only` is for the storefront; the admin lists see every product,
    published or not, because that is where publishing is switched. A deleted
    product is left out of both unless `include_deleted` (the admin's ask).
    """
    if published_only:
        stmt = stmt.where(Product.on_storefront())
        if access is not None:
            # "Grup Erişim Kısıtlamaları": what this viewer's group may not see is not there.
            stmt = stmt.where(visible(access))
    elif not include_deleted:
        stmt = stmt.where(Product.is_deleted.is_(False))
    if category:
        stmt = stmt.where(Product.id.in_(products_in(category_subtree(category))))
    if brand:
        # A brand's page (/<brand-slug>): its products, by the brand they belong to.
        stmt = stmt.where(Product.brand_id == select(Brand.id).where(Brand.slug == brand).scalar_subquery())
    if q and q.strip():
        text = _search_text(lang)
        # The storefront's search holds a query to its words, in any order
        # ("çelik takım"); the admin's lists to the text as it stands.
        words = [_fold_tr(w) for w in _typed_words(q)] if published_only else []
        folded = " ".join(words) or _fold_tr(q.strip())
        # And a word the shop does not use, the category it means: "yedek cam"
        # lists the Nargile Şişeleri too (app.services.search_synonyms).
        also = synonym_categories(folded)
        shelves = [Product.id.in_(products_in(synonym_subtree(also)))] if also else []
        found = list(shelves)
        if len(words) > 1:
            found.append(_every_word(words, text, shelves))
        # The query as one piece. Its words find all that this does, unless one
        # is short: "x hoob" is "Xhoob" here, and there needs an "x" by itself.
        if len(words) < 2 or any(len(word) <= SHORT_WORD for word in words):
            # A category's name finds what is filed under it: "lule" lists the Lüleler.
            named = select(Category.id).where(_name_matches(Category.name, folded))
            found += [_name_matches(text, folded), Product.id.in_(products_in(named))]
        stmt = stmt.where(or_(*found))
        # Folded, "maşa" and "masa" are one word, which keeps a phone without
        # Turkish keys finding the tongs by "masa". A word typed with a Turkish
        # letter was meant as typed: it must stand so in the product's name or
        # brand, a category it is filed under, or a shelf the query means —
        # "maşa" lists the köz maşaları and not the masaüstü sets.
        for word in _marked_words(q):
            as_typed = f"%{_escape_like(word)}%"
            typed_so = select(Category.id).where(_lowered(Category.name).like(as_typed, escape="\\"))
            stmt = stmt.where(
                or_(_lowered(text).like(as_typed, escape="\\"), Product.id.in_(products_in(typed_so)), *shelves)
            )
    return stmt


def _price_for(
    variant: ProductVariant, segment_id: int, rates: Rates | None, *, retail: bool
) -> tuple[CatalogPrice | None, CatalogPrice | None]:
    """(price in TRY, the foreign price it came from). `retail`: this is the
    RETAIL list, whose converted price is whole lira (pricing_engine.try_price).

    The second is None whenever the admin priced this segment in TRY, which is the
    usual case; the storefront shows both when it is set.
    """
    row = pick_price_row(variant.prices, segment_id)
    if row is None:
        return None, None
    entered = CatalogPrice.model_validate(row, from_attributes=True)
    if CurrencyType(row.currency) == CurrencyType.TRY:
        return entered, None
    converted = row_in_try(row, rates, retail=retail)
    if converted is None:
        return None, entered  # TCMB unreachable: show the foreign figure only
    excl, incl = converted
    return (
        CatalogPrice(currency=CurrencyType.TRY, price_excl_tax=excl, price_incl_tax=incl, vat_rate=row.vat_rate),
        entered,
    )


async def _rates_if_needed(products: list[Product], erp: bool = False) -> Rates | None:
    """Fetch TCMB rates only when some price on the page is in a foreign
    currency — with `erp`, an ERP price too (a price catalogue's)."""
    if not any(
        CurrencyType(price.currency) != CurrencyType.TRY
        for product in products
        for variant in product.variants
        for price in variant.prices
    ) and not (erp and any(c != "TRY" for product in products for c in (product.erp_prices or {}))):
        return None
    try:
        return await get_rates()
    except RatesUnavailable:
        return None


def _flash_sale_for(price: CatalogPrice | None, sale: FlashSale | None) -> FlashSaleInfo | None:
    """The sale as this caller would be charged it, or None if it doesn't beat their price."""
    if price is None or sale is None:
        return None
    incl = discounted_price(price.price_incl_tax, sale)
    if incl is None:
        return None
    return FlashSaleInfo(
        price=CatalogPrice(
            currency=price.currency,
            price_excl_tax=excl_tax(incl, price.vat_rate),
            price_incl_tax=incl,
            vat_rate=price.vat_rate,
        ),
        ends_at=sale.ends_at,
    )


async def _price_lists(db: AsyncSession, user: User | None) -> tuple[int, SegmentType | None, int]:
    """(the caller's price list, its code, the retail list's id): RETAIL for a visitor."""
    segments = {s.id: s.code for s in (await db.execute(select(CustomerSegment))).scalars()}
    retail_id = next(sid for sid, code in segments.items() if code == SegmentType.RETAIL)
    segment_id = (user.segment_id if user else None) or retail_id
    return segment_id, segments.get(segment_id), retail_id


async def _catalog_view(
    db: AsyncSession, user: User | None, products: list[Product], lang: str | None = None
) -> list[CatalogProductRead]:
    """Price products for the caller's segment (RETAIL when anonymous), matching
    what checkout will charge, including live flash sales.

    Every live colour of a product comes back as its own variant, in the admin's
    order, each with its own stock flag — the product page's colour picker is a
    choice between these. A retired colour is left out: it exists for the orders
    that contain it, not to be bought again.
    """
    segment_id, segment, retail_id = await _price_lists(db, user)
    rates = await _rates_if_needed(products)
    sales = await live_flash_sales(
        db, (v.id for p in products for v in p.variants), datetime.now(timezone.utc)
    )
    brands = await _brand_terms(db)
    ratings = await reviews.summaries(db, (p.id for p in products))

    views = []
    for product in products:
        variants = []
        for v in sorted(
            (v for v in product.variants if v.is_active), key=lambda v: (v.position, v.sku)
        ):
            price, origin = _price_for(v, segment_id, rates, retail=segment_id == retail_id)
            # The central pool: the same stock for every buyer, whatever their price list.
            available = stock_on_hand(v.inventory)
            variants.append(
                CatalogVariantRead(
                    id=v.id,
                    sku=v.sku,
                    color_name=v.color_name,
                    attributes=v.attributes,
                    weight_kg=v.weight_kg,
                    price=price,
                    origin_price=origin,
                    list_price=_price_for(v, retail_id, rates, retail=True)[0],
                    flash_sale=_flash_sale_for(price, sales.get(v.id)),
                    in_stock=available > 0,
                    # The count for a firm's account only (`shows_stock_count`).
                    available_quantity=available if user and shows_stock_count(segment) else None,
                )
            )
        view = ProductRead.model_validate(product).model_dump()
        # The card's line over the name says the brand: the one its name carries where the field is empty.
        if not (view.get("brand") or "").strip():
            view["brand"] = brand_in_name(product.name, brands)
        # The labels the live variants carry, so the picker and the pills agree
        # even if a colour was retired after the product's own list was written.
        view["color_names"] = [v.color_name for v in variants if v.color_name]
        # In the caller's language, saying which languages it has.
        views.append(
            CatalogProductRead(
                **localize.product_view(view, product.translations, lang),
                variants=variants,
                segment_havale=segment in HAVALE_SWITCH and bool(getattr(product, HAVALE_SWITCH[segment])),
                rating_average=ratings.get(product.id, (None, 0))[0],
                rating_count=ratings.get(product.id, (None, 0))[1],
            )
        )
    return views


_VARIANT_LOADS = (
    selectinload(Product.variants).selectinload(ProductVariant.prices),
    selectinload(Product.variants).selectinload(ProductVariant.inventory),
)


@router.get("", response_model=list[CatalogProductRead])
async def list_products(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    category: str | None = Query(None, max_length=180, description="Category slug"),
    brand: str | None = Query(None, max_length=100, description="Brand slug: that brand's products"),
    q: str | None = Query(None, max_length=100, description="Search name, brand or code"),
    ids: list[uuid.UUID] | None = Query(None, max_length=100, description="Only these products"),
    sort: Literal["name", "newest"] = Query("name", description="By name, or the newest first"),
    lang: Locale | None = LANG,
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Catalog page, priced for the caller (see _catalog_view).

    `ids` narrows it to a set the page already chose (the product page's
    "Benzer Ürünler", re-priced for a signed-in viewer). `sort=newest` is the
    homepage's "Yeni Gelenler": the latest added first — the imported catalog
    shares one creation time, so among those it falls back on the name."""
    access = await restrictions_for(db, user)
    await _guard_listing(db, access, category=category, brand=brand)
    if not ids:
        q, brand = await _search_or_brand(db, category=category, q=q, brand=brand, lang=lang, access=access)
    stmt = apply_catalog_filters(
        select(Product), category=category, q=q, published_only=True, lang=lang, brand=brand, access=access
    )
    if ids:
        stmt = stmt.where(Product.id.in_(ids))
    order = (Product.name, Product.id)
    if q and q.strip():
        # A name holding the query as typed first, then its words, then what they mean.
        order = (best_first(q, lang), *order)
    # In the catalog's own order ("Önerilen"), what nobody can buy goes last: a
    # colour of it in the central stock or not. "Yeni Gelenler" stays newest first.
    buyable = _buyable()
    if sort == "newest":
        order = (Product.created_at.desc(), *order)
        buyable = None
    elif brand and not category:
        # A brand's page: its nargile sets first, then the rest of what it makes.
        sets = Product.id.in_(products_in(category_subtree(SETS_CATEGORY)))
        order = (sets.desc(), *order)
    elif category:
        # A category page in its own order ("Önerilen"): the products the
        # admin ranked for this very category first, the rest by name, the
        # ones kept at the bottom last.
        rank = (
            select(CategoryProductOrder.position)
            .where(
                CategoryProductOrder.category_id == select(Category.id).where(Category.slug == category).scalar_subquery(),
                CategoryProductOrder.product_id == Product.id,
            )
            .correlate(Product)
            .scalar_subquery()
        )
        order = (*ranked_order(rank), *order)
        if category in THIN_FIRST and not (q and q.strip()):
            # The group's small brands first (still behind anything sold out,
            # as everywhere): their own pages are kept out of the index.
            thin = await _thin_children(db, category, access)
            if thin:
                order = (Product.id.in_(products_in(thin)).desc(), *order)
    result = await db.execute(
        stmt.options(*_VARIANT_LOADS).order_by(*((buyable.desc(),) if buyable is not None else ()), *order).offset(skip).limit(limit)
    )
    return await _catalog_view(db, user, list(result.scalars().all()), lang)


# Groups whose "Önerilen" opens with the products of their thin subcategories
# (1–2 published products: pages the storefront keeps out of the index), so a
# one- or two-model brand is still seen in the group's grid. Live: a brand that
# reaches THIN_LISTING drops out of it, one that falls below joins it.
THIN_FIRST: frozenset[str] = frozenset({"rus-takimlar"})


async def _thin_children(db: AsyncSession, slug: str, access: Restrictions) -> list[int]:
    """The active subcategories of this category listing 1 to THIN_LISTING - 1
    products on the storefront for this viewer, counted as the category list
    counts them (a product in two of them once each). Only their own products:
    the groups in THIN_FIRST have no deeper level."""
    parent = select(Category.id).where(Category.slug == slug).scalar_subquery()
    listed = memberships().subquery()
    rows = await db.execute(
        select(Category.id, func.count(func.distinct(listed.c.product_id)))
        .join(listed, listed.c.category_id == Category.id)
        .join(Product, Product.id == listed.c.product_id)
        .where(Category.parent_id == parent, Category.is_active.is_(True), Product.on_storefront(), visible(access))
        .group_by(Category.id)
    )
    return [category_id for category_id, count in rows.all() if 0 < count < THIN_LISTING]


def _buyable():
    """Whether a product has a live colour in the central stock, for ordering by
    (sold out last). The same for every caller: there is one stock."""
    return (
        select(ProductVariant.id)
        .join(Inventory, Inventory.variant_id == ProductVariant.id)
        .where(
            ProductVariant.product_id == Product.id,
            ProductVariant.is_active.is_(True),
            Inventory.warehouse_type == CENTRAL_STOCK,
            Inventory.quantity > 0,
        )
        .correlate(Product)
        .exists()
    )


async def _live_variants(db: AsyncSession, ids) -> list[ProductVariant]:
    """These colours, where they are still for sale (live, of a published product), with their stock."""
    return list(
        (
            await db.execute(
                select(ProductVariant)
                .join(Product, Product.id == ProductVariant.product_id)
                .where(ProductVariant.id.in_(ids), ProductVariant.is_active.is_(True), Product.on_storefront())
                .options(selectinload(ProductVariant.inventory), selectinload(ProductVariant.product))
            )
        ).scalars()
    )


@router.get("/summary", response_model=CatalogSummary)
async def catalog_summary(
    category: str | None = Query(None, max_length=180, description="Category slug"),
    brand: str | None = Query(None, max_length=100, description="Brand slug: that brand's products"),
    q: str | None = Query(None, max_length=100, description="Search name, brand or code"),
    lang: Locale | None = LANG,
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """A listing as a whole, where its page shows it a page at a time: how
    many products it has, and the cheapest and dearest of them as their cards
    price them for the caller — the colour a card shows (the first in the
    caller's stock, else the first), at a live flash sale's price, else the
    caller's own, else the retail one; in TRY."""
    access = await restrictions_for(db, user)
    await _guard_listing(db, access, category=category, brand=brand)
    q, brand = await _search_or_brand(db, category=category, q=q, brand=brand, lang=lang, access=access)
    products = (
        await db.execute(
            apply_catalog_filters(
                select(Product), category=category, q=q, published_only=True, lang=lang, brand=brand, access=access
            ).options(
                *_VARIANT_LOADS
            )
        )
    ).scalars().all()
    segment_id, segment, retail_id = await _price_lists(db, user)
    rates = await _rates_if_needed(list(products))
    sales = await live_flash_sales(db, (v.id for p in products for v in p.variants), datetime.now(timezone.utc))
    prices: list[Decimal] = []
    for product in products:
        live = sorted((v for v in product.variants if v.is_active), key=lambda v: (v.position, v.sku))
        if not live:
            continue
        shown = next((v for v in live if stock_on_hand(v.inventory) > 0), live[0])
        own, _ = _price_for(shown, segment_id, rates, retail=segment_id == retail_id)
        sale = _flash_sale_for(own, sales.get(shown.id))
        price = sale.price if sale else (own or _price_for(shown, retail_id, rates, retail=True)[0])
        if price is not None and price.currency == CurrencyType.TRY:
            prices.append(price.price_incl_tax)
    return CatalogSummary(
        total=len(products),
        price_min=min(prices) if prices else None,
        price_max=max(prices) if prices else None,
    )


@router.get("/cart-lines", response_model=list[CartLineInfo])
async def cart_lines(
    ids: list[uuid.UUID] = Query(..., max_length=100, description="Variant ids in the cart"),
    db: AsyncSession = Depends(get_db),
):
    """The cart's lines as the cart page shows them before a quote: each live
    colour of a published product with its page, its code and whether the
    central stock has any left. A colour no longer for sale is left out. How
    many are left is not said (`stock_check` holds a quantity to it).

    With each, the product's cart rules as they stand now — the Fırsat block's
    while the colour has a live deal — so the visitor's estimate follows an
    admin's change instead of the snapshot taken when the line was added."""
    variants = await _live_variants(db, ids)
    sales = await live_flash_sales(db, [v.id for v in variants], datetime.now(timezone.utc))
    lines = []
    for v in variants:
        deal = v.id in sales
        rules = "opp_" if deal else ""
        product = v.product
        ships_free = getattr(product, f"{rules}is_free_shipping")
        rule_min = getattr(product, f"{rules}cart_rule_min_quantity")
        lines.append(
            CartLineInfo(
                variant_id=v.id,
                product_id=v.product_id,
                product_slug=product.slug,
                sku=v.sku,
                in_stock=stock_on_hand(v.inventory) > 0,
                deal_live=deal,
                ships_free_from=max(1, getattr(product, f"{rules}free_shipping_min_quantity") or 1) if ships_free else None,
                cart_rule_from=rule_min if getattr(product, f"{rules}is_cart_rule_applied") and rule_min else None,
                volume_discount=getattr(product, f"{rules}has_volume_discount"),
            )
        )
    return lines


@router.post("/stock-check", response_model=list[StockCheckLine])
async def stock_check(
    payload: StockCheckRequest,
    db: AsyncSession = Depends(get_db),
):
    """Quantities held to the central stock — the same for every caller — so
    the cart and the product page can take a quantity down to the most
    there is the moment it is typed — "Stok sınırına ulaştınız" — without
    being told the count: each line comes back as asked, or as the most there
    is when that is less. A colour no longer for sale comes back as 0. Checkout
    holds the order to the same stock under a lock."""
    have = {v.id: stock_on_hand(v.inventory) for v in await _live_variants(db, [i.variant_id for i in payload.items])}
    out = []
    for item in payload.items:
        allowed = min(item.quantity, have.get(item.variant_id, 0))
        out.append(StockCheckLine(variant_id=item.variant_id, quantity=allowed, capped=allowed < item.quantity))
    return out


@router.get("/suggest", response_model=SearchSuggestions)
async def suggest(
    q: str = Query(..., min_length=2, max_length=100),
    lang: Locale | None = LANG,
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """The header search's suggestions as a visitor types (from the second
    letter): the first few products the full search would list, priced for
    the caller, the categories whose name matches, and how many products the
    full search finds. Matched as the search matches (`apply_catalog_filters`:
    Turkish letters folded, so "lule" suggests the Lüleler)."""
    access = await restrictions_for(db, user)
    found = apply_catalog_filters(select(Product.id), category=None, q=q, published_only=True, lang=lang, access=access)
    total = await db.scalar(select(func.count()).select_from(found.subquery()))
    buyable = _buyable()
    products = (
        await db.execute(
            apply_catalog_filters(select(Product), category=None, q=q, published_only=True, lang=lang, access=access)
            .options(*_VARIANT_LOADS)
            .order_by(buyable.desc(), best_first(q, lang), Product.name, Product.id)
            .limit(SUGGESTED_PRODUCTS)
        )
    ).scalars().all()
    typed = " ".join(_typed_words(q)) or _lower_tr(q.strip())
    folded = _fold_tr(typed)
    words = folded.split()
    categories = (
        await db.execute(
            select(Category)
            .where(
                Category.is_active.is_(True),
                *([Category.id.notin_(access.category_ids)] if access.category_ids else []),
                or_(
                    _name_matches(Category.name, folded),
                    # Its words in any order: "çelik takım" suggests the Çelik Nargile Takımları.
                    and_(*(_word_matches(Category.name, w, last=w == words[-1]) for w in words)),
                    # "yedek cam" suggests the Nargile Şişeleri (search_synonyms).
                    Category.slug.in_(synonym_categories(folded)),
                ),
                # "maşa" typed with its ş: the Köz Maşaları, not the masaüstü shelves.
                *(
                    or_(
                        _lowered(Category.name).like(f"%{_escape_like(word)}%", escape="\\"),
                        Category.slug.in_(synonym_categories(folded)),
                    )
                    for word in _marked_words(q)
                ),
            )
            # A name holding the query as typed first.
            .order_by(
                case((_lowered(Category.name).like(f"%{_escape_like(typed)}%", escape="\\"), 0), else_=1),
                Category.sort_order,
                Category.name,
            )
            .limit(SUGGESTED_CATEGORIES)
        )
    ).scalars().all()
    return SearchSuggestions(
        total=total or 0,
        products=await _catalog_view(db, user, list(products), lang),
        categories=[
            # In the page's language where the category has been translated.
            SuggestedCategory(name=(((c.translations or {}).get(lang) or {}).get("name") or c.name), slug=c.slug)
            for c in categories
        ],
    )


# Which price groups a B2B account may put in a catalogue: its own (shown to it
# as "Alış Fiyatınız") and every dearer group up to retail — never a cheaper
# group, whose buying price it has no business seeing (a Toptan account gets
# no Bayi price, a Kafe account neither Toptan nor Bayi). Cheapest first.
PRICE_LIST_ORDER: tuple[SegmentType, ...] = (
    SegmentType.DEALER, SegmentType.WHOLESALE, SegmentType.CAFE, SegmentType.RETAIL,
)
PRICE_LIST_GROUPS: dict[SegmentType, frozenset[SegmentType]] = {
    own: frozenset(PRICE_LIST_ORDER[PRICE_LIST_ORDER.index(own):])
    for own in (SegmentType.DEALER, SegmentType.WHOLESALE, SegmentType.CAFE)
}


@router.post("/price-list", response_model=list[PriceListItem])
async def price_list(
    payload: PriceListRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Prices for a B2B account's PDF catalogue ("Fiyat Kataloğu İndir").

    The products are the ones on the customer's screen, kept in their order;
    unpublished ones are left out. Each price is the regular list price of the
    group (no flash sales: a catalogue outlives a sale), in TRY — a price kept
    in USD/EUR converted at the day's TCMB rate, as checkout does. Which groups
    may be asked for depends on the account (PRICE_LIST_GROUPS), and that is
    checked here, not only in the dialog that offers them.
    """
    segments = {s.code: s.id for s in (await db.execute(select(CustomerSegment))).scalars()}
    own = next((code for code, sid in segments.items() if sid == user.segment_id), None)
    allowed = PRICE_LIST_GROUPS.get(own) if own else None
    if allowed is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Fiyat kataloğu yalnızca bayi, toptan ve kafe hesaplarına açıktır")
    asked = set(payload.groups)
    if not asked <= allowed:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Bu fiyat grubu hesabınız için kataloğa eklenemez")
    return await build_price_list(db, payload.product_ids, payload.groups, await restrictions_for(db, user))


# "ERP ve Katalog Fiyatları": each group's display choice on the product.
ERP_DISPLAY_FIELD = {
    SegmentType.DEALER: "erp_display_bayi",
    SegmentType.WHOLESALE: "erp_display_toptan",
    SegmentType.CAFE: "erp_display_kafe",
    SegmentType.RETAIL: "erp_display_perakende",
}


def _erp_for(
    product: Product, group: SegmentType, listed: CatalogPrice, rates: Rates | None
) -> tuple[Decimal | None, CurrencyType | None]:
    """The group's ERP price (before VAT) for a catalogue line priced as
    `listed`: the group's in that currency, else its first of TRY, USD, EUR —
    as the admin's price catalogue picks it (lib/erpCatalog.ts `erpPriceFor`).

    A TL line whose group has its ERP price only in USD or EUR (a USD
    worksheet applied) takes it in TL at the day's rate, after VAT — in whole
    lira for retail (0.375 USD + 20% = 0.45 USD → 23 TL), to the kuruş for a
    business group — its figure before VAT derived from that; the foreign
    figure without a rate."""
    matrix = product.erp_prices or {}
    for code in dict.fromkeys((CurrencyType(listed.currency).value, "TRY", "USD", "EUR")):
        value = (matrix.get(code) or {}).get(group.value)
        if value is None:
            continue
        price, currency = Decimal(value), CurrencyType(code)
        if CurrencyType(listed.currency) == CurrencyType.TRY and currency != CurrencyType.TRY:
            factor = 1 + listed.vat_rate / 100
            incl = to_try(
                (price * factor).quantize(CENT, rounding=ROUND_HALF_UP), currency, rates,
                retail=group == SegmentType.RETAIL,
            )
            if incl is not None:
                return (incl / factor).quantize(ERP_PLACES, rounding=ROUND_HALF_UP), CurrencyType.TRY
        return price, currency
    return None, None


async def build_price_list(
    db: AsyncSession, product_ids: list[uuid.UUID], groups: list[SegmentType], access: Restrictions | None = None
) -> list[PriceListItem]:
    """A price catalogue's rows: the published products among these, in the
    order given (each once), with each group's regular list price (no flash
    sales: a catalogue outlives a sale). A group the product is not sold to is
    left out of its prices. Who may ask for which group is the caller's to
    decide. Each group's price comes with the product's ERP price and display
    choice for it, which the catalogue prices from in place of the list price.

    A business group's price (Bayi, Toptan, Kafe) is given as it was entered:
    one priced in USD or EUR stays in USD or EUR, as that buyer is quoted it.
    Retail is always in TRY — a shopper's price — at the day's TCMB rate, and
    left out when that rate cannot be had."""
    segments = {s.code: s.id for s in (await db.execute(select(CustomerSegment))).scalars()}
    rows = (
        await db.execute(
            select(Product)
            .where(
                Product.id.in_(product_ids), Product.on_storefront(),
                # The requesting account's group: what it may not see stays out of its catalogue.
                *([visible(access)] if access is not None else []),
            )
            .options(selectinload(Product.variants).selectinload(ProductVariant.prices))
        )
    ).scalars().all()
    by_id = {p.id: p for p in rows}
    rates = await _rates_if_needed(list(rows), erp=True)
    items: list[PriceListItem] = []
    for product_id in dict.fromkeys(product_ids):  # screen order, each once
        product = by_id.get(product_id)
        if product is None:
            continue
        # Prices are product-wide (the sheet writes every colour the same): the
        # first live colour speaks for the product.
        variant = min(
            (v for v in product.variants if v.is_active), key=lambda v: (v.position, v.sku), default=None
        )
        prices = {}
        if variant is not None:
            for group in groups:
                price, entered = _price_for(variant, segments[group], rates, retail=group == SegmentType.RETAIL)
                if entered is not None and group != SegmentType.RETAIL:
                    listed = entered  # the foreign figure, as entered
                elif price is not None and price.currency == CurrencyType.TRY:
                    listed = price
                else:
                    continue
                erp_price, erp_currency = _erp_for(product, group, listed, rates)
                prices[group] = PriceListPrice(
                    **listed.model_dump(),
                    erp_price=erp_price,
                    erp_currency=erp_currency,
                    vat_display=getattr(product, ERP_DISPLAY_FIELD[group]),
                )
        items.append(PriceListItem(
            product_id=product.id, code=product.base_code, name=product.name,
            image_url=product.image_url, prices=prices,
        ))
    return items


@router.get("/flash-sales", response_model=list[CatalogProductRead])
async def list_flash_sale_products(
    limit: int = Query(12, ge=1, le=50),
    lang: Locale | None = LANG,
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """The "Fırsat Ürünleri" list: every product whose opportunity switch is on.

    A deal whose deadline has passed, or whose deal stock has run out, stays on
    the list — it simply has no claimable price any more ("Fırsat Kaçtı"), which
    the caller sees as a missing `flash_sale`. Only the admin switching the
    opportunity off takes a product off the list. Claimable deals come first,
    then the soonest deadline, with the undated ones last.
    """
    now = datetime.now(timezone.utc)
    missed = or_(
        Product.opportunity_stock == 0,
        and_(Product.opportunity_end_date.is_not(None), Product.opportunity_end_date <= now),
    )
    result = await db.execute(
        select(Product)
        .where(Product.is_opportunity.is_(True), Product.on_storefront(), visible(await restrictions_for(db, user)))
        # Sold out last, whatever the deal's state: the row opens on what can be bought.
        .order_by(_buyable().desc(), missed.asc(), Product.opportunity_end_date.asc().nulls_last(), Product.id)
        .options(*_VARIANT_LOADS)
        .limit(limit)
    )
    return await _catalog_view(db, user, list(result.scalars().all()), lang)


# Orders that count as sold: approved (paid), shipped or delivered. Pending,
# cancelled, failed and returned ones are not, and a quote (an export request) moves no
# stock — it is not a sale.
SOLD_STATUSES = PAID_STATUSES

# "Çok Satanlar" counts from here on (2026-12-01 00:00 Europe/Istanbul, the
# owner's reset): an order placed earlier is not in the ranking. The orders
# themselves are untouched — the dashboard and the reports still count them all.
BESTSELLERS_SINCE = datetime(2026, 12, 1, tzinfo=ZoneInfo("Europe/Istanbul"))


@router.get("/bestsellers", response_model=list[CatalogProductRead])
async def list_bestsellers(
    limit: int = Query(10, ge=1, le=50),
    lang: Locale | None = LANG,
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """The homepage's "Çok Satanlar": published products by the quantity sold
    on orders placed since `BESTSELLERS_SINCE`, every colour counted together,
    the most first. Read live from the orders: an order counts once it is
    approved, and stops counting if it is cancelled or returned.

    Only products that have sold are listed; a list shorter than asked for is
    the caller's to top up (the homepage fills it from its featured category).
    """
    sold = (
        select(ProductVariant.product_id, func.sum(OrderItem.quantity).label("sold"))
        .join(OrderItem, OrderItem.variant_id == ProductVariant.id)
        .join(Order, Order.id == OrderItem.order_id)
        .where(Order.status.in_(SOLD_STATUSES), Order.counts_as_sale(), Order.created_at >= BESTSELLERS_SINCE)
        .group_by(ProductVariant.product_id)
        .subquery()
    )
    result = await db.execute(
        select(Product)
        .join(sold, sold.c.product_id == Product.id)
        .where(Product.on_storefront(), visible(await restrictions_for(db, user)))
        # Sold out last: the row opens on what can be bought.
        .order_by(_buyable().desc(), sold.c.sold.desc(), Product.name, Product.id)
        .options(*_VARIANT_LOADS)
        .limit(limit)
    )
    return await _catalog_view(db, user, list(result.scalars().all()), lang)


# The cart's "Sepetinizi Tamamlayın" strip (2026-12-02): small add-ons a hookah
# order often lacks, one shelf after another in this order — the consumables
# first. Each shelf's own "Önerilen" order (the admin's ranking) picks within it.
CART_ADDON_SHELVES: tuple[str, ...] = (
    "folyolar",
    "deliciler",
    "contalar",
    "sipsiler",
    "tahliye-bilyeleri",
    "elekler",
    "temizlik-fircalari",
)
# "Under 200 TL": the price the viewer would pay for it now (VAT included).
CART_ADDON_MAX_PRICE = Decimal("200")
# How far into each shelf to look; the strip shows at most a dozen in all.
CART_ADDON_PER_SHELF = 8


def _addon_price(product: CatalogProductRead) -> Decimal | None:
    """What one click on the strip would add the product at, in TRY with VAT:
    its one colour's live deal price, else its price. None when that cannot be
    one click — several colours to choose from, none in stock, no price, or a
    price not in lira."""
    if len(product.variants) != 1:
        return None
    variant = product.variants[0]
    price = variant.flash_sale.price if variant.flash_sale else variant.price
    if not variant.in_stock or price is None or price.currency != CurrencyType.TRY:
        return None
    return price.price_incl_tax


def pick_cart_addons(
    shelves: list[list[CatalogProductRead]],
    *,
    limit: int,
    max_price: Decimal = CART_ADDON_MAX_PRICE,
) -> list[CatalogProductRead]:
    """The strip's products: from each shelf in turn its next one that can be
    added in one click for less than `max_price` — so a folyo, a delici, a
    conta… before a second of any — until `limit`. A product on two shelves is
    offered once."""
    queues = [[p for p in shelf if (price := _addon_price(p)) is not None and price < max_price] for shelf in shelves]
    picked: list[CatalogProductRead] = []
    seen: set[uuid.UUID] = set()
    while len(picked) < limit and any(queues):
        for queue in queues:
            while queue and queue[0].id in seen:
                queue.pop(0)
            if not queue or len(picked) >= limit:
                continue
            product = queue.pop(0)
            seen.add(product.id)
            picked.append(product)
    return picked


@router.get("/cart-addons", response_model=list[CatalogProductRead])
async def list_cart_addons(
    variants: list[uuid.UUID] | None = Query(None, max_length=100, description="The variant ids already in the cart"),
    limit: int = Query(6, ge=1, le=12),
    lang: Locale | None = LANG,
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """The cart's "Sepetinizi Tamamlayın": published, in-stock accessories from
    CART_ADDON_SHELVES under CART_ADDON_MAX_PRICE at the caller's own price,
    never a product already in the cart (any of its colours), picked by
    `pick_cart_addons`. Priced and translated as every catalog list is."""
    access = await restrictions_for(db, user)
    in_cart = select(ProductVariant.product_id).where(ProductVariant.id.in_(variants)) if variants else None
    shelf_ids: list[list[uuid.UUID]] = []
    found: dict[uuid.UUID, Product] = {}
    for slug in CART_ADDON_SHELVES:
        rank = (
            select(CategoryProductOrder.position)
            .where(
                CategoryProductOrder.category_id == select(Category.id).where(Category.slug == slug).scalar_subquery(),
                CategoryProductOrder.product_id == Product.id,
            )
            .correlate(Product)
            .scalar_subquery()
        )
        stmt = apply_catalog_filters(select(Product), category=slug, q=None, published_only=True, access=access).where(
            _buyable()
        )
        if in_cart is not None:
            stmt = stmt.where(Product.id.not_in(in_cart))
        rows = (
            await db.execute(
                stmt.options(*_VARIANT_LOADS)
                .order_by(*ranked_order(rank), Product.name, Product.id)
                .limit(CART_ADDON_PER_SHELF)
            )
        ).scalars().all()
        shelf_ids.append([p.id for p in rows])
        found.update((p.id, p) for p in rows)
    # Priced together: one rates lookup and one flash-sale query for the lot.
    views = {v.id: v for v in await _catalog_view(db, user, list(found.values()), lang)}
    return pick_cart_addons([[views[i] for i in ids] for ids in shelf_ids], limit=limit)


def _current_retail_price(product: CatalogProductRead):
    """What the product's card shows a retail buyer, in TRY with KDV: the colour
    it opens on (the first in stock, else the first), at its live deal price if
    one beats the regular price. None when that colour has no retail price."""
    variant = next((v for v in product.variants if v.in_stock), None) or next(iter(product.variants), None)
    if variant is None:
        return None
    price = variant.flash_sale.price if variant.flash_sale else variant.price
    return price.price_incl_tax if price else None


def _earns_points(product: CatalogProductRead) -> bool:
    """"Sultan Puan Kazandırır" for the colour its card opens on: the Fırsat
    block's switch while that colour's deal price is live, else the general one."""
    variant = next((v for v in product.variants if v.in_stock), None) or next(iter(product.variants), None)
    return product.opp_gives_points if variant is not None and variant.flash_sale else product.gives_points


@router.get("/sultanpuan", response_model=SultanPuanShowcase)
async def list_sultanpuan_products(lang: Locale | None = LANG, db: AsyncSession = Depends(get_db)):
    """The homepage's Sultan Puan row: every published product whose current
    retail price (see `_current_retail_price`) is inside the standard earning
    band, bounds included — bought on its own, it earns the rate.

    Band and rate are read live from the parameters ("Parametreler"), so a new
    band is a new list. Priced as retail whoever asks: Sultan Puan is earned on
    retail orders only. Cheapest first. With the programme off, no products.
    """
    loyalty = (await load_parameters(db)).loyalty
    showcase = SultanPuanShowcase(
        enabled=loyalty.enabled,
        rate_percent=(loyalty.base_rate * 100).quantize(Decimal("0.01")),
        band_min=loyalty.band_min,
        band_max=loyalty.band_max,
    )
    if not loyalty.enabled:
        return showcase
    result = await db.execute(
        select(Product)
        .where(Product.on_storefront(), visible(await restrictions_for(db, None)))  # a guest's view, as it is priced
        .options(*_VARIANT_LOADS)
        .order_by(Product.name, Product.id)
    )
    priced = [
        (price, product)
        for product in await _catalog_view(db, None, list(result.scalars().all()), lang)
        if (price := _current_retail_price(product)) is not None
        and loyalty.band_min <= price <= loyalty.band_max
        # A product whose "Sultan Puan Kazandırır" is off earns nothing alone.
        and _earns_points(product)
    ]
    showcase.products = [product for _, product in sorted(priced, key=lambda pair: pair[0])]
    return showcase


class ProductShelf(BaseModel):
    """Where a product the shop no longer shows sends its visitors."""

    category_slug: str


@router.get("/{product_ref}/shelf", response_model=ProductShelf)
async def product_shelf(
    product_ref: str = Path(max_length=255, description="The product's slug (current or old), or its id"),
    db: AsyncSession = Depends(get_db),
):
    """For a product that exists but is not on the storefront (unpublished, or
    deleted in the panel): the category its page now leads to, so its address
    — indexed, shared, bookmarked — keeps somewhere to go (the storefront
    answers it with a 308). Read like the product's own page: by slug, an old
    slug, or id.

    The category is one a shopper can open — live, and every category above
    it live too: its primary category, else the nearest such one above it,
    else another it is listed under. 404 for a product on sale (its own page
    answers), for one with nowhere to go, and for an address no product ever
    had."""
    try:
        match = Product.id == uuid.UUID(product_ref)
    except ValueError:
        slug = product_ref.lower()
        renamed = await slug_redirects.product_id_for(db, slug)
        match = or_(Product.slug == slug, Product.id == renamed) if renamed else Product.slug == slug
    product = await db.scalar(
        select(Product)
        .where(match)
        .order_by(Product.on_storefront().desc(), (Product.slug == product_ref.lower()).desc())
        .options(selectinload(Product.category_links))
        .limit(1)
    )
    if product is None or (product.is_published and not product.is_deleted):
        raise HTTPException(status_code=404, detail="Product not found")

    tree = {c.id: c for c in (await db.scalars(select(Category))).all()}

    def open_to_shoppers(category_id: int | None) -> bool:
        seen: set[int] = set()
        while category_id is not None:
            category = tree.get(category_id)
            if category is None or not category.is_active or category_id in seen:
                return False
            seen.add(category_id)
            category_id = category.parent_id
        return True

    # The primary category, then each one above it; then the others it is listed under.
    candidates: list[int] = []
    current = product.category_id
    while current is not None and current not in candidates:
        candidates.append(current)
        current = tree[current].parent_id if current in tree else None
    candidates += [link.category_id for link in product.category_links if link.category_id not in candidates]
    for category_id in candidates:
        if open_to_shoppers(category_id):
            return ProductShelf(category_slug=tree[category_id].slug)
    raise HTTPException(status_code=404, detail="No category to send this product's visitors to")


@router.get("/{product_ref}", response_model=CatalogProductDetail)
async def get_product(
    product_ref: str = Path(max_length=255, description="The product's slug, or its id"),
    lang: Locale | None = LANG,
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Product detail page, priced like the catalog (caller's segment, live sale,
    stock), together with its "birlikte satılanlar" — priced the same way, so the
    cards beside the product can be added to the cart straight from here.

    Read by slug, which is the page's address; an id still works (links from
    before slugs, the admin), and so does a slug the admin has since changed.
    Either way the answer's `slug` is the current one, which is where the page
    that asked otherwise sends its visitor for good."""
    try:
        match = Product.id == uuid.UUID(product_ref)
    except ValueError:
        slug = product_ref.lower()
        renamed = await slug_redirects.product_id_for(db, slug)
        match = or_(Product.slug == slug, Product.id == renamed) if renamed else Product.slug == slug
    product = await db.scalar(
        select(Product)
        .where(match, Product.on_storefront())
        # A live slug wins over a redirect that happens to share it.
        .order_by((Product.slug == product_ref.lower()).desc())
        .options(*_VARIANT_LOADS)
        .limit(1)
    )
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    access = await restrictions_for(db, user)
    # A product of a hidden category or brand: a notice, never its page or prices.
    await ensure_product_visible(db, access, product.id)

    pinned = (
        await db.execute(
            select(Product)
            .join(ProductCrossSell, ProductCrossSell.related_product_id == Product.id)
            .where(ProductCrossSell.product_id == product.id, Product.on_storefront(), visible(access))
            .order_by(ProductCrossSell.position)
            .options(*_VARIANT_LOADS)
        )
    ).scalars().all()

    # One view call, so every card on the page is priced against the same segment
    # and the same rates.
    views = await _catalog_view(db, user, [product, *pinned], lang)
    listed = memberships().subquery()
    linked = set(
        (await db.execute(select(listed.c.category_id).where(listed.c.product_id == product.id))).scalars()
    )
    primary = [product.category_id] if product.category_id in linked else []
    # The admin's Turkish "SEO Açıklaması" copied onto three or more products on
    # sale is boilerplate ("… peşin fiyatına 3 taksit …"): it says nothing of
    # this product, so the storefront writes one that does instead.
    shared = False
    own_meta = (product.meta_description or "").strip()
    if lang is None and own_meta:
        shared = (
            await db.scalar(
                select(func.count()).where(Product.on_storefront(), func.trim(Product.meta_description) == own_meta)
            )
            or 0
        ) >= META_SHARED_FROM
    return CatalogProductDetail(
        **views[0].model_dump(),
        cross_sells=views[1:],
        category_ids=primary + sorted(linked - set(primary)),
        meta_description_shared=shared,
    )
