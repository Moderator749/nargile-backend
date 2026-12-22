"""Cari Ödeme: who may pay, how much, how the payment page is asked for, and
what PayTR's notification does to the row.

- Only a signed-in Toptan (WHOLESALE) or Bayi (DEALER) account. The group is
  read by the account's segment id (a loaded ``user.segment`` may be stale),
  and written on the row as it was at that moment.
- Between ``MIN_AMOUNT`` and ``MAX_AMOUNT`` TL, two decimals at most.
- Always a single charge: ``no_installment=1`` and ``max_installment=1`` are
  set here, never from settings, whatever checkout's installment settings are.
- PayTR has one notification URL per merchant, so its notification comes to
  the same ``/payments/paytr/callback`` as checkout's; the hash is checked
  there, and a ``merchant_oid`` starting with ``CARI`` is handed to
  :func:`apply_notification` (an order's always starts with ``ORD``).
"""

import logging
import re
import secrets
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.cari_payment import FAILED, PAID, PENDING, CariPayment
from app.models.user import CustomerAddress, CustomerSegment, SegmentType, User
from app.services import admin_seen
from app.services.paytr_service import TokenRequest, asked_amount_matches, kurus

logger = logging.getLogger(__name__)

MIN_AMOUNT = Decimal("100.00")
MAX_AMOUNT = Decimal("500000.00")
DESCRIPTION_MAX = 200
#: Payment pages one account may open in an hour: enough for a few honest
#: retries, not enough to flood PayTR or the table.
MAX_ATTEMPTS_PER_HOUR = 10

ALLOWED_SEGMENTS = (SegmentType.WHOLESALE, SegmentType.DEALER)
SEGMENT_LABELS = {SegmentType.WHOLESALE.value: "Toptan", SegmentType.DEALER.value: "Bayi"}
MERCHANT_OID_PREFIX = "CARI"

#: The one refusal every other group (and a guest checkout) gets.
NOT_ALLOWED = {
    "code": "CARI_NOT_ALLOWED",
    "message": "Cari ödeme yalnızca Toptan ve Bayi hesaplarına açıktır.",
}


class AmountError(ValueError):
    """The amount is missing, malformed or out of bounds; the message says why."""


def parse_amount(raw: object) -> Decimal:
    """A TL amount as the form sends it: a number, "1250.50", "1250,50" or
    "1.250,50". Two decimals at most, between the bounds."""
    if isinstance(raw, bool) or raw is None:
        raise AmountError("Geçerli bir tutar girin.")
    text = str(raw).strip().replace(" ", "").replace("₺", "").removesuffix("TL")
    if "," in text:
        # Turkish writing: dots group thousands, the comma is the decimal point.
        text = text.replace(".", "").replace(",", ".")
    if not re.fullmatch(r"\d+(\.\d{1,2})?", text):
        raise AmountError("Tutar en fazla iki ondalık basamaklı, pozitif bir sayı olmalıdır.")
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:  # pragma: no cover - the pattern already excludes it
        raise AmountError("Geçerli bir tutar girin.") from exc
    if amount < MIN_AMOUNT:
        raise AmountError("En az 100,00 TL ödeme yapılabilir.")
    if amount > MAX_AMOUNT:
        raise AmountError("Tek seferde en fazla 500.000,00 TL ödeme yapılabilir.")
    return amount.quantize(Decimal("0.01"))


def clean_description(raw: str | None) -> str | None:
    """The customer's note, on one line, without control characters."""
    if raw is None:
        return None
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", raw)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:DESCRIPTION_MAX] or None


async def segment_of(db: AsyncSession, user: User) -> SegmentType | None:
    if not user.segment_id:
        return None
    code = await db.scalar(select(CustomerSegment.code).where(CustomerSegment.id == user.segment_id))
    return SegmentType(code) if code else None


async def allowed_segment(db: AsyncSession, user: User) -> SegmentType | None:
    """The account's group if it may pay its cari here, else None."""
    if user.is_guest or not user.is_active:
        return None
    segment = await segment_of(db, user)
    return segment if segment in ALLOWED_SEGMENTS else None


def new_reference(now: datetime) -> str:
    """"CARI-20261218143012-7F3A2C": the time (UTC) and six random hex digits."""
    return f"CARI-{now:%Y%m%d%H%M%S}-{secrets.token_hex(3).upper()}"


def merchant_oid_for(reference: str) -> str:
    """PayTR takes letters and digits only: "CARI-2026…-7F3A2C" → "CARI2026…7F3A2C"."""
    return re.sub(r"[^A-Za-z0-9]", "", reference)[:64]


def is_cari_oid(oid: str) -> bool:
    return oid.startswith(MERCHANT_OID_PREFIX)


LOCALES = ("tr", "en", "ar")


def return_url(outcome: str, reference: str, locale: str = "tr") -> str:
    """Where PayTR sends the browser back: the storefront's Cari Ödeme page, on
    the same site checkout's own return pages are on, in the customer's
    language (Turkish has no prefix)."""
    base = settings.CARI_PAYMENT_RETURN_URL.strip()
    if not base:
        parts = urlsplit(settings.PAYTR_OK_URL)
        prefix = f"/{locale}" if locale in LOCALES and locale != "tr" else ""
        base = f"{parts.scheme}://{parts.netloc}{prefix}/account/cari-payment"
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}payment={outcome}&ref={quote(reference)}"


async def payer_details(db: AsyncSession, user: User) -> tuple[str, str, str]:
    """Name, address and phone for PayTR (it requires all three; none is used
    to ship anything). The account's first saved address, if it has one."""
    address = await db.scalar(
        select(CustomerAddress).where(CustomerAddress.user_id == user.id).order_by(CustomerAddress.kind).limit(1)
    )
    line = ""
    if address is not None:
        line = " ".join(str(v) for v in (
            address.address_line1 or " ".join(filter(None, (address.street, address.building_no))),
            address.neighbourhood, address.district, address.city,
        ) if v)
    name = user.full_name or user.email
    phone = user.phone or "-"
    return name, line or "-", phone


def token_request(
    payment: CariPayment, *, user_ip: str, email: str, name: str, address: str, phone: str, locale: str = "tr"
) -> TokenRequest:
    """The PayTR request for a cari payment: one line, the amount as typed,
    and a single charge — no installments, whatever the card offers."""
    return TokenRequest(
        user_ip=user_ip,
        merchant_oid=payment.merchant_oid,
        email=email,
        amount=payment.amount,
        lines=[(f"Cari hesap tahsilatı {payment.reference_code}", payment.amount, 1)],
        user_name=name,
        user_address=address,
        user_phone=phone,
        ok_url=return_url("ok", payment.reference_code, locale),
        fail_url=return_url("failed", payment.reference_code, locale),
        test_mode=payment.test_mode,
        timeout_minutes=settings.PAYTR_TIMEOUT_MINUTES,
        no_installment=1,
        max_installment=1,
    )


async def apply_notification(db: AsyncSession, form: dict[str, str]) -> str:
    """PayTR's (already verified) notification for a cari payment; answers what
    was done, for the log. Locked on the row. Only "paid" is final: PayTR's
    page lets the customer try again under the same reference, so a "failed"
    may be followed by the success that counts. A repeat of a notification
    already recorded changes nothing. The caller commits."""
    oid = form.get("merchant_oid", "")
    payment = await db.scalar(
        select(CariPayment).where(CariPayment.merchant_oid == oid).with_for_update()
        .execution_options(populate_existing=True)
    )
    if payment is None:
        logger.error("PayTR notification for unknown cari merchant_oid %s", oid)
        return "ignored_unknown_oid"
    success = form.get("status") == "success"
    if payment.status == PAID:
        return "ignored_duplicate_success" if success else "ignored_failed_after_success"
    was_failed = payment.status == FAILED
    if was_failed and not success:
        return "ignored_repeat_failed"
    if was_failed and payment.callback_payload == form:
        return "ignored_repeat_amount_mismatch"

    now = datetime.now(timezone.utc)
    total = form.get("total_amount", "")
    collected = int(total) if total.isdigit() else None
    payment.callback_payload = form
    payment.completed_at = now
    payment.pos_transaction_id = (form.get("transaction_id") or oid)[:64]
    if collected is not None:
        payment.collected_amount = Decimal(collected) / 100
    # Seen again: the outcome is news to the panel — to every admin — even if
    # the pending row was looked at.
    payment.admin_seen_at = None
    await admin_seen.forget_cari(db, payment.id)

    if success:
        if collected is None or collected != kurus(payment.amount) or not asked_amount_matches(form, payment.amount):
            # A single charge collects exactly what was asked; anything else is for a person.
            payment.status = FAILED
            payment.failure_reason = (
                f"Tahsil edilen tutar ({total or '-'} kuruş) beklenenden ({kurus(payment.amount)} kuruş) farklı: "
                "PayTR panelinden elle kontrol edin."
            )[:300]
            logger.error("PayTR cari %s collected %s kuruş, expected %s", oid, total, kurus(payment.amount))
            return "amount_mismatch_review"
        payment.status = PAID
        payment.paid_at = now
        payment.failure_reason = None
        return "revived_from_failed" if was_failed else "paid"

    payment.status = FAILED
    code = form.get("failed_reason_code") or ""
    msg = form.get("failed_reason_msg") or "Ödeme tamamlanamadı"
    payment.failure_reason = (f"{msg} (kod {code})" if code else msg)[:300]
    return "failed"
