"""Havale/EFT discount: who gets it, at what rate, and how it is rounded.

The one place both checkout (app.services.checkout_engine) and the reports
(app.services.reports, "Fiyat Grubu Marjları") ask, so a price list's havale
figure on the report is the one its cart is charged.

The rules (confirmed by the shop, 2026-12-08):

- **Perakende** (Bireysel or Kurumsal on the retail price list): the ladder in
  "Parametreler" (`StoreParameters.bank_transfer_tiers`; by default 5% from
  ₺1, 7% from ₺30,000), judged on the cart's subtotal, on the whole cart
  (after the volume discount). The volume discount and Sultan Puan are retail
  only as well (app.services.perks).
- **Kafe, Toptan, Bayi**: a fixed 5% (`B2B_HAVALE_RATE`), and only on a line
  whose product has that list's switch on ("Kafede / Toptanda / Bayide Havale
  / EFT İndirimi", `HAVALE_SWITCH`). Never the 7% step, whatever the cart's
  size; no volume discount, no Sultan Puan.
- The discount is taken off an amount after VAT and rounded to the kuruş, as
  checkout charges it (`discount_on`); what is left before VAT is that amount
  over (1 + VAT), half up (`excl_vat`).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from app.models.user import SegmentType
from app.services.store_parameters import StoreParameters

CENT = Decimal("0.01")

#: A Kafe, Toptan or Bayi line's havale discount: fixed, at any cart value.
B2B_HAVALE_RATE = Decimal("0.05")

#: The product switch that gives each B2B list the havale discount, line by
#: line ("Bayide / Toptanda / Kafede Havale / EFT İndirimi").
HAVALE_SWITCH: dict[SegmentType, str] = {
    SegmentType.DEALER: "has_dealer_havale_discount",
    SegmentType.WHOLESALE: "has_toptan_havale_discount",
    SegmentType.CAFE: "has_cafe_havale_discount",
}


def is_b2b(segment: SegmentType | None) -> bool:
    return segment in HAVALE_SWITCH


def transfer_rate(segment: SegmentType | None, subtotal: Decimal, params: StoreParameters) -> Decimal:
    """The havale rate a cart of this price list and subtotal gets (0 for none).

    Perakende (or no list): the ladder's step the subtotal reaches. B2B: the
    fixed rate for any cart with something in it.
    """
    if is_b2b(segment):
        return B2B_HAVALE_RATE if subtotal > 0 else Decimal("0")
    return params.bank_transfer_rate(subtotal)


def takes_havale(product: object, segment: SegmentType | None) -> bool:
    """Whether this product's price takes the havale discount for this list:
    always for Perakende (the discount is cart-wide), by the product's switch
    for a B2B list."""
    if is_b2b(segment):
        return bool(getattr(product, HAVALE_SWITCH[segment]))
    return True


def discount_on(amount_incl_vat: Decimal, rate: Decimal) -> Decimal:
    """The havale discount on an amount after VAT, to the kuruş — as checkout
    takes it off a line (B2B) or off the cart (Perakende)."""
    return (amount_incl_vat * rate).quantize(CENT)


def excl_vat(amount_incl_vat: Decimal, vat_rate_percent: Decimal) -> Decimal:
    """An amount after VAT, before it: over (1 + VAT), half up to the kuruş."""
    return (amount_incl_vat / (1 + vat_rate_percent / 100)).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class HavaleOption:
    """One havale rate a price list can get, and from which cart subtotal."""

    rate: Decimal
    from_subtotal: Decimal
    # The next step's start, when there is one (a Perakende "1 – 29.999,99" band).
    below: Decimal | None


def options(segment: SegmentType | None, params: StoreParameters) -> list[HavaleOption]:
    """Every havale rate this list can get, lowest step first: the ladder's
    steps for Perakende (by default 5% and 7%), the fixed rate for B2B."""
    if is_b2b(segment):
        return [HavaleOption(B2B_HAVALE_RATE, Decimal("0.01"), None)]
    steps = [t for t in params.bank_transfer_tiers if t.rate > 0]
    return [
        HavaleOption(t.rate, t.threshold, steps[i + 1].threshold if i + 1 < len(steps) else None)
        for i, t in enumerate(steps)
    ]
