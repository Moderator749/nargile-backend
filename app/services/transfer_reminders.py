"""Unpaid havale/EFT reminders: an SMS and an e-mail at the 2nd and the 24th
hour of the 48 a bank-transfer order waits for the money (order_tasks cancels
it at 48). A recovered order ("WhatsApp ile Kurtar", the failed card page's
"Havale/EFT ile öde") counts its hours from `recovered_at`, as its 48 do.

Only the order and the payment: what to pay, to which account, for which order
(4207 — no product talk). Each step has its switch and text in "SMS Ayarları"
(sms_settings.TRANSFER_REMINDER_1 / _2); the switch covers the e-mail too.

Never twice: `orders.transfer_reminders_sent` is raised and committed before
anything leaves, so a crash after that misses a reminder rather than repeating
it. Quiet hours 22:00–09:00 Istanbul: nothing goes, the next run after 09:00
sends what fell due overnight. Left out: quotes, "Şube / Test" orders and
orders placed from a staff account (Order.placed_by_staff).
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html import escape
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.money import format_tl
from app.models.bank_account import BankAccount
from app.models.order import Order, OrderStatus, PaymentMethod
from app.models.user import User
from app.services import mailer, payment_info, sms_settings
from app.services.notify import dispatch
from app.services.order_sms import _phone

logger = logging.getLogger("notify")

TR = ZoneInfo("Europe/Istanbul")
FIRST_AFTER = timedelta(hours=2)
SECOND_AFTER = timedelta(hours=24)
#: The order is cancelled at 48 h (order_tasks.SLA_HOURS): nothing in its last hour.
LAST_SEND_BEFORE = timedelta(hours=47)
QUIET_FROM, QUIET_UNTIL = 22, 9  # Istanbul hours


def quiet(now: datetime) -> bool:
    hour = now.astimezone(TR).hour
    return hour >= QUIET_FROM or hour < QUIET_UNTIL


def due_step(sent: int, waited: timedelta) -> int | None:
    """The reminder to send now (1 or 2), or None. A first one that fell due
    while nothing could go (quiet hours, a stopped server) is skipped once the
    second is due: the customer gets one message, the later one."""
    if waited >= LAST_SEND_BEFORE:
        return None
    if sent < 2 and waited >= SECOND_AFTER:
        return 2
    if sent < 1 and waited >= FIRST_AFTER:
        return 1
    return None


def payable(order: Order) -> Decimal:
    """What the transfer must be: the goods and shipping less every discount
    (havale, volume, Sultan Puan — all in `discount_amount`)."""
    return order.total_amount + (order.shipping_cost or Decimal("0")) - (order.discount_amount or Decimal("0"))


def order_link(order: Order, user: User | None = None) -> str:
    """Where the reminder sends the buyer: a member to the order's page (after
    signing in), a guest — who has no password to sign in with — to the
    signed, read-only payment summary (app.services.payment_info)."""
    if user is not None and user.is_guest:
        return payment_info.payment_info_link(order)
    return f"{settings.SHOP_URL.rstrip('/')}/orders/{order.id}/confirmation"


@dataclass(frozen=True)
class Account:
    bank: str
    holder: str
    iban: str

    @property
    def line(self) -> str:
        return f"IBAN: {self.iban} ({self.bank}, {self.holder})"


async def accounts(db: AsyncSession) -> list[Account]:
    rows = await db.scalars(
        select(BankAccount).where(BankAccount.is_active.is_(True)).order_by(BankAccount.sort_order, BankAccount.id)
    )
    return [Account(a.bank_name, a.account_holder, a.iban) for a in rows]


def values(order: Order, user: User, account: Account | None) -> dict[str, str]:
    name = (user.full_name or (order.shipping_address or {}).get("full_name") or "").strip()
    return {
        "Name": name or "Değerli müşterimiz",
        "OrderNo": order.order_number,
        "Amount": format_tl(payable(order)),
        "Iban": account.line if account else "Banka bilgileri sipariş sayfanızdadır",
        "Link": order_link(order, user),
    }


def reminder_mail(order: Order, user: User, step: int, banks: list[Account]) -> mailer.Mail:
    """The e-mail beside the SMS: the same facts, every active account listed."""
    name = (user.full_name or "").strip()
    greeting = f"Sayın {name}," if name else "Sayın müşterimiz,"
    amount = format_tl(payable(order))
    lead = (
        "Siparişinizin havale/EFT ödemesi bekleniyor."
        if step == 1
        else "Siparişinizin ödemesi henüz bize ulaşmadı. Ödemesi alınmayan siparişler 48 saat sonunda iptal edilir."
    )
    link = order_link(order, user)
    # A guest's link opens the payment summary, not the order.
    text_label, link_label = (
        ("Ödeme bilgileriniz", "Ödeme bilgilerinizi görüntüleyin") if user.is_guest
        else ("Siparişiniz", "Siparişinizi görüntüleyin")
    )
    bank_text = [f"  - {a.bank} · {a.holder} · {a.iban}" for a in banks] or ["  - Sipariş sayfanızda yer alır."]
    text = "\n".join(
        [
            greeting,
            "",
            lead,
            "",
            f"Sipariş No: {order.order_number}",
            f"Ödenecek Tutar: {amount}",
            "Hesap bilgileri:",
            *bank_text,
            "Lütfen açıklamaya sipariş numaranızı yazınız.",
            "",
            f"{text_label}: {link}",
            "",
            f"{settings.SHOP_NAME}\n{settings.SHOP_URL}",
            f"Sorularınız için: {settings.SHOP_SUPPORT_PHONE} · {settings.SHOP_SUPPORT_EMAIL}",
        ]
    )
    bank_html = "".join(
        f"<li>{escape(a.bank)} · {escape(a.holder)} · <strong>{escape(a.iban)}</strong></li>" for a in banks
    ) or "<li>Sipariş sayfanızda yer alır.</li>"
    html = f"""\
<div style="font-family:Arial,Helvetica,sans-serif;color:#1d1d1f;line-height:1.6;max-width:600px">
  <p>{escape(greeting)}</p>
  <p><strong>{escape(lead)}</strong></p>
  <p>Sipariş No: <strong>{escape(order.order_number)}</strong><br />
    Ödenecek Tutar: <strong>{escape(amount)}</strong></p>
  <p>Hesap bilgileri:</p>
  <ul>{bank_html}</ul>
  <p>Lütfen açıklamaya sipariş numaranızı yazınız.</p>
  <p><a href="{escape(link)}" style="color:#b4122b">{escape(link_label)} →</a></p>
  <p><strong>{escape(settings.SHOP_NAME)}</strong><br />
    <span style="color:#6e6e73;font-size:13px">Sorularınız için: {escape(settings.SHOP_SUPPORT_PHONE)} · <a href="mailto:{escape(settings.SHOP_SUPPORT_EMAIL)}" style="color:#b4122b">{escape(settings.SHOP_SUPPORT_EMAIL)}</a></span></p>
</div>"""
    subject = "Havale/EFT ödemeniz bekleniyor" if step == 1 else "Siparişinizin ödemesi bekleniyor"
    return mailer.Mail(to=user.email, subject=f"{subject} · {order.order_number}", text=text, html=html)


def _waiting():
    """Bank-transfer orders still waiting for the money that may get a reminder."""
    return (
        select(Order)
        .where(
            Order.status == OrderStatus.AWAITING_TRANSFER,
            Order.payment_method == PaymentMethod.BANK_TRANSFER,
            Order.counts_as_sale(),  # no quote, no Şube / Test, no staff account's order
            Order.transfer_reminders_sent < 2,
        )
        .order_by(Order.created_at)
    )


async def send_due(factory: async_sessionmaker, now: datetime | None = None) -> int:
    """Send every reminder due now; how many orders got one."""
    now = now or datetime.now(timezone.utc)
    if quiet(now):
        return 0
    sent_count = 0
    async with factory() as db:
        config = await sms_settings.load(db)
        banks = await accounts(db)
        orders = (await db.scalars(_waiting())).all()
        for order in orders:
            start = order.recovered_at or order.created_at
            step = due_step(order.transfer_reminders_sent, now - start)
            if step is None:
                continue
            # Claim it first, committed: never twice, even if sending fails.
            claimed = await db.execute(
                Order.__table__.update()
                .where(Order.id == order.id, Order.transfer_reminders_sent == order.transfer_reminders_sent)
                .values(transfer_reminders_sent=step)
            )
            await db.commit()
            if claimed.rowcount != 1:
                continue
            event = sms_settings.TRANSFER_REMINDER_1 if step == 1 else sms_settings.TRANSFER_REMINDER_2
            template = config.templates[event]
            if not template.enabled:
                continue
            user = await db.get(User, order.user_id)
            if user is None:
                continue
            sent_count += 1
            try:
                number = _phone(order, user)
                if number:
                    await dispatch.send_sms(
                        db,
                        recipients=[(number, user.id)],
                        text=sms_settings.render(template.text, values(order, user, banks[0] if banks else None)),
                        purpose=event,
                        meta={"order_id": str(order.id), "order_number": order.order_number},
                    )
                if user.email:
                    await mailer.send(reminder_mail(order, user, step, banks))
            except Exception:  # noqa: BLE001 — a failed reminder never stops the others
                logger.exception("Transfer reminder %s for order %s failed", step, order.order_number)
    if sent_count:
        logger.info("Transfer reminders: %d sent.", sent_count)
    return sent_count

