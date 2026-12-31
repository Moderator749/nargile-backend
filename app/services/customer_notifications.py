"""In-site notifications ("Bildirimler"): who sees what, read tracking, and the
automatic triggers.

Who sees what — the one rule every customer read goes through (`_visible`):
published, not expired, published within the last 30 days, aimed at "ALL" or
at the viewer's own group (their segment; no segment = Perakende), and, when it
names a product, that product still on the storefront and not hidden from the
viewer by "Grup Erişim Kısıtlamaları". A Perakende account
cannot fetch a Kafe or Toptan price notification by any route: the list, the
count and marking one read all filter by it (a hidden one is a 404).
Admins see every group's, so the panel's own header is never short.

The automatic triggers (`scan`, every 5 minutes) compare each product on the
storefront with what they last saw of it (`notification_watch`):

- its lowest price per group, as the storefront charges it (TRY, else USD,
  else EUR, in TL at the day's TCMB rate), is not what it was, however small
  the difference — in the price's own currency, so a move of the exchange rate
  alone is never a price change — → "Fiyat Düştü" or "Fiyat Güncellendi" (a
  rise), old → new TL price (both at today's rate), for that group;
  groups that moved by the same amounts share one notification;
- no colour in stock before, one now → "Tekrar Stokta", for everyone;
- on the storefront for the first time → "Yeni Ürün", for the groups it is
  priced for, as soon as it is both priced and in stock. Until then it is kept
  as `unannounced`: stock that comes later is its first, not "Tekrar Stokta".

Every product on the storefront takes part, whatever its category.

In "Onay kuyruğu" mode (the default) they arrive as drafts for the panel to
approve; "Anında yayınla" publishes "Tekrar Stokta" at once. A price change and
a "Yeni Ürün" always wait for approval: the first because every kuruş makes one,
the second because an old product put back on the storefront for the first time
since the watch began looks the same. The panel can switch "Yeni Ürün" off: new
products are then only remembered. The very first scan of all, with nothing
remembered yet, finds the shop as it is; no product is new to it.

Anti-spam: one automatic notification per product, category and group within 24
hours: one that is out, or was turned down, holds back another of its kind. A
price draft still waiting, however long, is brought up to date instead: from
the price it started at to today's, a drop or a rise as that now is, and gone
when the price is back where it was. A product's "Yeni Ürün" stands
alone for its 24 hours, without a price or stock notification beside it; and
more than `BULK_LIMIT` changes in one scan (a bulk repricing) always wait for
approval, whatever the mode.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import and_, exists, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.catalog import CurrencyType, Inventory, Product, ProductVariant, VariantPrice, WarehouseType
from app.models.customer_notification import (
    ALL,
    AUTO_BACK_IN_STOCK,
    AUTO_NEW_PRODUCT,
    AUTO_PRICE_DROP,
    AUTO_PRICE_RISE,
    BACK_IN_STOCK,
    DRAFT,
    NEW_PRODUCT,
    PRICE_DROP,
    PRICE_RISE,
    PUBLISHED,
    CustomerNotification,
    CustomerNotificationRead,
    NotificationWatch,
)
from app.models.user import CustomerSegment, SegmentType, User, UserRole
from app.services.exchange_rates import Rates, get_rates
from app.services.pricing_engine import pick_price_row, row_in_try, to_try
from app.services.shop_settings import read_setting, save_setting
from app.services.tier_access import restrictions_for, visible

logger = logging.getLogger("notify")

GROUPS = tuple(s.value for s in SegmentType)  # RETAIL, CAFE, WHOLESALE, DEALER
GROUP_LABELS = {"RETAIL": "Perakende", "CAFE": "Kafe", "WHOLESALE": "Toptan", "DEALER": "Bayi"}
ADMIN_ROLES = {UserRole.SUPER_ADMIN.value, UserRole.ADMIN.value}

#: How far back a customer's list reaches, and a new notification's default life.
WINDOW_DAYS = 30
DEFAULT_VALID_DAYS = 30
MAX_VALID_DAYS = 365
#: One automatic notification per product, category and group in this window.
DEDUP_WINDOW = timedelta(hours=24)

MODE_KEY = "notify_auto_mode"
MODE_QUEUE, MODE_PUBLISH = "queue", "publish"
#: The threshold there used to be ("notify_price_drop_min_pct"): no longer read,
#: only answered to a panel page from before, which will not save without one.
RETIRED_MIN_DROP = Decimal("5")
#: "Yeni ürün bildirimi", on unless the panel has switched it off.
NEW_PRODUCTS_KEY = "notify_new_products"
ON, OFF = "on", "off"

PRODUCT_CTA = "Ürüne Git"
#: More changes than this in one scan is a bulk update: held for approval whatever the mode.
BULK_LIMIT = 25
#: The scan's advisory lock: two workers (or a manual run) never scan at once.
_SCAN_LOCK = 734_221_905


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── Settings ──────────────────────────────────────────────────────────────────


async def auto_settings(db: AsyncSession) -> dict:
    mode = await read_setting(db, MODE_KEY)
    return {
        "mode": MODE_PUBLISH if mode == MODE_PUBLISH else MODE_QUEUE,
        "min_drop_pct": RETIRED_MIN_DROP,
        "new_products": await read_setting(db, NEW_PRODUCTS_KEY) != OFF,
    }


async def save_auto_settings(
    db: AsyncSession, mode: str, admin_id=None, new_products: bool | None = None
) -> None:
    """`new_products` None: left as it is (a panel page older than the switch)."""
    await save_setting(db, MODE_KEY, mode, admin_id)
    if new_products is not None:
        await save_setting(db, NEW_PRODUCTS_KEY, ON if new_products else OFF, admin_id)


# ── Who sees what ─────────────────────────────────────────────────────────────

_segment_codes: dict[int, str] = {}


async def viewer_group(db: AsyncSession, user: User) -> str | None:
    """The viewer's group code; None for an admin (every group). Read from the
    account's segment id each time: an admin may have just moved them."""
    if user.role in ADMIN_ROLES:
        return None
    if user.segment_id is None:
        return SegmentType.RETAIL.value
    if user.segment_id not in _segment_codes:
        for sid, code in (await db.execute(select(CustomerSegment.id, CustomerSegment.code))).all():
            _segment_codes[sid] = SegmentType(code).value
    return _segment_codes.get(user.segment_id, SegmentType.RETAIL.value)


async def _visible(db: AsyncSession, user: User):
    """What this viewer gets: sent to their group, out now, and not about a
    product that is off the storefront or hidden from them ("Grup Erişim
    Kısıtlamaları", for their group or their account alone)."""
    N, now = CustomerNotification, _now()
    group, access = await viewer_group(db, user), await restrictions_for(db, user)
    product_live = exists(
        select(Product.id).where(Product.id == N.product_id, Product.on_storefront(), visible(access))
    )
    clauses = [
        N.status == PUBLISHED,
        N.published_at.is_not(None),
        N.published_at <= now,
        N.published_at > now - timedelta(days=WINDOW_DAYS),
        or_(N.expires_at.is_(None), N.expires_at > now),
        or_(N.product_id.is_(None), product_live),
    ]
    if group is not None:
        clauses.append(N.target_groups.overlap([ALL, group]))
    return and_(*clauses)


def _unread(user_id: uuid.UUID):
    R = CustomerNotificationRead
    return ~exists(select(R.notification_id).where(R.user_id == user_id, R.notification_id == CustomerNotification.id))


async def unread_count(db: AsyncSession, user: User) -> int:
    return await db.scalar(
        select(func.count(CustomerNotification.id)).where(await _visible(db, user), _unread(user.id))
    ) or 0


async def list_for(db: AsyncSession, user: User, limit: int = 100) -> list[tuple[CustomerNotification, datetime | None]]:
    """The viewer's notifications with when they read each: unread first, newest first."""
    R = CustomerNotificationRead
    N = CustomerNotification
    rows = await db.execute(
        select(N, R.read_at)
        .outerjoin(R, and_(R.notification_id == N.id, R.user_id == user.id))
        .where(await _visible(db, user))
        .order_by(R.read_at.is_(None).desc(), N.published_at.desc(), N.id.desc())
        .limit(limit)
    )
    return [(n, read_at) for n, read_at in rows.all()]


async def mark_read(db: AsyncSession, user: User, notification_id: int) -> bool:
    """False when the viewer may not see it (the caller answers 404)."""
    seen = await db.scalar(
        select(CustomerNotification.id).where(CustomerNotification.id == notification_id, await _visible(db, user))
    )
    if seen is None:
        return False
    await db.execute(
        pg_insert(CustomerNotificationRead)
        .values(user_id=user.id, notification_id=notification_id)
        .on_conflict_do_nothing()
    )
    await db.commit()
    return True


async def mark_all_read(db: AsyncSession, user: User) -> int:
    ids = (
        await db.scalars(select(CustomerNotification.id).where(await _visible(db, user), _unread(user.id)))
    ).all()
    if ids:
        await db.execute(
            pg_insert(CustomerNotificationRead)
            .values([{"user_id": user.id, "notification_id": i} for i in ids])
            .on_conflict_do_nothing()
        )
    await db.commit()
    return len(ids)


# ── Publishing ────────────────────────────────────────────────────────────────


def publish(n: CustomerNotification, now: datetime | None = None) -> None:
    now = now or _now()
    n.status = PUBLISHED
    n.rejected = False
    n.published_at = now
    n.expires_at = now + timedelta(days=n.valid_days or DEFAULT_VALID_DAYS)


async def product_url(db: AsyncSession, product_id: uuid.UUID | None) -> str | None:
    if product_id is None:
        return None
    slug = await db.scalar(select(Product.slug).where(Product.id == product_id))
    return f"/product/{slug}" if slug else None


# ── Automatic triggers ────────────────────────────────────────────────────────


def tl(amount: Decimal) -> str:
    """1850 → "1.850", 1690.5 → "1.690,50" (Turkish grouping)."""
    whole = amount == amount.to_integral_value()
    s = f"{amount:,.0f}" if whole else f"{amount:,.2f}"
    return s.replace(",", "§").replace(".", ",").replace("§", ".")


def tl2(amount: Decimal) -> str:
    """1850 → "1.850,00"."""
    return f"{amount:,.2f}".replace(",", "§").replace(".", ",").replace("§", ".")


def _groups_label(groups: list[str]) -> str:
    return ", ".join(GROUP_LABELS.get(g, g) for g in groups)


def _write_price_move(n: CustomerNotification, product: Product, groups: list[str], old: Decimal, new: Decimal) -> None:
    """The draft's prices, kind and words, in the three languages. A rise is
    said to be one: no "indirim", no "avantaj". The Turkish names the group, for
    the panel; a customer reads only their own."""
    drop = new < old
    n.old_price, n.new_price, n.target_groups = old, new, groups
    n.category, n.source = (PRICE_DROP, AUTO_PRICE_DROP) if drop else (PRICE_RISE, AUTO_PRICE_RISE)
    name, group = product.name, _groups_label(groups)
    n.title = f"{'Fiyat düştü' if drop else 'Fiyat güncellendi'}: {name}"[:120]
    n.body = (
        f"{name} {group} fiyatı {tl(old)} ₺ yerine artık {tl(new)} ₺ (KDV dahil)."
        if drop
        else f"{name} {group} fiyatı {tl(old)} ₺ iken {tl(new)} ₺ olarak güncellendi (KDV dahil)."
    )
    # As the card under the text writes them, on every language's page.
    was, now = f"{tl2(old)} TL", f"{tl2(new)} TL"
    en, ar = (((product.translations or {}).get(lang) or {}).get("name") or name for lang in ("en", "ar"))
    n.translations = {
        "en": {
            "title": f"{'Price reduced' if drop else 'Price updated'}: {en}"[:120],
            "body": f"The price of {en} {'is now ' + now + ' instead of ' + was if drop else 'has been updated from ' + was + ' to ' + now} (VAT included).",
        },
        "ar": {
            "title": f"{'انخفض السعر' if drop else 'تم تحديث السعر'}: {ar}"[:120],
            "body": f"{'انخفض سعر' if drop else 'تم تحديث سعر'} {ar} من {was} إلى {now} (شامل الضريبة).",
        },
    }


def _stock_text(name: str) -> tuple[str, str]:
    return f"Tekrar stokta: {name}"[:120], f"{name} yeniden stoklarımızda; tükenmeden siparişinizi verebilirsiniz."


def _new_product_text(name: str) -> tuple[str, str]:
    """No price in it: each group sees its own on the product's page."""
    return (
        f"Yeni ürün: {name}"[:120],
        f"{name} ürünlerimiz arasına katıldı; özelliklerini ürün sayfasında inceleyebilirsiniz.",
    )


@dataclass(frozen=True)
class Seen:
    """A group's price as the scan sees it: the amount as entered (`src`, after
    VAT) in its own currency, and what the storefront charges for it in TL."""

    src: Decimal
    cur: str
    tl: Decimal

    def stored(self) -> dict:
        return {"src": str(self.src), "cur": self.cur, "tl": str(self.tl)}

    @staticmethod
    def parse(raw) -> "Seen | None":
        """A watch entry: the current {"src","cur","tl"}, or the first version's
        bare TL string (a TRY price then)."""
        try:
            if isinstance(raw, dict):
                return Seen(Decimal(raw["src"]), str(raw["cur"]), Decimal(raw["tl"]))
            if raw is not None:
                value = Decimal(raw)
                return Seen(value, CurrencyType.TRY.value, value)
        except (InvalidOperation, KeyError, TypeError):
            pass
        return None


@dataclass
class Current:
    prices: dict[str, Seen] = field(default_factory=dict)
    in_stock: bool = False
    #: A foreign-currency price could not be put in TL (no rate): its prices
    #: are neither compared nor remembered this time.
    unpriced: bool = False

    @property
    def on_sale(self) -> bool:
        """Priced for at least one group, and in stock."""
        return bool(self.prices) and self.in_stock and not self.unpriced


async def _rates_or_none() -> Rates | None:
    try:
        return await get_rates()
    except Exception:  # RatesUnavailable, or anything else on the way to TCMB
        logger.warning("Notification scan: no TCMB rates; foreign-priced products skipped this time.")
        return None


async def _current_state(db: AsyncSession, product_ids: list[uuid.UUID] | None) -> tuple[dict[uuid.UUID, Current], Rates | None]:
    """{product: Current} for every product on the storefront, priced as the
    storefront prices it: per colour and group the row it charges (TRY, else
    USD, else EUR — `pricing_engine.pick_price_row`), in TL at the day's TCMB
    rate (`row_in_try`: retail whole lira); a group's price is its cheapest
    colour. Joined rather than listed: no query carries thousands of ids.
    The rates are only asked for when a foreign row is there to convert."""
    live = [Product.on_storefront()]
    if product_ids is not None:
        live.append(Product.id.in_(product_ids))
    ids = (await db.scalars(select(Product.id).where(*live))).all()
    state: dict[uuid.UUID, Current] = {pid: Current() for pid in ids}
    if not ids:
        return state, None
    rows = (
        await db.execute(
            select(ProductVariant.product_id, CustomerSegment.code, VariantPrice)
            .join(Product, Product.id == ProductVariant.product_id)
            .join(VariantPrice, VariantPrice.variant_id == ProductVariant.id)
            .join(CustomerSegment, CustomerSegment.id == VariantPrice.segment_id)
            .where(*live, ProductVariant.is_active.is_(True))
        )
    ).all()
    by_cell: dict[tuple[uuid.UUID, uuid.UUID, str], list[VariantPrice]] = {}
    for pid, code, row in rows:
        by_cell.setdefault((pid, row.variant_id, SegmentType(code).value), []).append(row)
    picked = {
        key: row
        for key, cell in by_cell.items()
        if (row := pick_price_row(cell, cell[0].segment_id)) is not None
    }
    foreign = any(CurrencyType(r.currency) != CurrencyType.TRY for r in picked.values())
    rates = await _rates_or_none() if foreign else None
    for (pid, _variant, group), row in picked.items():
        current = state.get(pid)
        if current is None:
            continue
        converted = row_in_try(row, rates, retail=group == SegmentType.RETAIL.value)
        if converted is None:
            current.unpriced = True
            continue
        seen = Seen(Decimal(row.price_incl_tax), CurrencyType(row.currency).value, converted[1])
        best = current.prices.get(group)
        if best is None or seen.tl < best.tl:
            current.prices[group] = seen
    stock_rows = await db.execute(
        select(ProductVariant.product_id)
        .join(Product, Product.id == ProductVariant.product_id)
        .join(Inventory, Inventory.variant_id == ProductVariant.id)
        .where(
            *live,
            ProductVariant.is_active.is_(True),
            Inventory.warehouse_type == WarehouseType.RETAIL_STOCK,
            Inventory.quantity > 0,
        )
        .distinct()
    )
    for (pid,) in stock_rows.all():
        if pid in state:
            state[pid].in_stock = True
    return state, rates


def _move(old: Seen, new: Seen, group: str, rates: Rates | None) -> tuple[Decimal, Decimal] | None:
    """(old TL, new TL) when the price changed, either way, else None.

    In the same currency the price as entered is compared — so the exchange
    rate is never a "price change" — and the old price is put in TL at today's
    rate, beside the new one, so the anchor is honest. A change of currency
    compares the TL figures themselves. No change the customer can see (the
    same whole lira) is none."""
    if old.cur != new.cur:
        before, after = old.tl, new.tl
    elif old.src == new.src:
        return None
    elif new.cur == CurrencyType.TRY.value:
        before, after = old.src, new.src
    else:
        before, after = to_try(old.src, old.cur, rates, retail=group == SegmentType.RETAIL.value), new.tl
    if before is None or before <= 0 or after <= 0 or before == after:
        return None
    return before, after


async def _recent_back_in_stock(db: AsyncSession, product_id: uuid.UUID, now: datetime):
    return (
        await db.scalars(
            select(CustomerNotification)
            .where(
                CustomerNotification.product_id == product_id,
                CustomerNotification.category == BACK_IN_STOCK,
                CustomerNotification.source == AUTO_BACK_IN_STOCK,
                CustomerNotification.created_at > now - DEDUP_WINDOW,
            )
            .order_by(CustomerNotification.created_at.desc())
        )
    ).all()


def _new_auto(**fields) -> CustomerNotification:
    return CustomerNotification(status=DRAFT, cta_label=PRODUCT_CTA, valid_days=DEFAULT_VALID_DAYS, **fields)


def _covered(n: CustomerNotification) -> list[str]:
    return list(GROUPS) if ALL in n.target_groups else list(n.target_groups)


def _start(draft: CustomerNotification, old: Decimal) -> Decimal:
    """Where a waiting draft's price began, at today's rate. `old` is the price
    it ended at, as today's rate has it: a foreign price waiting since another
    bulletin moves its start along by the same share."""
    if draft.old_price is None or draft.new_price is None or draft.new_price == old:
        return draft.old_price if draft.old_price is not None else old
    return (draft.old_price * old / draft.new_price).quantize(Decimal("0.01"))


async def _emit_price_moves(db, product, moves: list[tuple[str, Decimal, Decimal]], now: datetime) -> tuple[int, int]:
    """`moves` = [(group, old, new)]. Always drafts. Returns (created, updated);
    a draft taken back because the price is where it began counts as updated."""
    N = CustomerNotification
    rows = (
        await db.scalars(
            select(N)
            .where(
                N.product_id == product.id,
                N.source.in_((AUTO_PRICE_DROP, AUTO_PRICE_RISE)),
                or_(N.status == DRAFT, N.created_at > now - DEDUP_WINDOW),
            )
            .order_by(N.created_at.desc(), N.id.desc())
        )
    ).all()
    waiting = [n for n in rows if n.status == DRAFT and not n.rejected]
    settled = [n for n in rows if n not in waiting]

    def held(group: str, old: Decimal, new: Decimal) -> bool:
        """Nothing changed, or one of this kind is out (or was turned down) within 24 hours."""
        kind = PRICE_DROP if new < old else PRICE_RISE
        return new == old or any(n.category == kind and group in _covered(n) for n in settled)

    created = updated = 0

    def add(groups: list[str], old: Decimal, new: Decimal, since: datetime) -> None:
        nonlocal created
        n = _new_auto(product_id=product.id, cta_url=f"/product/{product.slug}", created_at=since)
        _write_price_move(n, product, groups, old, new)
        db.add(n)
        created += 1

    fresh: dict[tuple[Decimal, Decimal], list[str]] = {}
    changed: dict[int, dict[str, tuple[Decimal, Decimal]]] = {}
    for group, old, new in sorted(moves, key=lambda m: GROUPS.index(m[0])):
        draft = next((n for n in waiting if group in _covered(n)), None)
        if draft is not None:
            start = _start(draft, old)
            # Whole lira rounded on two bulletins: a lira apart is where it began.
            back = start != draft.old_price and draft.old_price is not None and abs(start - new) <= 1
            changed.setdefault(draft.id, {})[group] = (new if back else start, new)
        elif not held(group, old, new):
            fresh.setdefault((old, new), []).append(group)

    for draft in waiting:
        if draft.id not in changed:
            continue
        parts: dict[tuple[Decimal, Decimal], list[str]] = {}
        for group, (old, new) in changed[draft.id].items():
            if not held(group, old, new):
                parts.setdefault((old, new), []).append(group)
        updated += 1
        # Groups whose price did not move this time keep the draft as it is.
        rest = [g for g in _covered(draft) if g not in changed[draft.id]]
        if rest and draft.old_price is not None and draft.new_price is not None:
            _write_price_move(draft, product, rest, draft.old_price, draft.new_price)
        elif rest:
            draft.target_groups = rest  # its prices were taken off by hand
        elif parts:
            (old, new), groups = parts.popitem()
            _write_price_move(draft, product, groups, old, new)
        else:
            await db.delete(draft)
        for (old, new), groups in parts.items():
            add(groups, old, new, draft.created_at)
    for (old, new), groups in fresh.items():
        add(groups, old, new, now)
    return created, updated


async def _emit_back_in_stock(db, product, mode: str, now: datetime) -> int:
    if await _recent_back_in_stock(db, product.id, now):
        return 0
    title, body = _stock_text(product.name)
    n = _new_auto(
        title=title, body=body, category=BACK_IN_STOCK, source=AUTO_BACK_IN_STOCK, target_groups=[ALL],
        product_id=product.id, cta_url=f"/product/{product.slug}",
    )
    if mode == MODE_PUBLISH:
        publish(n, now)
    db.add(n)
    return 1


async def _emit_new_product(db, product, groups: list[str]) -> int:
    """A draft whatever the mode, for the `groups` it has a price for. Once per
    product: one written by hand in the panel counts too."""
    if await db.scalar(
        select(CustomerNotification.id)
        .where(CustomerNotification.product_id == product.id, CustomerNotification.category == NEW_PRODUCT)
        .limit(1)
    ):
        return 0
    title, body = _new_product_text(product.name)
    db.add(
        _new_auto(
            title=title, body=body, category=NEW_PRODUCT, source=AUTO_NEW_PRODUCT,
            target_groups=[ALL] if len(groups) == len(GROUPS) else groups,
            product_id=product.id, cta_url=f"/product/{product.slug}",
        )
    )
    return 1


async def scan(db: AsyncSession, product_ids: list[uuid.UUID] | None = None, now: datetime | None = None) -> dict:
    """Compare the storefront with what was last seen, write the notifications
    the changes call for, remember what is seen now, commit. `product_ids`
    narrows it (tests, a single product)."""
    now = now or _now()
    if not await db.scalar(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": _SCAN_LOCK}):
        return {"skipped": True, "created": 0, "updated": 0, "seen": 0, "bulk": False}
    settings_ = await auto_settings(db)
    mode, announce_new = settings_["mode"], settings_["new_products"]
    state, rates = await _current_state(db, product_ids)
    if not state:
        await db.commit()
        return {"skipped": False, "created": 0, "updated": 0, "seen": 0, "bulk": False}
    watch_q = select(NotificationWatch)
    if product_ids is not None:
        watch_q = watch_q.where(NotificationWatch.product_id.in_(product_ids))
    watched = {w.product_id: w for w in (await db.scalars(watch_q)).all()}
    # Nothing remembered at all yet: this scan meets the shop as it is.
    first_scan = not watched and await db.scalar(select(NotificationWatch.product_id).limit(1)) is None
    # A "Yeni Ürün" of the last 24 hours stands alone; one turned down does not.
    just_announced = set(
        (
            await db.scalars(
                select(CustomerNotification.product_id).where(
                    CustomerNotification.source == AUTO_NEW_PRODUCT,
                    CustomerNotification.rejected.is_(False),
                    CustomerNotification.created_at > now - DEDUP_WINDOW,
                )
            )
        ).all()
    )
    created = updated = 0
    products: dict[uuid.UUID, Product] = {}

    async def product_of(pid):
        if pid not in products:
            products[pid] = await db.get(Product, pid)
        return products[pid]

    # First pass: what changed. Nothing is written until the size is known.
    price_events: list[tuple[uuid.UUID, list[tuple[str, Decimal, Decimal]]]] = []
    stock_events: list[uuid.UUID] = []
    new_events: list[tuple[uuid.UUID, list[str]]] = []
    for pid, current in state.items():
        stored = {g: seen.stored() for g, seen in sorted(current.prices.items())}
        w = watched.get(pid)
        if w is None:
            # First sight. Not while a price could not be put in TL: it is
            # first seen once the rate is back.
            if current.unpriced:
                continue
            w = NotificationWatch(
                product_id=pid, prices=stored, in_stock=current.in_stock, unannounced=not first_scan
            )
            db.add(w)
        if w.unannounced:
            # Not on sale before now: its price moves and its first stock are no
            # news of their own. Switched off, it still stops being new here, so
            # switching on later does not announce what came in the meantime.
            if current.on_sale:
                w.unannounced = False
                if announce_new:
                    new_events.append((pid, [g for g in GROUPS if g in current.prices]))
        elif pid not in just_announced:
            moves = []
            prices = {} if current.unpriced else current.prices
            for group, new in prices.items():
                old = Seen.parse(w.prices.get(group))
                if old is None:
                    continue  # this group's first sight
                moved = _move(old, new, group, rates)
                if moved is not None:
                    moves.append((group, *moved))
            if moves:
                price_events.append((pid, moves))
            if current.in_stock and not w.in_stock:
                stock_events.append(pid)
        if not current.unpriced and w.prices != stored:
            # The day's rate too: remembered, never announced.
            w.prices = stored
        if w.in_stock != current.in_stock:
            w.in_stock = current.in_stock

    # A bulk repricing or a big delivery (an exchange-rate drop, a worksheet
    # applied, a stock import) is not news product by product: past the limit
    # its notifications wait in the queue even in "Anında yayınla".
    changes = len(price_events) + len(stock_events) + len(new_events)
    bulk = changes > BULK_LIMIT
    emit_mode = MODE_QUEUE if bulk else mode
    for pid, moves in price_events:
        c, u = await _emit_price_moves(db, await product_of(pid), moves, now)
        created += c
        updated += u
    for pid in stock_events:
        created += await _emit_back_in_stock(db, await product_of(pid), emit_mode, now)
    for pid, groups in new_events:
        created += await _emit_new_product(db, await product_of(pid), groups)
    if bulk and mode == MODE_PUBLISH:
        logger.warning("Notification scan: %d changes at once, held in the approval queue.", changes)
    await db.commit()
    if created or updated:
        logger.info("Notification scan: %d created, %d updated.", created, updated)
    return {"skipped": False, "created": created, "updated": updated, "seen": len(state), "bulk": bulk}


async def scan_job(factory: async_sessionmaker) -> None:
    async with factory() as db:
        await scan(db)
