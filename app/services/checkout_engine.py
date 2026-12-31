"""Checkout engine implementing Turhan Abi's commercial rules.

Four of these rules are retail promotions and reach every account on the
Perakende price list, Bireysel or Kurumsal — the volume discount, the havale
discount, Sultan Puan, and free shipping.
A Kafe, Toptan or Bayi account buys at a tier price those were never costed on
top of, so it pays that price net, whatever it pays with and whatever it has in
its wallet; an export customer's order is a quote. ``app.services.perks`` is
the one place that decides it.

Business rules (all tiers are judged on the merchandise subtotal). The figures
are the defaults; the admin panel's "Parametreler" page sets the live ones, read
once per cart (see ``app.services.store_parameters``):
- Volume discount ("ciro indirimi"): 5% for 30,000-49,999.99 TRY, 8% for >= 50,000
  — retail only, and only on the lines whose product has "Sepet İndirimi" on
  (the Fırsat block's while the deal price applies): the tier is judged on,
  and the rate taken off, their total alone (since 2026-12-18)
- Bank transfer discount: 5% for 1-29,999.99 TRY, 7% for >= 30,000, applied
  sequentially: on the amount left after the volume discount — retail, and
  since 2026-12-18 only on the lines whose product has "Havale / EFT İndirimi"
  on, whose own total decides the tier. A
  Kafe, Toptan or Bayi line takes a fixed 5% instead, only where its product's
  switch for that list is on, never the 7% step (``app.services.havale``, the
  one rule checkout and the reports share)
- Sultan Puan: granted when an order is paid (see app.services.wallet), by
  the loyalty parameters — retail only, and only while the program is on; on
  the "Sultan Puan Kazandırır" lines less their share of the points spent
  (Order.points_base, since 2026-12-18). An order that takes the volume
  discount earns none and does not count toward the annual bonus: one or the
  other (since 2026-12-23). Points already in the wallet may still be spent on it
- Sultan Puan redemption: 1 point = `conversion_rate` TRY (₺1.00 by default),
  capped at what the "Sultan Puan ile Alınabilir" lines come to after the ciro
  and havale discounts — retail only, and only while it is on
- Each product rule is read from the Fırsat block ("opp_") while the line is
  at the deal price, else from "Genel Kurallar"
- Shipping method: each kind of account is offered its own (see
  ``METHODS_BY_ACCOUNT_TYPE``); a nakliye ambarı and an export shipment are
  always paid by the receiver, since the shop cannot quote either at checkout
- Free shipping is retail only: a B2B account buys at a tier price that does not
  include carriage, so its shipments go "karşı ödemeli" whatever the cart is
  worth and whichever carrier takes them
- Cargo: the shop never charges carriage on the order — the cost is always ₺0.
  Free from 3,000 TRY means the shop pays the carrier; below that the shipment
  goes "karşı ödemeli" and the buyer pays the carrier on delivery (which the
  buyer confirms with a checkbox at checkout). A product with "Kargo Bedava"
  on ships the parcel free at any total, from its "Adet şartı" — counted over
  all its colours in the cart.
- The "%50 Kuralı" (back on 2026-12-18, see ``cart_rule_short``): while the
  products with "Sepet Kuralı" on and an "Adet şartı" make up more than half of
  a retail cart, it ships free — even past the threshold — only once it holds
  that many of them; a "Kargo Bedava" line still frees it
- The shop's own İstanbul run is free for a firm whose registered address is in
  İstanbul, from a subtotal the admin panel sets ("İstanbul içi 20000 ve üzeri
  alışverişlerde ücretsiz teslimat"; see ``app.services.shop_settings``).
  Below that limit the van is not offered at all
- Flash sales: a live sale price replaces the segment price when lower; once
  the sale ends the segment price applies again
"""

import uuid
from collections.abc import Iterable
from fractions import Fraction
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.catalog import (
    CurrencyType,
    Inventory,
    Product,
    ProductVariant,
    WarehouseType,
)
from app.models.loyalty import LoyaltyLedger, PointSource, TransactionType
from app.models.order import (
    Order,
    OrderItem,
    OrderStatus,
    PaymentMethod,
    ShippingMethod,
    ShippingPayer,
    TransportMode,
)
from app.models.user import AccountType, SegmentType, User
from app.services import stock_alerts
from app.services.delivery import delivers_in_istanbul
from app.services.perks import LOYALTY_OFF_FOR_B2B, loyalty_perks, retail_perks
from app.services.shop_settings import ISTANBUL_FREE_MIN_DEFAULT, istanbul_free_minimum
from app.services.store_parameters import (
    DEFAULT_LOYALTY,
    DEFAULT_PARAMETERS,
    LoyaltyParameters,
    StoreParameters,
    load_parameters,
)
from app.services.exchange_rates import Rates, RatesUnavailable, cached_rates, get_rates
from app.services.flash_sales import discounted_price, live_flash_sales
from app.services import point_campaigns
from app.services.wallet import Wallet, get_wallet, net_paid, points_for
from app.services.pricing_engine import calculate_line_total, pick_price_row, to_try
from app.services import havale
from app.services.havale import HAVALE_SWITCH  # noqa: F401 (re-exported)
from app.services.tier_access import RESTRICTED_MESSAGE, hidden_product_ids, restrictions_for

# ── Constants ────────────────────────────────────────────────────────────────

LOYALTY_OFF = "Sultan Puan programı şu anda kapalı; puan kullanılamıyor"
#: A campaign's points asked for under a phone number that has spent them already.
CAMPAIGN_PHONE_USED = (
    "Kampanya puanı bu telefon numarasıyla başka bir hesapta kullanılmış; "
    "her telefon numarası için bir kez kullanılabilir"
)

#: The "%50 Kuralı": the products under it must be MORE than this share of the
#: cart (by line totals) before their "Adet şartı" counts.
CART_RULE_SHARE = Decimal("0.5")


def try_amount(value: Decimal) -> str:
    """An amount the way it is written in Turkish: 20.000,00."""
    return f"{value:,.2f}".translate(str.maketrans(",.", ".,"))


#: The one stock pool every buyer draws from — a visitor, Perakende and the
#: Bayi / Toptan / Kafe lists alike, first come, first served. Only the prices
#: differ by list. The other WarehouseType values are the per-segment quotas
#: this replaced: their rows are no longer read or written.
CENTRAL_STOCK = WarehouseType.RETAIL_STOCK


# HAVALE_SWITCH lives in app.services.havale (re-exported here for older imports).


def shows_stock_count(code: SegmentType | None) -> bool:
    """Whether a buyer is told how many there are: a firm's account (Bayi,
    Toptan, Kafe) plans its order by the count; a visitor and a bireysel buyer
    are held to the same stock without being told the number."""
    return code is not None and code != SegmentType.RETAIL


def stock_on_hand(inventory: Iterable[Inventory]) -> int:
    """How many of a variant anyone may buy: the central pool (CENTRAL_STOCK),
    the same number for every buyer. No row, or 0, is sold out for everyone."""
    on_hand = next((i.quantity for i in inventory if WarehouseType(i.warehouse_type) is CENTRAL_STOCK), 0)
    return max(on_hand, 0)


# What each kind of account may be shipped by. A bireysel parcel goes to a door
# or to a branch. A firm's goes to its door by Yurtiçi, to a nakliye ambarı, or
# — in İstanbul only, and then free — on the shop's own van. An export order
# goes one way, and its cost is quoted afterwards.
_BUSINESS_METHODS = frozenset({
    ShippingMethod.YURTICI_DOOR,
    ShippingMethod.NAKLIYE_AMBARI,
    ShippingMethod.ISTANBUL_FREE,
})
def is_quote_account(user: User) -> bool:
    """Whether this account asks for orders instead of placing them.

    An export customer buys nothing at checkout: there is no gateway open to
    them, the freight and the customs are not known yet, and the quantities
    they put in the cart are what they want quoted rather than what the
    warehouse is about to hand over. So their order is a request — it reserves
    nothing, charges nothing and moves no stock — until an admin turns it into
    an order.
    """
    return user.account_type == AccountType.INTERNATIONAL


METHODS_BY_ACCOUNT_TYPE: dict[AccountType, frozenset[ShippingMethod]] = {
    AccountType.INDIVIDUAL: frozenset({ShippingMethod.YURTICI_DOOR, ShippingMethod.YURTICI_BRANCH}),
    AccountType.CAFE: _BUSINESS_METHODS,
    AccountType.TOBACCO_SHOP: _BUSINESS_METHODS,
    AccountType.SOLE_PROPRIETOR: _BUSINESS_METHODS,
    AccountType.COMPANY: _BUSINESS_METHODS,
    AccountType.INTERNATIONAL: frozenset({ShippingMethod.INTERNATIONAL_FREIGHT}),
}


def shipping_methods_for(account_type: AccountType | str) -> frozenset[ShippingMethod]:
    """The methods this account may pick from; a door delivery if we have never
    heard of its type.

    ``ISTANBUL_FREE`` is in a firm's set but is offered only where the van goes:
    ``resolve_cart`` checks the registered address as well.
    """
    return METHODS_BY_ACCOUNT_TYPE.get(
        AccountType(account_type), frozenset({ShippingMethod.YURTICI_DOOR})
    )


# ── Resolved cart item (after DB lookup) ─────────────────────────────────────

@dataclass
class ResolvedCartItem:
    variant: ProductVariant
    product: Product
    unit_price: Decimal
    quantity: int
    line_total: Decimal = field(init=False)
    tags: list[str] = field(init=False)
    # Charged at the product's "Fırsat" price, so the deal's stock is spent.
    offer_applied: bool = False
    # The VAT rate (percent) the line's price includes, from its price row.
    vat_rate: Decimal = Decimal("0")
    # A B2B list buying a product with its havale switch on (HAVALE_SWITCH):
    # the line takes the havale discount when the order is paid by transfer.
    havale_eligible: bool = False
    # That discount on this line (VAT-inclusive, like the line); 0 otherwise.
    havale_discount: Decimal = Decimal("0.00")
    # How many of this variant there are right now (stock_on_hand), and the
    # pool they come out of: the central one, for every buyer.
    available: int = 0
    stock_warehouse: WarehouseType = CENTRAL_STOCK
    # What one unit cost in TRY before VAT today, for the reports; None when
    # the product has no cost or its currency's rate is not at hand.
    unit_cost: Decimal | None = None
    # Units of this product in the whole cart under the same rules block (all
    # its colours at the deal price, or all of them at the regular one), set by
    # `pool_quantities`; 0 = not pooled yet, the line's own quantity counts.
    pooled_quantity: int = 0

    @property
    def _rules(self) -> str:
        """The prefix of the rules block that applies: the Fırsat block's
        ("opp_") while the line is at the deal price, else "Genel Kurallar"."""
        return "opp_" if self.offer_applied else ""

    @property
    def product_quantity(self) -> int:
        return self.pooled_quantity or self.quantity

    @property
    def ships_free(self) -> bool:
        """The product's "Kargo Bedava" holds for this line: its switch is on
        (the Fırsat block's while the line is at the deal price) and the cart
        has at least the "Adet şartı" units of the product, its colours counted
        together (none set = any)."""
        on = getattr(self.product, f"{self._rules}is_free_shipping", False)
        minimum = getattr(self.product, f"{self._rules}free_shipping_min_quantity", None)
        return bool(on) and self.product_quantity >= (minimum or 1)

    @property
    def takes_retail_havale(self) -> bool:
        """"Havale / EFT İndirimi": the line takes the retail transfer discount."""
        return bool(getattr(self.product, f"{self._rules}has_havale_discount", True))

    @property
    def earns_points(self) -> bool:
        """"Sultan Puan Kazandırır": the line counts towards the points earned."""
        return bool(getattr(self.product, f"{self._rules}gives_points", True))

    @property
    def points_spendable(self) -> bool:
        """"Sultan Puan ile Alınabilir": points may be spent on the line."""
        return bool(getattr(self.product, f"{self._rules}can_use_points", True))

    @property
    def volume_eligible(self) -> bool:
        """"Sepet İndirimi": the line counts towards, and takes, the ciro discount."""
        return bool(getattr(self.product, f"{self._rules}has_volume_discount", True))

    @property
    def cart_rule_minimum(self) -> int | None:
        """The "%50 Kuralı"'s "Adet şartı" for this line, or None when its
        product is out of the rule: "Sepet Kuralı" off, or no minimum set."""
        if not getattr(self.product, f"{self._rules}is_cart_rule_applied", False):
            return None
        minimum = getattr(self.product, f"{self._rules}cart_rule_min_quantity", None)
        return minimum if minimum and minimum > 0 else None

    @property
    def line_total_excl_tax(self) -> Decimal:
        """The line before VAT: prices are stored and charged VAT-inclusive."""
        return (self.line_total / (1 + self.vat_rate / 100)).quantize(Decimal("0.01"))

    @property
    def net_line_total(self) -> Decimal:
        """What the line comes to after its own discount."""
        return self.line_total - self.havale_discount

    @property
    def net_line_total_excl_tax(self) -> Decimal:
        return (self.net_line_total / (1 + self.vat_rate / 100)).quantize(Decimal("0.01"))

    def __post_init__(self) -> None:
        self.line_total = calculate_line_total(self.unit_price, self.quantity)
        self.tags = self.product.tags or []


def _pool_key(item: ResolvedCartItem) -> tuple:
    product_id = getattr(item.product, "id", None)
    return (product_id if product_id is not None else id(item.product), item.offer_applied)


def pool_quantities(items: list[ResolvedCartItem]) -> None:
    """Set each line's `pooled_quantity`: the units of its product in the cart
    under the same rules block. A product's "Adet şartı" is about the product,
    so 2 red + 1 blue meet a condition of 3. Idempotent."""
    totals: dict[tuple, int] = {}
    for item in items:
        totals[_pool_key(item)] = totals.get(_pool_key(item), 0) + item.quantity
    for item in items:
        item.pooled_quantity = totals[_pool_key(item)]


@dataclass(frozen=True)
class CartRuleShortfall:
    """The "%50 Kuralı" holds a retail cart back from free shipping."""

    # The one "Adet şartı" when every product under the rule in the cart has
    # the same; None when they differ (each counts as its share of its own).
    minimum: int | None
    # Units of those products in the cart.
    quantity: int


def cart_rule_short(items: list[ResolvedCartItem], subtotal: Decimal) -> CartRuleShortfall | None:
    """The "%50 Kuralı", restored on 2026-12-18 with a minimum per product.

    The lines under the rule are those whose product has "Sepet Kuralı" on and
    an "Adet şartı" set (the Fırsat block's pair while the line is at the deal
    price; ResolvedCartItem.cart_rule_minimum). Below or at half of the
    subtotal they change nothing. Above it the cart must hold enough of them:
    each product counts as its units over its own minimum, colours together,
    and the shares must add up to one — 10 of a product needing 20 and 5 of one
    needing 10 make it, as 20 of the first alone or 10 of the second would.
    Short of that, the shortfall; otherwise None. Exact (fractions), so the
    same cart always gets the same answer.
    """
    ruled = [i for i in items if i.cart_rule_minimum]
    if not ruled or subtotal <= 0:
        return None
    if sum((i.line_total for i in ruled), Decimal("0.00")) / subtotal <= CART_RULE_SHARE:
        return None
    pool_quantities(items)
    products: dict[tuple, tuple[int, int]] = {}
    for item in ruled:
        products[_pool_key(item)] = (item.product_quantity, item.cart_rule_minimum)  # type: ignore[assignment]
    if sum((Fraction(q, m) for q, m in products.values()), Fraction(0)) >= 1:
        return None
    minimums = {m for _, m in products.values()}
    return CartRuleShortfall(
        minimum=next(iter(minimums)) if len(minimums) == 1 else None,
        quantity=sum(q for q, _ in products.values()),
    )


def unit_cost_try(variant: ProductVariant, rates: Rates | None) -> Decimal | None:
    """The variant's cost before VAT in TRY, at `rates` when it is in USD/EUR."""
    if variant.cost_price is None:
        return None
    currency = CurrencyType(variant.cost_currency)
    if currency == CurrencyType.TRY:
        return variant.cost_price
    rate = rates.try_per_unit.get(currency.value) if rates else None
    if not rate or rate <= 0:
        return None
    return (variant.cost_price * rate).quantize(Decimal("0.0001"))


# ── Shipping quote ───────────────────────────────────────────────────────────

ShippingReason = Literal[
    "free", "below_threshold", "cart_rule", "freight", "international", "tier_price"
]


@dataclass(frozen=True)
class ShippingQuote:
    # Always 0.00: carriage is never added to the order. `reason` says who pays it.
    cost: Decimal
    reason: ShippingReason  # who pays the carriage and why, for the cart's explanation
    # reason "cart_rule": what the "%50 Kuralı" still wants.
    cart_rule: CartRuleShortfall | None = None

    @property
    def free(self) -> bool:
        """The shop pays the carrier: nothing is collected from the buyer."""
        return self.reason == "free"

    @property
    def receiver_pays(self) -> bool:
        """"Karşı ödemeli": the buyer pays the carrier (or courier) on delivery."""
        return not self.free

    @property
    def payer(self) -> ShippingPayer:
        return ShippingPayer.SHOP if self.free else ShippingPayer.RECEIVER


# ── Cart calculation result ──────────────────────────────────────────────────

@dataclass
class CampaignPoints:
    """The campaign points in the buyer's wallet, as this cart stands to them."""

    code: str
    points: int
    min_cart: Decimal
    expires_at: datetime | None
    # What the cart is short of `min_cart`; 0 = open.
    missing: Decimal
    # Spent already under this phone number, on another account.
    phone_used: bool = False

    @property
    def usable(self) -> bool:
        return self.missing <= 0 and not self.phone_used


@dataclass
class CartResult:
    items: list[ResolvedCartItem]
    subtotal: Decimal
    cargo_cost: Decimal
    shipping: ShippingQuote
    volume_discount_rate: Decimal
    volume_discount_amount: Decimal
    # Bank transfer (havale/EFT) discount.
    discount_rate: Decimal
    discount_amount: Decimal
    points_discount: Decimal
    net_total: Decimal
    loyalty_points_to_earn: int
    points_redeemed: int
    payment_method: PaymentMethod
    # Whether this account gets the retail promotions at all. False means every
    # discount above is zero by rule, not by arithmetic.
    perks_eligible: bool = True
    # Whether it has Sultan Puan (earns, may spend): the Perakende price list.
    loyalty_eligible: bool = True
    # The parameters this cart was priced with, so the response can state them.
    params: StoreParameters = DEFAULT_PARAMETERS
    # What the ciro tiers are judged on: the lines with "Sepet İndirimi" on.
    volume_base: Decimal = Decimal("0.00")
    # What Sultan Puan is earned on (Order.points_base), and the most the
    # points may take off: the "Sultan Puan ile Alınabilir" lines after the
    # ciro and havale discounts.
    points_base: Decimal = Decimal("0.00")
    points_spend_cap: Decimal = Decimal("0.00")
    # What this cart may spend of the balance (campaign points only from their
    # least cart up), how the points it does spend are drawn, and the campaign
    # points themselves. Not looked up (None) for an account without the program.
    points_usable: int | None = None
    points_parts: list[tuple[str | None, int]] = field(default_factory=list)
    campaign_points: list[CampaignPoints] = field(default_factory=list)


# ── Engine ───────────────────────────────────────────────────────────────────

class CheckoutEngine:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    # ── Public API ───────────────────────────────────────────────────────

    async def resolve_cart(
        self,
        user: User,
        variant_quantities: dict[uuid.UUID, int],
        payment_method: PaymentMethod,
        points_to_redeem: int = 0,
        shipping_method: ShippingMethod = ShippingMethod.YURTICI_DOOR,
        *,
        wallet: Wallet | None = None,
        phones: Iterable[str | None] = (),
        preview: bool = False,
    ) -> CartResult:
        """Resolve raw cart items into a full calculation with all business rules.

        `wallet` is the buyer's, when the caller has read it already. `phones`
        are the order's own numbers, beside the account's: campaign points are
        spent once per number. A `preview` holds the points asked for to what
        the cart may spend, and says so (`points_usable`), so taking a line out
        of the cart never leaves it without a price; an order is refused instead.
        """
        segment_code = user.segment.code if user.segment else None
        if shipping_method not in shipping_methods_for(user.account_type):
            raise ValueError("Bu kargo seçeneği hesabınız için geçerli değil")
        if shipping_method is ShippingMethod.ISTANBUL_FREE and not await delivers_in_istanbul(
            self._db, user
        ):
            raise ValueError(
                "İstanbul içi ücretsiz teslimat yalnızca İstanbul'daki kayıtlı adresler için geçerlidir"
            )
        perks = retail_perks(user, segment_code)
        # Sultan Puan / Kumbara go by the price list alone: Perakende, Bireysel or Kurumsal.
        loyalty = loyalty_perks(user, segment_code)
        params = await load_parameters(self._db)

        segment_id = user.segment_id or 1  # default to RETAIL
        items = await self._load_items(variant_quantities, segment_id, segment_code)
        # "Grup Erişim Kısıtlamaları": a product this account's group may not
        # see cannot be bought either, whatever the cart was sent.
        hidden = await hidden_product_ids(
            self._db, await restrictions_for(self._db, user), {i.product.id for i in items}
        )
        if hidden:
            sku = next(i.variant.sku for i in items if i.product.id in hidden)
            raise ValueError(f"{sku}: {RESTRICTED_MESSAGE}")

        subtotal = sum((i.line_total for i in items), Decimal("0.00"))
        # The van is free from a limit the admin sets, and below it the option is
        # not offered: a firm that asks for it anyway is told what is missing.
        istanbul_min = ISTANBUL_FREE_MIN_DEFAULT
        if shipping_method is ShippingMethod.ISTANBUL_FREE:
            istanbul_min = await istanbul_free_minimum(self._db)
            if subtotal < istanbul_min:
                raise ValueError(
                    f"İstanbul içi ücretsiz teslimat {try_amount(istanbul_min)} TL ve üzeri "
                    f"siparişlerde geçerlidir; sepetinizde {try_amount(subtotal)} TL var"
                )
        shipping = self.quote_shipping(
            subtotal, items, shipping_method, perks=perks, istanbul_min=istanbul_min, params=params
        )
        # The three retail promotions, all of them off for a B2B account.
        # The ciro discount reaches the "Sepet İndirimi" lines only.
        volume_base = sum((i.line_total for i in items if i.volume_eligible), Decimal("0.00"))
        volume_rate, volume_amount = (
            self.calculate_volume_discount(subtotal, params, base=volume_base)
            if perks
            else (Decimal("0.00"), Decimal("0.00"))
        )
        # What each line comes to after its share of the ciro discount.
        after_volume = {
            id(i): i.line_total - (
                volume_amount * i.line_total / volume_base if i.volume_eligible and volume_base > 0 else 0
            )
            for i in items
        }
        # Sequential: the transfer discount applies to what's left after the
        # volume discount — of the "Havale / EFT İndirimi" lines only, whose
        # own total decides the tier (5%, 7% from 30,000 TL by default).
        havale_lines = [i for i in items if i.takes_retail_havale]
        havale_total = sum((i.line_total for i in havale_lines), Decimal("0.00"))
        havale_base = sum((after_volume[id(i)] for i in havale_lines), Decimal("0")).quantize(Decimal("0.01"))
        discount_rate, discount_amount = (
            self.calculate_discounts(havale_total, payment_method, base=havale_base, params=params)
            if perks
            else (Decimal("0.00"), Decimal("0.00"))
        )
        # And after its share of that.
        after_havale = {
            id(i): after_volume[id(i)] - (
                discount_amount * after_volume[id(i)] / havale_base
                if i.takes_retail_havale and havale_base > 0
                else 0
            )
            for i in items
        }
        if segment_code in HAVALE_SWITCH:
            # A B2B list has no retail perks, but a product may still give it the
            # havale discount ("Bayide / Toptanda / Kafede …"): line by line.
            discount_rate, discount_amount = self.apply_segment_havale(
                items, segment_code, subtotal, payment_method, params
            )

        # Points are spent on the "Sultan Puan ile Alınabilir" lines only, up to
        # what they come to after the ciro and havale discounts.
        spend_net = {id(i): after_havale[id(i)] for i in items if i.points_spendable}
        spend_total = sum(spend_net.values(), Decimal("0"))
        spend_cap = min(
            spend_total.quantize(Decimal("0.01"), rounding=ROUND_DOWN),
            subtotal - volume_amount - discount_amount,
        )

        # Campaign points open at their least cart, which is judged on the goods
        # alone (the subtotal: before discounts, carriage never in it).
        campaign_points: list[CampaignPoints] = []
        points_usable: int | None = None
        if loyalty and params.loyalty.enabled:
            wallet = wallet or await get_wallet(self._db, user.id, point_campaigns.clock())
            balance = wallet.balance
            keys = point_campaigns.phone_keys(user.phone, *phones)
            for lot in wallet.campaign_lots:
                used = await point_campaigns.spent_elsewhere(self._db, user.id, keys, lot.campaign_code)
                campaign_points.append(CampaignPoints(
                    code=lot.campaign_code, points=lot.remaining, min_cart=lot.min_cart, expires_at=lot.expires_at,
                    missing=max(lot.min_cart - subtotal, Decimal("0.00")), phone_used=used,
                ))
                if used:
                    wallet = wallet.without_campaign(lot.campaign_code)
            points_usable = wallet.spendable(subtotal)

        # Points redemption: validate and cap
        points_discount = Decimal("0.00")
        points_parts: list[tuple[str | None, int]] = []
        actual_redeemed = 0
        if points_to_redeem > 0:
            if not loyalty:
                raise ValueError(LOYALTY_OFF_FOR_B2B)
            if not params.loyalty.enabled:
                raise ValueError(LOYALTY_OFF)
            if points_to_redeem > balance:
                raise ValueError(
                    f"Yetersiz Sultan Puan: {points_to_redeem} puan kullanmak istediniz, "
                    f"bakiyeniz {balance} puan"
                )
            if points_to_redeem > points_usable and not preview:
                raise ValueError(self._campaign_refusal(campaign_points, points_usable))
            points_discount, actual_redeemed = self.redeem_points(
                min(points_to_redeem, points_usable), spend_cap, params.loyalty
            )
            points_parts = wallet.allocate(actual_redeemed, subtotal)

        net_total = (
            subtotal + shipping.cost - volume_amount - discount_amount - points_discount
        ).quantize(Decimal("0.01"))
        # Earned on the "Sultan Puan Kazandırır" lines less their share of the
        # points spent (`points_base`, which the order keeps for
        # `wallet.earning_base`): the havale discount does not reduce
        # it; never shipping. Every switch on: the goods less the points spent.
        # A cart that takes the ciro discount earns nothing (0 keeps it out of
        # both the band and the annual bonus): the discount is in its place.
        earn_lines = [i for i in items if i.earns_points]
        points_share = (
            points_discount * sum((spend_net[id(i)] for i in earn_lines if id(i) in spend_net), Decimal("0")) / spend_total
            if points_discount > 0 and spend_total > 0
            else Decimal("0")
        )
        points_base = (
            Decimal("0.00")
            if volume_amount > 0
            else net_paid(sum((i.line_total for i in earn_lines), Decimal("0.00")), points_share)
        )
        loyalty_points = self.calculate_loyalty_earnings(points_base, params.loyalty) if loyalty else 0

        return CartResult(
            items=items,
            subtotal=subtotal,
            cargo_cost=shipping.cost,
            shipping=shipping,
            volume_discount_rate=volume_rate,
            volume_discount_amount=volume_amount,
            discount_rate=discount_rate,
            discount_amount=discount_amount,
            points_discount=points_discount,
            net_total=net_total,
            loyalty_points_to_earn=loyalty_points,
            points_redeemed=actual_redeemed,
            payment_method=payment_method,
            perks_eligible=perks,
            loyalty_eligible=loyalty,
            params=params,
            volume_base=volume_base,
            points_base=points_base,
            points_spend_cap=max(spend_cap, Decimal("0.00")),
            points_usable=points_usable,
            points_parts=points_parts,
            campaign_points=campaign_points,
        )

    @staticmethod
    def _campaign_refusal(campaigns: list[CampaignPoints], usable: int) -> str:
        """Why an order may not spend the campaign points it asked for."""
        left = f"Bu siparişte en fazla {usable} puan kullanabilirsiniz."
        if any(c.phone_used for c in campaigns):
            return f"{CAMPAIGN_PHONE_USED}. {left}"
        locked = next(c for c in campaigns if not c.usable)
        return (
            f"Kampanya puanı {try_amount(locked.min_cart)} TL ve üzeri ürün tutarında kullanılabilir; "
            f"sepetinize {try_amount(locked.missing)} TL daha ürün eklemeniz gerekiyor. {left}"
        )

    async def execute_checkout(
        self,
        user: User,
        variant_quantities: dict[uuid.UUID, int],
        payment_method: PaymentMethod,
        order_number: str,
        points_to_redeem: int = 0,
        shipping_method: ShippingMethod = ShippingMethod.YURTICI_DOOR,
        shipping_address: dict | None = None,
        shipping_consent: bool = False,
        receiver_name: str | None = None,
        receiver_phone: str | None = None,
        shipping_contract_no: str | None = None,
        freight_company_name: str | None = None,
        freight_phone: str | None = None,
        shipping_branch_name: str | None = None,
        invoice_to_company: bool = False,
        invoice_company_title: str | None = None,
        invoice_trade_name: str | None = None,
        invoice_tax_office: str | None = None,
        invoice_tax_number: str | None = None,
        invoice_address: dict | None = None,
        save_card: bool = False,
        order_note: str | None = None,
        transport_mode: TransportMode | None = None,
        distance_sales_accepted: bool = False,
        terms_accepted: bool = False,
        preliminary_info_accepted: bool | None = None,
    ) -> Order:
        """Execute the full checkout: calculate, create order, deduct inventory.

        Bank-transfer orders start as AWAITING_TRANSFER ("Havale Bekliyor") until an
        admin confirms the money; card orders as AWAITING_PAYMENT until PayTR
        confirms the payment; an export request as PENDING_APPROVAL. Stock and
        spent points are held from here either way, and released if the order
        is cancelled or its payment fails.

        `shipping_consent` is the buyer ticking "gönderim ücreti teslimatta alıcı
        tarafından ödenecektir"; a shipment the shop does not cover cannot be
        ordered without it.

        `receiver_name` / `receiver_phone` are "başka biri teslim alacak": who
        signs for the parcel when it is not the customer.

        `shipping_contract_no` is the buyer's own Yurtiçi agreement; the freight
        pair is the nakliye ambarı they want the goods handed to. Both optional,
        and both only on the method they belong to.

        `shipping_branch_name` is "Şubeme istiyorum": the firm's own branch this
        order is for, which is why its address is not the registered one.

        The invoice fields are "faturayı firmaya istiyorum": who the invoice is
        made out to and where that firm is registered, kept apart from the
        delivery address even when they name the same place.

        `order_note` is "Sipariş Notu": the customer's own message about this
        order, stored as given for whoever picks the order up in the panel.

        `transport_mode` is road, air or sea, and belongs to an export request:
        it is what the carriage will be quoted against. An export account must
        give one, and nobody else may.

        The two agreements — mesafeli satış sözleşmesi and şartlar ve kurallar —
        are not optional: an order is a contract, and this is where the shop
        records that both were accepted. A price preview never comes through
        here, so nothing is asked of a customer who is only looking.

        `preliminary_info_accepted` is the "Ön Bilgilendirme Formu", which the
        checkout confirms in one box with the agreement. None is a page opened
        before the form existed: its order is taken, with no date for the form.
        """
        # An export request and a paid order are different things, and neither
        # may be submitted as the other.
        quote = is_quote_account(user)
        # The two agreements are what makes an order a contract. A request is
        # not one: nothing is sold, nothing is charged, and the sale — with its
        # agreements — is the conversation that follows. So they are asked of
        # an order and not of a request.
        if not quote:
            if not distance_sales_accepted:
                raise ValueError("Mesafeli Satış Sözleşmesi'ni onaylamanız gerekiyor")
            if not terms_accepted:
                raise ValueError("Şartlar ve Kurallar Sözleşmesi'ni onaylamanız gerekiyor")
            if preliminary_info_accepted is False:
                raise ValueError("Ön Bilgilendirme Formu'nu onaylamanız gerekiyor")
        if quote:
            if transport_mode is None:
                raise ValueError("Please choose a transport type for your order request")
            payment_method = PaymentMethod.QUOTE
        else:
            if payment_method == PaymentMethod.QUOTE:
                raise ValueError("Bu hesap için ödeme yöntemi seçilmelidir")
            if transport_mode is not None:
                raise ValueError("Taşıma tipi yalnızca yurt dışı siparişlerinde seçilir")

        # The numbers this order is placed under, for a campaign's once-a-number rule.
        phones = [(shipping_address or {}).get("phone")]
        phone_keys = point_campaigns.phone_keys(user.phone, *phones)
        cart = await self.resolve_cart(
            user, variant_quantities, payment_method, points_to_redeem, shipping_method, phones=phones
        )
        consent_at: datetime | None = None
        # Who pays the carriage is part of the quote, not a box to tick before
        # one exists: an export request is not asked to consent to a cost
        # nobody has named yet.
        if cart.shipping.receiver_pays and not quote:
            if not shipping_consent:
                raise ValueError(
                    "Gönderim ücretinin teslimat sırasında alıcı tarafından ödeneceğini onaylamanız gerekiyor"
                )
            consent_at = datetime.now(timezone.utc)

        # Validate inventory and deduct — but not for a request. A quote is a
        # question about quantities the shop may or may not be able to meet;
        # answering it is the admin's job, and taking the goods out of the
        # warehouse before anyone has agreed a price would be the wrong answer.
        # Nor for a branch or test account ("Şube / Test"): a branch sells from
        # its own shelf, so the online stock is neither checked (it may be 0)
        # nor taken, and the Fırsat quota is left to online buyers.
        internal = bool(user.exclude_from_stock_and_reports)
        if not quote and not internal:
            await self._deduct_inventory(cart.items, user.segment.code if user.segment else None)
            self._spend_offer_stock(cart.items)

        # Build order: discount_amount is volume + bank transfer + points
        total_discount = cart.volume_discount_amount + cart.discount_amount + cart.points_discount
        order_items = [
            OrderItem(
                variant_id=item.variant.id,
                quantity=item.quantity,
                unit_price=item.unit_price,
                line_total=item.line_total,
                # Where its stock came from, for a cancellation to put it back;
                # a request, and a branch's or test account's order, took none.
                stock_warehouse=None if quote or internal else item.stock_warehouse,
                vat_rate=item.vat_rate,
                unit_cost=item.unit_cost,
            )
            for item in cart.items
        ]

        order = Order(
            order_number=order_number,
            user_id=user.id,
            total_amount=cart.subtotal,
            points_discount=cart.points_discount,
            points_base=cart.points_base,
            shipping_cost=cart.cargo_cost,
            discount_amount=total_discount,
            payment_method=payment_method,
            # A transfer waits for the money; a card waits for PayTR to confirm
            # it (see app.api.v1.payments); a quote request waits for an admin.
            status=(
                OrderStatus.AWAITING_TRANSFER
                if payment_method == PaymentMethod.BANK_TRANSFER
                else OrderStatus.AWAITING_PAYMENT
                if payment_method == PaymentMethod.CREDIT_CARD
                else OrderStatus.PENDING_APPROVAL
            ),
            shipping_method=shipping_method,
            shipping_payer=cart.shipping.payer,
            shipping_consent_at=consent_at,
            shipping_address=shipping_address,
            receiver_name=receiver_name,
            receiver_phone=receiver_phone,
            shipping_contract_no=shipping_contract_no,
            freight_company_name=freight_company_name,
            freight_phone=freight_phone,
            shipping_branch_name=shipping_branch_name,
            invoice_to_company=invoice_to_company,
            invoice_company_title=invoice_company_title,
            invoice_trade_name=invoice_trade_name,
            invoice_tax_office=invoice_tax_office,
            invoice_tax_number=invoice_tax_number,
            invoice_address=invoice_address,
            save_card=save_card,
            order_note=order_note,
            is_quote=quote,
            # The account's "Şube / Test" flag as it stands now, kept with the order.
            exclude_from_stock_and_reports=internal,
            transport_mode=transport_mode,
            # The list it was priced from: Perakende for an account in no group.
            segment_code=user.segment.code if user.segment else SegmentType.RETAIL,
            # Recorded when they were actually accepted, which a request does
            # not do; the sale that may follow records its own.
            agreements_accepted_at=(
                datetime.now(timezone.utc)
                if distance_sales_accepted and terms_accepted
                else None
            ),
            preliminary_info_accepted_at=(
                datetime.now(timezone.utc) if preliminary_info_accepted and not quote else None
            ),
            items=order_items,
        )
        self._db.add(order)
        await self._db.flush()

        # Write the SPENT ledger entries if points were redeemed: one for the
        # standard points, one for each campaign's.
        spent_at = point_campaigns.clock()
        for code, amount in cart.points_parts:
            self._db.add(LoyaltyLedger(
                user_id=user.id,
                order_id=order.id,
                amount=amount,
                transaction_type=TransactionType.SPENT,
                source=PointSource.CHECKOUT,
                created_at=spent_at,
                campaign_code=code,
                phone_keys=phone_keys if code else None,
            ))

        # NOTE: EARNED ledger entries are NOT written here. Sultan Puan is
        # awarded only when an admin approves the order (see admin_orders.py).

        await self._db.commit()
        await self._db.refresh(order, attribute_names=["items"])
        return order

    # ── Discount calculation ─────────────────────────────────────────────

    @staticmethod
    def calculate_volume_discount(
        subtotal: Decimal, params: StoreParameters = DEFAULT_PARAMETERS, base: Decimal | None = None
    ) -> tuple[Decimal, Decimal]:
        """Return (rate, amount) of the volume discount ("ciro indirimi"):
        the rate of the highest tier in `params.volume_tiers` that `base` — the
        total of the lines with "Sepet İndirimi" on, the subtotal if omitted —
        reaches, taken off `base`. By default:
          - 30,000.00 – 49,999.99 TRY → 5%
          - >= 50,000.00 TRY          → 8%
        """
        base = subtotal if base is None else base
        rate = params.volume_rate(base)
        if not rate:
            return Decimal("0.00"), Decimal("0.00")
        return rate, (base * rate).quantize(Decimal("0.01"))

    @staticmethod
    def calculate_discounts(
        subtotal: Decimal,
        payment_method: PaymentMethod,
        base: Decimal | None = None,
        params: StoreParameters = DEFAULT_PARAMETERS,
    ) -> tuple[Decimal, Decimal]:
        """Return (rate, amount) of the bank transfer discount.

        The tier (from `params.bank_transfer_tiers`) is judged on the subtotal;
        the rate applies to `base` (the amount left after the volume discount),
        or to the subtotal if omitted. By default:
          - below 1.00 TRY        → 0%
          - 1.00 – 29,999.99 TRY  → 5%
          - >= 30,000.00 TRY      → 7%
        Credit card: 0%
        """
        if payment_method != PaymentMethod.BANK_TRANSFER:
            return Decimal("0.00"), Decimal("0.00")

        rate = havale.transfer_rate(SegmentType.RETAIL, subtotal, params)
        if not rate:
            return Decimal("0.00"), Decimal("0.00")

        amount = havale.discount_on(subtotal if base is None else base, rate)
        return rate, amount

    @staticmethod
    def apply_segment_havale(
        items: list[ResolvedCartItem],
        segment: SegmentType,
        subtotal: Decimal,
        payment_method: PaymentMethod,
        params: StoreParameters = DEFAULT_PARAMETERS,
    ) -> tuple[Decimal, Decimal]:
        """A B2B list's havale discount: (rate, amount), on its own lines only.

        Each line whose product has that list's switch on (havale.HAVALE_SWITCH)
        is marked `havale_eligible` whatever the payment (so the cart can say
        what a transfer would take off); paid by transfer, it takes the B2B
        rate — a fixed 5% at any cart value, never the retail 7% step
        (havale.transfer_rate) — on its own line total, rounded per line. Lines
        without the switch are charged in full; there is no cart-wide discount.
        """
        eligible = [item for item in items if havale.takes_havale(item.product, segment)]
        for item in eligible:
            item.havale_eligible = True
        if payment_method != PaymentMethod.BANK_TRANSFER:
            return Decimal("0.00"), Decimal("0.00")
        rate = havale.transfer_rate(segment, subtotal, params)
        if not eligible or not rate:
            return Decimal("0.00"), Decimal("0.00")
        for item in eligible:
            item.havale_discount = havale.discount_on(item.line_total, rate)
        return rate, sum((item.havale_discount for item in eligible), Decimal("0.00"))

    # ── Cargo calculation ────────────────────────────────────────────────

    @staticmethod
    def quote_shipping(
        subtotal: Decimal,
        items: list[ResolvedCartItem],
        method: ShippingMethod = ShippingMethod.YURTICI_DOOR,
        *,
        perks: bool = True,
        istanbul_min: Decimal = ISTANBUL_FREE_MIN_DEFAULT,
        params: StoreParameters = DEFAULT_PARAMETERS,
    ) -> ShippingQuote:
        """Who pays the carriage, and why. The cost is always ₺0.

        The shop's own İstanbul run is free from `istanbul_min` upwards — the
        limit the panel sets. `resolve_cart` refuses the method below that, so
        the quote only says so for its own sake. Otherwise, for a
        retail cart the shop pays from `params.free_shipping_threshold` (3,000
        TRY by default), whether the parcel goes to a door or to a branch.

        In this order, the first that holds decides a retail parcel:
        1. a product with "Kargo Bedava" on, at its "Adet şartı" over all its
           colours (ResolvedCartItem.ships_free): free at any total;
        2. the "%50 Kuralı" (`cart_rule_short`): the products under it are
           more than half of the cart and short of their "Adet şartı" —
           "cart_rule", the buyer pays, whatever the total;
        3. below the threshold: "below_threshold";
        4. otherwise free.

        Free shipping is one of the retail promotions, so ``perks=False`` — a
        B2B account — never reaches that threshold: a tier price does not
        include carriage, and Yurtiçi Kargo is then the same deal as a nakliye
        ambarı.

        A nakliye ambarı and an export shipment are never covered either: the
        depot collects its own fee, and freight and customs abroad are quoted
        after the order. Anything the shop does not cover is paid on delivery.
        """
        reason: ShippingReason
        shortfall: CartRuleShortfall | None = None
        pool_quantities(items)
        if method == ShippingMethod.ISTANBUL_FREE:
            # The shop's own van: free from the limit the panel sets.
            reason = "free" if subtotal >= istanbul_min else "below_threshold"
        elif method == ShippingMethod.NAKLIYE_AMBARI:
            reason = "freight"  # the depot collects its fee from the receiver
        elif method == ShippingMethod.INTERNATIONAL_FREIGHT:
            reason = "international"  # quoted after the order: freight plus customs
        elif not perks:
            # A tier price does not include carriage, at any cart value.
            reason = "tier_price"
        elif any(i.ships_free for i in items):
            # A product the admin ships free ("Kargo Bedava", with its "Adet
            # şartı"): the whole parcel goes on the shop, at any total and
            # whatever else is in it — the promise its badge makes.
            reason = "free"
        elif (shortfall := cart_rule_short(items, subtotal)) is not None:
            reason = "cart_rule"
        elif subtotal < params.free_shipping_threshold:
            reason = "below_threshold"
        else:
            reason = "free"

        return ShippingQuote(
            # The buyer is never charged carriage here; see the class docstring.
            cost=Decimal("0.00"),
            reason=reason,
            cart_rule=shortfall,
        )

    @staticmethod
    def calculate_cargo(subtotal: Decimal, items: list[ResolvedCartItem]) -> Decimal:
        return CheckoutEngine.quote_shipping(subtotal, items).cost

    # ── Loyalty / Sultan Puan calculation ────────────────────────────────

    @staticmethod
    def calculate_loyalty_earnings(subtotal: Decimal, loyalty: LoyaltyParameters = DEFAULT_LOYALTY) -> int:
        return points_for(subtotal, loyalty)

    @staticmethod
    def redeem_points(
        points: int, max_redeemable: Decimal, loyalty: LoyaltyParameters = DEFAULT_LOYALTY
    ) -> tuple[Decimal, int]:
        """(discount in TRY, points actually used) for spending `points`.

        Each point is worth `conversion_rate` TRY, and no more points are used
        than the discounted subtotal can absorb, so a point is never spent for
        less than its value — at ₺1 a point, the kuruş left over by the cap is
        paid in money.
        """
        rate = loyalty.conversion_rate
        usable = min(points, int(max(max_redeemable, Decimal("0")) // rate))
        return (Decimal(usable) * rate).quantize(Decimal("0.01")), usable

    # ── Private helpers ──────────────────────────────────────────────────

    @staticmethod
    def _spend_offer_stock(items: list[ResolvedCartItem]) -> None:
        """Draw down the "Fırsat stoğu" of every line bought at its offer price.

        At zero the offer stops being claimable (see `live_flash_sales`) while the
        product stays on the Fırsat list as "Fırsat Kaçtı". A product with no quota
        (null) runs until its deadline or the admin. Cancelling an order does not
        give the quota back: an order does not record which lines were on offer,
        so topping it up is the admin's call.
        """
        for item in items:
            quota = item.product.opportunity_stock
            if item.offer_applied and quota is not None:
                item.product.opportunity_stock = max(0, quota - item.quantity)

    @staticmethod
    async def _rates_for(variants: Iterable[ProductVariant], segment_id: int) -> Rates | None:
        """TCMB rates, fetched only when a price in this cart is in a foreign currency."""
        foreign = any(
            CurrencyType(p.currency) != CurrencyType.TRY
            for v in variants
            for p in v.prices
            if p.segment_id == segment_id
        )
        if not foreign:
            return None
        try:
            return await get_rates()
        except RatesUnavailable:
            return None

    async def _load_items(
        self,
        variant_quantities: dict[uuid.UUID, int],
        segment_id: int,
        segment_code: SegmentType | None = None,
    ) -> list[ResolvedCartItem]:
        """Load variants with their products, segment prices and stock."""
        variant_ids = list(variant_quantities.keys())

        result = await self._db.execute(
            select(ProductVariant)
            .where(ProductVariant.id.in_(variant_ids))
            .options(
                selectinload(ProductVariant.product),
                selectinload(ProductVariant.prices),
                selectinload(ProductVariant.inventory),
            )
        )
        variants = {v.id: v for v in result.scalars().all()}
        sales = await live_flash_sales(self._db, variant_ids, datetime.now(timezone.utc))
        rates = await self._rates_for(variants.values(), segment_id)
        # A foreign cost is converted only at rates already in hand: the
        # reports' figure never sends a checkout to TCMB, nor waits on it.
        cost_rates = rates or cached_rates()

        items: list[ResolvedCartItem] = []
        for vid, qty in variant_quantities.items():
            variant = variants.get(vid)
            if variant is None:
                raise ValueError(f"Variant {vid} not found")
            # A retired colour, or a deleted product's, keeps its order lines
            # but cannot be bought again.
            if not variant.is_active or variant.product.is_deleted:
                raise ValueError(f"{variant.sku} artık satışta değil")

            price_row = pick_price_row(variant.prices, segment_id)
            if price_row is None:
                raise ValueError(f"{variant.sku} bu müşteri grubuna satılmıyor")
            # The cart is always TRY: a price entered in USD/EUR is converted at
            # the day's TCMB rate and locked in here — whole lira for retail,
            # to the kuruş for a business group (pricing_engine.try_price).
            unit_price = to_try(
                price_row.price_incl_tax, price_row.currency, rates,
                retail=segment_code in (None, SegmentType.RETAIL),
            )
            if unit_price is None:
                raise ValueError(f"{variant.sku} için güncel döviz kuru alınamadı, lütfen sonra deneyin")

            sale_price = discounted_price(unit_price, sales.get(vid))
            charged = sale_price if sale_price is not None else unit_price
            if charged <= 0:
                # A 0 TL (or negative) row is a data error, never a free item.
                raise ValueError(f"{variant.sku} için geçerli bir fiyat yok, lütfen bizimle iletişime geçin")
            available = stock_on_hand(variant.inventory)
            items.append(
                ResolvedCartItem(
                    variant=variant,
                    product=variant.product,
                    unit_price=charged,
                    quantity=qty,
                    offer_applied=sale_price is not None,
                    vat_rate=price_row.vat_rate,
                    available=available,
                    unit_cost=unit_cost_try(variant, cost_rates),
                )
            )

        return items

    async def _deduct_inventory(
        self,
        items: list[ResolvedCartItem],
        segment_code: SegmentType | None,
    ) -> None:
        """Validate stock and deduct it, line by line, from the central pool —
        whoever is buying, at whichever list's price.

        The row is read again under a lock (SELECT … FOR UPDATE), so two orders —
        a shop's and a bireysel buyer's alike — cannot both take the last units;
        the pool is recorded on the line for a cancellation to put back.
        """
        for item in items:
            rows = (
                await self._db.execute(
                    select(Inventory)
                    .where(Inventory.variant_id == item.variant.id, Inventory.warehouse_type == CENTRAL_STOCK)
                    .with_for_update()
                )
            ).scalars().all()
            available = stock_on_hand(rows)
            if available < item.quantity:
                name = item.product.name + (f" ({item.variant.color_name})" if item.variant.color_name else "")
                raise ValueError(
                    (
                        f"{name} için stokta yalnızca {available} adet var; sepetinizde {item.quantity} adet bulunuyor"
                        if shows_stock_count(segment_code)
                        else f"{name} için stok sınırına ulaştınız; lütfen adedi azaltın"
                    )
                    if available
                    else f"{name} tükendi; lütfen sepetinizden çıkarın"
                )
            rows[0].quantity -= item.quantity
            item.stock_warehouse = CENTRAL_STOCK
            # The last one sold: the storefront's cached pages stop offering it at once.
            stock_alerts.note_stock_change(self._db, item.variant.id, available, available - item.quantity)
