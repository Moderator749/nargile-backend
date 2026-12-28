"""Admin "Genel Bakış": exchange rates, members, B2B applications and sales KPIs."""

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin_user
from app.core.database import get_db
from app.models.b2b import ApplicationStatus, B2BApplication
from app.models.order import PAID_STATUSES, Order, PaymentMethod
from app.models.user import SegmentType, User, UserRole
from app.schemas.b2b import DashboardRead, GroupSalesRow, PeriodTotals
from app.services.exchange_rates import RatesUnavailable, get_rates
from app.services.reports import SEGMENT_LABELS

router = APIRouter(prefix="/admin", tags=["admin-dashboard"])

TR = ZoneInfo("Europe/Istanbul")
PAID = PAID_STATUSES
ZERO = Decimal("0.00")
# The customer group matrix, top to bottom; "Toplam" closes it.
GROUP_ROWS = (SegmentType.DEALER, SegmentType.WHOLESALE, SegmentType.CAFE, SegmentType.RETAIL)


def period_starts(now: datetime) -> dict[str, datetime]:
    """Start of today (00:00), this week (Monday), month and year, in Turkey time."""
    local = now.astimezone(TR)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return {
        "daily": midnight,
        "weekly": midnight - timedelta(days=local.weekday()),
        "monthly": midnight.replace(day=1),
        "yearly": midnight.replace(month=1, day=1),
    }


async def _sales(db: AsyncSession, since: datetime) -> tuple[PeriodTotals, list[GroupSalesRow]]:
    """Paid orders since `since` (by payment date); amounts are what the customer paid.

    In total and by customer group, both added up from the same rows. The group
    is the one kept on the order when it was placed, so an account that moves to
    another group takes no past sale with it; an order without one is Perakende,
    as in Raporlar."""
    paid = Order.total_amount + Order.shipping_cost - Order.discount_amount
    rows = (
        await db.execute(
            select(
                Order.segment_code.label("segment"),
                func.count().label("orders"),
                func.coalesce(func.sum(paid), 0).label("total"),
                func.coalesce(
                    func.sum(case((Order.payment_method == PaymentMethod.CREDIT_CARD, paid), else_=0)), 0
                ).label("card"),
                func.coalesce(
                    func.sum(case((Order.payment_method == PaymentMethod.BANK_TRANSFER, paid), else_=0)), 0
                ).label("transfer"),
            )
            .where(
                Order.status.in_(PAID),
                Order.paid_at.is_not(None),
                Order.paid_at >= since,
                Order.counts_as_sale(),  # no quote, no branch's or test account's order
            )
            .group_by(Order.segment_code)
        )
    ).all()
    q = lambda v: Decimal(v).quantize(ZERO)  # noqa: E731
    totals = PeriodTotals(
        order_count=sum(r.orders for r in rows),
        order_total=q(sum(r.total for r in rows)),
        card_total=q(sum(r.card for r in rows)),
        transfer_total=q(sum(r.transfer for r in rows)),
    )
    matrix = []
    for group in GROUP_ROWS:
        mine = [r for r in rows if (r.segment or SegmentType.RETAIL) == group]
        matrix.append(GroupSalesRow(
            group=group,
            label=SEGMENT_LABELS[group],
            order_count=sum(r.orders for r in mine),
            net_total=q(sum(r.total for r in mine)),
        ))
    matrix.append(GroupSalesRow(
        group="TOTAL", label="Toplam", order_count=totals.order_count, net_total=totals.order_total
    ))
    return totals, matrix


@router.get("/dashboard", response_model=DashboardRead)
async def dashboard(_admin: User = Depends(get_current_admin_user), db: AsyncSession = Depends(get_db)):
    try:
        rates = await get_rates()
        usd, eur, rates_date = rates.try_per_unit["USD"], rates.try_per_unit["EUR"], rates.bulletin_date.isoformat()
    except RatesUnavailable:
        usd = eur = rates_date = None

    totals, group_sales = {}, {}
    for period, since in period_starts(datetime.now(TR)).items():
        totals[period], group_sales[period] = await _sales(db, since)
    return DashboardRead(
        usd_try=usd,
        eur_try=eur,
        rates_date=rates_date,
        member_count=await db.scalar(select(func.count()).select_from(User).where(User.role == UserRole.CUSTOMER)),
        pending_applications=await db.scalar(
            select(func.count()).select_from(B2BApplication).where(B2BApplication.status == ApplicationStatus.PENDING)
        ),
        **totals,
        group_sales=group_sales,
    )
