"""Toptan Satış başvuruları: storing one and telling the team.

A new application posts a line to the panel's team channel (Ekip Kanalı) and
sends a short e-mail to WHOLESALE_NOTIFY_EMAILS (or every active admin). The
e-mail carries the business, its type, city and contact, and the panel link;
no SMS (the SMS templates are the customers').
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.admin_chat import AdminMessage
from app.models.user import User, UserRole
from app.models.wholesale import WholesaleApplication
from app.schemas.wholesale import WholesaleApplicationCreate
from app.services.notify import dispatch

logger = logging.getLogger(__name__)

SYSTEM_SENDER = "Sistem"
PURPOSE = "wholesale_application"

BUSINESS_LABELS = {
    "CAFE": "Kafe / Lounge",
    "RETAIL": "Perakende Mağaza",
    "WHOLESALE": "Toptancı / Bayi",
    "ECOMMERCE": "E-ticaret",
    "OTHER": "Diğer",
}
VOLUME_LABELS = {
    "lt10k": "10.000 TL altı",
    "10k-50k": "10.000–50.000 TL",
    "50k-150k": "50.000–150.000 TL",
    "gt150k": "150.000 TL üzeri",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def admin_link(application: WholesaleApplication) -> str:
    return f"{settings.SHOP_URL.rstrip('/')}/admin/wholesale?id={application.id}"


async def create(db: AsyncSession, payload: WholesaleApplicationCreate) -> WholesaleApplication:
    """The application as a row, with the team-channel line. The caller commits."""
    if not payload.consent:
        raise ValueError("KVKK aydınlatma metnini okuduğunuzu onaylayın.")
    application = WholesaleApplication(
        company_name=payload.company_name,
        contact_name=payload.contact_name,
        phone=payload.phone,
        email=payload.email,
        city=payload.city,
        district=payload.district,
        business_type=payload.business_type,
        product_groups=payload.product_groups,
        monthly_volume=payload.monthly_volume,
        tax_number=payload.tax_number,
        tax_office=payload.tax_office,
        note=payload.note,
        consent_at=_now(),
        locale=payload.locale,
        utm_source=payload.utm_source,
        utm_medium=payload.utm_medium,
        utm_campaign=payload.utm_campaign,
        referrer=payload.referrer,
    )
    db.add(application)
    await db.flush()
    place = ", ".join(p for p in (application.district, application.city) if p)
    db.add(
        AdminMessage(
            sender_id=None,
            sender_name=SYSTEM_SENDER,
            body=(
                f"Yeni toptan başvuru: {application.company_name} "
                f"({BUSINESS_LABELS.get(application.business_type, application.business_type)}, {place}). "
                f"Toptan Başvurular: {admin_link(application)}"
            ),
            created_at=_now(),
        )
    )
    return application


async def recipients(db: AsyncSession) -> list[str]:
    listed = [a.strip() for a in settings.WHOLESALE_NOTIFY_EMAILS.split(",") if a.strip()]
    if listed:
        return listed
    rows = await db.scalars(
        select(User.email).where(
            User.is_active.is_(True),
            User.role.in_([UserRole.SUPER_ADMIN.value, UserRole.ADMIN.value]),
            User.email.is_not(None),
            User.email != "",
        )
    )
    return sorted({e.strip().lower() for e in rows if "@" in (e or "")})


def mail_text(application: WholesaleApplication) -> tuple[str, str]:
    subject = f"Yeni toptan başvuru: {application.company_name}"
    lines = [
        f"Firma: {application.company_name}",
        f"Yetkili: {application.contact_name}",
        f"Telefon: +{application.phone}",
        f"E-posta: {application.email}",
        f"İl / İlçe: {application.city}" + (f" / {application.district}" if application.district else ""),
        f"İşletme türü: {BUSINESS_LABELS.get(application.business_type, application.business_type)}",
    ]
    if application.monthly_volume:
        lines.append(f"Tahmini aylık hacim: {VOLUME_LABELS.get(application.monthly_volume, application.monthly_volume)}")
    if application.product_groups:
        lines.append(f"Ürün grupları: {', '.join(application.product_groups)}")
    if application.utm_source:
        lines.append(f"Kaynak: {application.utm_source} / {application.utm_medium or '-'} / {application.utm_campaign or '-'}")
    lines += ["", f"Başvuruyu panelde açın: {admin_link(application)}"]
    return subject, "\n".join(lines)


async def notify(factory: async_sessionmaker, application_id) -> int:
    """E-mail the team about one application, after the response has gone.
    Returns how many e-mails were attempted; a failure is logged, never raised."""
    try:
        async with factory() as db:
            application = await db.get(WholesaleApplication, application_id)
            if application is None:
                return 0
            subject, text = mail_text(application)
            to = await recipients(db)
            for address in to:
                await dispatch.send_email(db, to=address, subject=subject, text=text, purpose=PURPOSE)
            await db.commit()
            return len(to)
    except Exception:  # noqa: BLE001 — a lost notice must not surface to the visitor
        logger.exception("Wholesale application notice failed for %s", application_id)
        return 0
