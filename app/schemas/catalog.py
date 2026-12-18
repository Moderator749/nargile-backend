import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator


from app.models.catalog import CurrencyType
from app.models.user import SegmentType

# Absolute http(s) URL with no quotes, brackets or whitespace, so the frontend can
# safely drop it into an <img src> or a CSS url().
IMAGE_URL_PATTERN = r"^https?://[^\s\"'()<>\\]+$"


class CategoryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    slug: str
    parent_id: int | None
    sort_order: int = 0
    image_url: str | None = None
    # The wide banner under the page's heading; null = none.
    banner_url: str | None = None
    # The page's introduction, as the admin wrote it; null = none of its own.
    description: str | None = None
    # The passage closing its page (heading, HTML); null = the shop's own. Turkish only.
    seo_title: str | None = None
    seo_text: str | None = None
    # SEO overrides from the panel: <title>, meta description, the page's H1
    # and the one-or-two-sentence summary above the grid; null = the shop's own.
    meta_title: str | None = None
    meta_description: str | None = None
    h1: str | None = None
    summary: str | None = None
    # The languages it is translated into, Turkish first (?lang= answers in one
    # of them; app.services.localize).
    locales: list[str] = ["tr"]
    # Published products listed under it or any of its subcategories (each
    # once), and the newest `updated_at` among them: the sitemap lists a
    # category with products, dated by its newest one. Only the public list
    # (GET /categories/) fills them in.
    product_count: int = 0
    updated_at: datetime | None = None


class ProductRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    # The page's address, /<slug> at the storefront's root (GET /products/<slug> reads it too).
    slug: str
    base_code: str
    name: str
    brand: str | None
    # The brand's own page, /<brand_slug>; null for a product without a brand.
    brand_slug: str | None = None
    description: str | None
    # "Açıklama ve SEO": overrides for the product page's title and description;
    # null falls back to the name and the description.
    meta_title: str | None = None
    meta_description: str | None = None
    category_id: int | None
    tags: list | None
    # The cover; `image_urls` is the whole gallery, cover first.
    image_url: str | None = None
    image_urls: list[str] | None = None
    youtube_video_url: str | None = None
    # The colour labels, in the admin's order. Each one is a variant with its own
    # stock; `variants[].color_name` is what to add to the cart.
    color_names: list[str] | None = None
    # On the "Fırsat Ürünleri" list while this is true, whether or not the offer
    # is still claimable; `variants[].flash_sale` says whether it is.
    is_opportunity: bool = False
    # Badge colour for a product on offer ("Fırsat rengi"), "#rrggbb".
    opportunity_color: str | None = None
    # Last edit of the product itself — the sitemap's <lastmod>.
    updated_at: datetime | None = None
    # "Kargo Bedava" on the product sheet (and the Fırsat block's own, which
    # applies while the deal's price does): a retail cart holding it, at least
    # the "Adet şartı" units of it (null = any), ships free at any total
    # (CheckoutEngine.quote_shipping). The storefront shows its badge from these.
    is_free_shipping: bool = False
    free_shipping_min_quantity: int | None = None
    opp_is_free_shipping: bool = False
    opp_free_shipping_min_quantity: int | None = None
    # "Sepet İndirimi": the product counts towards (and takes) the ciro discount
    # (CheckoutEngine.calculate_volume_discount); the Fırsat block's while the
    # deal's price applies.
    has_volume_discount: bool = True
    opp_has_volume_discount: bool = True
    # "Havale / EFT İndirimi", "Sultan Puan Kazandırır" and "Sultan Puan ile
    # Alınabilir" (retail; the Fırsat block's while the deal price applies):
    # read by checkout since 2026-12-18, so the storefront shows the havale
    # price and the Sultan Puan badge only where they hold.
    has_havale_discount: bool = True
    opp_has_havale_discount: bool = True
    gives_points: bool = True
    opp_gives_points: bool = True
    can_use_points: bool = True
    opp_can_use_points: bool = True
    # "Sepet Kuralı" (the "%50 Kuralı") with its "Adet şartı" (null = the
    # product stays out of it): checkout_engine.cart_rule_short.
    is_cart_rule_applied: bool = False
    cart_rule_min_quantity: int | None = None
    opp_is_cart_rule_applied: bool = False
    opp_cart_rule_min_quantity: int | None = None

    @model_validator(mode="after")
    def _gallery_always_has_the_cover(self) -> "ProductRead":
        """A list, never null, and never empty while the product has a photo.

        Products written before galleries existed — or through the plain create
        endpoint — have only `image_url`.
        """
        if not self.image_urls and self.image_url:
            self.image_urls = [self.image_url]
        if self.color_names is None:
            self.color_names = []
        return self


class CatalogPrice(BaseModel):
    currency: CurrencyType
    price_excl_tax: Decimal
    price_incl_tax: Decimal
    vat_rate: Decimal


class FlashSaleInfo(BaseModel):
    """A claimable offer: checkout charges `price` until `ends_at`.

    `ends_at` is null for an offer with no deadline; it then runs until its deal
    stock runs out or the admin turns the opportunity off.
    """

    price: CatalogPrice
    ends_at: datetime | None = None


class CatalogVariantRead(BaseModel):
    """One buyable colour, priced for one segment only — never the full matrix.

    A product with colour pills has one of these per colour, in the admin's
    order, and the customer picks one on the product page; a colourless product
    has a single entry whose `color_name` is null. Retired colours are left out
    entirely.
    """

    id: uuid.UUID
    sku: str
    # The "Renk" this variant is; null on a product with no colour axis.
    color_name: str | None = None
    attributes: dict | None
    # Its weight in kg where the admin recorded one (no shipping rule reads it).
    weight_kg: Decimal | None = None
    # Always TRY, because that is what the cart charges. None = not sold to this
    # segment (or its foreign price could not be converted today).
    price: CatalogPrice | None
    # Set only when the admin priced this segment in USD/EUR: the amount as they
    # typed it, to show beside the TRY figure. `price` is this, converted.
    origin_price: CatalogPrice | None = None
    list_price: CatalogPrice | None  # public RETAIL price, for "was/now" display
    # Live sale that beats `price` for this caller; None when there is none.
    flash_sale: FlashSaleInfo | None = None
    # Whether it can be bought: stock in the central pool (stock_on_hand),
    # the same for every buyer.
    in_stock: bool = True
    # How many of it, for a firm's account only — the most the product page
    # lets them order. A visitor gets the flag alone: quantities stay private
    # to those who can order, and checkout holds everyone to them anyway.
    available_quantity: int | None = None


class CatalogProductRead(ProductRead):
    variants: list[CatalogVariantRead] = []
    # The caller's B2B price list takes the havale discount on this product (its
    # "Bayide / Toptanda / Kafede Havale / EFT İndirimi" switch), as checkout
    # gives it line by line. Always false for a guest and a retail account,
    # whose havale discount is the cart-wide one.
    segment_havale: bool = False
    # Approved customer reviews only (app.services.reviews): the average to one
    # decimal and how many; None / 0 without one — then no stars anywhere.
    rating_average: Decimal | None = None
    rating_count: int = 0
    # The languages it is translated into, Turkish first: the storefront links
    # and indexes an English or Arabic page only where one exists. With ?lang=
    # the text fields above are already in that language (app.services.localize).
    locales: list[str] = ["tr"]


class CatalogProductDetail(CatalogProductRead):
    """The product page: the product plus what is sold with it.

    Only the detail endpoint carries the cross-sells — a list page would repeat
    them for every row — and they are plain products, so the nesting stops here.
    """

    cross_sells: list[CatalogProductRead] = []
    # Every category the product is listed under, the primary one first: the
    # page's "İlgili Kategoriler" links.
    category_ids: list[int] = []
    # Its Turkish meta description is boilerplate, copied onto three or more
    # products on sale: the storefront writes its own instead.
    meta_description_shared: bool = False


# ── B2B price catalogue (PDF) ────────────────────────────────────────────────


class PriceListRequest(BaseModel):
    """The products on the customer's screen, in screen order, and the price
    groups their catalogue shows."""

    product_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)
    groups: list[SegmentType] = Field(min_length=1, max_length=4)


class AdminCatalogRequest(BaseModel):
    """An admin's catalogue from the storefront ("PDF Oluştur"): the products of
    one section, in screen order, at one price group's prices — any group."""

    product_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)
    segment: SegmentType


class SultanPuanShowcase(BaseModel):
    """The homepage's Sultan Puan row: the live earning rule and the products
    whose retail price alone falls in its band."""

    enabled: bool
    # The earn rate as a percentage ("10.00"), and the band of one order's
    # subtotal it applies to, TRY inclusive.
    rate_percent: Decimal
    band_min: Decimal
    band_max: Decimal
    products: list[CatalogProductRead] = []


class PriceListPrice(CatalogPrice):
    """A group's price in a price catalogue: its list price, with the product's
    "ERP ve Katalog Fiyatları" for that group (the product sheet's)."""

    # The group's ERP price, before VAT, for a catalogue in this currency — the
    # group's in it, else its first of TRY, USD, EUR — which the catalogue shows
    # in place of the list price. None without one.
    erp_price: Decimal | None = None
    erp_currency: CurrencyType | None = None
    # How the catalogue shows the group's price: True only after VAT ("KDV
    # dahil göster"), False only before it ("KDV hariç göster"), None as it
    # always has.
    vat_display: bool | None = None


class PriceListItem(BaseModel):
    product_id: uuid.UUID
    code: str
    name: str
    image_url: str | None
    # One entry per requested group the product is sold to: a business group's
    # in the currency it was entered in, retail's always in TRY. Only the
    # requested groups: an account never receives another group's figures.
    prices: dict[SegmentType, PriceListPrice]


class SuggestedCategory(BaseModel):
    name: str
    slug: str


class CatalogSummary(BaseModel):
    """A listing as a whole (`GET /products/summary`): its size and price range for the caller."""

    total: int
    # The cheapest and dearest card price, VAT included, in TRY; None with no priced product.
    price_min: Decimal | None = None
    price_max: Decimal | None = None


class SearchSuggestions(BaseModel):
    """The header search's suggestions (`GET /products/suggest`)."""

    # How many products the full search finds.
    total: int
    products: list[CatalogProductRead]
    categories: list[SuggestedCategory]
