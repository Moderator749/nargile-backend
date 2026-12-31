"""Sultan Puan given by a campaign: who gets it, when, and on what terms.

Campaign points are a lot of their own in the ledger, beside the standard ones:
the row carries the campaign's code, the least cart they may be spent on
(`min_cart`) and their own `expires_at`. Standard points carry none of it
(`campaign_code` NULL, `min_cart` 0) and nothing here touches them.

**Yılbaşı 2027** (`NY2027_WELCOME_200`): 200 points for every account opened
from 1 January 00:00 to 3 January 2027 23:59:59, İstanbul time — by the sign-up
itself, or for an existing customer by an admin's button, which stays open one
day longer (to 4 January 23:59:59) for the messages of the last night. Once per account (a unique index holds it), for carts of ₺1,000 of goods
and up, valid 365 days from the grant.

One phone number spends them once: what an order spends keeps the numbers it
was placed under (`phone_keys`), and another account with any of them may not
spend its own. Points of an order that came to nothing do not count, so a
cancelled order frees the number again.
"""

import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.loyalty import LoyaltyLedger, TransactionType
from app.models.order import VOID_STATUSES, Order
from app.models.user import User

ISTANBUL = ZoneInfo("Europe/Istanbul")


@dataclass(frozen=True)
class PointCampaign:
    code: str
    name: str
    points: int
    min_cart: Decimal
    lifetime: timedelta
    # Open from `starts_at` up to, and not including, `ends_at`.
    starts_at: datetime
    ends_at: datetime
    # Until when an admin may still give it by hand (not included either).
    admin_ends_at: datetime

    def is_open(self, now: datetime) -> bool:
        """For new members: the gift that comes with the account."""
        return self.starts_at <= now < self.ends_at

    def is_open_to_admins(self, now: datetime) -> bool:
        return self.starts_at <= now < self.admin_ends_at


NEW_YEAR_2027 = PointCampaign(
    code="NY2027_WELCOME_200",
    name="Yılbaşı 2027",
    points=200,
    min_cart=Decimal("1000.00"),
    lifetime=timedelta(days=365),
    starts_at=datetime(2027, 1, 1, tzinfo=ISTANBUL),
    ends_at=datetime(2027, 1, 4, tzinfo=ISTANBUL),
    admin_ends_at=datetime(2027, 1, 5, tzinfo=ISTANBUL),
)

BY_SIGN_UP = "Yılbaşı 2027 yeni üyelik hediyesi"
BY_ADMIN = "Yılbaşı 2027 hediyesi · mağaza tarafından tanımlandı"


def clock() -> datetime:
    """The server's time; the tests put their own in its place."""
    return datetime.now(timezone.utc)


def phone_key(raw: str | None) -> str | None:
    """A number as it is compared: its last ten digits, so "0532 123 45 67",
    "+90 (532) 123-45-67" and "5321234567" are one. None when it is no number."""
    digits = re.sub(r"\D", "", raw or "")
    return digits[-10:] if len(digits) >= 7 else None


def phone_keys(*numbers: str | None) -> list[str]:
    return sorted({key for key in map(phone_key, numbers) if key})


async def grant(
    db: AsyncSession,
    user: User,
    now: datetime,
    *,
    admin_id: uuid.UUID | None = None,
    campaign: PointCampaign = NEW_YEAR_2027,
) -> bool:
    """Give `user` the campaign's points, once ever. False when the account has
    had them, two requests at the same moment included (the unique index
    decides). The caller checks the window and the account, and commits."""
    row = await db.execute(
        insert(LoyaltyLedger)
        .values(
            id=uuid.uuid4(),
            user_id=user.id,
            amount=campaign.points,
            transaction_type=TransactionType.EARNED,
            campaign_code=campaign.code,
            min_cart=campaign.min_cart,
            created_at=now,
            expires_at=now + campaign.lifetime,
            note=BY_ADMIN if admin_id else BY_SIGN_UP,
            created_by=admin_id,
        )
        .on_conflict_do_nothing(
            index_elements=["user_id", "campaign_code"],
            index_where=LoyaltyLedger.campaign_grant(),
        )
        .returning(LoyaltyLedger.id)
    )
    return row.scalar_one_or_none() is not None


async def spent_elsewhere(db: AsyncSession, user_id: uuid.UUID, keys: Iterable[str], campaign_code: str) -> bool:
    """Whether another account has spent this campaign's points under any of
    these phone numbers, on an order that still stands."""
    keys = list(keys)
    if not keys:
        return False
    return (
        await db.scalar(
            select(LoyaltyLedger.id)
            .join(Order, LoyaltyLedger.order_id == Order.id)
            .where(
                LoyaltyLedger.campaign_code == campaign_code,
                LoyaltyLedger.transaction_type == TransactionType.SPENT,
                LoyaltyLedger.user_id != user_id,
                LoyaltyLedger.phone_keys.overlap(keys),
                Order.status.not_in(VOID_STATUSES),
            )
            .limit(1)
        )
        is not None
    )


async def lock_spending(db: AsyncSession, user_id: uuid.UUID, keys: Iterable[str]) -> None:
    """Hold this account's points, then its phone numbers, until the order is
    written: two checkouts at the same moment (two tabs, or two accounts with
    one number) go one after the other, and the second sees what the first spent."""
    for name in (f"points:{user_id}", *(f"points-phone:{key}" for key in sorted(keys))):
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(name, 0))))
