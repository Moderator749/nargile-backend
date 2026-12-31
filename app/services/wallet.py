"""Sultan Puan wallet: balance, expiry, and awards.

What a point is worth, how many an order earns and the annual bonus are store
parameters (``LoyaltyParameters``, edited under "Parametreler"); they are read
when an order is paid, not baked in here. Points expire one year after they are
earned.

The ledger keeps its original source names: ``PARAPUAN`` is a standard Sultan
Puan award and ``KUMBARA`` the annual bonus (which took over from Kumbarapuan),
so rows written before the rename read the same as rows written after it. The ledger is
append-only; the balance is derived by replaying it in order, with spending
consuming the soonest-expiring points first (FIFO by expiry). A row whose order was
cancelled is skipped, so points spent on it come back with their original expiry
and points earned on it (an approved order that was later cancelled) are void.

Campaign points (``app.services.point_campaigns``) are lots with a least cart of
their own. What is spent of them is written apart from standard points (a SPENT
row with the campaign's code), so each row draws on its own kind only: spending
one never moves the other, and a cancelled order gives each back to the lot it
came from, with that lot's expiry and terms.
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.money import format_tl
from app.models.loyalty import LoyaltyLedger, PointSource, TransactionType
from app.models.order import PAID_STATUSES, VOID_STATUSES, Order
from app.models.user import User
from app.services.perks import loyalty_perks
from app.services.store_parameters import DEFAULT_LOYALTY, LoyaltyParameters, load_parameters

POINT_LIFETIME = timedelta(days=365)
EXPIRY_WARNING = timedelta(days=30)

ZERO = Decimal("0.00")


def points_for(subtotal: Decimal, loyalty: LoyaltyParameters = DEFAULT_LOYALTY) -> int:
    """Standard Sultan Puan for a single order of this subtotal."""
    return loyalty.points_for(subtotal)


def net_paid(goods: Decimal, points_discount: Decimal) -> Decimal:
    """What Sultan Puan is earned on: the goods' total less the Sultan Puan
    spent on them, in TRY. The havale discount does not reduce it, and
    shipping is never part of it; never below zero."""
    return max((goods - points_discount).quantize(Decimal("0.01")), ZERO)


def earning_base(order: Order) -> Decimal:
    """What an order earns Sultan Puan on: its goods less the points spent.

    A ₺20,000 transfer earns on ₺20,000 (its 5% havale discount does not take
    it under the band); ₺25,000 with 3,000 points spent earns on ₺22,000;
    ₺4,000 with 2,000 points spent on ₺2,000 — under the band, so it counts
    toward the annual bonus instead; paid in full with points, on nothing.
    The band and the annual ceiling are judged on this too. Orders from before
    `points_discount` existed spent no points, so this is their goods' total.

    Since 2026-12-18 checkout fixes it on the order (`points_base`): only the
    lines whose product has "Sultan Puan Kazandırır" on count, less their share
    of the points spent. Orders from before then have none and earn as above.
    Since 2026-12-23 it is 0 on an order that took the ciro discount.
    """
    fixed = getattr(order, "points_base", None)
    if fixed is not None:
        return max(fixed, ZERO)
    return net_paid(order.total_amount, order.points_discount or ZERO)


def _milestone_amount():
    """`earning_base` in SQL, for the annual bonus's sum."""
    return func.greatest(
        func.coalesce(Order.points_base, Order.total_amount - func.coalesce(Order.points_discount, 0)), 0
    )


@dataclass
class Lot:
    entry_id: uuid.UUID
    source: str | None
    amount: int
    remaining: int
    created_at: datetime
    expires_at: datetime | None
    # Campaign points only: the campaign, and the least cart they are spent on.
    campaign_code: str | None = None
    min_cart: Decimal = ZERO


@dataclass
class MilestoneProgress:
    """Where a customer stands on the annual bonus."""

    # Paid order totals counted so far: within the rolling window, and after
    # the last bonus if there was one inside it.
    spent: Decimal
    target: Decimal
    bonus_points: int
    period_days: int
    # Where the count starts: the window's start, or the last bonus if later.
    counting_since: datetime
    # True when the last bonus falls inside the window (the count restarted there).
    restarted: bool

    @property
    def remaining(self) -> Decimal:
        return max(self.target - self.spent, Decimal("0.00"))


@dataclass
class Wallet:
    balance: int
    lots: list[Lot] = field(default_factory=list)  # live lots with points left, soonest expiry first
    expiring_soon: int = 0  # points expiring within EXPIRY_WARNING

    @property
    def standard(self) -> int:
        """Points with no least cart: Sultan Puan as it has always been."""
        return sum(lot.remaining for lot in self.lots if lot.campaign_code is None)

    @property
    def campaign_lots(self) -> list[Lot]:
        return [lot for lot in self.lots if lot.campaign_code is not None]

    def spendable(self, subtotal: Decimal) -> int:
        """What a cart with this much goods in it may spend."""
        return self.standard + sum(lot.remaining for lot in self.campaign_lots if subtotal >= lot.min_cart)

    def allocate(self, points: int, subtotal: Decimal) -> list[tuple[str | None, int]]:
        """How `points` are drawn for a cart of this subtotal: whatever expires
        soonest first, standard or campaign, so none runs out while a later one
        is spent. Campaign points only from their least cart up. (campaign code
        or None, points) for each kind, one SPENT row's worth."""
        parts: dict[str | None, int] = {}
        for lot in self.lots:  # soonest expiry first, those without one last
            used = min(lot.remaining, points) if subtotal >= lot.min_cart else 0
            if used:
                parts[lot.campaign_code] = parts.get(lot.campaign_code, 0) + used
                points -= used
        return list(parts.items())

    def without_campaign(self, code: str) -> "Wallet":
        """The same wallet with that campaign's points out of reach."""
        lots = [lot for lot in self.lots if lot.campaign_code != code]
        return Wallet(balance=sum(lot.remaining for lot in lots), lots=lots, expiring_soon=self.expiring_soon)


async def get_wallet(db: AsyncSession, user_id: uuid.UUID, now: datetime | None = None) -> Wallet:
    now = now or datetime.now(timezone.utc)
    rows = (
        await db.execute(
            select(LoyaltyLedger, Order.status)
            .outerjoin(Order, LoyaltyLedger.order_id == Order.id)
            .where(LoyaltyLedger.user_id == user_id)
            .order_by(LoyaltyLedger.created_at, LoyaltyLedger.id)
        )
    ).all()

    def is_credit(entry: LoyaltyLedger) -> bool:
        return entry.transaction_type == TransactionType.EARNED or (
            entry.transaction_type == TransactionType.ADJUSTMENT and entry.amount > 0
        )

    lots: list[Lot] = []
    # Of rows with one and the same moment, points given come before points spent.
    for entry, order_status in sorted(rows, key=lambda row: (row[0].created_at, not is_credit(row[0]))):
        at = entry.created_at
        if is_credit(entry):
            if order_status in VOID_STATUSES:
                continue  # points earned on an order that was later cancelled are void
            lots.append(Lot(
                entry.id, entry.source, entry.amount, entry.amount, at, entry.expires_at,
                entry.campaign_code, entry.min_cart,
            ))
            continue
        if entry.transaction_type == TransactionType.SPENT:
            if order_status in VOID_STATUSES:
                continue  # spending on a cancelled (or unpaid) order is void
            debit = entry.amount
        elif entry.transaction_type == TransactionType.ADJUSTMENT:
            debit = -entry.amount
        else:
            continue  # EXPIRED rows are informational; expiry is derived
        # Spend the soonest-expiring points that were still valid at that moment:
        # of the row's own kind, except that a removal by an admin goes on to
        # campaign points once the standard ones are gone.
        removal = entry.transaction_type == TransactionType.ADJUSTMENT
        for lot in sorted(
            (
                lot for lot in lots
                if lot.remaining > 0
                and (lot.expires_at is None or lot.expires_at > at)
                and (removal or lot.campaign_code == entry.campaign_code)
            ),
            key=lambda lot: (lot.campaign_code != entry.campaign_code, lot.expires_at is None, lot.expires_at or at),
        ):
            used = min(lot.remaining, debit)
            lot.remaining -= used
            debit -= used
            if debit == 0:
                break

    live = sorted(
        (lot for lot in lots if lot.remaining > 0 and (lot.expires_at is None or lot.expires_at > now)),
        key=lambda lot: (lot.expires_at is None, lot.expires_at or now),
    )
    return Wallet(
        balance=sum(lot.remaining for lot in live),
        lots=live,
        expiring_soon=sum(
            lot.remaining for lot in live if lot.expires_at is not None and lot.expires_at <= now + EXPIRY_WARNING
        ),
    )


async def _last_bonus(db: AsyncSession, user_id: uuid.UUID) -> datetime | None:
    """When the last annual bonus (or Kumbarapuan, its predecessor) was granted.

    A bonus whose order was later cancelled is void in the wallet, and is
    ignored here too: the spending it was for counts again toward the next one.
    """
    return await db.scalar(
        select(func.max(LoyaltyLedger.created_at))
        .outerjoin(Order, LoyaltyLedger.order_id == Order.id)
        .where(
            LoyaltyLedger.user_id == user_id,
            LoyaltyLedger.source == PointSource.KUMBARA,
            LoyaltyLedger.transaction_type == TransactionType.EARNED,
            (Order.status.is_(None)) | (Order.status.not_in(VOID_STATUSES)),
        )
    )


async def milestone_progress(
    db: AsyncSession,
    user_id: uuid.UUID,
    loyalty: LoyaltyParameters = DEFAULT_LOYALTY,
    now: datetime | None = None,
) -> MilestoneProgress:
    """The customer's paid spending toward the annual bonus.

    One indexed SUM over the customer's paid orders since the later of
    "`annual_period_days` ago" and their last bonus — so spending that earned a
    bonus never counts toward another, and spending older than the window drops
    out of it. Orders at or above `annual_order_ceiling` are left out. Each
    order counts its goods less the points spent on them (`earning_base`).
    """
    now = now or datetime.now(timezone.utc)
    window_start = now - timedelta(days=loyalty.annual_period_days)
    last = await _last_bonus(db, user_id)
    restarted = last is not None and last > window_start
    since = last if restarted else window_start
    amount = _milestone_amount()
    stmt = select(func.coalesce(func.sum(amount), 0)).where(
        Order.user_id == user_id,
        Order.status.in_(PAID_STATUSES),
        # A branch's or test account's order is no spending (Order.counts_as_sale).
        Order.counts_as_sale(),
        Order.paid_at > since,
        Order.paid_at <= now,
    )
    if loyalty.annual_order_ceiling:
        stmt = stmt.where(amount < loyalty.annual_order_ceiling)
    spent = await db.scalar(stmt)
    return MilestoneProgress(
        spent=Decimal(spent).quantize(Decimal("0.01")),
        target=loyalty.annual_spend_threshold,
        bonus_points=loyalty.annual_bonus_points,
        period_days=loyalty.annual_period_days,
        counting_since=since,
        restarted=restarted,
    )


async def award_for_paid_order(db: AsyncSession, order: Order, now: datetime) -> tuple[int, int]:
    """Grant Sultan Puan for an order that was just marked paid (order.paid_at =
    now, already flushed). Returns (standard, annual bonus) granted. Idempotent
    per order.

    The rules are the live store parameters: nothing at all while the program
    is switched off; the standard award for an order inside the band; and the
    annual bonus when this order brings the rolling spend to the target. Both
    go by `earning_base`, the goods less the points spent: spending Sultan
    Puan does not stop an order from earning, and a havale discount does not
    reduce it. An order that took the ciro discount has a base of 0: it earns
    neither.

    Points belong to the Perakende price list, Bireysel or Kurumsal; a Kafe,
    Toptan or Bayi account earns none — see ``app.services.perks.loyalty_perks``. Loading the buyer here rather than taking it as an
    argument keeps every caller (the admin API, the SLA job) out of the rule.
    """
    loyalty = (await load_parameters(db)).loyalty
    if not loyalty.enabled:
        return 0, 0
    buyer = await db.scalar(
        select(User).where(User.id == order.user_id).options(selectinload(User.segment))
    )
    if buyer is None or not loyalty_perks(buyer, buyer.segment.code if buyer.segment else None):
        return 0, 0
    if order.exclude_from_stock_and_reports or order.is_quote:
        # A branch's or test account's order earns nothing, and counts toward no bonus.
        return 0, 0

    already = await db.scalar(
        select(LoyaltyLedger.id).where(
            LoyaltyLedger.order_id == order.id, LoyaltyLedger.transaction_type == TransactionType.EARNED
        )
    )
    if already is not None:
        return 0, 0

    base = earning_base(order)
    standard = loyalty.points_for(base)
    if standard:
        rate = f"{loyalty.base_rate * 100:.2f}".rstrip("0").rstrip(".")
        db.add(LoyaltyLedger(
            user_id=order.user_id, order_id=order.id, amount=standard,
            transaction_type=TransactionType.EARNED, source=PointSource.PARAPUAN,
            created_at=now, expires_at=now + POINT_LIFETIME,
            note=f"%{rate} Sultan Puan · {order.order_number}",
        ))

    bonus = 0
    if loyalty.annual_bonus_points and base > 0 and loyalty.counts_toward_milestone(base):
        progress = await milestone_progress(db, order.user_id, loyalty, now)  # includes this order
        if progress.spent >= progress.target:
            bonus = loyalty.annual_bonus_points
            db.add(LoyaltyLedger(
                user_id=order.user_id, order_id=order.id, amount=bonus,
                transaction_type=TransactionType.EARNED, source=PointSource.KUMBARA,
                created_at=now, expires_at=now + POINT_LIFETIME,
                note=f"Yıllık Sultan Puan bonusu · son {loyalty.annual_period_days} günde {format_tl(progress.spent)}",
            ))
    return standard, bonus
