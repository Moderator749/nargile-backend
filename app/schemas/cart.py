import uuid
from datetime import datetime
from decimal import Decimal

from typing import Literal

from pydantic import BaseModel, Field

from app.models.order import PaymentMethod


class CartItemBreakdown(BaseModel):
    variant_id: uuid.UUID
    product_id: uuid.UUID | None = None
    # For the link to the product's page, /product/<slug>.
    product_slug: str | None = None
    sku: str
    product_name: str
    # The "Renk" of the variant in the cart; null on a colourless product.
    color_name: str | None = None
    quantity: int
    unit_price: Decimal
    line_total: Decimal
    tags: list[str]
    image_url: str | None = None
    # Percent; `unit_price` and `line_total` include it.
    vat_rate: Decimal = Decimal("0")
    # A B2B line (bayi, toptan or kafe) whose product has that list's havale
    # switch on — set whatever the payment, so the cart can say what a transfer
    # takes off.
    havale_eligible: bool = False
    # The havale discount on this line itself (VAT-inclusive); 0 unless it is a
    # havale_eligible line paid by transfer. Included in `discount_amount`.
    havale_discount: Decimal = Decimal("0.00")
    # How many the buyer may have (their own list's quota) — told to a firm's
    # account only (`shows_stock_count`); null for a bireysel buyer, who gets
    # `stock_short` instead. A line above it cannot be ordered.
    available_quantity: int | None = None
    # More in the cart than can be had: the cart says so before checkout.
    stock_short: bool = False


class CartLineInfo(BaseModel):
    """What a visitor's cart needs about one of its colours before they sign in
    (they have no quote yet): its page, its code, and whether any is left —
    not how many (`StockCheckLine` holds a quantity to the stock)."""

    variant_id: uuid.UUID
    product_id: uuid.UUID
    product_slug: str | None = None
    sku: str
    in_stock: bool
    # The product's rules as checkout applies them to this colour now (the
    # Fırsat block's while its deal price is live), for the visitor's estimate:
    # a snapshot taken when the line was added goes stale once the admin
    # changes them. `ships_free_from`: "Kargo Bedava" from this many units of
    # the product (null = off). `cart_rule_from`: the "%50 Kuralı"'s "Adet
    # şartı" (null = out of the rule). `volume_discount`: "Sepet İndirimi".
    deal_live: bool = False
    ships_free_from: int | None = None
    cart_rule_from: int | None = None
    volume_discount: bool = True


class StockCheckItem(BaseModel):
    variant_id: uuid.UUID
    quantity: int = Field(ge=1, le=999_999)


class StockCheckRequest(BaseModel):
    items: list[StockCheckItem] = Field(min_length=1, max_length=100)


class StockCheckLine(BaseModel):
    """A quantity held to the caller's stock: what was asked for, or the most
    there is when that is less (`capped`). The count itself is never sent."""

    variant_id: uuid.UUID
    quantity: int
    capped: bool

class ShippingBreakdown(BaseModel):
    """Who pays the carriage and why, so the cart can explain it.

    Carriage is never added to the order (`cargo_cost` is always 0): either the
    shop covers it, or the shipment goes "karşı ödemeli" and the buyer pays the
    carrier on delivery.
    """

    # The shop pays the carrier.
    free: bool
    # "Karşı ödemeli": paid to the carrier/courier on delivery. Requires the
    # buyer's consent at checkout.
    receiver_pays: bool
    # freight: nakliye ambarı, which collects its own fee from the receiver.
    # international: freight and customs, quoted after the order.
    # tier_price: a B2B account, whose price list does not include carriage, so
    # the free-shipping threshold does not apply to it at all.
    # cart_rule: the "%50 Kuralı" — the products under it are more than half of
    # the cart and short of their "Adet şartı" (whatever the total).
    reason: Literal[
        "free", "below_threshold", "cart_rule", "freight", "international", "tier_price"
    ]
    free_threshold: Decimal
    # reason "cart_rule": the one "Adet şartı" (null when the products in the
    # cart have different ones) and how many of them the cart holds.
    cart_rule_min_quantity: int | None = None
    cart_rule_quantity: int | None = None


class VolumeTier(BaseModel):
    threshold: Decimal
    rate: Decimal


class CampaignPointsRead(BaseModel):
    """Campaign points in the wallet, and whether this cart opens them."""

    code: str
    points: int
    min_cart: Decimal
    expires_at: datetime | None
    # Goods still to add before they may be spent; 0 = the cart is there.
    missing: Decimal
    # The account's phone number has spent this campaign's points elsewhere.
    phone_used: bool = False


class CartCalculateResponse(BaseModel):
    subtotal: Decimal
    # Whether this account gets the retail promotions (Sultan Puan, ciro and havale
    # discounts). False means the amounts below are zero by rule: a B2B account
    # pays its tier price net. See app.services.perks.
    perks_eligible: bool = True
    # Whether it has Sultan Puan — earns on this cart, may spend — which goes by
    # the price list alone: Perakende, Bireysel or Kurumsal (perks.loyalty_perks).
    loyalty_eligible: bool = True
    cargo_cost: Decimal
    shipping: ShippingBreakdown
    # Volume discount ("ciro indirimi"), on the subtotal.
    volume_discount_rate: Decimal
    volume_discount_amount: Decimal
    # What the ciro tiers are judged on: the lines with "Sepet İndirimi" on
    # (the subtotal when every product has it).
    volume_base: Decimal = Decimal("0.00")
    # Sultan Puan (2026-12-18): what the cart earns on — the "Sultan Puan
    # Kazandırır" lines less their share of the points spent — and the most the
    # points may take off: the "Sultan Puan ile Alınabilir" lines after the
    # ciro and havale discounts.
    points_base: Decimal = Decimal("0.00")
    points_spend_cap: Decimal = Decimal("0.00")
    # How many points of the balance this cart may spend: campaign points count
    # from their least cart up. None for an account without the program.
    points_usable: int | None = None
    campaign_points: list[CampaignPointsRead] = Field(default_factory=list)
    # The next volume tier the cart hasn't reached (for "₺X more for 8%"); None at the top.
    volume_next_tier: VolumeTier | None
    # Bank transfer (havale/EFT) discount: for retail on what's left after the
    # volume discount; for a bayi the sum of its lines' `havale_discount`.
    discount_rate: Decimal
    discount_amount: Decimal
    points_discount: Decimal
    net_total: Decimal
    # The VAT inside the merchandise, for a business invoice: the lines before
    # VAT, the line discounts before VAT (a bayi's havale), the VAT on what the
    # lines come to after them, and the rates involved. subtotal_excl_tax −
    # line_discount_excl_tax + vat_total is what the lines come to.
    # A Perakende cart (a Kurumsal account's invoice view) has cart-wide
    # discounts instead: each before VAT below, and vat_total is then the VAT
    # left after them all — subtotal_excl_tax − the three + vat_total is what
    # the merchandise comes to (net_total, carriage being never charged).
    subtotal_excl_tax: Decimal = Decimal("0.00")
    line_discount_excl_tax: Decimal = Decimal("0.00")
    volume_discount_excl_tax: Decimal = Decimal("0.00")
    discount_excl_tax: Decimal = Decimal("0.00")
    points_discount_excl_tax: Decimal = Decimal("0.00")
    vat_total: Decimal = Decimal("0.00")
    vat_rates: list[Decimal] = Field(default_factory=list)
    loyalty_points_to_earn: int
    payment_method: PaymentMethod
    # The same cart paid by havale/EFT, whichever method is picked: what the
    # payment step's havale card states up front ("Havale ile 1.473,94 TL").
    # None when havale would take nothing off (a B2B list, a cart of products
    # without the discount) or could not be priced.
    transfer_net_total: Decimal | None = None
    transfer_discount_rate: Decimal | None = None
    transfer_discount_amount: Decimal | None = None
    items: list[CartItemBreakdown]
