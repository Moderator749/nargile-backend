import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.api.v1.payments import client_ip
from app.core.database import get_db
from app.core.security import (
    NO_PASSWORD,
    create_session_token,
    hash_password_async,
    needs_rehash,
    verify_password_async,
)
from app.models.user import (
    AccountType,
    AddressKind,
    CustomerAddress,
    CustomerProfile,
    CustomerSegment,
    SegmentType,
    User,
    UserRole,
)
from app.schemas.address import InternationalAddress, StructuredAddress
from app.schemas.registration import RegistrationCreate
from app.schemas.user import GuestClaim, GuestStart, LoginRequest, Token, UserMe, UserRead
from app.services.b2b_intake import application_for
from app.services.loyalty_service import get_user_loyalty_balance
from app.services import point_campaigns
from app.services.marketing_consent import prompt_due
from app.services.perks import loyalty_perks
from app.services.store_parameters import load_parameters

router = APIRouter(prefix="/auth", tags=["auth"])


def _address(
    user_id: uuid.UUID, kind: AddressKind, address: StructuredAddress | InternationalAddress
) -> CustomerAddress:
    """Both shapes are a subset of the same columns, and both name their country,
    so the row says which of the two it is without being told."""
    return CustomerAddress(user_id=user_id, kind=kind, **address.model_dump())


def _profile(user_id: uuid.UUID, payload: RegistrationCreate) -> CustomerProfile:
    """The sign-up form minus the login: who they are and who to invoice. One row
    per self-registered account, however little of it applies."""
    company = payload.company
    return CustomerProfile(
        user_id=user_id,
        national_id=payload.national_id,
        international_kind=payload.international_kind,
        contact_name=payload.contact_name,
        billing_entity_type=company.entity_type if company else None,
        company_title=company.title if company else None,
        tax_plate_name=company.tax_plate_name if company else None,
        tax_office=company.tax_office if company else None,
        tax_number=company.tax_number if company else None,
    )


# New accounts per client address per window, so a script cannot open them by
# the hundred for a campaign's points. Roomy on purpose: a mobile operator puts
# many phones behind one address. In-process, like the login count below.
SIGN_UPS, SIGN_UP_WINDOW = 20, 10 * 60
_sign_ups: dict[str, deque[float]] = defaultdict(deque)


def _limit_sign_ups(request: Request) -> None:
    now = time.monotonic()
    # Addresses whose window has passed are dropped, so the table stays small.
    if len(_sign_ups) > 5000:
        for address in [a for a, seen in _sign_ups.items() if not seen or now - seen[-1] > SIGN_UP_WINDOW]:
            del _sign_ups[address]
    hits = _sign_ups[client_ip(request) or "?"]
    while hits and now - hits[0] > SIGN_UP_WINDOW:
        hits.popleft()
    if len(hits) >= SIGN_UPS:
        raise HTTPException(
            status_code=429, detail="Kısa sürede çok fazla üyelik denemesi yapıldı. Lütfen 10 dakika sonra tekrar deneyin."
        )
    hits.append(now)


async def _welcome_points(db: AsyncSession, user: User) -> None:
    """The Yılbaşı 2027 gift for an account that has just come to be, while the
    campaign is open. Every new account trades at Perakende; an export one has
    no Sultan Puan to spend. Not committed: it stands or falls with the account."""
    now = point_campaigns.clock()
    if not point_campaigns.NEW_YEAR_2027.is_open(now) or not loyalty_perks(user, SegmentType.RETAIL):
        return
    if (await load_parameters(db)).loyalty.enabled:
        await point_campaigns.grant(db, user, now)


@router.post("/register", response_model=UserRead, status_code=status.HTTP_201_CREATED)
async def register(payload: RegistrationCreate, request: Request, db: AsyncSession = Depends(get_db)):
    """Create an account of one of the three kinds. See
    :class:`~app.schemas.registration.RegistrationCreate` for what each needs."""
    _limit_sign_ups(request)
    if await db.scalar(select(User.id).where(func.lower(User.email) == payload.email, User.is_guest.is_(False))):
        raise HTTPException(status_code=409, detail="Email already registered")
    if payload.username and await db.scalar(
        select(User.id).where(func.lower(User.username) == payload.username.lower())
    ):
        raise HTTPException(status_code=409, detail="Username already taken")

    # Self-service sign-ups are always RETAIL, whatever kind of account it is.
    # The B2B segments (CAFE/WHOLESALE/DEALER) unlock lower prices, so they are
    # an admin's to grant — from the queue a firm joins the moment it registers.
    retail_id = await db.scalar(
        select(CustomerSegment.id).where(CustomerSegment.code == SegmentType.RETAIL)
    )
    if retail_id is None:
        raise HTTPException(status_code=500, detail="Default segment not configured")

    # One box on the form covers both channels; the moment it was ticked is
    # what the consent record is, so the server's clock stamps it.
    consented_at = datetime.now(timezone.utc) if payload.marketing_consent else None
    user = User(
        email=payload.email,
        username=payload.username,
        hashed_password=await hash_password_async(payload.password),
        full_name=payload.full_name,
        phone=payload.phone,
        landline_phone=payload.landline_phone,
        account_type=payload.account_type,
        segment_id=retail_id,
        marketing_email_consent_at=consented_at,
        marketing_sms_consent_at=consented_at,
        # The sign-up form asks, so the one-time card never has to.
        consent_prompted_at=datetime.now(timezone.utc),
    )
    db.add(user)
    await db.flush()  # user.id for everything hanging off it

    db.add(_profile(user.id, payload))
    if payload.billing_address is not None:
        db.add(_address(user.id, AddressKind.BILLING, payload.billing_address))
    if payload.company is not None and payload.company.address is not None:
        db.add(_address(user.id, AddressKind.CORPORATE_BILLING, payload.company.address))

    # A firm puts itself in the approval queue by registering: it should never
    # be left trading at retail with nobody aware of it.
    application = application_for(user.id, payload)
    if application is not None:
        db.add(application)
    await _welcome_points(db, user)

    await db.commit()
    await db.refresh(user)
    return user


# Failed logins per account name per window, so guessing a password — six
# characters is enough for a customer — stays slow. Counted per name, not per
# client address: the API sits behind the storefront's proxy, where one
# address is many shoppers. A success clears the count. In-process: one per
# worker, which is enough to blunt a script.
LOGIN_FAILURES, LOGIN_WINDOW = 10, 15 * 60
_failures: dict[str, deque[float]] = defaultdict(deque)


def _recent_failures(name: str, now: float) -> deque[float]:
    failures = _failures[name]
    while failures and now - failures[0] > LOGIN_WINDOW:
        failures.popleft()
    return failures


@router.post("/login", response_model=Token)
async def login(payload: LoginRequest, db: AsyncSession = Depends(get_db)):
    """Either the e-mail address or the username, both matched case-insensitively."""
    given = payload.email.strip().lower()
    now = time.monotonic()
    failures = _recent_failures(given, now)
    if len(failures) >= LOGIN_FAILURES:
        raise HTTPException(
            status_code=429,
            detail="Çok fazla hatalı giriş denemesi. Lütfen 15 dakika sonra tekrar deneyin.",
        )
    result = await db.execute(
        select(User)
        .where(or_(func.lower(User.email) == given, func.lower(User.username) == given), User.is_guest.is_(False))
        .order_by(User.created_at)
        .limit(1)
    )
    user = result.scalars().first()
    if not user or not await verify_password_async(payload.password, user.hashed_password):
        failures.append(now)
        raise HTTPException(status_code=401, detail="Invalid credentials")
    _failures.pop(given, None)
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account disabled")
    # An account from the old store signs in with its OpenCart password once;
    # from then on it has a bcrypt hash like everyone else.
    if needs_rehash(user.hashed_password):
        user.hashed_password = await hash_password_async(payload.password)
        await db.commit()

    return Token(access_token=create_session_token(user))


ACCOUNT_EXISTS = "Bu e-posta adresiyle kayıtlı bir hesabınız var. Lütfen giriş yapın."


async def _account_with(db: AsyncSession, email: str) -> uuid.UUID | None:
    """The account (not a guest) that already has this e-mail address."""
    return await db.scalar(select(User.id).where(func.lower(User.email) == email.lower(), User.is_guest.is_(False)))


@router.post("/guest", response_model=Token, status_code=status.HTTP_201_CREATED)
async def start_guest(payload: GuestStart, db: AsyncSession = Depends(get_db)):
    """"Üye olmadan devam et": a session for one guest checkout.

    Each call is a buyer of its own — a new guest row, even for an address a
    guest has used before — so nobody who knows an e-mail address can see
    another guest's orders, addresses or points. An address that belongs to an
    account is sent to sign in instead: its orders belong in that account.
    The checkout's own box asks for campaign consent, so the one-time card
    never does.
    """
    if await _account_with(db, payload.email):
        raise HTTPException(status_code=409, detail=ACCOUNT_EXISTS)
    retail_id = await db.scalar(select(CustomerSegment.id).where(CustomerSegment.code == SegmentType.RETAIL))
    if retail_id is None:
        raise HTTPException(status_code=500, detail="Default segment not configured")
    user = User(
        email=payload.email,
        full_name=payload.full_name,
        phone=payload.phone,
        hashed_password=NO_PASSWORD,
        is_guest=True,
        account_type=AccountType.INDIVIDUAL,
        segment_id=retail_id,
        role=UserRole.CUSTOMER,
        consent_prompted_at=datetime.now(timezone.utc),
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return Token(access_token=create_session_token(user))


@router.post("/guest/claim", response_model=Token)
async def claim_guest(
    payload: GuestClaim,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """A guest sets a password on its order's confirmation: the guest becomes an
    account, keeping its orders and points. Not when the address already has
    an account — those orders are followed from the order page or by
    "Kargo Takip". Every earlier session of the guest ends."""
    user = await db.get(User, current_user.id)
    if user is None or not user.is_guest:
        raise HTTPException(status_code=409, detail="Bu oturum zaten bir hesaba ait.")
    if await _account_with(db, user.email):
        raise HTTPException(status_code=409, detail=ACCOUNT_EXISTS)
    user.hashed_password = await hash_password_async(payload.password)
    user.is_guest = False
    user.token_version = (user.token_version or 0) + 1
    try:
        await db.flush()
        await _welcome_points(db, user)
        await db.commit()
    except IntegrityError:  # an account took the address a moment ago
        await db.rollback()
        raise HTTPException(status_code=409, detail=ACCOUNT_EXISTS)
    await db.refresh(user)
    return Token(access_token=create_session_token(user))


@router.post("/refresh", response_model=Token)
async def refresh_session(user: User = Depends(get_current_user)):
    """A fresh token for a session still alive: the storefront asks on each
    visit, so a session ends only after a whole lifetime without one (30 days
    for a customer, a day for the panel's staff). An expired or ended token
    cannot be refreshed — that is a new login."""
    return Token(access_token=create_session_token(user))


@router.get("/me", response_model=UserMe)
async def read_me(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # Fetch the code explicitly: lazy-loading user.segment fails under AsyncSession.
    segment_code = None
    if user.segment_id is not None:
        segment_code = await db.scalar(
            select(CustomerSegment.code).where(CustomerSegment.id == user.segment_id)
        )
    return UserMe.model_validate(user).model_copy(
        update={
            "segment_code": segment_code,
            "loyalty_balance": await get_user_loyalty_balance(db, user.id),
            "marketing_email_consent": user.marketing_email_consent_at is not None,
            "marketing_sms_consent": user.marketing_sms_consent_at is not None,
            "consent_prompt_due": user.role == UserRole.CUSTOMER and not user.is_guest and prompt_due(user),
        }
    )
