""""Gelince Haber Ver": back-in-stock alerts.

A visitor on a sold-out colour leaves an e-mail or a mobile number (with an
explicit consent tick) — `subscribe`. When that colour's central stock comes
back above zero, each pending alert gets ONE short message naming the product
and linking its page, and is closed (`notified_at`); it is never sent again.

How the moment is caught, in one place:

- every write of the central stock (`product_blueprint.sync_stock` — the
  product sheet and the panel's stock list — and `order_lifecycle`'s putting
  a cancelled order's goods back) calls `note_stock_change(db, variant_id,
  before, after)`. A rise from ≤ 0 to > 0 is remembered on the session;
- once that session commits, `_after_commit` starts `notify_back_in_stock`
  for those colours in a task of its own (its own session; a failure there is
  logged and never reaches the request that saved the stock);
- a scheduled job (every 15 minutes, `notify_back_in_stock(factory)` with no
  colours) sends whatever is still pending for a colour now in stock, so a
  write path that does not call the hook still notifies, a little later.

Alerts are taken with FOR UPDATE SKIP LOCKED and closed in the same
transaction as their send, so the hook and the job never both send one.

The text is utility only — the product's name and its address — as the shop's
messages must be (Law 4207): no wording about use, no offer, no discount.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import and_, event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.catalog import Inventory, Product, ProductVariant, WarehouseType
from app.models.stock_alert import StockAlert
from app.schemas.i18n import TRANSLATED_LOCALES, is_live
from app.services import storefront_cache
from app.services.notify import dispatch
from app.services.notify.phone import normalize_tr_mobile

logger = logging.getLogger("notify")

PURPOSE = "stock_alert"
_TR = ZoneInfo("Europe/Istanbul")
LOCALES = ("tr", *TRANSLATED_LOCALES)
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
#: The central pool, as checkout_engine.CENTRAL_STOCK (not imported: it imports this module's users).
CENTRAL_STOCK = WarehouseType.RETAIL_STOCK
_INFO_KEY = "stock_alert_restocked"
_BIND_KEY = "stock_alert_bind"
# A colour that crossed zero either way in this session (sold out, or back):
# the storefront's cached pages show the wrong button until they are dropped.
_CROSSED_KEY = "stock_alert_crossed"

#: Sends started by `_after_commit`, kept so they are not garbage-collected
#: mid-flight and so tests (and shutdown) can wait for them (`drain`).
_tasks: set[asyncio.Task] = set()


class AlertError(ValueError):
    """A request the shop cannot take; the message is for the visitor."""


# ── Contact ───────────────────────────────────────────────────────────────────


def parse_contact(raw: str | None) -> tuple[str | None, str | None]:
    """(email, phone) from what the visitor typed in the one field: an e-mail
    (lower-cased) or a Turkish mobile (normalised); AlertError otherwise."""
    value = (raw or "").strip()
    if not value:
        raise AlertError("E-posta adresi veya cep telefonu gerekli.")
    if "@" in value:
        if len(value) > 254 or not _EMAIL.match(value):
            raise AlertError("Geçerli bir e-posta adresi yazın.")
        return value.lower(), None
    phone = normalize_tr_mobile(value)
    if phone is None:
        raise AlertError("Geçerli bir cep telefonu numarası yazın.")
    return None, phone


# ── Stock test (the storefront's "Tükendi", as /admin/reports/out-of-stock) ───


def _on_hand():
    return func.coalesce(Inventory.quantity, 0)


def _with_stock(q):
    return q.outerjoin(
        Inventory, and_(Inventory.variant_id == ProductVariant.id, Inventory.warehouse_type == CENTRAL_STOCK)
    )


async def subscribe(
    db: AsyncSession, *, variant_id: uuid.UUID, contact: str, consent: bool, locale: str | None
) -> tuple[StockAlert, bool]:
    """Record an alert for a sold-out colour on sale; (alert, created). The
    same contact asking again for the same colour before it is back gets the
    existing alert (created False). The caller commits."""
    if consent is not True:
        raise AlertError("Bildirim için onay kutusunu işaretleyin.")
    email, phone = parse_contact(contact)
    row = (
        await db.execute(
            _with_stock(
                select(ProductVariant.id, ProductVariant.product_id, _on_hand())
                .join(Product, Product.id == ProductVariant.product_id)
            ).where(ProductVariant.id == variant_id, ProductVariant.is_active.is_(True), Product.on_storefront())
        )
    ).first()
    if row is None:
        raise LookupError("Ürün bulunamadı")
    _, product_id, on_hand = row
    if on_hand > 0:
        raise AlertError("Bu ürün şu anda stokta; hemen sipariş verebilirsiniz.")
    existing = await db.scalar(
        select(StockAlert).where(
            StockAlert.variant_id == variant_id,
            StockAlert.notified_at.is_(None),
            StockAlert.email == email if email else StockAlert.phone == phone,
        )
    )
    if existing is not None:
        return existing, False
    alert = StockAlert(
        variant_id=variant_id, product_id=product_id, email=email, phone=phone, consent=True,
        consent_at=datetime.now(timezone.utc), locale=locale if locale in LOCALES else "tr",
    )
    db.add(alert)
    await db.flush()
    return alert, True


# ── The hook on every central-stock write ─────────────────────────────────────


def note_stock_change(db: AsyncSession, variant_id: uuid.UUID, before: int | None, after: int | None) -> None:
    """Called where the central stock of a colour is written. A rise from
    nothing (≤ 0, or no row) to something is sent for once the session
    commits; a crossing of zero either way (back in stock, or sold out) drops
    the storefront's cached pages at once, so the product page, its shelves
    and the "Haber Ver" link in the notice show the new state right away
    rather than after the panel's minute-long refresh delay."""
    was, now = (before or 0) > 0, (after or 0) > 0
    if was == now:
        return
    db.info.setdefault(_CROSSED_KEY, set()).add(variant_id)
    db.info.setdefault(_BIND_KEY, db.bind)
    if now:
        db.info.setdefault(_INFO_KEY, set()).add(variant_id)


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    restocked = session.info.pop(_INFO_KEY, None) or set()
    crossed = session.info.pop(_CROSSED_KEY, None)
    bind = session.info.pop(_BIND_KEY, None)
    if not crossed or bind is None or not settings.BACKGROUND_JOBS:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # a script without a loop: the scheduled job catches it
        return
    factory = async_sessionmaker(bind, class_=AsyncSession, expire_on_commit=False)
    task = loop.create_task(_notify_quietly(factory, set(restocked)))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


@event.listens_for(Session, "after_rollback")
def _after_rollback(session: Session) -> None:
    session.info.pop(_INFO_KEY, None)
    session.info.pop(_CROSSED_KEY, None)
    session.info.pop(_BIND_KEY, None)


async def _notify_quietly(factory: async_sessionmaker, variant_ids: set[uuid.UUID]) -> None:
    """Drop the storefront's cache first (awaited), then send: whoever taps the
    notice's link gets the page as it now is, with the buy button."""
    try:
        await storefront_cache.refresh_now()
    except Exception:  # noqa: BLE001 — a stale page for a minute is no reason to stop
        logger.exception("storefront refresh after a stock change failed")
    if not variant_ids:
        return
    try:
        await notify_back_in_stock(factory, variant_ids)
    except Exception:  # noqa: BLE001 — a notice must never fail anything else
        logger.exception("back-in-stock notices failed for %d colour(s)", len(variant_ids))


async def drain() -> None:
    """Wait for the sends started after commits (tests, shutdown)."""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)


# ── Sending ───────────────────────────────────────────────────────────────────


def _localized(product: Product, lang: str) -> tuple[str, str]:
    """(name, page URL) in the alert's language when the product really is in
    it (a reviewed translation), else Turkish."""
    base = settings.INDEXNOW_SITE_URL.rstrip("/")
    found = (product.translations or {}).get(lang) if lang in TRANSLATED_LOCALES else None
    if found and is_live(found) and found.get("name"):
        return found["name"], f"{base}/{lang}/{product.slug}"
    return product.name, f"{base}/{product.slug}"


def message(name: str, url: str, lang: str, at: datetime | None = None) -> tuple[str, str]:
    """(subject, text) of the notice: the product, when, and its address.

    The time is there for the customer and for Netgsm: it drops a text that is
    word for word one it delivered to the same number shortly before (report
    status 13, "mükerrer"), which is what a second sign-up for the same product
    used to get (MR.02-02, 2026-12-07)."""
    stamp = (at or datetime.now(timezone.utc)).astimezone(_TR).strftime("%d.%m.%Y %H:%M")
    if lang == "en":
        return (
            f"Back in stock: {name}",
            f"Nargile Malzemesi: {name}, which you asked us about, is back in stock as of {stamp}: {url}",
        )
    if lang == "ar":
        return (
            f"متوفر مجددًا: {name}",
            f"Nargile Malzemesi: المنتج {name} الذي طلبت إشعارًا عنه متوفر مجددًا ({stamp}): {url}",
        )
    return (
        f"Yeniden stokta: {name}",
        f"Nargile Malzemesi: Haber vermemizi istediğiniz {name} {stamp} itibarıyla yeniden stokta: {url}",
    )


async def notify_back_in_stock(factory: async_sessionmaker, variant_ids: set[uuid.UUID] | None = None) -> int:
    """Send the pending alerts of colours now in stock (only `variant_ids`
    when given); each once, closed with `notified_at`. How many were sent."""
    sent = 0
    async with factory() as db:
        q = (
            _with_stock(
                select(StockAlert, Product, ProductVariant.color_name)
                .join(ProductVariant, ProductVariant.id == StockAlert.variant_id)
                .join(Product, Product.id == ProductVariant.product_id)
            )
            .where(
                StockAlert.notified_at.is_(None),
                ProductVariant.is_active.is_(True),
                Product.on_storefront(),
                _on_hand() > 0,
            )
            .order_by(StockAlert.id)
            .with_for_update(of=StockAlert, skip_locked=True)
        )
        if variant_ids is not None:
            if not variant_ids:
                return 0
            q = q.where(StockAlert.variant_id.in_(variant_ids))
        rows = (await db.execute(q)).all()
        now = datetime.now(timezone.utc)
        for alert, product, _colour in rows:
            name, url = _localized(product, alert.locale)
            subject, text = message(name, url, alert.locale, now)
            meta = {"stock_alert_id": alert.id, "variant_id": str(alert.variant_id)}
            try:
                if alert.email:
                    await dispatch.send_email(db, to=alert.email, subject=subject, text=text, purpose=PURPOSE)
                elif alert.phone:
                    await dispatch.send_sms(db, recipients=[(alert.phone, None)], text=text, purpose=PURPOSE, meta=meta)
            except Exception:  # noqa: BLE001 — logged; the alert still closes (once means once)
                logger.exception("back-in-stock notice %s failed", alert.id)
            alert.notified_at = now
            sent += 1
        await db.commit()
    if sent:
        logger.info("back-in-stock notices sent: %d", sent)
    return sent
