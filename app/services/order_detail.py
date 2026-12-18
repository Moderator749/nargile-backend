""""Siparişlerim" › an order in full, for the customer who placed it.

The order lines store ids, quantities and prices — frozen at checkout — but not
what the product was called or looked like. Those come from the catalogue as it
stands now, in one query for all the lines. A product that has been unpublished
or deleted since keeps its name on the line, but gets no link and no photo, so
the page never sends the customer to a 404 or shows an image that may be gone.

The amounts are the order's own, as recorded when it was placed: `total_amount`
is the goods before any discount, `discount_amount` every discount together
(volume, havale/EFT, Sultan Puan, a recovery's), `shipping_cost` the carriage.
"""

import uuid
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Product, ProductVariant
from app.models.order import Order
from app.schemas.i18n import TRANSLATED_LOCALES
from app.schemas.order import CustomerOrderItem, OrderDetailRead, OrderItemRead, OrderRead
from app.services.order_lifecycle import payable

ZERO = Decimal("0.00")


def _name(product: Product, lang: str | None) -> str:
    """The product's name in `lang` when it has one there, else the Turkish."""
    if lang in TRANSLATED_LOCALES:
        found = (product.translations or {}).get(lang) or {}
        if found.get("name"):
            return found["name"]
    return product.name


async def _lines(db: AsyncSession, order: Order, lang: str | None) -> list[CustomerOrderItem]:
    variant_ids = {item.variant_id for item in order.items}
    catalog: dict[uuid.UUID, tuple[ProductVariant, Product]] = {}
    if variant_ids:
        rows = await db.execute(
            select(ProductVariant, Product)
            .join(Product, ProductVariant.product_id == Product.id)
            .where(ProductVariant.id.in_(variant_ids))
        )
        catalog = {variant.id: (variant, product) for variant, product in rows.tuples().all()}

    lines = []
    for item in sorted(order.items, key=lambda i: i.id):
        base = OrderItemRead.model_validate(item).model_dump()
        found = catalog.get(item.variant_id)
        if found is None:                      # no catalogue row at all: the line alone
            lines.append(CustomerOrderItem(**base))
            continue
        variant, product = found
        live = bool(product.is_published) and not product.is_deleted
        lines.append(
            CustomerOrderItem(
                **base,
                sku=variant.sku,
                product_code=product.base_code,
                product_name=_name(product, lang),
                color_name=variant.color_name,
                product_id=product.id,
                product_slug=product.slug if live else None,
                image_url=product.image_url if live else None,
            )
        )
    return lines


async def customer_order_detail(db: AsyncSession, order: Order, lang: str | None = None) -> OrderDetailRead:
    """The order, its lines with their products, and its amounts broken down."""
    points = order.points_discount or ZERO
    recovery = order.recovery_discount or ZERO
    discount = order.discount_amount or ZERO
    return OrderDetailRead(
        **OrderRead.model_validate(order).model_dump(exclude={"items"}),
        items=await _lines(db, order, lang),
        subtotal=order.total_amount,
        points_discount=points,
        other_discount=max(discount - points - recovery, ZERO),
        grand_total=payable(order),
    )
