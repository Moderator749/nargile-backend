"""Raporlar: sales and profitability, read-only.

Money is TRY. Revenue ("ciro") is what the goods sold for: each line after its
share of the order's discounts, VAT included, shipping left out. Profit and
margin are before VAT: the line's revenue without its VAT, less its cost.
A margin is worked out on the lines whose cost is known; how much of the
revenue that covers is reported beside it.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel

from app.models.order import PaymentMethod
from app.models.user import SegmentType


class Period(BaseModel):
    date_from: date
    date_to: date


class Kpis(BaseModel):
    revenue: Decimal
    orders: int
    average_order_value: Decimal
    revenue_excl_vat: Decimal
    # On the lines with a cost; None when no line has one.
    gross_profit: Decimal | None
    margin_percent: Decimal | None
    # How much of revenue_excl_vat had a cost to set against it.
    costed_share_percent: Decimal | None
    # Lines sold before costs were recorded, costed at today's cost.
    estimated_cost_lines: int
    # "Kurtarılan Ciro": paid orders that "Siparişi Kurtar" brought back.
    recovered_revenue: Decimal
    recovered_orders: int


class KpiChanges(BaseModel):
    """Against the previous period of the same length: percent, or None when
    there was nothing to compare with. The margin moves in points."""

    revenue: Decimal | None
    orders: Decimal | None
    average_order_value: Decimal | None
    gross_profit: Decimal | None
    recovered_revenue: Decimal | None
    margin_points: Decimal | None


class ExcludedOrders(BaseModel):
    """Paid orders of "Şube / Test" accounts in the period: left out of every
    figure on purpose (Order.counts_as_sale), counted here so a quiet period
    does not read as a broken report."""

    orders: int
    # What they came to: goods after discounts, VAT included, shipping left out.
    amount: Decimal


class SummaryRead(BaseModel):
    period: Period
    previous_period: Period
    current: Kpis
    previous: Kpis
    changes: KpiChanges
    excluded: ExcludedOrders


Granularity = Literal["hour", "day", "week"]


class TrendPoint(BaseModel):
    # Where the bucket begins, in Turkey time.
    start: datetime
    revenue: Decimal
    orders: int
    average_order_value: Decimal


class TrendRead(BaseModel):
    granularity: Granularity
    points: list[TrendPoint]


class SegmentRow(BaseModel):
    segment: SegmentType
    label: str
    revenue: Decimal
    orders: int
    share_percent: Decimal
    gross_profit: Decimal | None
    margin_percent: Decimal | None


class TopRow(BaseModel):
    # The product's id, the category's or the brand's; "" for none.
    key: str
    name: str
    code: str | None = None
    quantity: int
    revenue: Decimal
    orders: int


class SlowMoverRow(BaseModel):
    product_id: uuid.UUID
    code: str
    name: str
    category: str | None
    brand: str | None
    is_published: bool
    stock: int
    # The stock at today's cost; None when the cost is unknown.
    stock_value: Decimal | None
    last_sold_at: datetime | None


class PaymentMethodRow(BaseModel):
    payment_method: PaymentMethod
    placed: int
    paid: int
    pending: int
    cancelled: int
    failed: int
    returned: int
    revenue: Decimal
    # Of the orders that are settled one way or the other (not still pending).
    conversion_percent: Decimal | None
    cancellation_percent: Decimal | None


class ProfitRow(BaseModel):
    key: str
    name: str
    code: str | None = None
    quantity: int
    revenue_excl_vat: Decimal
    cost: Decimal | None
    gross_profit: Decimal | None
    margin_percent: Decimal | None
    # Units sold with no cost known at all, left out of the margin.
    uncosted_quantity: int
    # Some of the cost is today's cost standing in for one never recorded.
    estimated: bool
    below_threshold: bool


class HavaleScenario(BaseModel):
    """A group's price paid by havale/EFT at one rate it can get
    (app.services.havale): for Perakende each step of the ladder (by default
    5% from ₺1 and 7% from ₺30,000), for Kafe / Toptan / Bayi the fixed 5%."""

    rate_percent: Decimal
    # The cart subtotal the rate starts at, and where the next step takes over.
    from_subtotal: Decimal
    below_subtotal: Decimal | None
    discount_incl_vat: Decimal
    discount_excl_vat: Decimal
    price_incl_vat: Decimal
    price_excl_vat: Decimal
    # Net profit per unit before VAT: the price paid less the cost.
    profit: Decimal
    # Of the price ("brüt marj") and on the cost ("maliyet üzeri", the Cetvel's).
    margin_percent: Decimal | None
    markup_percent: Decimal | None


MarginStatus = Literal["loss", "low", "ok"]


class TierMargin(BaseModel):
    segment: SegmentType
    price_incl_vat: Decimal | None
    price_excl_vat: Decimal | None
    vat_rate_percent: Decimal | None
    profit: Decimal | None
    margin_percent: Decimal | None
    markup_percent: Decimal | None
    # Every havale rate this group's price can get; empty when it never takes
    # the discount (a B2B list whose product switch is off).
    havale: list[HavaleScenario] = []
    # The first of them (Perakende's standard step, B2B's only one), flat.
    havale_rate_percent: Decimal | None
    havale_price_excl_vat: Decimal | None
    havale_margin_percent: Decimal | None
    # The group's minimum margin, and where it stands against it — judged on
    # the list price and its standard havale price, whichever is lower:
    # "loss" under 0, "low" under the minimum, "ok" otherwise; None unpriced.
    min_margin_percent: Decimal
    status: MarginStatus | None = None
    below_threshold: bool


class TierMarginRow(BaseModel):
    """A product's list prices against its cost, group by group, as of today —
    as listed, and after the havale discount where the group takes it."""

    product_id: uuid.UUID
    code: str
    name: str
    category: str | None
    brand: str | None
    cost: Decimal
    tiers: list[TierMargin]
    lowest_margin_percent: Decimal | None
    # The worst of its groups' statuses.
    status: MarginStatus | None = None
    alert: bool


class MissingCostRow(BaseModel):
    product_id: uuid.UUID
    code: str
    name: str
    category: str | None
    brand: str | None
    is_published: bool
    stock: int
    # Sold in the last 90 days: which gaps matter most.
    sold_quantity_90d: int
    revenue_90d: Decimal


# ── Stoğu Biten Ürünler ──────────────────────────────────────────────────────


class OutOfStockRow(BaseModel):
    """A colour on sale (published product, active variant) with nothing in
    the central stock, and how fast it was selling."""

    product_id: uuid.UUID
    variant_id: uuid.UUID
    code: str
    sku: str
    name: str
    # The colour; None for a product's single "Standart" variant.
    variant: str | None
    category: str | None
    brand: str | None
    slug: str
    # What the central stock holds: 0, or below 0 when oversold.
    stock: int
    sold_30d: int
    sold_90d: int
    orders_90d: int
    last_sold_at: datetime | None


class OutOfStockRead(BaseModel):
    # Every match, though `rows` stops at the limit.
    total: int
    rows: list[OutOfStockRow]


# ── En Çok İlgi Gören Sayfa ve Ürünler ───────────────────────────────────────


class ViewedProductRow(BaseModel):
    product_id: uuid.UUID
    code: str
    name: str
    slug: str
    category: str | None
    brand: str | None
    is_published: bool
    # Units in the central stock today, across its colours on sale.
    stock: int
    views: int
    # Paid orders in the period that had it, and the units in them.
    orders: int
    quantity: int
    # orders / views; None without views.
    conversion_percent: Decimal | None


class ViewedPageRow(BaseModel):
    kind: Literal["category", "brand", "page"]
    path: str
    title: str
    views: int


class ViewsMeta(BaseModel):
    # The first day anything was counted; None until the first view.
    tracking_since: date | None
    # Every view of this kind in the period, beyond the rows shown.
    total_views: int


class ViewedProductsRead(ViewsMeta):
    rows: list[ViewedProductRow]


class ViewedPagesRead(ViewsMeta):
    rows: list[ViewedPageRow]
